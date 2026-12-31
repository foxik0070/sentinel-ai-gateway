"""Model list, embeddings without a name, probes, broken streams, rights of keys, external providers, time limits."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway import __main__ as program
from sentinel_ai_gateway import quirks
from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load

MESSAGE = {"model": "", "messages": [{"role": "user", "content": "hello"}]}
KEY, OTHER = "k" * 32, "o" * 32
AUTH = {"Authorization": "Bearer " + KEY}


def _answer(text="ok"):
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


def _app(cfg, handler=lambda r: httpx.Response(200, json=_answer())):
    return create(cfg, transport=httpx.MockTransport(handler))


def _cfg(*backends, **kw):
    kw.setdefault("health_probe_seconds", 0)
    return Config(backends=list(backends) or [Backend("a", "http://a/v1", "m", embeddings=True)], **kw)


def _load(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    return load(str(p))


def test_the_model_list_holds_the_default_and_the_other_models():
    cfg = _cfg(Backend("a", "http://a/v1", "llama3.2", models=["nomic-embed-text", "llama3.2:latest"]))
    with TestClient(_app(cfg)) as c:
        assert [m["id"] for m in c.get("/v1/models").json()["data"]] == ["llama3.2", "nomic-embed-text"]


def test_embeddings_without_a_name_stay_with_one_model():
    asked = []

    def h(r):
        asked.append(r.url.host)
        return httpx.Response(503) if r.url.host == "a" else httpx.Response(200, json={"data": []})
    cfg = _cfg(Backend("a", "http://a/v1", "one", embeddings=True), Backend("b", "http://b/v1", "two", embeddings=True),
               Backend("c", "http://c/v1", "one:latest", embeddings=True))
    with TestClient(_app(cfg, h)) as c:
        r = c.post("/v1/embeddings", json={"input": "x"})
    assert r.status_code == 200 and asked == ["a", "c"]


def test_a_failed_probe_is_not_a_failed_request():
    def down(r):
        raise httpx.ConnectError("down", request=r)
    app = _app(_cfg(fail_threshold=2), down)
    for _ in range(2):
        asyncio.run(app.state.probe_once())
    s = app.state.states["a"]
    assert not s.available and s.requests["error"] == 0 and s.probe_failures == 2
    with TestClient(app) as c:
        assert 'sentinel_ai_gateway_probe_failures_total{backend="a"} 2' in c.get("/metrics").text


def _sse(*lines):
    body = "".join("data: %s\n\n" % (x if isinstance(x, str) else json.dumps(x)) for x in lines)
    return lambda r: httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


PIECE = {"choices": [{"index": 0, "delta": {"content": "part"}}]}


def test_an_error_inside_a_stream_counts_as_a_failure():
    app = _app(_cfg(), _sse(PIECE, {"error": {"message": "out of memory"}}, "[DONE]"))
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    s = app.state.states["a"]
    assert "out of memory" in r.text and "[DONE]" not in r.text
    assert s.requests == {"ok": 0, "error": 1} and s.gate.running == 0


def test_a_line_that_is_not_an_object_is_skipped():
    app = _app(_cfg(), _sse(PIECE, "[1]", "7", "[DONE]"))
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert r.status_code == 200 and "part" in r.text and "[DONE]" in r.text and "[1]" not in r.text


def test_no_schema_without_a_key():
    with TestClient(_app(_cfg(api_keys=[KEY]))) as c:
        assert c.get("/openapi.json").status_code == 404


# ── external providers ──────────────────────────────────────────
EXTERNAL = "backends: [{name: x, url: '%s', %s}]\n"


def test_an_external_backend_needs_https_and_a_model(tmp_path):
    with pytest.raises(ConfigError, match="https"):
        _load(tmp_path, EXTERNAL % ("http://llm.example.com/v1", "model: m"))
    with pytest.raises(ConfigError, match="model"):
        _load(tmp_path, EXTERNAL % ("https://llm.example.com/v1", "api_key: k"))
    assert _load(tmp_path, EXTERNAL % ("http://llm.example.com/v1", "model: m, allow_http: true"))
    assert _load(tmp_path, EXTERNAL % ("http://llm.example.com/v1", "external: false"))


def test_only_the_allowed_parameters_reach_a_backend_with_a_list():
    b = Backend("x", "https://llm.example.com/v1", "m", allowed_params=["temperature"])
    body = dict(MESSAGE, temperature=0.2, best_of=8, options={"num_ctx": 99999}, max_tokens=5, stream=False)
    assert set(quirks.request(body, b)) == {"model", "messages", "temperature", "max_tokens", "stream"}
    assert set(quirks.request(body, Backend("a", "http://a/v1", "m"))) == set(body)


def test_embeddings_keep_the_input_with_a_list_of_parameters():
    seen = []

    def h(r):
        seen.append(json.loads(r.content))
        return httpx.Response(200, json={"data": []})
    cfg = _cfg(Backend("a", "http://a/v1", "m", embeddings=True, allowed_params=["dimensions"]))
    with TestClient(_app(cfg, h)) as c:
        c.post("/v1/embeddings", json={"input": "x", "dimensions": 8, "user": "u"})
    assert seen == [{"input": "x", "dimensions": 8, "model": "m"}]


# ── rights of a key ─────────────────────────────────────────────
def test_rights_of_a_key(tmp_path):
    cfg = _load(tmp_path, "health_probe_seconds: 0\napi_keys:\n  - %s\n  - {name: o, key: %s, allow_external: false, "
                          "admin: false, routes: [chat]}\nbackends:\n  - {name: x, url: 'https://llm.example.com/v1', "
                          "model: big}\n  - {name: a, url: http://a/v1, model: m, embeddings: true}\n" % (KEY, OTHER))
    hosts = []

    def h(r):
        hosts.append(r.url.host)
        return httpx.Response(200, content=_sse(PIECE, "[DONE]")(r).content) if b'"stream": true' in r.content \
            or b'"stream":true' in r.content else httpx.Response(200, json=_answer())
    other = {"Authorization": "Bearer " + OTHER}
    with TestClient(_app(cfg, h)) as c:
        assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True), headers=other).status_code == 200
        assert hosts == ["a"]
        for path, body in (("/v1/chat/completions", MESSAGE), ("/v1/embeddings", {"input": "x"})):
            assert c.post(path, json=body, headers=other).status_code == 403     # batch and embeddings
        hosts.clear()       # asking for the external model: answered by the own backend, never by the provider
        assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True, model="big"), headers=other).status_code == 200
        assert hosts == ["a"]
        assert [c.get(p, headers=other).status_code for p in ("/status", "/metrics")] == [403, 403]
        assert c.get("/v1/models", headers=other).status_code == 200
        hosts.clear()
        assert c.post("/v1/chat/completions", json=MESSAGE, headers=AUTH).status_code == 200
        assert hosts == ["llm.example.com"] and c.get("/status", headers=AUTH).status_code == 200


@pytest.mark.parametrize("entry, word", [("allow_external: 'no'", "allow_external"), ("admin: 0", "admin"),
                                         ("routes: [chta]", "routes")])
def test_wrong_rights_are_reported(tmp_path, entry, word):
    with pytest.raises(ConfigError, match=word):
        _load(tmp_path, "api_keys: [{key: %s, %s}]\nbackends: [{name: a, url: http://a/v1}]\n" % (KEY, entry))


def test_a_key_without_external_backends_is_refused_when_there_is_no_other():
    from sentinel_ai_gateway.config import Rights
    cfg = _cfg(Backend("x", "https://llm.example.com/v1", "m"), api_keys=[KEY],
               key_rights={KEY: Rights(allow_external=False)})
    app = _app(cfg, lambda r: pytest.fail("the provider was asked"))
    with TestClient(app) as c:
        for stream in (False, True):
            assert c.post("/v1/chat/completions", json=dict(MESSAGE, stream=stream), headers=AUTH).status_code == 403


def test_backend_names_must_not_repeat(tmp_path):
    with pytest.raises(ConfigError, match="repeat"):
        _load(tmp_path, "backends: [{name: a, url: http://a/v1}, {name: a, url: http://b/v1}]\n")


# ── the time for a whole answer ─────────────────────────────────
class _Drip(httpx.AsyncByteStream):
    """Every read succeeds, the answer never ends."""

    def __init__(self, first: bytes, piece: bytes):
        self.first, self.piece = first, piece

    async def __aiter__(self):
        yield self.first
        while True:
            await asyncio.sleep(0.01)
            yield self.piece


@pytest.mark.parametrize("piece", [b"x", b'data: {"choices": []}\n\n'])
def test_a_dripping_stream_ends(piece):
    first = ("data: %s\n\n" % json.dumps(PIECE)).encode()
    app = _app(_cfg(Backend("a", "http://a/v1", "m", total_timeout=0.2)),
               lambda r: httpx.Response(200, stream=_Drip(first, piece)))
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    s = app.state.states["a"]
    assert "stream_interrupted" in r.text and s.requests["error"] == 1 and s.gate.running == 0


@pytest.mark.parametrize("stream", [False, True])
def test_an_answer_that_never_starts_is_given_up(stream):
    async def h(r):
        await asyncio.sleep(30)
    app = _app(_cfg(Backend("a", "http://a/v1", "m", total_timeout=0.1)), h)
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=stream))
    s = app.state.states["a"]
    assert r.status_code == 503 and s.requests["error"] == 1 and s.gate.running == 0


def test_a_broken_configuration_ends_with_78(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.argv", ["g", "--config", str(tmp_path / "none"), "--check-config"])
    with pytest.raises(SystemExit) as e:
        program.main()
    assert e.value.code == 78
