"""HTTP API of the gateway: OpenAI-compatible /v1/chat/completions and
/v1/embeddings, /v1/models, /health, /status, /metrics.

A request goes to the first available backend of its route (chat / batch /
embeddings); when that fails (connection, timeout, HTTP 5xx, or an answer that
only concerns this backend: its key, model or quota), the next one is tried. Priority comes from the X-Priority header: interactive (default for
streamed chat) or batch.
"""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import random
import re
import time
from collections import Counter
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from . import __version__, quirks
from .config import HashedKey, Rights, _model_key
from .config import EXPIRY_WARNING_DAYS, ROUTE_KINDS
from .state import BackendState, KeyLimiter, QueueFull, QueueTimeout, WrongKeys, prometheus

log = logging.getLogger("uvicorn.error")    # the logger that reaches the journal


def privilege(status_path="/proc/self/status"):
    """The rights this process really runs with: "root", "limited" (holds capabilities) or "none"."""
    if os.geteuid() == 0:
        return "root"
    try:
        with open(status_path) as f:
            caps = next((int(line.split()[1], 16) for line in f if line.startswith("CapEff:")), 0)
    except (OSError, ValueError, IndexError):
        caps = 0
    return "limited" if caps else "none"


# 4xx answers that concern the backend (the gateway's key there, a missing model, a quota), not the request:
# the next backend may do better. The client's own key is checked by the gateway before any backend is asked.
_BACKEND_4XX = (401, 403, 404, 408, 429)
_CONNECT_TIMEOUT = 10.0     # a dead host must not hold the queue for the whole time allowed to an answer
_GONE_CHECK = 0.5           # how often a request still waiting for an answer is checked for a client that left
BODY_TIMEOUT = 60           # for the whole body of a request
WRONG_KEY_LIMIT = 10        # wrong keys a minute from one address, then 429 instead of 401
WRONG_KEY_DELAY = 1.0
MAX_RETRY_AFTER = 600       # the longest a backend's Retry-After keeps it out
MAX_SLEEPING_REFUSALS = 100  # wrong keys being answered slowly at once; over it at once with 429
_CODE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")


class _Stream(StreamingResponse):
    """A streamed answer that gives its slots back also when the client left before the first chunk
    (the generator is then never started)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.on_end = []
        self.upstream = None        # the backend's response, closed at the end

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                if self.upstream is not None:
                    await self.upstream.aclose()
            finally:
                for release in self.on_end:
                    release()


def _finite(number: str) -> float:
    """1e999, Infinity and NaN cannot be passed on to a backend: refuse them as invalid JSON."""
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def _backend_json(data):
    """JSON of a backend's answer; raises ValueError also for numbers the client could not be given."""
    return json.loads(data, parse_float=_finite, parse_constant=_finite)


# What building the request for a backend raises for a body that cannot be sent: a lone surrogate (valid JSON,
# no UTF-8) or too deep nesting. No backend has seen it, so none of them failed.
_UNSENDABLE = (ValueError, TypeError, RecursionError)


