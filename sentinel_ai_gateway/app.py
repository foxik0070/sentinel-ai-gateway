"""HTTP API of the gateway: OpenAI-compatible /v1/chat/completions and
/v1/embeddings, /v1/models, /health, /status, /metrics.

A request goes to the first available backend of its route (chat / batch /
embeddings); when that fails (connection, HTTP 5xx, timeout), the next one is
tried. Priority comes from the X-Priority header: interactive (default for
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
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.background import BackgroundTask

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


def _finite(number: str) -> float:
    """1e999, Infinity and NaN cannot be passed on to a backend: refuse them as invalid JSON."""
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def create(cfg, transport: httpx.AsyncBaseTransport = None) -> FastAPI:
    states = {b.name: BackendState(b, cfg.fail_threshold, cfg.cooldown_seconds) for b in cfg.backends}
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
        except ValueError:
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
        if isinstance(resp, StreamingResponse):
            # Released by whichever comes first: the end of the generator (also when the client went away,
            # where newer ASGI servers never run the background task) or the background task.
            left = []

            def _leave_once():
                if not left:
                    left.append(True)
                    key_gate.leave(who)

            async def _released(body_iterator):
                try:
                    async for piece in body_iterator:
                        yield piece
                finally:
                    _leave_once()

            resp.body_iterator = _released(resp.body_iterator)
            resp.background = BackgroundTask(_leave_once)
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
    async def _attempt(b, s, path: str, body: dict, priority: int, errors: list, who: str = "local"):
        """One attempt on one backend. None = failed (try the next), else the response."""
        tq = time.monotonic()
        await s.gate.enter(priority)
        t0 = time.monotonic()
        s.queue_wait(t0 - tq)
        s.client(who)
        try:
            adj = quirks.request(body, b) if path == "/chat/completions" else dict(body, model=body.get("model") or b.model)
            r = await client.post(b.url + path, json=adj, headers=_headers(b), timeout=b.timeout)
            if r.status_code >= 500:
                raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
            if r.status_code >= 400:
                # A request error (4xx) is not a backend error: return it to the client, do not go on.
                s.success(time.monotonic() - t0)
                return JSONResponse(r.json() if r.headers.get("content-type", "").startswith("application/json")
                                    else {"error": {"message": r.text[:500]}}, status_code=r.status_code)
            data = r.json()
            s.success(time.monotonic() - t0, data.get("usage"))
            if path == "/chat/completions":
                data = quirks.response(data, b)
            return JSONResponse(data, headers={"X-Sentinel-Backend": b.name})
        except (httpx.HTTPError, ValueError) as e:
            s.failure(f"{type(e).__name__}: {e}")
            errors.append(f"{b.name}: {type(e).__name__}")
            return None
        finally:
            s.gate.leave()

    def _none_answered(errors):
        return JSONResponse({"error": {"message": "no backend answered", "type": "unavailable",
                                       "attempts": errors}}, status_code=503)

    async def _non_stream(kind: str, path: str, body: dict, priority: int, who: str = "local"):
        errors = []
        for b in cfg.order(kind):
            s = states[b.name]
            if not s.available:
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

    async def _stream(body: dict, priority: int, who: str = "local"):
        """Streamed chat. Fallback only BEFORE the first chunk: once the answer
        has started, the backend cannot change."""
        errors = []
        for b in cfg.order("chat"):
            s = states[b.name]
            if not s.available:
                errors.append(f"{b.name}: temporarily out")
                continue
            if b.no_stream:
                resp = await _attempt(b, s, "/chat/completions", dict(body, stream=False), priority, errors, who)
                if resp is None:
                    continue
                if resp.status_code != 200:
                    return resp
                return StreamingResponse(_as_stream(json.loads(resp.body)), media_type="text/event-stream",
                                         headers={"X-Sentinel-Backend": b.name, "Cache-Control": "no-cache"})
            tq = time.monotonic()
            await s.gate.enter(priority)
            t0 = time.monotonic()
            s.queue_wait(t0 - tq)
            s.client(who)
            try:
                adj = quirks.request(body, b)
                # Count streamed answers too: ask for the usage chunk, and hide it from a client that did not ask.
                want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
                if b.stream_usage and not want_usage:
                    adj["stream_options"] = dict(adj.get("stream_options") or {}, include_usage=True)
                req = client.build_request("POST", b.url + "/chat/completions", json=adj,
                                           headers=_headers(b), timeout=b.timeout)
                r = await client.send(req, stream=True)
                if r.status_code == 400 and adj.get("stream_options") and not want_usage:
                    # A backend that does not know stream_options: ask again without them (the answer is just not counted).
                    await r.aclose()
                    adj.pop("stream_options", None)
                    req = client.build_request("POST", b.url + "/chat/completions", json=adj,
                                               headers=_headers(b), timeout=b.timeout)
                    r = await client.send(req, stream=True)
            except httpx.HTTPError as e:
                s.failure(f"{type(e).__name__}: {e}")
                s.gate.leave()
                errors.append(f"{b.name}: {type(e).__name__}")
                continue
            except BaseException:       # anything else (also a cancelled request) must not keep the slot
                s.gate.leave()
                raise
            if r.status_code >= 400:
                try:
                    await r.aclose()
                except BaseException:
                    s.gate.leave()
                    raise
                if r.status_code >= 500:
                    s.failure(f"HTTP {r.status_code}")
                    s.gate.leave()
                    errors.append(f"{b.name}: HTTP {r.status_code}")
                    continue
                s.gate.leave()
                return JSONResponse({"error": {"message": f"backend returned HTTP {r.status_code}"}},
                                    status_code=r.status_code)

            filt = quirks.StreamFilter(b)

            async def _gen(r=r, s=s, filt=filt, t0=t0, want_usage=want_usage):
                ok = False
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
                    async for line in r.aiter_lines():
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
                    s.failure(f"stream: {type(e).__name__}")
                finally:
                    await r.aclose()
                    if ok:
                        s.success(time.monotonic() - t0, usage)
                    s.gate.leave()

            return StreamingResponse(_gen(), media_type="text/event-stream",
                                     headers={"X-Sentinel-Backend": b.name, "Cache-Control": "no-cache"})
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
            if body.get("stream"):
                return await _stream(body, priority, who)
            kind = "chat" if priority == 0 else ("batch" if cfg.routes.get("batch") else "chat")
            return await _non_stream(kind, "/chat/completions", body, priority, who)
        return await _with_key_gate(who, _go)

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
        return await _with_key_gate(who, lambda: _non_stream("embeddings", "/embeddings", body, 1, who))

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
