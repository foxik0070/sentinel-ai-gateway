"""HTTP API of the gateway: OpenAI-compatible /v1/chat/completions and
/v1/embeddings, /v1/models, /health, /status, /metrics.

A request goes to the first available backend of its route (chat / batch /
embeddings); when that fails (connection, timeout, HTTP 5xx, or an answer that
only concerns this backend: its key, model or quota), the next one is tried. Priority comes from the X-Priority header: interactive (default for
streamed chat) or batch.
"""
import asyncio
import hmac
import json
import math
import os
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from . import __version__, quirks
from .state import BackendState, KeyLimiter, prometheus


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


def create(cfg, transport: httpx.AsyncBaseTransport = None) -> FastAPI:
    clients = len({cfg.key_names.get(k) or "client" for k in cfg.api_keys}) or 1
    states = {b.name: BackendState(b, cfg.fail_threshold, cfg.cooldown_seconds, clients) for b in cfg.backends}
    key_gate = KeyLimiter(cfg.max_concurrent_per_key)
    client = httpx.AsyncClient(transport=transport, timeout=None)

    async def _probe_one(b, s):
        """GET <url>/models. Any HTTP answer below 500 proves the backend is up (some have no /models)."""
        try:
            r = await client.get(b.url + "/models", headers=_headers(b), timeout=5.0)
            if r.status_code >= 500:
                s.probed(False, f"HTTP {r.status_code}")
            else:
                s.probed(True)
        except httpx.HTTPError as e:
            s.probed(False, f"{type(e).__name__}")

    async def _probe_all():
        await asyncio.gather(*(_probe_one(b, states[b.name]) for b in cfg.backends))

    async def _probe_loop():
        while True:
            try:
                await _probe_all()
            except Exception:       # a probe must never stop the loop
                pass
            await asyncio.sleep(cfg.health_probe_seconds)

    @asynccontextmanager
    async def _lifespan(app):
        task = asyncio.create_task(_probe_loop()) if cfg.health_probe_seconds > 0 else None
        yield
        if task:
            task.cancel()
        await client.aclose()

    app = FastAPI(title="Sentinel AI Gateway", version=__version__, docs_url=None, redoc_url=None,
                  lifespan=_lifespan)
    app.state.states = states
    app.state.probe_once = _probe_all

    # ── authentication ───────────────────────────────────────────────────
    def _client_name(request: Request):
        """Name of the client whose key was sent; "local" without keys (loopback); None = not allowed."""
        if not cfg.api_keys:
            # loopback only (the config refuses to start otherwise). A browser adds Origin to a cross-site
            # POST: without keys a web page open on this machine must not be able to use the models.
            if request.method == "POST" and request.headers.get("origin"):
                return None
            return "local"
        h = request.headers.get("authorization", "")
        tok = h[7:].strip() if h.lower().startswith("bearer ") else ""
        found = None
        for k in cfg.api_keys:          # no early exit: the time does not tell which key was close
            if hmac.compare_digest(tok.encode("utf-8", "replace"), k.encode("utf-8")):   # bytes: str with non-ASCII raises TypeError
                found = cfg.key_names.get(k) or "client"
        return found

    def _authorized(request: Request) -> bool:
        return _client_name(request) is not None

    async def _read_json(request: Request):
        """The JSON body, or (None, error response). The size is limited before parsing."""
        limit = cfg.max_body_bytes
        declared = request.headers.get("content-length", "")
        if limit and declared.isdigit() and int(declared) > limit:
            return None, JSONResponse({"error": {"message": "request too large"}}, status_code=413)
        # Read in pieces and stop at the limit: a chunked body has no Content-Length, and request.body() would
        # first hold all of it in memory.
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if limit and len(raw) > limit:
                return None, JSONResponse({"error": {"message": "request too large"}}, status_code=413)
        try:
            return json.loads(bytes(raw), parse_float=_finite, parse_constant=_finite), None
        except (ValueError, RecursionError):
            return None, JSONResponse({"error": {"message": "invalid JSON"}}, status_code=400)

    def _refuse():
        return JSONResponse({"error": {"message": "unauthorized", "type": "auth"}}, status_code=401)

    def _rate_limited(who: str):
        return JSONResponse({"error": {"message": f"too many concurrent requests for this key ({who})",
                                       "type": "rate_limit"}}, status_code=429, headers={"Retry-After": "1"})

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
    def _timeout(b):
        return httpx.Timeout(b.timeout, connect=min(b.timeout, _CONNECT_TIMEOUT))

    def _failed(b, s, errors: list, e: Exception, who: str):
        s.failure(f"{type(e).__name__}: {e}", unreachable=isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)),
                  who=who)
        errors.append(f"{b.name}: {type(e).__name__}")

    def _refused(b, s, errors: list, status: int, who: str):
        """An HTTP status that means "try the next backend". 403 and 404 can depend on the content or the
        model asked for, so they do not take the backend out for everybody."""
        # 401: the gateway's own key is wrong, whoever asked
        s.failure(f"HTTP {status}", counts=status not in (403, 404), who=None if status == 401 else who)
        errors.append(f"{b.name}: HTTP {status}")

    def _candidates(kind: str, body: dict, errors: list) -> list:
        found, left_out = cfg.candidates(kind, body.get("model"))
        errors.extend(f"{name}: external, does not serve this model" for name in left_out)
        if kind == "embeddings" and body.get("model"):       # vectors of another model are of no use
            found = [b for b in found if b.serves(body["model"])]
        return found

    async def _attempt(b, s, path: str, body: dict, priority: int, errors: list, who: str = "local"):
        """One attempt on one backend. None = failed (try the next), else the response."""
        tq = time.monotonic()
        await s.gate.enter(priority)
        t0 = time.monotonic()
        s.queue_wait(t0 - tq)
        if not s.available_for(who):    # taken out while this request waited for its turn
            s.gate.leave()
            errors.append(f"{b.name}: temporarily out")
            return None
        s.client(who)
        try:
            adj = quirks.request(body, b) if path == "/chat/completions" else dict(body, model=body.get("model") or b.model)
            r = await client.post(b.url + path, json=adj, headers=_headers(b), timeout=_timeout(b))
            if r.status_code >= 500 or r.status_code in _BACKEND_4XX:
                _refused(b, s, errors, r.status_code, who)
                return None
            if r.status_code >= 400:
                # A request error (4xx) is not a backend error: return it to the client, do not go on.
                s.success(time.monotonic() - t0, who=who)
                return JSONResponse(r.json() if r.headers.get("content-type", "").startswith("application/json")
                                    else {"error": {"message": r.text[:500]}}, status_code=r.status_code)
            data = r.json()
            if not isinstance(data, dict) or (path == "/chat/completions" and not data.get("choices")):
                raise ValueError("no answer in the response")
            s.success(time.monotonic() - t0, data.get("usage"), who)
            if path == "/chat/completions":
                data = quirks.response(data, b)
            return JSONResponse(data, headers={"X-Sentinel-Backend": b.name})
        except (httpx.HTTPError, ValueError) as e:
            _failed(b, s, errors, e, who)
            return None
        finally:
            s.gate.leave()

    def _none_answered(errors):
        # When every backend gave the same reason, a missing model or a quota keeps its status for the client.
        status = next((code for code in (404, 429) if errors and all(e.endswith(f": HTTP {code}") for e in errors)), 503)
        return JSONResponse({"error": {"message": "no backend answered", "type": "unavailable",
                                       "attempts": errors}}, status_code=status)

    def _no_candidate(kind: str, body: dict):
        """The route holds no backend this request may go to: a clear refusal instead of another provider."""
        return JSONResponse({"error": {"message": f"model {str(body.get('model'))[:100]!r} is not served by any backend of the route "
                                                  f"{kind!r}, and the route's external backends do not get its requests",
                                       "type": "model_not_in_route"}}, status_code=400)

    async def _non_stream(kind: str, path: str, body: dict, priority: int, who: str = "local"):
        errors = []
        backends = _candidates(kind, body, errors)
        if not backends:
            return _no_candidate(kind, body)
        for b in backends:
            s = states[b.name]
            if not s.available_for(who):
                errors.append(f"{b.name}: temporarily out")
                continue
            resp = await _attempt(b, s, path, body, priority, errors, who)
            if resp is not None:
                return resp
        return _none_answered(errors)

    async def _as_stream(data: dict):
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
                piece = json.loads(content)
            except ValueError:
                continue
            return line if isinstance(piece, dict) and not piece.get("error") else None
        return None

    async def _chain(first, rest):
        yield first
        async for line in rest:
            yield line

    async def _stream(kind: str, body: dict, priority: int, who: str = "local"):
        """Streamed chat. Fallback only BEFORE the first chunk: once the answer
        has started, the backend cannot change."""
        errors = []
        backends = _candidates(kind, body, errors)
        if not backends:
            return _no_candidate(kind, body)
        for b in backends:
            s = states[b.name]
            if not s.available_for(who):
                errors.append(f"{b.name}: temporarily out")
                continue
            if b.no_stream:
                resp = await _attempt(b, s, "/chat/completions", dict(body, stream=False), priority, errors, who)
                if resp is None:
                    continue
                if resp.status_code != 200:
                    return resp
                return _Stream(_as_stream(json.loads(resp.body)), media_type="text/event-stream",
                               headers={"X-Sentinel-Backend": b.name, "Cache-Control": "no-cache"})
            tq = time.monotonic()
            await s.gate.enter(priority)
            t0 = time.monotonic()
            s.queue_wait(t0 - tq)
            if not s.available_for(who):    # taken out while this request waited for its turn
                s.gate.leave()
                errors.append(f"{b.name}: temporarily out")
                continue
            s.client(who)
            r = None
            try:
                adj = quirks.request(body, b)
                # Count streamed answers too: ask for the usage chunk, and hide it from a client that did not ask.
                want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
                if b.stream_usage and not want_usage:
                    adj["stream_options"] = dict(adj.get("stream_options") or {}, include_usage=True)
                req = client.build_request("POST", b.url + "/chat/completions", json=adj,
                                           headers=_headers(b), timeout=_timeout(b))
                r = await client.send(req, stream=True)
                if r.status_code == 400 and adj.get("stream_options") and not want_usage:
                    # A backend that does not know stream_options: ask again without them (the answer is just not counted).
                    await r.aclose()
                    adj.pop("stream_options", None)
                    req = client.build_request("POST", b.url + "/chat/completions", json=adj,
                                               headers=_headers(b), timeout=_timeout(b))
                    r = await client.send(req, stream=True)
                lines = r.aiter_lines()
                # Nothing is promised to the client before the first piece of the answer: a login page, an error
                # with status 200 or a connection cut before the first word still goes to the next backend.
                start = await _first_piece(lines) if r.status_code == 200 else None
                if r.status_code < 400 and start is None:
                    raise ValueError(f"HTTP {r.status_code} without a streamed answer")
            except (httpx.HTTPError, ValueError) as e:
                s.gate.leave()
                _failed(b, s, errors, e, who)
                if r is not None:
                    await r.aclose()
                continue
            except BaseException:       # anything else (also a cancelled request) must not keep the slot
                s.gate.leave()
                if r is not None:
                    await r.aclose()
                raise
            if r.status_code >= 400:
                s.gate.leave()
                await r.aclose()
                if r.status_code >= 500 or r.status_code in _BACKEND_4XX:
                    _refused(b, s, errors, r.status_code, who)
                    continue
                return JSONResponse({"error": {"message": f"backend returned HTTP {r.status_code}"}},
                                    status_code=r.status_code)

            filt = quirks.StreamFilter(b)

            async def _gen(r=r, s=s, filt=filt, t0=t0, want_usage=want_usage, start=start, lines=lines):
                ok = False
                finished = False
                usage = None
                first = False
                last = {}

                def _tail():
                    """What the filter still holds back, as one more chunk (a text ending like the start of a tag)."""
                    rest = filt.flush()
                    if not rest:
                        return []
                    piece = {k: last[k] for k in ("id", "object", "created", "model") if k in last}
                    piece["choices"] = [{"index": 0, "delta": {"content": rest}, "finish_reason": None}]
                    return ["data: " + json.dumps(piece, ensure_ascii=False) + "\n\n"]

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
                            piece = json.loads(content)
                        except ValueError:
                            continue
                        if isinstance(piece.get("usage"), dict):
                            usage = piece["usage"]
                            if not piece.get("choices") and not want_usage:
                                continue            # the usage-only chunk is for the gateway, not for this client
                        for ch in piece.get("choices") or []:
                            d = ch.get("delta") or {}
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
                        last = piece
                        yield "data: " + json.dumps(piece, ensure_ascii=False) + "\n\n"
                    ok = True
                    for tail in _tail():        # the stream ended without finish_reason and [DONE]
                        yield tail
                except httpx.HTTPError as e:
                    s.failure(f"stream: {type(e).__name__}", who=who)
                    if not finished:        # without this a cut answer looks like a complete one
                        yield "data: " + json.dumps({"error": {"message": "the backend cut the answer short",
                                                               "type": "stream_interrupted"}}) + "\n\n"
                finally:
                    if ok:
                        s.success(time.monotonic() - t0, usage, who)

            resp = _Stream(_gen(), media_type="text/event-stream",
                           headers={"X-Sentinel-Backend": b.name, "Cache-Control": "no-cache"})
            resp.upstream = r
            resp.on_end.append(s.gate.leave)
            return resp
        return _none_answered(errors)

    # ── endpoints ────────────────────────────────────────────────────────
    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        who = _client_name(request)
        if who is None:
            return _refuse()
        body, err = await _read_json(request)
        if err is not None:
            return err
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return JSONResponse({"error": {"message": "messages are missing"}}, status_code=400)
        if body.get("stream_options") is not None and not isinstance(body["stream_options"], dict):
            return JSONResponse({"error": {"message": "stream_options must be an object"}}, status_code=400)
        priority = _priority(request, body)

        async def _go():
            kind = "chat" if priority == 0 else ("batch" if cfg.routes.get("batch") else "chat")
            if body.get("stream"):
                return await _stream(kind, body, priority, who)
            return await _non_stream(kind, "/chat/completions", body, priority, who)
        return await _with_key_gate(who, lambda: _until_gone(request, _go()))

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        who = _client_name(request)
        if who is None:
            return _refuse()
        body, err = await _read_json(request)
        if err is not None:
            return err
        if not isinstance(body, dict):
            return JSONResponse({"error": {"message": "the body must be a JSON object"}}, status_code=400)
        if not cfg.order("embeddings"):
            return JSONResponse({"error": {"message": "no backend serves embeddings"}}, status_code=501)
        # Only a configured model: anything else would be the client's choice of what the provider runs and bills.
        model = body.get("model")
        if model and not any(b.serves(model) for b in cfg.order("embeddings")):
            return JSONResponse({"error": {"message": f"model {str(model)[:100]!r} is not configured for embeddings "
                                                      "(`model` or `models` of a backend)",
                                           "type": "model_not_found"}}, status_code=404)
        return await _with_key_gate(who, lambda: _until_gone(request, _non_stream("embeddings", "/embeddings", body, 1, who)))

    @app.get("/v1/models")
    async def models(request: Request):
        if not _authorized(request):
            return _refuse()
        seen, data = set(), []
        for b in cfg.backends:
            for m in (b.models or [b.model]):
                if m and m not in seen:
                    seen.add(m)
                    data.append({"id": m, "object": "model", "owned_by": b.name})
        return {"object": "list", "data": data}

    @app.get("/health")
    async def health():
        # No login and no details: for availability monitoring.
        up = sum(1 for s in states.values() if s.available)
        return JSONResponse({"status": "ok" if up else "degraded", "version": __version__,
                             "backends_available": up, "backends_total": len(states)},
                            status_code=200 if up else 503)

    @app.get("/status")
    async def status(request: Request):
        if not _authorized(request):
            return _refuse()
        return {"version": __version__, "privilege": privilege(), "backends": [s.summary() for s in states.values()],
                "routes": {k: [b.name for b in cfg.order(k)] for k in ("chat", "batch", "embeddings")}}

    @app.get("/metrics")
    async def metrics(request: Request):
        if not _authorized(request):
            return _refuse()
        return PlainTextResponse(prometheus(list(states.values())), media_type="text/plain; version=0.0.4")

    return app