def _sse(data, errors: str = "strict") -> bytes:
    """One event of a stream. Encoded here: text that is no UTF-8 fails where it can still be answered."""
    return ("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode("utf-8", errors)


def _too_long():
    return httpx.ReadTimeout("no complete answer within total_timeout")


async def _in_time(coro, deadline):
    """httpx limits one read, not a whole answer: a backend that drips it would hold its slot for ever."""
    if deadline is None:
        return await coro
    try:
        return await asyncio.wait_for(coro, deadline - time.monotonic())
    except asyncio.TimeoutError:
        raise _too_long() from None


async def _lines_in_time(lines, deadline):
    it = lines.__aiter__()
    while True:
        try:
            line = await _in_time(it.__anext__(), deadline)
        except StopAsyncIteration:
            return
        yield line


async def _read(r, limit: int) -> bytes:
    """The body of a backend's answer, never more than `limit` bytes of it in memory."""
    body = bytearray()
    async for chunk in r.aiter_bytes():
        body.extend(chunk)
        if limit and len(body) > limit:
            raise ValueError("the answer is over max_response_bytes")
    return bytes(body)


async def _split_lines(r, limit: int):
    """The lines of a stream; one that never ends is not collected for ever."""
    rest = bytearray()
    async for chunk in r.aiter_bytes():
        if b"\n" in chunk:
            *lines, last = (bytes(rest) + chunk).split(b"\n")
            rest = bytearray(last)
            for line in lines:
                if limit and len(line) > limit:
                    raise ValueError("a line over max_response_bytes")
                yield line.rstrip(b"\r").decode("utf-8", "replace")
        else:
            rest.extend(chunk)
        if limit and len(rest) > limit:
            raise ValueError("a line over max_response_bytes")
    if rest:
        yield rest.rstrip(b"\r").decode("utf-8", "replace")


def _reason(status: int, body: bytes, backend) -> tuple:
    """What a backend says about a refused request: (text without its addresses and paths, its error code)."""
    code = None
    try:
        error = json.loads(body)["error"]
        if isinstance(error, dict):
            text, code = error["message"], error.get("code")
        else:
            text = error
    except (ValueError, KeyError, TypeError, RecursionError):
        text = body.decode("utf-8", "replace")
    text = quirks.scrub(str(text or "")[:500], backend).encode("utf-8", "replace").decode()   # it goes into the answer
    if not (isinstance(code, str) and _CODE_RE.match(code)):
        code = None
    return text or f"backend returned HTTP {status}", code


def _texts(body: dict):
    """The texts of a request: of chat messages, or the embedding inputs."""
    if isinstance(body.get("messages"), list):
        for message in body["messages"]:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                yield content
            elif isinstance(content, list):
                yield from (p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
        return
    given = body.get("input")
    for item in given if isinstance(given, list) else [given]:
        if isinstance(item, (str, list)):
            yield item


def _error(status: int, message: str, kind: str, headers: dict = None, **more):
    """A refusal in the shape of the OpenAI API."""
    return JSONResponse({"error": {"message": message, "type": kind, "code": kind, **more}},
                        status_code=status, headers=headers)


def _local_host(host: str) -> bool:
    """Whether a Host header may be of a request made on this machine. A web page that points its own domain
    at this machine (DNS rebinding) sends that domain: a name with a dot."""
    host = (host or "").rstrip(".").lower()
    if "." not in host or host.endswith((".localhost", ".localdomain")):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _deadline(backend, start):
    return start + backend.total_timeout if backend.total_timeout else None


async def _until_gone(request: Request, coro):
    """The work of one request. A client that hangs up takes it along: the backend's connection is closed
    (it stops generating) and the slot is free for the next one."""
    work = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({work}, timeout=_GONE_CHECK)
            if done:
                return work.result()
            if await request.is_disconnected():
                return Response(status_code=499)
    finally:
        if not work.done():
            work.cancel()
            await asyncio.wait({work})


def _good_choices(choices, part: str) -> bool:
    """A list of choices as the OpenAI API has it; `part` is "message" or "delta"."""
    return isinstance(choices, list) and all(
        isinstance(c, dict) and isinstance(c.get(part) or {}, dict) and isinstance(c.get("index", 0), int)
        for c in choices)


def _good_answer(data, path: str) -> bool:
    """Has a finished answer of a backend the shape the gateway and its client can work with?"""
    if not isinstance(data, dict) or not isinstance(data.get("usage") or {}, dict):
        return False
    if path != "/chat/completions":
        return True
    choices = data.get("choices")
    if not choices or not _good_choices(choices, "message"):
        return False
    calls = [(c.get("message") or {}).get("tool_calls") or [] for c in choices]
    return all(isinstance(x, list) and all(isinstance(call, dict) for call in x) for x in calls)


def create(cfg, transport: httpx.AsyncBaseTransport = None) -> FastAPI:
    clients = len({cfg.key_names.get(k) or "client" for k in cfg.api_keys}) or 1
    states = {b.name: BackendState(b, cfg.fail_threshold, cfg.cooldown_seconds, clients) for b in cfg.backends}
    key_gate = KeyLimiter(cfg.max_concurrent_per_key)
    client = httpx.AsyncClient(transport=transport, timeout=None)
    wrong_keys = WrongKeys(WRONG_KEY_LIMIT)
    logged = {"at": -60.0, "total": 0}
    said = {}       # (event, backend or client) -> [start of its minute, lines left out]
    warned = {}     # client -> the day its expiring key was last mentioned
    sleeping = [0]  # refusals of wrong keys being delayed right now
    fallbacks = Counter()   # (first backend meant, the one that answered) -> requests
    shadows = set()         # running shadow requests
    counts = Counter()      # refusals and cancelled requests, for /status
    started_at = time.monotonic()

    def _say(key: tuple, text: str, *args):
        """A warning at most once a minute for one event: a client can cause them as fast as it likes."""
        now = time.monotonic()
        entry = said.get(key)
        if entry and now - entry[0] < 60:
            entry[1] += 1
            return
        if entry and entry[1]:
            text, args = text + " (%d more not written)", (*args, entry[1])
        said[key] = [now, 0]
        log.warning(text, *args)

    def _audit(b, who: str, path: str, started: float, outcome: str, usage=None):
        """One call of a backend, without anything of the request or the answer."""
        if outcome == "cancelled":
            counts["cancelled"] += 1
        if not cfg.audit_log:
            return
        usage = usage if isinstance(usage, dict) else {}
        tokens = [usage.get(k) if type(usage.get(k)) is int else "-" for k in ("prompt_tokens", "completion_tokens")]
        log.info("audit client=%s backend=%s external=%s path=%s result=%s seconds=%.1f prompt_tokens=%s "
                 "completion_tokens=%s", who, b.name, "yes" if b.external else "no", path, outcome,
                 time.monotonic() - started, *tokens)

    async def _probe_one(b, s):
        """GET <url>/models. Any HTTP answer below 500 proves the backend is up (some have no /models)."""
        try:
            r = await client.get(b.url + "/models", headers=_headers(b), timeout=5.0)
            _check_models(b, s, r)
            if r.status_code >= 500:
                s.probed(False, f"HTTP {r.status_code}")
            else:
                s.probed(True)
        except httpx.HTTPError as e:
            s.probed(False, f"{type(e).__name__}")

    def _check_models(b, s, r):
        """A configured model that is gone is said before a request finds out. The backend stays in use."""
        try:
            listed = {_model_key(m["id"]) for m in r.json()["data"]} if r.status_code == 200 else set()
        except (ValueError, KeyError, TypeError, RecursionError):
            listed = set()
        wanted = [b.model, *b.models, *b.aliases.values()]
        missing = sorted({m for m in wanted if m and _model_key(m) not in listed}) if listed else []
        warning = "model not there: " + ", ".join(missing) if missing else ""
        if warning and warning != s.probe_warning:
            log.warning("backend %s: %s", b.name, warning)
        s.probe_warning = warning

    async def _probe_all():
        await asyncio.gather(*(_probe_one(b, states[b.name]) for b in cfg.backends))

    def _probe_due(s) -> bool:
        """No probe for a backend that has just answered a request: it is plainly there."""
        answered = time.time() - s.last_success < cfg.health_probe_seconds
        return not (answered and s.available and not s.failures_in_row and s.probe_ok is not False)

    async def _probe_loop():
        while True:
            try:
                await asyncio.gather(*(_probe_one(b, states[b.name]) for b in cfg.backends
                                       if _probe_due(states[b.name])))
            except Exception:       # a probe must never stop the loop
                pass
            await asyncio.sleep(cfg.health_probe_seconds)

    @asynccontextmanager
    async def _lifespan(app):
        for b in cfg.backends:      # the usual reason of "model_not_found" for the knowledge base
            if b.embeddings and not b.models and not b.aliases and "embed" not in b.model.lower():
                log.warning("backend %s serves embeddings, but its `models` does not name the embedding model", b.name)
        for key, name in cfg.key_names.items():
            left = cfg.key_rights[key].days_left() if key in cfg.key_rights else None
            if left is not None and left <= EXPIRY_WARNING_DAYS:
                log.warning("the key of client %s %s", name,
                            "has expired" if left < 0 else f"expires in {left} day(s)")
                warned[name] = time.strftime("%j")
        task = asyncio.create_task(_probe_loop()) if cfg.health_probe_seconds > 0 else None
        yield
        if task:
            task.cancel()
        for copy in shadows:
            copy.cancel()
        await client.aclose()

    app = FastAPI(title="Sentinel AI Gateway", version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    app.state.states = states
    app.state.probe_once = _probe_all
    app.state.probe_due = _probe_due

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, e: HTTPException):
        return _error(e.status_code, str(e.detail), "not_found" if e.status_code == 404 else "invalid_request_error",
                      headers=e.headers)

    # ── authentication ───────────────────────────────────────────────────
    def _client_name(request: Request):
        """Name of the client whose key was sent; "local" without keys (loopback); None = not allowed.
        What the key may do is left in request.state.rights."""
        request.state.rights = Rights()
        if not cfg.api_keys:
            # loopback only (the config refuses to start otherwise). A browser adds Origin to a cross-site
            # POST: without keys a web page open on this machine must not be able to use the models.
            if request.method == "POST" and request.headers.get("origin"):
                return None
            if not _local_host(request.url.hostname):
                return None
            return "local"
        h = request.headers.get("authorization", "")
        tok = h[7:].strip() if h.lower().startswith("bearer ") else ""
        found = None
        sent = tok.encode("utf-8", "replace")
        sent_hash = hashlib.sha256(sent).hexdigest().encode()
        for k in cfg.api_keys:          # no early exit: the time does not tell which key was close
            # bytes: str with non-ASCII raises TypeError
            if hmac.compare_digest(sent_hash if isinstance(k, HashedKey) else sent, k.encode("utf-8")):
                found = cfg.key_names.get(k) or "client"
                request.state.rights = cfg.key_rights.get(k) or request.state.rights
        return found if found is None or _still_good(found, request) else None

    def _still_good(who: str, request: Request) -> bool:
        """The key's `expires` and `from`. A key used where it must not is answered like a wrong one."""
        rights = request.state.rights
        if rights.expired():
            _say(("expired", who), "client %s: refused, its key has expired", who)
            return False
        if rights.networks:
            try:
                address = ipaddress.ip_address(request.client.host if request.client else "")
                address = getattr(address, "ipv4_mapped", None) or address
            except ValueError:
                address = None
            if address is None or not any(address in n for n in rights.networks):
                _say(("from", who), "client %s: refused, its key is not for the address %s", who,
                     address or "unknown")
                return False
        left = rights.days_left()
        if left is not None and left <= EXPIRY_WARNING_DAYS and warned.get(who) != time.strftime("%j"):
            warned[who] = time.strftime("%j")
            log.warning("the key of client %s expires in %d day(s)", who, left)
        return True

    async def _refuse(request: Request):
        """401, or 429 for an address that keeps sending wrong keys. A valid key never pays for those of others."""
        if not cfg.api_keys:        # nothing to guess: a browser's cross-site request on this machine
            return _error(401, "unauthorized", "auth")
        address = request.client.host if request.client else "unknown"
        allowed = wrong_keys.hit(address)
        now = time.monotonic()
        if now - logged["at"] >= 60:    # one line a minute at most: anybody can cause them
            log.warning("refused %d request(s) with a wrong key, the last one from %s",
                        wrong_keys.total - logged["total"], address)
            logged.update(at=now, total=wrong_keys.total)
        if sleeping[0] >= MAX_SLEEPING_REFUSALS:     # delayed answers must not pile up in memory
            allowed = False
        else:
            sleeping[0] += 1
            try:
                await asyncio.sleep(WRONG_KEY_DELAY)
            finally:
                sleeping[0] -= 1
        if allowed:
            return _error(401, "unauthorized", "auth")
        return _error(429, "too many wrong keys from this address", "rate_limit", {"Retry-After": "60"})

    def _too_large():
        counts["too_large"] += 1
        _say(("too_large", ""), "refused a request over max_body_bytes")
        return _error(413, "request too large", "request_too_large")

    async def _read_json(request: Request):
        """The JSON body, or (None, error response). The size is limited before parsing."""
        limit = cfg.max_body_bytes
        declared = request.headers.get("content-length", "")
        if limit and declared.isdigit() and int(declared) > limit:
            return None, _too_large()
        # Read in pieces and stop at the limit: a chunked body has no Content-Length, and request.body() would
        # first hold all of it in memory.
        raw = bytearray()

        async def read():
            async for chunk in request.stream():
                raw.extend(chunk)
                if limit and len(raw) > limit:
                    return False
            return True
        try:
            if not await asyncio.wait_for(read(), BODY_TIMEOUT):
                return None, _too_large()
        except asyncio.TimeoutError:
            return None, _error(408, "the request body did not arrive in time", "timeout", {"Connection": "close"})
        except ClientDisconnect:        # nobody to answer, and no traceback for each one
            _say(("gone", ""), "a client left while sending its request")
            return None, Response(status_code=499)
        try:
            return json.loads(bytes(raw), parse_float=_finite, parse_constant=_finite), None
        except (ValueError, RecursionError):
            return None, _error(400, "invalid JSON", "invalid_request_error")

    def _rate_limited(who: str):
        _say(("limit", who), "client %s: refused, too many requests at once", who)
        counts["rate_limit"] += 1
        return _error(429, f"too many concurrent requests for this key ({who})", "rate_limit", {"Retry-After": "1"})

    async def _with_key_gate(who: str, make_response):
        """Runs one request under the per-key concurrency limit (cfg.max_concurrent_per_key):
        refuses with 429 right away if the key is already at its limit (no queueing - a
        queued-forever request would starve others just the same), otherwise frees the
        slot once the response - streamed or not - is fully done."""
        if not key_gate.enter(who):
            return _rate_limited(who)
        try:
            resp = await make_response()
        except BaseException:
            key_gate.leave(who)
            raise
        if isinstance(resp, _Stream):
            resp.on_end.append(lambda: key_gate.leave(who))
        else:
            key_gate.leave(who)
        return resp

    def _forbidden(what: str, who: str):
        if cfg.audit_log:
            log.info("audit client=%s result=forbidden wanted=%r", who, what)
        _say(("forbidden", who, what), "client %s: refused, its key may not %s", who, what)
        return _error(403, f"this key may not {what}", "not_allowed")

    def _over_limit(body: dict):
        """A request with more than one request should hold; None when it is within the limits."""
        many = None
        if isinstance(body.get("messages"), list):
            if cfg.max_messages and len(body["messages"]) > cfg.max_messages:
                many = f"more than {cfg.max_messages} messages"
        else:
            given = body.get("input")
            if cfg.max_inputs and isinstance(given, list) and given and not isinstance(given[0], int) \
                    and len(given) > cfg.max_inputs:
                many = f"more than {cfg.max_inputs} inputs"
        if not many and cfg.max_text_chars and any(len(t) > cfg.max_text_chars for t in _texts(body)):
            many = f"a text longer than {cfg.max_text_chars}"
        if many is None:
            return None
        counts["too_large"] += 1
        _say(("over", ""), "refused a request with %s", many)
        return _error(413, f"request too large: {many}", "request_too_large")

    async def _in_request_time(coro):
        """The whole of one request: all queues and all backends tried."""
        if not cfg.request_timeout:
            return await coro
        try:
            return await asyncio.wait_for(coro, cfg.request_timeout)
        except asyncio.TimeoutError:
            _say(("request_timeout", ""), "a request was not answered within request_timeout")
            return _error(504, "no answer within request_timeout", "timeout")

    def _priority(request: Request, body: dict) -> int:
        p = request.headers.get("x-priority", "").lower()
        if p in ("batch", "low"):
            return 1
        if p in ("interactive", "high"):
            return 0
        return 0 if body.get("stream") else 1

    def _headers(b):
        h = {"Content-Type": "application/json"}
        if b.api_key:
            h["Authorization"] = f"Bearer {b.api_key}"
        return h

    # ── calling backends with fallback ───────────────────────────────────
    def _unsendable():
        return _error(400, "the request cannot be passed on: text that is no valid UTF-8, or nested too deeply",
                      "invalid_request_error")

    def _timeout(b):
        return httpx.Timeout(b.timeout, connect=min(b.timeout, _CONNECT_TIMEOUT))

    def _failed(b, s, errors: list, e: Exception, who: str):
        s.failure(f"{type(e).__name__}: {e}", unreachable=isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)),
                  who=who)
        errors.append(f"{b.name}: {type(e).__name__}")
        _say(("failed", b.name), "backend %s failed: %s", b.name, type(e).__name__)

    def _refused(b, s, errors: list, status: int, who: str, retry_after: str = ""):
        """An HTTP status that means "try the next backend". 403 and 404 can depend on the content or the
        model asked for, so they do not take the backend out for everybody."""
        # 401: the gateway's own key is wrong, whoever asked
        s.failure(f"HTTP {status}", counts=status not in (403, 404), who=None if status == 401 else who)
        errors.append(f"{b.name}: HTTP {status}")
        if status in (429, 503) and retry_after.isdecimal() and int(retry_after[:9]):
            s.hold(min(int(retry_after[:9]), MAX_RETRY_AFTER), who)
        _say(("refused", b.name), "backend %s answered HTTP %d", b.name, status)

    async def _queued(b, s, priority: int, errors: list) -> bool:
        """Waits for a slot of the backend. False = its queue is full or the wait took too long."""
        try:
            await s.gate.enter(priority, b.max_queue, b.queue_timeout)
            return True
        except QueueFull as e:
            s.dropped["queue_timeout" if isinstance(e, QueueTimeout) else "queue_full"] += 1
            errors.append(f"{b.name}: queue full")
            _say(("queue", b.name), "backend %s: queue full", b.name)
            return False

    def _candidates(kind: str, body: dict, errors: list, rights: Rights) -> list:
        found, left_out = cfg.candidates(kind, body.get("model"))
        errors.extend(f"{name}: external, does not serve this model" for name in left_out)
        if kind == "embeddings" and found:       # vectors of another model are of no use
            if body.get("model"):
                found = [b for b in found if b.serves(body["model"])]
            else:       # no name: only backends whose default is the same model as the first one's
                default = _model_key(found[0].model)
                found = [b for b in found if _model_key(b.model) == default]
        if not rights.allow_external:
            errors.extend(f"{b.name}: external, not allowed for this key" for b in found if b.external)
            found = [b for b in found if not b.external]
        if rights.models:
            # A model some backend serves must be listed; without one (or an unknown name) the backend's default is.
            may = {_model_key(m) for m in rights.models}
            asked = _model_key(body.get("model"))
            if asked not in may and any(b.serves(asked) for b in cfg.backends):
                return []
            found = [b for b in found if (asked in may and b.serves(asked))
                     or _model_key(quirks.model_name(body.get("model") or b.model, b)) in may]
        length = sum(len(t) for t in _texts(body)) if any(b.max_prompt_chars for b in found) else 0
        errors.extend(f"{b.name}: prompt too long" for b in found if 0 < b.max_prompt_chars < length)
        return [b for b in found if not 0 < b.max_prompt_chars < length]

    async def _attempt(b, s, path: str, body: dict, priority: int, errors: list, who: str = "local",
                       key_cap: int = 0):
        """One attempt on one backend. None = failed (try the next), else the response."""
        tq = time.monotonic()
        if not await _queued(b, s, priority, errors):
            return None
        t0 = time.monotonic()
        s.queue_wait(t0 - tq)
        if not s.available_for(who):    # taken out while this request waited for its turn
            s.gate.leave()
            errors.append(f"{b.name}: temporarily out")
            return None
        s.client(who)
        outcome, usage, r = "cancelled", None, None
        try:
            adj = (quirks.request(body, b, key_cap) if path == "/chat/completions"
                   else quirks.allowed(dict(body, model=quirks.model_name(body.get("model") or b.model, b)
                                            if b.aliases else body.get("model") or b.model), b))
            try:
                req = client.build_request("POST", b.url + path, json=adj, headers=_headers(b), timeout=_timeout(b))
            except _UNSENDABLE:
                outcome = "rejected"
                return _unsendable()
            r = await _in_time(client.send(req, stream=True), _deadline(b, t0))
            if r.status_code >= 500 or r.status_code in _BACKEND_4XX:
                _refused(b, s, errors, r.status_code, who, r.headers.get("retry-after", ""))
                outcome = "failed"
                return None
            if r.status_code >= 400:
                outcome = "rejected"
                # A request error (4xx) is not a backend error: return it to the client, do not go on.
                s.success(time.monotonic() - t0, who=who)
                reason, code = _reason(r.status_code,
                                       await _in_time(_read(r, cfg.max_response_bytes), _deadline(b, t0)), b)
                return _error(r.status_code, reason, "invalid_request_error", **({"code": code} if code else {}))
            data = _backend_json(await _in_time(_read(r, cfg.max_response_bytes), _deadline(b, t0)))
            if not _good_answer(data, path):
                raise ValueError("no answer in the response")
            if path == "/chat/completions":
                data = quirks.response(data, b)
            answer = JSONResponse(data, headers={"X-Sentinel-Backend": b.name})     # may fail: before success
            usage, outcome = data.get("usage"), "ok"
            s.success(time.monotonic() - t0, usage, who)
            return answer
        except (httpx.HTTPError, ValueError, RecursionError) as e:
            _failed(b, s, errors, e, who)
            outcome = "failed"
            return None
        finally:
            s.gate.leave()
            _audit(b, who, path, t0, outcome, usage)
            if r is not None:
                await r.aclose()

    def _answered(b, errors: list):
        """Counts an answer that another backend was meant to give."""
        first = next((e.split(": ", 1)[0] for e in errors if ": external, " not in e), None)
        if first and first != b.name:
            fallbacks[(first, b.name)] += 1

    def _none_answered(errors, backends=(), who: str = "local"):
        # When every backend gave the same reason, a missing model or a quota keeps its status for the client.
        status = next((code for code in (404, 429) if errors and all(e.endswith(f": HTTP {code}") for e in errors)), 503)
        _say(("unanswered", ""), "no backend answered: %s", ", ".join(errors))
        headers = {"Retry-After": "5"} if any(e.endswith(": queue full") for e in errors) else None
        if not headers and backends and not any(states[b.name].available_for(who) for b in backends):
            until = min(max(states[b.name].out_until, states[b.name].client_out.get(who, 0)) for b in backends)
            headers = {"Retry-After": str(max(1, math.ceil(until - time.time())))}
        return _error(status, "no backend answered", "unavailable", headers, attempts=errors)

    def _no_candidate(kind: str, body: dict, rights: Rights, errors: list, who: str):
        """The route holds no backend this request may go to: a clear refusal instead of another provider."""
        if any(e.endswith(": prompt too long") for e in errors):
            return _error(400, "the prompt is longer than any backend of the route takes", "context_length_exceeded")
        if rights.models:
            return _forbidden("use this model", who)
        if not rights.allow_external:
            return _forbidden("use an external backend, and no other one can serve this request", who)
        return _error(400, f"model {str(body.get('model'))[:100]!r} is not served by any backend of the route "
                           f"{kind!r}, and the route's external backends do not get its requests", "model_not_in_route")

    def _shadow(body: dict, who: str, rights: Rights):
        """A copy of some batch requests for a backend under trial: one at a time, never queued, the answer
        is thrown away."""
        if not cfg.shadow or random.random() * 100 >= cfg.shadow["percent"]:
            return
        s = states[cfg.shadow["backend"]]
        b = s.b
        if shadows or not s.available_for(who) or (b.external and not rights.allow_external) or (
                b.max_prompt_chars and sum(len(t) for t in _texts(body)) > b.max_prompt_chars):
            return
        plain = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        copy = asyncio.create_task(_attempt(b, s, "/chat/completions", plain, 1, [], who, rights.max_tokens))
        shadows.add(copy)
        copy.add_done_callback(shadows.discard)

    async def _non_stream(kind: str, path: str, body: dict, priority: int, who: str, rights: Rights):
        errors = []
        backends = _candidates(kind, body, errors, rights)
        if not backends:
            return _no_candidate(kind, body, rights, errors, who)
        for b in backends:
            s = states[b.name]
            if not s.available_for(who):
                errors.append(f"{b.name}: temporarily out")
                continue
            resp = await _attempt(b, s, path, body, priority, errors, who, rights.max_tokens)
            if resp is not None:
                if resp.status_code == 200:
                    _answered(b, errors)
                    if priority and path == "/chat/completions":
                        _shadow(body, who, rights)
                return resp
        return _none_answered(errors, backends, who)

    async def _as_stream(data: dict, include_usage: bool = False):
        """A finished answer as SSE with a single chunk (for backends without streaming)."""
        for ch in data.get("choices") or []:
            message = ch.get("message") or {}
            delta = {"role": "assistant", "content": message.get("content", "")}
            if message.get("tool_calls"):       # a streamed tool call carries its index
                delta["tool_calls"] = [dict(call, index=i) for i, call in enumerate(message["tool_calls"])]
            piece = {"id": data.get("id", ""), "object": "chat.completion.chunk", "model": data.get("model", ""),
                     "choices": [{"index": ch.get("index", 0),
                                  "delta": delta,
                                  "finish_reason": ch.get("finish_reason", "stop")}]}
            yield "data: " + json.dumps(piece, ensure_ascii=False) + "\n\n"
        if include_usage and isinstance(data.get("usage"), dict):
            piece = {"id": data.get("id", ""), "object": "chat.completion.chunk", "model": data.get("model", ""),
                     "choices": [], "usage": data["usage"]}
            yield "data: " + json.dumps(piece, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    async def _first_piece(lines):
        """The first data line of a stream; None when it ends, or says it failed, without any answer."""
        async for line in lines:
            if not line.startswith("data:"):
                continue
            content = line[5:].strip()
            if content == "[DONE]":
                return None
            try:
                piece = _backend_json(content)
            except (ValueError, RecursionError):
                continue
            good = (isinstance(piece, dict) and not piece.get("error")
                    and _good_choices(piece.get("choices") or [], "delta"))
            if good:
                try:
                    _sse(piece)         # one the client cannot be given: the next backend
                except (ValueError, RecursionError):
                    return None
            return line if good else None
        return None

    async def _chain(first, rest):
        yield first
        async for line in rest:
            yield line

    async def _stream(kind: str, body: dict, priority: int, who: str, rights: Rights):
        """Streamed chat. Fallback only BEFORE the first chunk: once the answer
        has started, the backend cannot change."""
        errors = []
        backends = _candidates(kind, body, errors, rights)
        if not backends:
            return _no_candidate(kind, body, rights, errors, who)
        for b in backends:
            s = states[b.name]
            if not s.available_for(who):
                errors.append(f"{b.name}: temporarily out")
                continue
            if b.no_stream:
                plain = {k: v for k, v in body.items() if k != "stream_options"}    # only goes with a stream
                resp = await _attempt(b, s, "/chat/completions", dict(plain, stream=False), priority, errors, who,
                                      rights.max_tokens)
                if resp is None:
                    continue
                if resp.status_code != 200:
                    return resp
                _answered(b, errors)
                wanted = bool((body.get("stream_options") or {}).get("include_usage"))
                return _Stream(_as_stream(json.loads(resp.body), wanted), media_type="text/event-stream",
                               headers={"X-Sentinel-Backend": b.name, "Cache-Control": "no-cache"})
            tq = time.monotonic()
            if not await _queued(b, s, priority, errors):
                continue
            t0 = time.monotonic()
            s.queue_wait(t0 - tq)
            if not s.available_for(who):    # taken out while this request waited for its turn
                s.gate.leave()
                errors.append(f"{b.name}: temporarily out")
                continue
            s.client(who)
            r = None
            try:
                adj = quirks.request(body, b, rights.max_tokens)
                # Count streamed answers too: ask for the usage chunk, and hide it from a client that did not ask.
                want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
                if b.stream_usage and not want_usage and not s.no_stream_options:
                    adj["stream_options"] = dict(adj.get("stream_options") or {}, include_usage=True)
                try:
                    req = client.build_request("POST", b.url + "/chat/completions", json=adj,
                                               headers=_headers(b), timeout=_timeout(b))
                except _UNSENDABLE:
                    s.gate.leave()
                    _audit(b, who, "/chat/completions", t0, "rejected")
                    return _unsendable()
                deadline = _deadline(b, t0)
                r = await _in_time(client.send(req, stream=True), deadline)
                if r.status_code == 400 and adj.get("stream_options") and not want_usage:
                    # A backend that does not know stream_options: ask again without them (the answer is just not counted).
                    await r.aclose()
                    adj.pop("stream_options", None)
                    req = client.build_request("POST", b.url + "/chat/completions", json=adj,
                                               headers=_headers(b), timeout=_timeout(b))
                    r = await _in_time(client.send(req, stream=True), deadline)
                    s.no_stream_options = r.status_code < 400
                lines = _lines_in_time(_split_lines(r, cfg.max_response_bytes), deadline)
                # Nothing is promised to the client before the first piece of the answer: a login page, an error
                # with status 200 or a connection cut before the first word still goes to the next backend.
                start = await _first_piece(lines) if r.status_code == 200 else None
                if r.status_code < 400 and start is None:
                    raise ValueError(f"HTTP {r.status_code} without a streamed answer")
            except (httpx.HTTPError, ValueError, RecursionError) as e:
                s.gate.leave()
                _failed(b, s, errors, e, who)
                _audit(b, who, "/chat/completions", t0, "failed")
                if r is not None:
                    await r.aclose()
                continue
            except BaseException:       # anything else (also a cancelled request) must not keep the slot
                s.gate.leave()
                _audit(b, who, "/chat/completions", t0, "cancelled")
                if r is not None:
                    await r.aclose()
                raise
            if r.status_code >= 400:
                backend_side = r.status_code >= 500 or r.status_code in _BACKEND_4XX
                reason, code = f"backend returned HTTP {r.status_code}", None
                try:
                    if not backend_side:        # why the request was refused, as without streaming
                        reason, code = _reason(r.status_code,
                                               await _in_time(_read(r, cfg.max_response_bytes), deadline), b)
                except (httpx.HTTPError, ValueError):
                    pass
                finally:
                    s.gate.leave()
                    await r.aclose()
                _audit(b, who, "/chat/completions", t0, "failed" if backend_side else "rejected")
                if backend_side:
                    _refused(b, s, errors, r.status_code, who, r.headers.get("retry-after", ""))
                    continue
                return _error(r.status_code, reason, "invalid_request_error", **({"code": code} if code else {}))
            s.recovered()       # it has started to answer: the queue need not wait for the end of this one
            _answered(b, errors)
            done = {"result": "cancelled", "usage": None}

            async def _gen(r=r, s=s, b=b, t0=t0, want_usage=want_usage, start=start, lines=lines, done=done):
                ok = False
                finished = False
                usage = None
                first = False
                last = {}
                filters = {}        # one per choice

                def _tail():
                    """What the filters still hold back, as more chunks (a text ending like the start of a tag)."""
                    out = []
                    for index, filt in filters.items():
                        rest = filt.flush()
                        if not rest:
                            continue
                        piece = {k: last[k] for k in ("id", "object", "created", "model") if k in last}
                        piece["choices"] = [{"index": index, "delta": {"content": rest}, "finish_reason": None}]
                        out.append(_sse(piece))
                    return out

                try:
                    async for line in _chain(start, lines):
                        if not line.startswith("data:"):
                            continue
                        content = line[5:].strip()
                        if content == "[DONE]":
                            ok = True
                            for tail in _tail():
                                yield tail
                            yield "data: [DONE]\n\n"
                            break
                        try:
                            piece = _backend_json(content)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(piece, dict):
                            continue
                        if piece.get("error"):      # the backend gives up in the middle of the answer
                            s.failure("stream: the backend reported an error", who=who)
                            done["result"] = "failed"
                            reason, code = _reason(502, json.dumps(piece).encode(), b)
                            yield _sse({"error": {"message": reason, "type": "backend_error",
                                                  "code": code or "backend_error"}}, "replace")
                            return
                        if not _good_choices(piece.get("choices") or [], "delta"):
                            raise ValueError("a piece of an unexpected shape")
                        if isinstance(piece.get("usage"), dict):
                            usage = piece["usage"]
                            if not piece.get("choices") and not want_usage:
                                continue            # the usage-only chunk is for the gateway, not for this client
                        for ch in piece.get("choices") or []:
                            d = ch.get("delta") or {}
                            index = ch.get("index", 0)
                            filt = filters.get(index)
                            if filt is None:
                                filt = filters[index] = quirks.StreamFilter(b)
                            if "content" in d:
                                if d["content"] and not first:
                                    first = True
                                    s.first_token(time.monotonic() - t0)
                                d["content"] = filt.chunk(d["content"])
                            if ch.get("finish_reason"):     # nothing follows: give back what was held
                                finished = True
                                rest = filt.flush()
                                if rest:
                                    d["content"] = (d.get("content") or "") + rest
                                    ch["delta"] = d
                        out = _sse(piece)
                        last = piece
                        yield out
                    for tail in _tail():        # the stream ended without [DONE]
                        yield tail
                    if not (ok or finished):
                        raise ValueError("the stream ended without finish_reason and [DONE]")
                    if not ok:          # a strict client waits for it
                        yield "data: [DONE]\n\n"
                    ok = True
                except (httpx.HTTPError, ValueError, RecursionError) as e:
                    s.failure(f"stream: {type(e).__name__}", who=who)
                    done["result"] = "failed"
                    if not finished:        # without this a cut answer looks like a complete one
                        yield "data: " + json.dumps({"error": {"message": "the backend cut the answer short",
                                                               "type": "stream_interrupted"}}) + "\n\n"
                finally:
                    if ok:
                        done.update(result="ok", usage=usage)
                        s.success(time.monotonic() - t0, usage, who)

            resp = _Stream(_gen(), media_type="text/event-stream",
                           headers={"X-Sentinel-Backend": b.name, "Cache-Control": "no-cache"})
            resp.upstream = r
            resp.on_end.append(s.gate.leave)
            resp.on_end.append(lambda b=b, t0=t0, done=done:
                               _audit(b, who, "/chat/completions", t0, done["result"], done["usage"]))
            return resp
        return _none_answered(errors, backends, who)

    # ── endpoints ────────────────────────────────────────────────────────
    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        who = _client_name(request)
        if who is None:
            return await _refuse(request)
        rights = request.state.rights

        async def _handle():
            body, err = await _read_json(request)
            if err is not None:
                return err
            if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
                return _error(400, "messages are missing", "invalid_request_error")
            if body.get("stream_options") is not None and not isinstance(body["stream_options"], dict):
                return _error(400, "stream_options must be an object", "invalid_request_error")
            over = _over_limit(body)
            if over is not None:
                return over
            priority = _priority(request, body)
            asked = "chat" if priority == 0 else "batch"
            if asked not in rights.routes:
                return _forbidden(f"send {asked} requests", who)
            queued_as = priority if rights.interactive else 1

            async def _go():
                kind = "chat" if priority == 0 else ("batch" if cfg.routes.get("batch") else "chat")
                if body.get("stream"):
                    return await _stream(kind, body, queued_as, who, rights)
                return await _non_stream(kind, "/chat/completions", body, queued_as, who, rights)
            return await _until_gone(request, _in_request_time(_go()))
        # The key's limit is taken before the body is read: otherwise one key could fill the memory with them.
        return await _with_key_gate(who, _handle)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        who = _client_name(request)
        if who is None:
            return await _refuse(request)

        rights = request.state.rights
        if "embeddings" not in rights.routes:
            return _forbidden("send embeddings requests", who)

        async def _handle():
            body, err = await _read_json(request)
            if err is not None:
                return err
            if not isinstance(body, dict):
                return _error(400, "the body must be a JSON object", "invalid_request_error")
            if not cfg.order("embeddings"):
                return _error(501, "no backend serves embeddings", "not_supported")
            # Only a configured model: anything else would be the client's choice of what the provider runs and bills.
            model = body.get("model")
            if model and not any(b.serves(model) for b in cfg.order("embeddings")):
                return _error(404, f"model {str(model)[:100]!r} is not configured for embeddings "
                                   "(`model` or `models` of a backend)", "model_not_found")
            body.pop("messages", None)      # the limits and the prompt length read `input` only without it
            over = _over_limit(body)
            if over is not None:
                return over
            return await _until_gone(request, _in_request_time(
                _non_stream("embeddings", "/embeddings", body, 1, who, rights)))
        return await _with_key_gate(who, _handle)

    @app.get("/v1/models")
    async def models(request: Request):
        if _client_name(request) is None:
            return await _refuse(request)
        seen, data, rights = set(), [], request.state.rights
        may = {_model_key(m) for m in rights.models}
        for b in cfg.backends:
            if (b.external and not rights.allow_external) or b.name == cfg.shadow.get("backend"):
                continue
            for m in [b.model, *b.models, *b.aliases]:
                if may and not {_model_key(m), _model_key(quirks.model_name(m, b))} & may:
                    continue
                if m and _model_key(m) not in seen:
                    seen.add(_model_key(m))
                    data.append({"id": m, "object": "model", "owned_by": b.name})
        return {"object": "list", "data": data}

    @app.get("/health")
    async def health(request: Request, route: str = None):
        # No login and no details: for availability monitoring. The version only for one who has a key.
        # ?route=chat|batch|embeddings: only the backends of that kind of request.
        if route is not None and route not in ROUTE_KINDS:
            return _error(400, f"route must be one of {', '.join(ROUTE_KINDS)}", "invalid_request_error")
        checked = list(states.values())
        if route is not None:
            names = [b.name for b in cfg.order(route)]
            if route == "batch" and not cfg.routes.get("batch"):
                names = [b.name for b in cfg.order("chat")]
            checked = [states[n] for n in names]
        up = sum(1 for s in checked if s.available)
        found = {"status": "ok" if up else "degraded", "backends_available": up, "backends_total": len(checked)}
        if _client_name(request) is not None:
            found["version"] = __version__
        elif cfg.api_keys and request.headers.get("authorization", "").lower().startswith("bearer "):
            # The version tells whether a key is right: a wrong one is slowed and counted like anywhere else.
            refused = await _refuse(request)
            if refused.status_code == 429:
                return refused
        return JSONResponse(found, status_code=200 if up else 503)

    async def _set_drained(request: Request, name: str, drained: bool):
        who = _client_name(request)
        if who is None:
            return await _refuse(request)
        if not request.state.rights.maintain:
            return _forbidden("maintain the gateway", who)
        if name not in states:
            return _error(404, "no such backend", "not_found")
        states[name].drained = drained
        log.warning("backend %s %s by client %s", name, "drained" if drained else "in use again", who)
        return {"backend": name, "drained": drained, "running": states[name].gate.running}

    # Not under /v1: a reverse proxy set up as the example does not pass them on from the network.
    @app.post("/drain/{name}")
    async def drain(request: Request, name: str):
        return await _set_drained(request, name, True)

    @app.post("/undrain/{name}")
    async def undrain(request: Request, name: str):
        return await _set_drained(request, name, False)

    @app.get("/status")
    async def status(request: Request):
        who = _client_name(request)
        if who is None:
            return await _refuse(request)
        if not request.state.rights.admin:
            return _forbidden("read the state of the gateway", who)
        return {"fallbacks": [{"from": a, "to": b, "count": n} for (a, b), n in sorted(fallbacks.items())],"version": __version__, "privilege": privilege(), "refused_keys": wrong_keys.total,
                "uptime_s": round(time.monotonic() - started_at),
                "refused": {k: counts[k] for k in ("rate_limit", "too_large")}, "cancelled": counts["cancelled"],
                "backends": [s.summary() for s in states.values()],
                "routes": {k: [b.name for b in cfg.order(k)] for k in ("chat", "batch", "embeddings")}}

    @app.get("/metrics")
    async def metrics(request: Request):
        who = _client_name(request)
        if who is None:
            return await _refuse(request)
        if not request.state.rights.admin:
            return _forbidden("read the state of the gateway", who)
        return PlainTextResponse(prometheus(list(states.values()), wrong_keys.total, __version__, fallbacks),
                                 media_type="text/plain; version=0.0.4")

    return app
