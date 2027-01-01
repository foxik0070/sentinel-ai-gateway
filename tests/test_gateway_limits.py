"""Generation limits, client names, body limit, stream usage and the active probe."""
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
from sentinel_ai_gateway.state import prometheus  # noqa: E402

MESSAGE = {"model": "", "messages": [{"role": "user", "content": "hello"}]}


def _answer(text="ok"):
    return {"id": "x", "object": "chat.completion", "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5}}


def _client(cfg, handler):
    return TestClient(create(cfg, transport=httpx.MockTransport(handler)))


def _sse(*pieces):
    return ("".join("data: %s\n\n" % (p if isinstance(p, str) else json.dumps(p)) for p in pieces) + "data: [DONE]\n\n").encode()


# ── generation limits ───────────────────────────────────────────
def test_limits_are_off_by_default():
    b = Backend("a", "http://a/v1", "m")
    assert "max_tokens" not in quirks.request(dict(MESSAGE), b)
    assert quirks.request(dict(MESSAGE, max_tokens=99999), b)["max_tokens"] == 99999


def test_default_fills_in_what_the_client_did_not_send():
    b = Backend("a", "http://a/v1", "m", max_tokens_default=512)
    assert quirks.request(dict(MESSAGE), b)["max_tokens"] == 512
    assert quirks.request(dict(MESSAGE, max_tokens=64), b)["max_tokens"] == 64
    assert quirks.request(dict(MESSAGE, max_tokens=0), b)["max_tokens"] == 512
    assert quirks.request(dict(MESSAGE, max_tokens="junk"), b)["max_tokens"] == 512


def test_cap_clamps_what_the_client_asks_for_and_what_the_default_gives():
    b = Backend("a", "http://a/v1", "m", max_tokens_cap=1000)
    assert quirks.request(dict(MESSAGE, max_tokens=50000), b)["max_tokens"] == 1000
    assert quirks.request(dict(MESSAGE), b)["max_tokens"] == 1000          # no default: the cap is the ceiling
    b2 = Backend("a", "http://a/v1", "m", max_tokens_default=300, max_tokens_cap=1000)
    assert quirks.request(dict(MESSAGE), b2)["max_tokens"] == 300


def test_max_completion_tokens_is_respected():
    b = Backend("a", "http://a/v1", "m", max_tokens_cap=100)
    out = quirks.request(dict(MESSAGE, max_completion_tokens=900), b)
    assert out["max_completion_tokens"] == 100 and "max_tokens" not in out


def test_the_limit_reaches_the_backend_in_both_modes():
    seen = []

    def h(req):
        seen.append(json.loads(req.content))
        if seen[-1].get("stream"):
            return httpx.Response(200, content=_sse({"choices": [{"delta": {"content": "x"}}]}), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=_answer())
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m", max_tokens_cap=200)]), h)
    c.post("/v1/chat/completions", json=dict(MESSAGE, max_tokens=5000))
    c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert [b["max_tokens"] for b in seen] == [200, 200]


def test_config_refuses_default_above_cap(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("backends:\n  - {name: a, url: 'http://a/v1', model: m, max_tokens_default: 900, max_tokens_cap: 100}\n")
    with pytest.raises(ConfigError):
        load(str(p))


# ── client names ────────────────────────────────────────────────
def test_keys_with_names_and_plain_keys_mix(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("api_keys:\n  - {name: sentinel, key: k1}\n  - plain-key\nbackends:\n  - {name: a, url: 'http://a/v1', model: m}\n")
    cfg = load(str(p))
    assert cfg.api_keys == ["k1", "plain-key"]
    assert cfg.key_names == {"k1": "sentinel", "plain-key": "client2"}


def test_duplicate_key_and_empty_key_are_refused(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("api_keys: [k1, {name: x, key: k1}]\nbackends:\n  - {name: a, url: 'http://a/v1', model: m}\n")
    with pytest.raises(ConfigError):
        load(str(p))
    p.write_text("api_keys: [{name: x}]\nbackends:\n  - {name: a, url: 'http://a/v1', model: m}\n")
    with pytest.raises(ConfigError):
        load(str(p))


def test_requests_are_counted_per_client_in_status_and_metrics():
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], api_keys=["k1", "k2"], key_names={"k1": "sentinel", "k2": 'odd"name'})
    c = _client(cfg, lambda req: httpx.Response(200, json=_answer()))
    for _ in range(2):
        c.post("/v1/chat/completions", json=MESSAGE, headers={"Authorization": "Bearer k1"})
    c.post("/v1/chat/completions", json=MESSAGE, headers={"Authorization": "Bearer k2"})
    st = c.get("/status", headers={"Authorization": "Bearer k1"}).json()["backends"][0]
    assert st["clients"] == {"sentinel": 2, 'odd"name': 1}
    m = c.get("/metrics", headers={"Authorization": "Bearer k1"}).text
    assert 'client_requests_total{backend="a",client="sentinel"} 2' in m
    assert 'client="odd\\"name"' in m, "a quote in a name must be escaped"


# ── body limit ──────────────────────────────────────────────────
def test_oversized_body_is_refused_before_it_is_parsed():
    called = []
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m")], max_body_bytes=1000),
                lambda req: called.append(1) or httpx.Response(200, json=_answer()))
    big = dict(MESSAGE, messages=[{"role": "user", "content": "x" * 5000}])
    assert c.post("/v1/chat/completions", json=big).status_code == 413
    assert not called
    assert c.post("/v1/chat/completions", json=MESSAGE).status_code == 200


def test_invalid_json_and_wrong_shapes():
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m")]), lambda req: httpx.Response(200, json=_answer()))
    assert c.post("/v1/chat/completions", content=b"{nope").status_code == 400
    assert c.post("/v1/chat/completions", json=[1, 2]).status_code == 400
    assert c.post("/v1/embeddings", json=[1]).status_code in (400, 501)


# ── streaming: usage, first token, hidden usage chunk ─────────────────
def _stream_backend():
    seen = []

    def h(req):
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(
            {"choices": [{"delta": {"content": "Hel"}}]}, {"choices": [{"delta": {"content": "lo"}}]},
            {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}}))
    return seen, h


