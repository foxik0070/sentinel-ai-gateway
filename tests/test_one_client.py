"""What one client does must not change what the others get: failing requests, abandoned requests, a model name of its choice."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config

A, B = {"Authorization": "Bearer key-a"}, {"Authorization": "Bearer key-b"}
NAMES = {"key-a": "alice", "key-b": "bob"}
MSG = [{"role": "user", "content": "hello"}]
SSE = {"content-type": "text/event-stream"}


def _ok(req):
    if json.loads(req.content).get("stream"):
        piece = json.dumps({"choices": [{"index": 0, "delta": {"content": "ok"}}]})
        return httpx.Response(200, content=("data: %s\n\ndata: [DONE]\n\n" % piece).encode(), headers=SSE)
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def _setup(handler, backends=None, **kw):
    cfg = Config(backends=backends or [Backend("local", "http://localhost:1/v1", "m"), Backend("ext", "https://llm.example.org/v1", "big")],
                 api_keys=list(NAMES), key_names=dict(NAMES), health_probe_seconds=0, **kw)
    app = create(cfg, transport=httpx.MockTransport(handler))
    return TestClient(app), app


def _chat(c, headers, text="hello", stream=False):
    return c.post("/v1/chat/completions", headers=headers, json={"messages": [{"role": "user", "content": text}], "stream": stream})


def _poisoned(failure):
    hosts = []

    def h(req):
        hosts.append(req.url.host)
        if req.url.host == "localhost" and b"poison" in req.content:
            if failure == "timeout":
                raise httpx.ReadTimeout("slow", request=req)
            return httpx.Response(int(failure))
        return _ok(req)
    return h, hosts


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["500", "408", "429", "timeout"])
def test_one_clients_failing_requests_do_not_send_the_others_away(failure, stream):
    h, hosts = _poisoned(failure)
    c, app = _setup(h)
    for _ in range(3):
        _chat(c, A, "poison", stream)
    del hosts[:]
    assert _chat(c, B, stream=stream).headers["x-sentinel-backend"] == "local" and hosts == ["localhost"]
    assert app.state.states["local"].available


def test_the_failing_client_itself_skips_the_backend_for_the_cooldown():
    h, hosts = _poisoned("500")
    c, _ = _setup(h)
    for _ in range(3):
        _chat(c, A, "poison")
    del hosts[:]
    assert _chat(c, A).headers["x-sentinel-backend"] == "ext" and hosts == ["llm.example.org"]


def test_failures_of_two_clients_take_the_backend_out():
    h, _ = _poisoned("500")
    c, app = _setup(h)
    for who in (A, A, B):
        _chat(c, who, "poison")
    assert not app.state.states["local"].available


def test_a_dead_backend_is_taken_out_by_one_client():
    def h(req):
        if req.url.host == "localhost":
            raise httpx.ConnectError("down", request=req)
        return _ok(req)
    c, app = _setup(h)
    for _ in range(3):
        _chat(c, A)
    assert not app.state.states["local"].available


def _embed(model, backends):
    sent = []

    def h(req):
        sent.append((req.url.host, json.loads(req.content).get("model")))
        return httpx.Response(200, json={"data": []})
    c, _ = _setup(h, backends=backends)
    body = {"input": ["x"]} if model is None else {"model": model, "input": ["x"]}
    return c.post("/v1/embeddings", headers=A, json=body), sent


def _embedders():
    return [Backend("one", "http://one/v1", "chat", embeddings=True),
            Backend("two", "http://two/v1", "chat", models=["embedder"], embeddings=True)]


@pytest.mark.parametrize("model", ["most-expensive-model", ["embedder"], 7])
def test_embeddings_refuse_a_model_that_is_not_configured(model):
    r, sent = _embed(model, _embedders())
    assert r.status_code == 404 and r.json()["error"]["type"] == "model_not_found" and sent == []


def test_embeddings_go_to_a_backend_that_lists_the_model_or_use_its_own():
    assert _embed("embedder:latest", _embedders())[1] == [("two", "embedder:latest")]
    assert _embed(None, _embedders())[1] == [("one", "chat")]
    assert _embed("", _embedders())[1] == [("one", "chat")]


@pytest.mark.parametrize("path, stream", [("/v1/chat/completions", False), ("/v1/chat/completions", True), ("/v1/embeddings", False)])
def test_an_abandoned_request_is_cancelled_and_frees_its_slots(path, stream):
    state = {"cancelled": False}

    async def h(req):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return _ok(req)
    cfg = Config(backends=[Backend("a", "http://a/v1", "m", embeddings=True)], health_probe_seconds=0, max_concurrent_per_key=1)
    app = create(cfg, transport=httpx.MockTransport(h))
    body = json.dumps({"messages": MSG, "input": ["x"], "stream": stream}).encode()

    async def go():
        messages = [{"type": "http.request", "body": body, "more_body": False}]

        gone = asyncio.get_running_loop().time() + 0.2       # then the client hangs up

        async def receive():
            if messages:
                return messages.pop()
            while asyncio.get_running_loop().time() < gone:
                await asyncio.sleep(0.02)
            return {"type": "http.disconnect"}

        async def send(message):
            pass
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "http_version": "1.1", "method": "POST", "path": path,
                 "raw_path": b"", "query_string": b"", "root_path": "", "scheme": "http", "headers": [],
                 "client": ("127.0.0.1", 1), "server": ("t", 80)}
        await asyncio.wait_for(app(scope, receive, send), 5)
    asyncio.run(go())
    s = app.state.states["a"]
    assert state["cancelled"] and s.gate.running == 0 and s.gate.queued == 0 and s.requests == {"ok": 0, "error": 0}


def test_a_deeply_nested_body_is_a_bad_request():
    c, _ = _setup(_ok)
    r = c.post("/v1/chat/completions", headers=A, content='{"messages":[],"x":' + "[" * 100000 + "]" * 100000 + "}")
    assert r.status_code == 400
