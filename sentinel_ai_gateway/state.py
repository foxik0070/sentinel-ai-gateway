"""Priority queue, backend state (temporary removal after failures) and metrics."""
import asyncio
import heapq
import ipaddress
import itertools
import logging
import time
from collections import OrderedDict

log = logging.getLogger("uvicorn.error")    # the logger that reaches the journal


class QueueFull(Exception):
    pass


class PriorityGate:
    """Limits concurrent requests to a backend, with priority: interactive chat
    (priority 0) overtakes batch jobs (1). FIFO within a priority."""

    def __init__(self, limit: int):
        self.limit = limit
        self.running = 0
        self._waiting = []
        self._seq = itertools.count()

    @property
    def queued(self) -> int:
        return len(self._waiting)

    async def enter(self, priority: int, max_queue: int = 0, timeout: float = 0):
        if self.running < self.limit and not self._waiting:
            self.running += 1
            return
        # Only those that would go first count: a queue of batch jobs does not turn a chat away.
        if max_queue and sum(1 for w in self._waiting if w[0] <= priority) >= max_queue:
            raise QueueFull
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (priority, next(self._seq), fut))
        try:
            await (asyncio.wait_for(fut, timeout) if timeout else fut)
        except (asyncio.CancelledError, asyncio.TimeoutError) as e:
            # The client left or the wait was too long: a slot already given goes back.
            if fut.done() and not fut.cancelled():
                self.leave()
            else:
                self._waiting = [x for x in self._waiting if x[2] is not fut]
                heapq.heapify(self._waiting)
            if isinstance(e, asyncio.TimeoutError):
                raise QueueFull from None
            raise

    def leave(self):
        while self._waiting:
            _, _, fut = heapq.heappop(self._waiting)
            if not fut.done():
                fut.set_result(None)   # the slot passes straight to the next one
                return
        self.running = max(0, self.running - 1)


class KeyLimiter:
    """Limits how many requests a single API key (client) may have in flight at once,
    across all backends. Without this, one key can fill every backend's queue and
    starve every other key sharing it (DoS lever from a single leaked key).

    Non-blocking by design: a key over its limit is refused (429) right away instead
    of being queued, so it cannot silently starve others either way."""

    def __init__(self, limit: int):
        self.limit = limit
        self._running = {}      # client name -> count

    def enter(self, name: str) -> bool:
        if self.limit <= 0:     # 0 = disabled
            return True
        if self._running.get(name, 0) >= self.limit:
            return False
        self._running[name] = self._running.get(name, 0) + 1
        return True

    def leave(self, name: str):
        n = self._running.get(name, 0)
        if n <= 1:
            self._running.pop(name, None)
        else:
            self._running[name] = n - 1


class WrongKeys:
    """Counts the requests with a wrong key: at most `limit` a minute for one address (an IPv6 /64), the table
    holds at most `entries` addresses."""

    def __init__(self, limit: int, entries: int = 10000):
        self.limit, self.entries = limit, entries
        self.hits = OrderedDict()   # address -> [start of its minute, count]
        self.total = 0

    def hit(self, address: str) -> bool:
        """Counts one. False = the address is over its limit."""
        try:
            ip = ipaddress.ip_address(address)
            if ip.version == 6:
                address = str(ipaddress.ip_network((int(ip), 64), strict=False))
        except ValueError:
            pass
        now = time.monotonic()
        entry = self.hits.get(address)
        if entry is None or now - entry[0] >= 60:
            entry = self.hits[address] = [now, 0]
        self.hits.move_to_end(address)
        if len(self.hits) > self.entries:
            self.hits.popitem(last=False)
        entry[1] += 1
        self.total += 1
        return entry[1] <= self.limit