def _texts(resp):
    out = []
    for line in resp.text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            out.append(json.loads(line[6:]))
    return out


def test_streamed_answers_are_counted_and_the_usage_chunk_is_hidden():
    seen, h = _stream_backend()
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m")]), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert seen[0]["stream_options"] == {"include_usage": True}
    pieces = _texts(r)
    assert all(p["choices"] for p in pieces), "the client did not ask for usage: no empty-choices chunk"
    st = c.get("/status").json()["backends"][0]
    assert st["tokens"] == {"prompt": 7, "completion": 2}
    assert st["avg_first_token_s"] is not None and st["requests"]["ok"] == 1


def test_a_client_that_asks_for_usage_gets_it():
    seen, h = _stream_backend()
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m")]), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True, stream_options={"include_usage": True}))
    assert any(not p["choices"] and p.get("usage") for p in _texts(r))


def test_backend_that_rejects_stream_options_is_asked_again_without_them():
    seen = []

    def h(req):
        body = json.loads(req.content)
        seen.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "unknown field"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse({"choices": [{"delta": {"content": "ok"}}]}))
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m")]), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert r.status_code == 200 and _texts(r)[0]["choices"][0]["delta"]["content"] == "ok"
    assert len(seen) == 2 and "stream_options" not in seen[1]


def test_stream_usage_can_be_turned_off_per_backend():
    seen, h = _stream_backend()
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m", stream_usage=False)]), h)
    c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert "stream_options" not in seen[0]


