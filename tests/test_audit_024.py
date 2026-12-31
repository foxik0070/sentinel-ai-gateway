"""Findings of the independent audit of 2026.12.023."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, Rights
from sentinel_ai_gateway.state import BackendState

KEY = {"Authorization": "Bearer key-a"}
SSE = {"content-type": "text/event-stream"}
GOOD = {"choices": [{"index": 0, "message": {"content": "ok"}}]}


def _piece(data) -> bytes:
    return ("data: %s\n\n" % json.dumps(data)).encode()


def _setup(first):
    """The first backend answers with `first`, the second one well."""
    def handler(req):
        if req.url.host == "localhost":
            return first
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, content=_piece({"choices": [{"delta": {"content": "ok"}}]}) + b"data: [DONE]\n\n",
                                  headers=SSE)
        return httpx.Response(200, json=GOOD)
    cfg = Config(backends=[Backend("local", "http://localhost:1/v1", "m"), Backend("other", "https://llm.example.org/v1", "m")],
                 api_keys=["key-a"], health_probe_seconds=0)
    app = create(cfg, transport=httpx.MockTransport(handler))
    return TestClient(app), app.state.states["local"]


def _chat(c, stream=False):
    return c.post("/v1/chat/completions", headers=KEY, json={"messages": [{"role": "user", "content": "x"}], "stream": stream})


@pytest.mark.parametrize("answer", [
    {"choices": [None]}, {"choices": ["text"]}, {"choices": {"a": 1}}, {"choices": [{"message": "text"}]},
    {"choices": [{"message": {"content": "x"}}], "usage": "text"}, {"choices": [{"message": {"tool_calls": "x"}}]}])
def test_an_answer_of_a_wrong_shape_goes_to_the_next_backend(answer):
    c, state = _setup(httpx.Response(200, json=answer))
    r = _chat(c)
    assert r.status_code == 200 and r.headers["x-sentinel-backend"] == "other"
    assert state.failures_in_row == 1


@pytest.mark.parametrize("piece", [{"choices": "text"}, {"choices": {"a": 1}}, {"choices": [{"index": [1], "delta": {}}]},
                                   {"choices": [{"delta": "text"}]}])
def test_a_wrong_first_piece_goes_to_the_next_backend(piece):
    c, state = _setup(httpx.Response(200, content=_piece(piece), headers=SSE))
    r = _chat(c, stream=True)
    assert r.headers["x-sentinel-backend"] == "other" and '"ok"' in r.text
    assert state.failures_in_row == 1


@pytest.mark.parametrize("rest", [_piece({"choices": "text"}), b""], ids=["wrong second piece", "cut"])
def test_a_broken_stream_says_so(rest):
    start = _piece({"choices": [{"index": 0, "delta": {"content": "par"}}]})
    c, state = _setup(httpx.Response(200, content=start + rest, headers=SSE))
    r = _chat(c, stream=True)
    assert "par" in r.text and "stream_interrupted" in r.text
    assert state.failures_in_row == 1 and state.requests["ok"] == 0


def test_a_stream_with_a_finish_reason_needs_no_done():
    c, state = _setup(httpx.Response(200, content=_piece({"choices": [{"delta": {"content": "a"}, "finish_reason": "stop"}]}),
                                     headers=SSE))
    r = _chat(c, stream=True)
    assert "stream_interrupted" not in r.text and state.requests["ok"] == 1


@pytest.mark.parametrize("clients", [1, 2])
def test_a_success_does_not_end_the_wait_the_backend_asked_for(clients):
    state = BackendState(Backend("local", "http://localhost:1/v1", "m"), 3, 30, clients=clients)
    state.hold(300, "alice")
    state.success(0.1, who="alice")
    assert not state.available_for("alice")


def test_models_of_external_backends_need_the_right():
    cfg = Config(backends=[Backend("local", "http://localhost:1/v1", "m"),
                           Backend("ext", "https://llm.example.org/v1", "big", external=True)],
                 api_keys=["key-a", "key-b"], key_names={"key-a": "a", "key-b": "b"}, health_probe_seconds=0,
                 key_rights={"key-a": Rights(allow_external=False)})
    c = TestClient(create(cfg, transport=httpx.MockTransport(lambda r: httpx.Response(200))))
    seen = {k: [m["id"] for m in c.get("/v1/models", headers={"Authorization": "Bearer " + k}).json()["data"]]
            for k in ("key-a", "key-b")}
    assert seen == {"key-a": ["m"], "key-b": ["m", "big"]}
