"""Token cap, browser requests without keys, slot release."""
import json

import httpx
from fastapi.testclient import TestClient

from test_gateway_limits import MESSAGE, _answer, _sse

from sentinel_ai_gateway import quirks
from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config


def test_second_limit_field_and_n_do_not_pass_the_cap():
    b = Backend("a", "http://a/v1", "m", max_tokens_cap=100)
    out = quirks.request(dict(MESSAGE, max_tokens=50, max_completion_tokens=999999, n=40), b)
    assert out["max_tokens"] == 50 and "max_completion_tokens" not in out and out["n"] == 1
    free = quirks.request(dict(MESSAGE, max_tokens=50, max_completion_tokens=999, n=4), Backend("a", "http://a/v1", "m"))
    assert free["max_completion_tokens"] == 999 and free["n"] == 4


def _app(**kw):
    def handler(request):
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, content=_sse({"choices": [{"index": 0, "delta": {"content": "x"}}]}),
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=_answer())
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], health_probe_seconds=0, **kw)
    return TestClient(create(cfg, transport=httpx.MockTransport(handler)))


def test_without_keys_a_browser_post_is_refused():
    with _app() as c:
        assert c.post("/v1/chat/completions", json=MESSAGE, headers={"Origin": "https://example.org"}).status_code == 401
        assert c.post("/v1/chat/completions", json=MESSAGE).status_code == 200


def test_stream_slot_is_free_again():
    with _app(max_concurrent_per_key=1) as c:
        for _ in range(3):
            assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True)).status_code == 200