def test_stream_falls_back_on_5xx_before_the_first_chunk_and_frees_the_slot():
    def h(req):
        if req.url.host == "a":
            return httpx.Response(503)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse({"choices": [{"delta": {"content": "B"}}]}))
    app = create(Config(backends=[Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")]), transport=httpx.MockTransport(h))
    c = TestClient(app)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert r.headers["x-sentinel-backend"] == "b" and _texts(r)[0]["choices"][0]["delta"]["content"] == "B"
    for s in app.state.states.values():
        assert s.gate.running == 0, "a finished stream gives its slot back"


def test_4xx_before_the_stream_goes_to_the_client_not_the_next_backend():
    called = []

    def h(req):
        called.append(req.url.host)
        return httpx.Response(422, json={"error": {"message": "bad"}})
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")]), h)
    r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert r.status_code == 422 and called == ["a"]


# ── queue wait ───────────────────────────────────────────────
def test_queue_wait_is_recorded():
    c = _client(Config(backends=[Backend("a", "http://a/v1", "m")]), lambda req: httpx.Response(200, json=_answer()))
    c.post("/v1/chat/completions", json=MESSAGE)
    assert c.get("/status").json()["backends"][0]["avg_queue_wait_s"] is not None
    assert "queue_wait_seconds_count" in c.get("/metrics").text


# ── active probe ───────────────────────────────────────────────
def _probe_app(handler, **kw):
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], fail_threshold=2, cooldown_seconds=600, **kw)
    return create(cfg, transport=httpx.MockTransport(handler))


def _probe(app):
    import asyncio
    asyncio.new_event_loop().run_until_complete(app.state.probe_once())


def test_probe_failures_take_a_dead_backend_out_before_a_request_finds_out():
    app = _probe_app(lambda req: httpx.Response(503))
    s = app.state.states["a"]
    _probe(app)
    assert s.available
    _probe(app)
    assert not s.available and s.probe_ok is False
    assert TestClient(app).get("/health").status_code == 503


def test_a_good_probe_ends_the_cooldown():
    state = {"up": False}
    app = _probe_app(lambda req: httpx.Response(200, json={"data": []}) if state["up"] else httpx.Response(503))
    s = app.state.states["a"]
    _probe(app)
    _probe(app)
    assert not s.available
    state["up"] = True
    _probe(app)
    assert s.available and s.probe_ok is True
    assert s.summary()["probe"]["ok"] is True


def test_a_backend_without_models_endpoint_is_still_up():
    app = _probe_app(lambda req: httpx.Response(404))
    _probe(app)
    assert app.state.states["a"].probe_ok is True


def test_connection_error_counts_as_a_failed_probe():
    def h(req):
        raise httpx.ConnectError("down", request=req)
    app = _probe_app(h)
    _probe(app)
    assert app.state.states["a"].probe_ok is False and app.state.states["a"].failures_in_row == 1


# ── cleaning ───────────────────────────────────────────────────
def test_reasoning_cut_off_by_the_limit_is_removed():
    b = Backend("a", "http://a/v1", "m")
    assert quirks.text("<think>half a thought and no end", b) == ""
    assert quirks.text("<think>x</think>answer", b) == "answer"
    assert quirks.text("answer <think>trailing", b) == "answer <think>trailing"


def test_label_escaping_in_prometheus():
    from sentinel_ai_gateway.state import BackendState
    s = BackendState(Backend("a", "http://a/v1", "m"), 3, 60)
    s.client("x\ny")
    assert 'client="x y"' in prometheus([s])


def test_non_ascii_bearer_token_is_401_not_500():
    # hmac.compare_digest raises TypeError for str with non-ASCII characters; that used to end as a 500.
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], api_keys=["k" * 32], key_names={"k" * 32: "t"}, host="127.0.0.1")
    c = TestClient(create(cfg, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))), raise_server_exceptions=False)
    for tok in (b"caf\xe9", "naïve".encode("latin-1"), b"\xff\xfe"):
        assert c.get("/v1/models", headers=[(b"authorization", b"Bearer " + tok)]).status_code == 401
    assert c.get("/v1/models", headers={"authorization": "Bearer " + "k" * 32}).status_code == 200


# ── chunked body and key length ──────────────────────────
def test_chunked_body_is_limited_without_content_length():
    def handler(request):
        return httpx.Response(200, json=_answer())
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], max_body_bytes=2000)
    c = _client(cfg, handler)

    def chunks(n):
        yield b'{"model": "", "messages": [{"role": "user", "content": "'
        for _ in range(n):
            yield b"x" * 500
        yield b'"}]}'

    big = c.post("/v1/chat/completions", content=chunks(20))          # a generator: sent chunked, no Content-Length
    assert big.status_code == 413
    small = c.post("/v1/chat/completions", content=chunks(1))
    assert small.status_code == 200


