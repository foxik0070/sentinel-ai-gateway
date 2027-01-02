"""Which backend gets a request: refusals, dead backends, broken streams, external providers."""
import asyncio
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from test_gateway_limits import MESSAGE, _answer, _sse

from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load

SSE = {"content-type": "text/event-stream"}
PIECE = {"choices": [{"index": 0, "delta": {"content": "ok"}}]}


def _ok(req):
    if req.method == "GET":
        return httpx.Response(200, json={"data": []})
    if json.loads(req.content).get("stream"):
        return httpx.Response(200, content=_sse(PIECE), headers=SSE)
    return httpx.Response(200, json=_answer())


def _setup(first, backends=None, **kw):
    """Client over two backends; `first` answers for host a, everybody else is fine. Returns (client, app, hosts)."""
    hosts = []

    def h(req):
        if req.method == "POST":
            hosts.append(req.url.host)
        return first(req) if req.url.host == "a" else _ok(req)
    cfg = Config(backends=backends or [Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")],
                 health_probe_seconds=0, **kw)
    app = create(cfg, transport=httpx.MockTransport(h))
    return TestClient(app), app, hosts


def _chat(c, stream=False, **kw):
    headers = kw.pop("headers", None)
    return c.post("/v1/chat/completions", json=dict(MESSAGE, stream=stream, **kw), headers=headers)


# ── refusals by a backend ───────────────────────────────────────
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [401, 403, 404, 408, 429])
def test_a_refusal_that_concerns_the_backend_tries_the_next(status, stream):
    c, app, hosts = _setup(lambda req: httpx.Response(status, json={"error": {"message": "no"}}))
    r = _chat(c, stream)
    assert r.status_code == 200 and hosts == ["a", "b"] and r.headers["x-sentinel-backend"] == "b"
    assert app.state.states["a"].requests["error"] == 1
    assert all(s.gate.running == 0 for s in app.state.states.values())


