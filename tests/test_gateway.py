"""Gateway: fallback, backend quirks, streaming, authentication, metrics, queue."""
import asyncio
import json
import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sentinel_ai_gateway import quirks  # noqa: E402
from sentinel_ai_gateway.app import create  # noqa: E402
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load  # noqa: E402
from sentinel_ai_gateway.state import PriorityGate  # noqa: E402


def _answer(text, model="m"):
    return {"id": "x", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5}}


def _cfg(*backends, **kw):
    return Config(backends=list(backends), **kw)


def _client(cfg, handler):
    return TestClient(create(cfg, transport=httpx.MockTransport(handler)))


MESSAGE = {"model": "", "messages": [{"role": "user", "content": "hello"}]}


def test_fallback_on_outage():
    def h(req):
        if req.url.host == "a":
            raise httpx.ConnectError("down", request=req)
        return httpx.Response(200, json=_answer("from B"))
    c = _client(_cfg(Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")), h)
    r = c.post("/v1/chat/completions", json=MESSAGE)
    assert r.status_code == 200
    assert r.headers["x-sentinel-backend"] == "b"
    assert r.json()["choices"][0]["message"]["content"] == "from B"


def test_5xx_tries_next_4xx_does_not():
    called = []
    def h(req):
        called.append(req.url.host)
        return httpx.Response(500 if req.url.host == "a" else 400, json={"error": {"message": "x"}})
    c = _client(_cfg(Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")), h)
    r = c.post("/v1/chat/completions", json=MESSAGE)
    assert r.status_code == 400 and called == ["a", "b"]


def test_all_down_503():
    def h(req):
        raise httpx.ConnectError("down", request=req)
    c = _client(_cfg(Backend("a", "http://a/v1", "m")), h)
    r = c.post("/v1/chat/completions", json=MESSAGE)
    assert r.status_code == 503 and "attempts" in r.json()["error"]


def test_backend_taken_out_after_failures():
    def h(req):
        raise httpx.ConnectError("down", request=req)
    cfg = _cfg(Backend("a", "http://a/v1", "m"), fail_threshold=2, cooldown_seconds=60)
    c = _client(cfg, h)
    c.post("/v1/chat/completions", json=MESSAGE)
    c.post("/v1/chat/completions", json=MESSAGE)
    st = c.get("/status").json()["backends"][0]
    assert st["available"] is False and st["requests"]["error"] == 2
    assert c.get("/health").status_code == 503


def test_strips_think_and_control_tokens():
    def h(req):
        return httpx.Response(200, json=_answer("<think>pondering</think>\nResult<|im_end|>"))
    c = _client(_cfg(Backend("a", "http://a/v1", "m")), h)
    assert c.post("/v1/chat/completions", json=MESSAGE).json()["choices"][0]["message"]["content"] == "Result"


def test_no_response_format():
    sent = {}
    def h(req):
        sent.update(json.loads(req.content))
        return httpx.Response(200, json=_answer("{}"))
    c = _client(_cfg(Backend("a", "http://a/v1", "m", no_response_format=True)), h)
    c.post("/v1/chat/completions", json=dict(MESSAGE, response_format={"type": "json_object"}))
    assert "response_format" not in sent
    assert sent["messages"][0]["role"] == "system" and "JSON" in sent["messages"][0]["content"]


def test_model_and_extra_body():
    sent = {}
    def h(req):
        sent.update(json.loads(req.content))
        return httpx.Response(200, json=_answer("ok"))
    b = Backend("a", "http://a/v1", "qwen", extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    _client(_cfg(b), h).post("/v1/chat/completions", json=dict(MESSAGE, model="unknown"))
    assert sent["model"] == "qwen"
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}


def test_stream_with_filter():
    chunks = ['{"choices":[{"delta":{"content":"<thi"}}]}', '{"choices":[{"delta":{"content":"nk>secret</th"}}]}',
              '{"choices":[{"delta":{"content":"ink>Hello"}}]}', '{"choices":[{"delta":{"content":" world"}}]}']
    body = "".join(f"data: {k}\n\n" for k in chunks) + "data: [DONE]\n\n"
    def h(req):
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})
    c = _client(_cfg(Backend("a", "http://a/v1", "m")), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    text = ""
    for line in r.text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            for ch in json.loads(line[6:])["choices"]:
                text += ch["delta"].get("content", "")
    assert text == "Hello world" and r.text.rstrip().endswith("data: [DONE]")


def test_authentication():
    def h(req):
        return httpx.Response(200, json=_answer("ok"))
    c = _client(_cfg(Backend("a", "http://a/v1", "m"), api_keys=["secret"]), h)
    assert c.post("/v1/chat/completions", json=MESSAGE).status_code == 401
    assert c.post("/v1/chat/completions", json=MESSAGE, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.post("/v1/chat/completions", json=MESSAGE, headers={"Authorization": "Bearer secret"}).status_code == 200
    assert c.get("/health").status_code == 200       # health needs no login
    assert c.get("/metrics").status_code == 401


def test_embeddings_only_on_a_backend_that_serves_them():
    hosts = []
    def h(req):
        hosts.append(req.url.host)
        return httpx.Response(200, json={"data": [{"embedding": [0.1]}]})
    c = _client(_cfg(Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "e", embeddings=True)), h)
    assert c.post("/v1/embeddings", json={"input": "x"}).status_code == 200 and hosts == ["b"]


def test_metrics():
    def h(req):
        return httpx.Response(200, json=_answer("ok"))
    c = _client(_cfg(Backend("a", "http://a/v1", "m")), h)
    c.post("/v1/chat/completions", json=MESSAGE)
    m = c.get("/metrics").text
    assert 'sentinel_ai_gateway_requests_total{backend="a",result="ok"} 1' in m
    assert 'sentinel_ai_gateway_tokens_total{backend="a",kind="completion"} 5' in m


def test_priority_gate_chat_overtakes_batch():
    async def scenario():
        gate = PriorityGate(1)
        order = []
        await gate.enter(1)                      # a batch job is running
        async def job(name, prio):
            await gate.enter(prio)
            order.append(name)
            gate.leave()
        t1 = asyncio.create_task(job("batch2", 1))
        await asyncio.sleep(0)
        t2 = asyncio.create_task(job("chat", 0))
        await asyncio.sleep(0)
        gate.leave()
        await asyncio.gather(t1, t2)
        return order
    assert asyncio.run(scenario()) == ["chat", "batch2"]


def test_config_network_without_key(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("host: 0.0.0.0\nbackends: [{name: a, url: http://a/v1}]\n")
    with pytest.raises(ConfigError):
        load(str(p))
    p.write_text("host: 0.0.0.0\napi_keys: [k]\nbackends: [{name: a, url: http://a/v1}]\n")
    with pytest.raises(ConfigError):                    # a one-character key does not guard a network address
        load(str(p))
    p.write_text("host: 0.0.0.0\napi_keys: [%s]\nbackends: [{name: a, url: http://a/v1}]\n" % ("k" * 16))
    assert load(str(p)).host == "0.0.0.0"


def test_config_unknown_backend_in_route(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("backends: [{name: a, url: http://a/v1}]\nroutes: {chat: [b]}\n")
    with pytest.raises(ConfigError):
        load(str(p))


def test_stream_filter_without_think():
    f = quirks.StreamFilter(Backend("a", "http://a", "m", strip_think=False))
    assert f.chunk("<think>x</think>y") == "<think>x</think>y"


def test_backend_without_streaming_answers_in_one_chunk():
    sent = {}
    def h(req):
        sent.update(json.loads(req.content))
        return httpx.Response(200, json=_answer("<think>x</think>Whole answer"))
    c = _client(_cfg(Backend("a", "http://a/v1", "m", no_stream=True)), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert sent["stream"] is False
    lines = [l for l in r.text.splitlines() if l.startswith("data: ")]
    assert json.loads(lines[0][6:])["choices"][0]["delta"]["content"] == "Whole answer"
    assert lines[-1] == "data: [DONE]"


def test_backend_without_streaming_falls_back_on_outage():
    def h(req):
        if req.url.host == "a":
            return httpx.Response(500)
        return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"B"}}]}\n\ndata: [DONE]\n\n',
                              headers={"content-type": "text/event-stream"})
    c = _client(_cfg(Backend("a", "http://a/v1", "m", no_stream=True), Backend("b", "http://b/v1", "m")), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert r.headers["x-sentinel-backend"] == "b" and '"B"' in r.text