class BackendState:
    def __init__(self, backend, fail_threshold: int, cooldown: int, clients: int = 1):
        self.b = backend
        self.gate = PriorityGate(backend.max_concurrency)
        self.fail_threshold = fail_threshold
        self.cooldown = cooldown
        self.failures_in_row = 0
        self.unreachable_in_row = 0   # those of failures_in_row that a good probe disproves
        self.out_until = 0.0
        self.out_unreachable = False  # taken out by a failed connection or probe
        self.reported_out = False     # in the log as taken out and not yet as back
        self.last_error = ""
        # A request can fail because of what is in it: one client's failures alone do not take the backend away
        # from the others, only from that client.
        self.clients_needed = min(2, max(1, clients))
        self.failing = set()          # clients behind the failures in a row
        self.client_failures = {}     # client -> its own failures in a row
        self.client_out = {}          # client -> until when it skips this backend
        # metrics
        self.requests = {"ok": 0, "error": 0}
        self.probe_failures = 0
        self.latency_sum = 0.0
        self.latency_count = 0
        self.tokens = {"prompt": 0, "completion": 0}
        self.first_token_sum = 0.0
        self.first_token_count = 0
        self.queue_wait_sum = 0.0
        self.queue_wait_count = 0
        self.by_client = {}
        # active probe
        self.probe_ok = None          # None = not probed yet
        self.last_probe = 0.0
        self.probe_error = ""

    @property
    def available(self) -> bool:
        return time.time() >= self.out_until

    def available_for(self, who: str) -> bool:
        return self.available and time.time() >= self.client_out.get(who, 0)

    def success(self, latency: float, usage: dict = None, who: str = None):
        self.failures_in_row = self.unreachable_in_row = 0
        self.failing.clear()
        self.client_failures.pop(who, None)
        self.client_out.pop(who, None)
        self.out_until = 0.0
        self._report_back()
        self.requests["ok"] += 1
        self.latency_sum += latency
        self.latency_count += 1
        for api_key, k in (("prompt_tokens", "prompt"), ("completion_tokens", "completion")):
            try:
                self.tokens[k] += int((usage or {}).get(api_key) or 0)
            except (TypeError, ValueError):
                pass

    def client(self, name: str):
        self.by_client[name] = self.by_client.get(name, 0) + 1

    def first_token(self, seconds: float):
        self.first_token_sum += seconds
        self.first_token_count += 1

    def queue_wait(self, seconds: float):
        self.queue_wait_sum += seconds
        self.queue_wait_count += 1

    def probed(self, ok: bool, error: str = ""):
        """Result of the active probe: a failure takes the backend out like a failed request, but is counted
        apart from the requests. A success only proves that
        the backend can be reached: it does not end a cooldown caused by requests that failed otherwise."""
        self.probe_ok, self.last_probe, self.probe_error = ok, time.time(), error[:200]
        if ok:
            self.failures_in_row -= self.unreachable_in_row
            self.unreachable_in_row = 0
            if self.out_unreachable:
                self.out_until = 0.0
                self._report_back()
        else:
            self.failure("probe: " + error, unreachable=True, request=False)

    def failure(self, error: str, unreachable: bool = False, counts: bool = True, who: str = None,
                request: bool = True):
        """counts=False: recorded, but does not help to take the backend out. who: the client whose request
        failed; None when the failure has nothing to do with a request (a probe, the gateway's own key)."""
        if request:
            self.requests["error"] += 1
        else:
            self.probe_failures += 1
        self.last_error = error[:300]
        if not counts:
            return
        self.failures_in_row += 1
        self.unreachable_in_row += unreachable
        if who is not None and not unreachable:
            self.failing.add(who)
            self.client_failures[who] = self.client_failures.get(who, 0) + 1
            if self.client_failures[who] >= self.fail_threshold:
                self.client_out[who] = time.time() + self.cooldown
            if len(self.failing) < self.clients_needed:
                return
        if self.failures_in_row >= self.fail_threshold:
            self.out_until = time.time() + self.cooldown
            self.out_unreachable = unreachable
            if not self.reported_out:       # once, not again after every cooldown of a dead backend
                self.reported_out = True
                log.warning("backend %s taken out for %d s: %s", self.b.name, self.cooldown, self.last_error[:200])

    def _report_back(self):
        if self.reported_out:
            self.reported_out = False
            log.info("backend %s is back", self.b.name)

    def summary(self) -> dict:
        return {
            "name": self.b.name, "type": self.b.type, "model": self.b.model,
            "available": self.available,
            "unavailable_for_s": max(0, round(self.out_until - time.time())),
            "running": self.gate.running, "queued": self.gate.queued,
            "max_concurrency": self.b.max_concurrency,
            "requests": dict(self.requests),
            "avg_latency_s": round(self.latency_sum / self.latency_count, 3) if self.latency_count else None,
            "tokens": dict(self.tokens),
            "avg_first_token_s": round(self.first_token_sum / self.first_token_count, 3) if self.first_token_count else None,
            "avg_queue_wait_s": round(self.queue_wait_sum / self.queue_wait_count, 3) if self.queue_wait_count else None,
            "clients": dict(self.by_client),
            "probe": {"ok": self.probe_ok, "age_s": round(time.time() - self.last_probe) if self.last_probe else None,
                      "error": self.probe_error, "failures": self.probe_failures},
            "last_error": self.last_error,
        }