def test_a_wrong_client_key_never_reaches_a_backend():
    c, app, hosts = _setup(_ok, api_keys=["k" * 32])
    for stream in (False, True):
        assert _chat(c, stream, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert hosts == [] and all(s.requests["error"] == 0 for s in app.state.states.values())


def test_a_missing_model_does_not_take_the_backend_out_but_a_bad_gateway_key_does():
    for status, stays in ((404, True), (403, True), (401, False), (429, False)):
        c, app, _ = _setup(lambda req, status=status: httpx.Response(status), fail_threshold=2)
        for _ in range(3):
            _chat(c)
        assert app.state.states["a"].available is stays, status


@pytest.mark.parametrize("status, expected", [(429, 429), (404, 404), (401, 503)])
def test_the_only_backend_refuses(status, expected):
    c, _, _ = _setup(lambda req: httpx.Response(status), backends=[Backend("a", "http://a/v1", "m")])
    r = _chat(c)
    assert r.status_code == expected and r.json()["error"]["attempts"] == [f"a: HTTP {status}"]


# ── a dead backend ──────────────────────────────────────────────
def _hang(req):
    if req.method == "GET":
        return httpx.Response(200, json={"data": []})
    raise httpx.ReadTimeout("slow", request=req)


def test_a_good_probe_does_not_bring_back_a_backend_that_does_not_answer_requests():
    c, app, _ = _setup(_hang, fail_threshold=2)
    for _ in range(2):
        _chat(c)
        asyncio.run(app.state.probe_once())
    assert not app.state.states["a"].available


def test_a_good_probe_brings_back_a_backend_that_refused_connections():
    def down(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": []})
        raise httpx.ConnectError("down", request=req)
    c, app, _ = _setup(down, fail_threshold=2)
    _chat(c)
    _chat(c)
    assert not app.state.states["a"].available
    asyncio.run(app.state.probe_once())
    assert app.state.states["a"].available


@pytest.mark.parametrize("stream", [False, True])
def test_requests_waiting_for_a_backend_taken_out_move_on(stream):
    hosts = []

    async def h(req):
        hosts.append(req.url.host)
        if req.url.host == "a":
            await asyncio.sleep(0.02)
            raise httpx.ReadTimeout("slow", request=req)
        return _ok(req)
    cfg = Config(backends=[Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m", max_concurrency=8)],
                 fail_threshold=2, health_probe_seconds=0)
    app = create(cfg, transport=httpx.MockTransport(h))

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return await asyncio.gather(*(c.post("/v1/chat/completions", json=dict(MESSAGE, stream=stream)) for _ in range(8)))
    assert all(r.status_code == 200 for r in asyncio.run(go()))
    assert hosts.count("a") == 2 and hosts.count("b") == 8
    assert all(s.gate.running == 0 for s in app.state.states.values())


def test_connecting_has_a_short_limit_of_its_own():
    seen = []
    c, _, _ = _setup(lambda req: seen.append(req.extensions["timeout"]) or _ok(req),
                     backends=[Backend("a", "http://a/v1", "m", timeout=300)])
    _chat(c)
    _chat(c, True)
    assert [(t["connect"], t["read"]) for t in seen] == [(10.0, 300), (10.0, 300)]


# ── broken streams ──────────────────────────────────────────────
class _Cut(httpx.AsyncByteStream):
    def __init__(self, *pieces):
        self.pieces = pieces

    async def __aiter__(self):
        for p in self.pieces:
            yield p
        raise httpx.RemoteProtocolError("peer closed connection")


@pytest.mark.parametrize("answer", [
    lambda: httpx.Response(302, headers={"location": "http://a/login"}),
    lambda: httpx.Response(200, html="<html>login</html>"),
    lambda: httpx.Response(200, json={"error": {"message": "overloaded"}}),
    lambda: httpx.Response(200, content=_sse(), headers=SSE),
    lambda: httpx.Response(200, content=_sse({"error": {"message": "overloaded"}}), headers=SSE),
    lambda: httpx.Response(200, stream=_Cut(), headers=SSE),
], ids=["redirect", "html", "json-error", "only-done", "error-event", "cut"])
def test_a_stream_without_an_answer_goes_to_the_next_backend(answer):
    c, app, _ = _setup(lambda req: answer())
    r = _chat(c, True)
    assert r.headers["x-sentinel-backend"] == "b" and '"ok"' in r.text
    assert app.state.states["a"].requests == {"ok": 0, "error": 1}
    assert all(s.gate.running == 0 for s in app.state.states.values())


@pytest.mark.parametrize("no_stream", [False, True])
def test_an_error_with_status_200_is_not_an_answer(no_stream):
    c, _, _ = _setup(lambda req: httpx.Response(200, json={"error": {"message": "overloaded"}}),
                     backends=[Backend("a", "http://a/v1", "m", no_stream=no_stream), Backend("b", "http://b/v1", "m")])
    assert _chat(c, no_stream).headers["x-sentinel-backend"] == "b"


def test_a_stream_cut_in_the_middle_ends_with_an_error():
    first = ("data: %s\n\n" % json.dumps(PIECE)).encode()
    c, app, hosts = _setup(lambda req: httpx.Response(200, stream=_Cut(first), headers=SSE))
    r = _chat(c, True)
    lines = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
    assert hosts == ["a"] and "[DONE]" not in lines
    assert json.loads(lines[-1])["error"]["type"] == "stream_interrupted"
    assert app.state.states["a"].requests == {"ok": 0, "error": 1} and app.state.states["a"].gate.running == 0


def test_a_client_gone_before_the_first_piece_gives_its_slots_back():
    _, app, _ = _setup(_ok, max_concurrent_per_key=1)
    for _ in range(2):
        body = [{"type": "http.request", "body": json.dumps(dict(MESSAGE, stream=True)).encode(), "more_body": False}]

        async def receive(body=body):
            return body.pop() if body else {"type": "http.disconnect"}

        async def send(message):
            assert message.get("status", 200) == 200
            raise OSError("gone")
        scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "http_version": "1.1", "method": "POST",
                 "path": "/v1/chat/completions", "raw_path": b"", "query_string": b"", "root_path": "",
                 "scheme": "http", "headers": [], "client": ("127.0.0.1", 1), "server": ("t", 80)}
        with pytest.raises(Exception):
            asyncio.run(app(scope, receive, send))
        assert app.state.states["a"].gate.running == 0


# ── external providers and routes ───────────────────────────────
def _mixed():
    return [Backend("ext", "https://llm.example.org/v1", "big"), Backend("a", "http://localhost:1/v1", "local-small"),
            Backend("b", "http://192.0.2.5/v1", "other")]


def _asked(model, stream=False, fail=(), path="/v1/chat/completions", backends=None, **kw):
    asked = []

    def h(req):
        asked.append(req.url.host)
        return httpx.Response(500) if req.url.host in fail else _ok(req)
    cfg = Config(backends=backends or _mixed(), health_probe_seconds=0, **kw)
    r = TestClient(create(cfg, transport=httpx.MockTransport(h))).post(path, json=dict(MESSAGE, model=model, stream=stream))
    return r, asked


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["local-small", "local-small:latest", "Local-Small"])
def test_a_local_model_never_goes_to_an_external_backend(model, stream):
    r, asked = _asked(model, stream, fail=("localhost", "192.0.2.5"))
    assert asked == ["localhost", "192.0.2.5"] and r.status_code == 503
    assert "ext: external, does not serve this model" in r.json()["error"]["attempts"]


@pytest.mark.parametrize("model", ["", "big", "not-configured"])
def test_other_requests_keep_the_configured_order(model):
    assert _asked(model)[1] == ["llm.example.org"]
    assert _asked(model, fail=("llm.example.org",))[1] == ["llm.example.org", "localhost"]


def test_a_route_with_only_an_external_backend_refuses_a_local_model():
    for stream in (False, True):
        r, asked = _asked("local-small", stream, routes={"chat": ["ext"]})
        assert r.status_code == 400 and r.json()["error"]["type"] == "model_not_in_route" and asked == []


def test_a_model_listed_at_the_external_backend_too_may_go_there():
    backends = _mixed()
    backends[0].models = ["big", "local-small"]
    assert _asked("local-small", backends=backends)[1] == ["llm.example.org"]


def test_embeddings_follow_the_same_rule():
    backends = [Backend("ext", "https://llm.example.org/v1", "big", embeddings=True),
                Backend("a", "http://localhost:1/v1", "m", models=["m", "embed"], embeddings=True)]
    assert _asked("embed", path="/v1/embeddings", backends=backends)[1] == ["localhost"]


@pytest.mark.parametrize("url, external", [
    ("http://localhost:11434/v1", False), ("http://127.0.0.1/v1", False), ("http://[::1]:1/v1", False),
    ("http://192.0.2.7/v1", False), ("http://gpu:8000/v1", False),
    ("http://gpu.lan/v1", False), ("https://llm.example.org/v1", True)])
def test_external_by_the_address(url, external):
    assert Backend("a", url, "m").external is external
    assert Backend("a", url, "m", external=not external).external is not external


def test_a_streamed_batch_request_uses_the_batch_route():
    asked = []
    cfg = Config(backends=_mixed(), routes={"chat": ["ext"], "batch": ["a"]}, health_probe_seconds=0)
    c = TestClient(create(cfg, transport=httpx.MockTransport(lambda req: asked.append(req.url.host) or _ok(req))))
    _chat(c, True, headers={"X-Priority": "batch"})
    _chat(c, True)
    assert asked == ["localhost", "llm.example.org"]


@pytest.mark.parametrize("name", ["Chat", "embedding", "default"])
def test_an_unknown_route_is_refused_at_start(tmp_path, name):
    p = tmp_path / "c.yaml"
    p.write_text(f"backends: [{{name: a, url: 'http://a/v1'}}]\nroutes: {{{name}: [a]}}\n")
    with pytest.raises(ConfigError, match=f"routes.{name}: unknown route"):
        load(str(p))


def test_external_must_be_a_boolean(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("backends: [{name: a, url: 'http://a/v1', external: 'false'}]\n")
    with pytest.raises(ConfigError, match="external"):
        load(str(p))


def test_the_example_configuration_loads_and_keeps_its_order():
    cfg = load(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.example.yaml"))
    for model in ("", "llama3.2", "qwen2.5-coder:1.5b", "anything"):
        assert [b.name for b in cfg.candidates("chat", model)[0]] == ["hailo", "cpu"]
    assert [b.name for b in cfg.candidates("embeddings", "nomic-embed-text")[0]] == ["cpu"]