def test_short_key_is_refused_on_a_network_address_only(tmp_path):
    p = tmp_path / "c.yaml"
    backends = "backends: [{name: a, url: http://a/v1}]\n"
    p.write_text("host: 0.0.0.0\napi_keys: [short]\n" + backends)
    with pytest.raises(ConfigError, match="shorter than"):
        load(str(p))
    p.write_text(f"host: 0.0.0.0\napi_keys: [{{name: x, key: {'a' * 15}}}]\n{backends}")
    with pytest.raises(ConfigError, match="shorter than"):
        load(str(p))
    p.write_text("host: 127.0.0.1\napi_keys: [short]\n" + backends)           # loopback: the key is a convenience
    assert load(str(p)).api_keys == ["short"]
    p.write_text(f"host: 0.0.0.0\napi_keys: [{'a' * 16}]\n{backends}")
    assert load(str(p)).api_keys == ["a" * 16]


# ── a failed request must give its backend slot back ────────────
def test_bad_stream_options_is_refused_and_frees_the_slot():
    def h(req):
        return httpx.Response(200, content=_sse({"choices": [{"delta": {"content": "x"}}]}), headers={"content-type": "text/event-stream"})
    app = create(Config(backends=[Backend("a", "http://a/v1", "m", max_concurrency=1)]), transport=httpx.MockTransport(h))
    c = TestClient(app, raise_server_exceptions=False)
    for bad in ("x", [1], 5):
        assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True, stream_options=bad)).status_code == 400
    assert c.get("/status").json()["backends"][0]["running"] == 0
    assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True)).status_code == 200


def test_an_unexpected_error_before_the_first_chunk_frees_the_slot():
    def h(req):
        raise RuntimeError("boom")
    app = create(Config(backends=[Backend("a", "http://a/v1", "m", max_concurrency=1)]), transport=httpx.MockTransport(h))
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True)).status_code == 500
    assert c.get("/status").json()["backends"][0]["running"] == 0


# ── numbers that are not numbers, and the end of a stream ────────
@pytest.mark.parametrize("value", ["1e999", "-1e999", "Infinity", "NaN"])
@pytest.mark.parametrize("stream", ["false", "true"])
def test_a_non_finite_number_is_a_bad_request(value, stream):
    seen = []
    cfg = Config(backends=[Backend("a", "http://a/v1", "m", max_tokens_cap=100)], routes={"chat": ["a"]})
    with _client(cfg, lambda r: seen.append(r) or httpx.Response(200, json=_answer())) as c:
        r = c.post("/v1/chat/completions", headers={"Content-Type": "application/json"},
                   content='{"messages": [], "stream": %s, "max_tokens": %s}' % (stream, value))
    assert r.status_code == 400 and not [q for q in seen if q.method == "POST"]


def _delta(content=None, finish=None):
    return {"id": "x", "object": "chat.completion.chunk", "model": "m",
            "choices": [{"index": 0, "delta": {} if content is None else {"content": content},
                         "finish_reason": finish}]}


def _streamed(*pieces, done=True):
    body = _sse(*pieces)
    if not done:
        body = body.replace(b"data: [DONE]\n\n", b"")
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], routes={"chat": ["a"]})
    with _client(cfg, lambda r: httpx.Response(200, content=body)) as c:
        r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    lines = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
    text = "".join(ch["delta"].get("content") or "" for line in lines if line != "[DONE]"
                   for ch in json.loads(line).get("choices", []))
    return text, lines


@pytest.mark.parametrize("tail", ["<", "<th", "<think"])
@pytest.mark.parametrize("end", ["finish", "done", "eof"])
def test_a_stream_ending_in_a_possible_tag_is_not_cut(tail, end):
    pieces = [_delta("a " + tail)] + ([_delta(finish="stop")] if end == "finish" else [])
    text, lines = _streamed(*pieces, done=end != "eof")
    assert text == "a " + tail
    if end != "eof":
        assert lines[-1] == "[DONE]"


def test_an_unclosed_reasoning_block_is_still_removed():
    assert _streamed(_delta(" <think>secret </thi"), _delta(finish="length"))[0] == ""