def _label(v: str) -> str:
    """A label value for Prometheus: backslash, quote and newline must be escaped."""
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def prometheus(states: list, refused_keys: int = 0) -> str:
    lines = [
        "# HELP sentinel_ai_gateway_requests_total Requests per backend and result",
        "# TYPE sentinel_ai_gateway_requests_total counter",
    ]
    for s in states:
        for v, n in s.requests.items():
            lines.append(f'sentinel_ai_gateway_requests_total{{backend="{s.b.name}",result="{v}"}} {n}')
    lines += ["# TYPE sentinel_ai_gateway_probe_failures_total counter"]
    for s in states:
        lines.append(f'sentinel_ai_gateway_probe_failures_total{{backend="{s.b.name}"}} {s.probe_failures}')
    lines += ["# TYPE sentinel_ai_gateway_latency_seconds summary"]
    for s in states:
        lines.append(f'sentinel_ai_gateway_latency_seconds_sum{{backend="{s.b.name}"}} {s.latency_sum:.3f}')
        lines.append(f'sentinel_ai_gateway_latency_seconds_count{{backend="{s.b.name}"}} {s.latency_count}')
    lines += ["# TYPE sentinel_ai_gateway_tokens_total counter"]
    for s in states:
        for k, n in s.tokens.items():
            lines.append(f'sentinel_ai_gateway_tokens_total{{backend="{s.b.name}",kind="{k}"}} {n}')
    lines += ["# TYPE sentinel_ai_gateway_first_token_seconds summary"]
    for s in states:
        lines.append(f'sentinel_ai_gateway_first_token_seconds_sum{{backend="{s.b.name}"}} {s.first_token_sum:.3f}')
        lines.append(f'sentinel_ai_gateway_first_token_seconds_count{{backend="{s.b.name}"}} {s.first_token_count}')
    lines += ["# TYPE sentinel_ai_gateway_queue_wait_seconds summary"]
    for s in states:
        lines.append(f'sentinel_ai_gateway_queue_wait_seconds_sum{{backend="{s.b.name}"}} {s.queue_wait_sum:.3f}')
        lines.append(f'sentinel_ai_gateway_queue_wait_seconds_count{{backend="{s.b.name}"}} {s.queue_wait_count}')
    lines += ["# TYPE sentinel_ai_gateway_client_requests_total counter"]
    for s in states:
        for c, n in sorted(s.by_client.items()):
            lines.append(f'sentinel_ai_gateway_client_requests_total{{backend="{s.b.name}",client="{_label(c)}"}} {n}')
    lines += ["# TYPE sentinel_ai_gateway_queue gauge", "# TYPE sentinel_ai_gateway_backend_up gauge"]
    for s in states:
        lines.append(f'sentinel_ai_gateway_queue{{backend="{s.b.name}"}} {s.gate.queued}')
        lines.append(f'sentinel_ai_gateway_backend_up{{backend="{s.b.name}"}} {1 if s.available else 0}')
    lines += ["# TYPE sentinel_ai_gateway_refused_keys_total counter",
              f"sentinel_ai_gateway_refused_keys_total {refused_keys}"]
    return "\n".join(lines) + "\n"
