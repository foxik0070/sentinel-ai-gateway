"""Findings of the independent audit of 2027.01.001."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway import quirks
from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load

KEY = {"Authorization": "Bearer key-a", "Content-Type": "application/json"}
SSE = {"content-type": "text/event-stream"}
GOOD = {"choices": [{"index": 0, "message": {"content": "ok"}}]}
LONE = '"\\udcff"'                     # valid JSON, no UTF-8
DEEP = "[" * 100000 + "]" * 100000


def _event(text: str) -> bytes:
    return ("data: %s\n\n" % text).encode()


GOOD_STREAM = _event('{"choices": [{"index": 0, "delta": {"content": "ok"}}]}') + _event("[DONE]")


def _setup(first=None, **backend):
    """The first backend answers with `first`, the second one well."""
    asked = []

    def handler(req):
        asked.append(req.url.host)
        if req.url.host == "localhost" and first is not None:
            return first
        if json.loads(req.content).get("stream"):
            return httpx.Response(200, content=GOOD_STREAM, headers=SSE)
        return httpx.Response(200, json=GOOD)
    cfg = Config(backends=[Backend("local", "http://localhost:1/v1", "m", **backend),
                           Backend("other", "https://llm.example.org/v1", "m")],
                 api_keys=["key-a"], health_probe_seconds=0)
    app = create(cfg, transport=httpx.MockTransport(handler))
    return TestClient(app), app, asked


def _chat(c, stream=False, content='"x"'):
    body = '{"messages": [{"role": "user", "content": %s}], "stream": %s}' % (content, json.dumps(stream))
    return c.post("/v1/chat/completions", headers=KEY, content=body.encode())


@pytest.mark.parametrize("stream,no_stream", [(False, False), (True, False), (True, True)])
def test_a_request_that_cannot_be_sent_is_no_failure_of_a_backend(stream, no_stream):
    c, app, asked = _setup(no_stream=no_stream)
    for _ in range(4):
        assert _chat(c, stream, LONE).status_code == 400
    assert not asked
    assert all(s.available and not s.failures_in_row and not s.gate.running for s in app.state.states.values())
    assert _chat(c, stream).status_code == 200


@pytest.mark.parametrize("url", ["http://localhost:abc/v1", "localhost:11434/v1", "http://[::1/v1",
                                 "ftp://localhost/v1", "http:///v1", "http://localhost:99999/v1"])
def test_a_wrong_address_stops_the_start(tmp_path, url):
    path = tmp_path / "gw.yaml"
    path.write_text(json.dumps({"backends": [{"name": "a", "url": url, "model": "m"}]}))
    with pytest.raises(ConfigError, match="url"):
        load(str(path))


@pytest.mark.parametrize("more", [{"api_key": "klíč"}, {"extra_body": {"a": float("nan")}}])
def test_what_cannot_be_sent_from_the_settings_stops_the_start(tmp_path, more):
    import yaml
    path = tmp_path / "gw.yaml"
    path.write_text(yaml.safe_dump({"backends": [{"name": "a", "url": "http://[::1]:1/v1", "model": "m", **more}]},
                                   allow_unicode=True), encoding="utf-8")
    with pytest.raises(ConfigError):
        load(str(path))


@pytest.mark.parametrize("strip_think", [True, False])
@pytest.mark.parametrize("size", [1, 2, 5, 13])
def test_a_control_token_split_between_chunks_is_removed(strip_think, size):
    f = quirks.StreamFilter(Backend("a", "http://a.example.org", "m", strip_think=strip_think))
    answer = "a <b> <|im_end|>c < d<|end|> e <|"
    got = "".join(f.chunk(answer[i:i + size]) for i in range(0, len(answer), size)) + f.flush()
    assert got == "a <b> c < d e <|"


def _answer(text: str) -> httpx.Response:
    return httpx.Response(200, content=text.encode(), headers={"content-type": "application/json"})


BAD = {"deep": DEEP,
       "huge usage": '{"choices": [{"message": {"content": "x"}}], "usage": {"prompt_tokens": 1e999}}',
       "surrogate": '{"choices": [{"message": {"content": %s}}]}' % LONE}


@pytest.mark.parametrize("text", BAD.values(), ids=BAD)
def test_a_broken_answer_goes_to_the_next_backend(text):
    c, app, _ = _setup(_answer(text))
    r = _chat(c)
    assert r.status_code == 200 and r.headers["x-sentinel-backend"] == "other"
    state = app.state.states["local"]
    assert state.failures_in_row == 1 and state.requests == {"ok": 0, "error": 1}


def test_a_deeply_nested_refusal_is_still_an_answer():
    c, _, _ = _setup(httpx.Response(400, content=DEEP.encode()))
    assert _chat(c, stream=True).status_code == 400


FIRST = {"deep": DEEP,
         "huge usage": '{"choices": [], "usage": {"prompt_tokens": 1e999}}',
         "surrogate": '{"choices": [{"index": 0, "delta": {"content": %s}}]}' % LONE}


@pytest.mark.parametrize("piece", FIRST.values(), ids=FIRST)
def test_a_broken_first_piece_goes_to_the_next_backend(piece):
    c, _, _ = _setup(httpx.Response(200, content=_event(piece), headers=SSE))
    r = _chat(c, stream=True)
    assert r.headers["x-sentinel-backend"] == "other" and '"ok"' in r.text


def test_a_surrogate_in_the_middle_of_a_stream_is_said():
    content = (_event('{"choices": [{"index": 0, "delta": {"content": "par"}}]}')
               + _event(FIRST["surrogate"]) + _event("[DONE]"))
    c, app, _ = _setup(httpx.Response(200, content=content, headers=SSE))
    r = _chat(c, stream=True)
    assert "par" in r.text and "stream_interrupted" in r.text
    assert app.state.states["local"].failures_in_row == 1


def test_a_client_that_leaves_while_sending_writes_no_traceback():
    _, app, asked = _setup()
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions", "root_path": "", "query_string": b"",
             "headers": [(b"host", b"localhost"), (b"authorization", b"Bearer key-a")],
             "client": ("192.0.2.1", 1), "server": ("localhost", 1)}
    asyncio.run(app(scope, receive, send))      # raised ClientDisconnect before
    assert sent[0]["status"] == 499 and not asked
