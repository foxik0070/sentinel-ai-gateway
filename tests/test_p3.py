"""Usage of streams without streaming, keys as hashes, the Host without keys, error shape, Retry-After, metrics."""
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway import __main__ as program
from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load

MESSAGE = {"model": "", "messages": [{"role": "user", "content": "hello"}]}
KEY = "k~" * 16
AUTH = {"Authorization": "Bearer " + KEY}


def _answer():
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1}}


def _app(cfg, handler=lambda r: httpx.Response(200, json=_answer())):
    return create(cfg, transport=httpx.MockTransport(handler))


def _cfg(*backends, **kw):
    kw.setdefault("health_probe_seconds", 0)
    return Config(backends=list(backends) or [Backend("a", "http://a/v1", "m")], **kw)


def _load(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text + "\nbackends: [{name: a, url: 'http://a/v1', model: m}]\n")
    return load(str(p))


@pytest.mark.parametrize("asked", [True, False])
def test_usage_from_a_backend_that_cannot_stream(asked):
    sent = []

    def h(r):
        sent.append(json.loads(r.content))
        return httpx.Response(200, json=_answer())
    body = dict(MESSAGE, stream=True, **({"stream_options": {"include_usage": True}} if asked else {}))
    with TestClient(_app(_cfg(Backend("a", "http://a/v1", "m", no_stream=True)), h)) as c:
        text = c.post("/v1/chat/completions", json=body).text
    assert ('"usage"' in text) is asked
    assert "stream_options" not in sent[0]


def test_a_backend_name_cannot_break_the_metrics():
    with TestClient(_app(_cfg(Backend('a"b', "http://a/v1", "m")))) as c:
        text = c.get("/metrics").text
    assert 'backend="a\\"b"' in text and "sentinel_ai_gateway_build_info{version=" in text
    assert "# HELP sentinel_ai_gateway_running " in text


def test_an_automatic_name_is_not_one_already_given(tmp_path):
    cfg = _load(tmp_path, f"api_keys:\n  - {{name: client2, key: '{KEY}'}}\n  - '{'o~' * 16}'")
    assert len(set(cfg.key_names.values())) == 2


def test_a_key_given_as_its_hash(tmp_path):
    digest = hashlib.sha256(KEY.encode()).hexdigest()
    cfg = _load(tmp_path, f"host: 0.0.0.0\napi_keys: [{{name: x, sha256: '{digest}'}}]")
    with TestClient(_app(cfg)) as c:
        assert c.get("/v1/models", headers=AUTH).status_code == 200
        assert c.get("/v1/models", headers={"Authorization": "Bearer " + digest}).status_code == 401
    with pytest.raises(ConfigError, match="twice"):
        _load(tmp_path, f"api_keys: ['{KEY}', {{sha256: '{digest}'}}]")
    with pytest.raises(ConfigError, match="sha256"):
        _load(tmp_path, "api_keys: [{sha256: abc}]")


def test_the_new_key_line_is_a_valid_configuration(tmp_path):
    out = program.new_key()
    key = out.splitlines()[0].split(": ")[1]
    cfg = _load(tmp_path, "api_keys:\n" + out.splitlines()[-1])
    with TestClient(_app(cfg)) as c:
        assert c.get("/v1/models", headers={"Authorization": "Bearer " + key}).status_code == 200


def test_the_check_tells_what_is_configured_without_keys(tmp_path):
    cfg = _load(tmp_path, f"api_keys: ['{KEY}']")
    text = program.summary(cfg)
    assert "route chat: a" in text and "local" in text and KEY not in text


def test_the_version_only_with_a_key():
    with TestClient(_app(_cfg(api_keys=[KEY]))) as c:
        assert "version" not in c.get("/health").json()
        assert "version" in c.get("/health", headers=AUTH).json()


@pytest.mark.parametrize("host, status", [("localhost:5057", 200), ("127.0.0.1:5057", 200), ("[::1]:5057", 200),
                                          ("gateway:5057", 200), ("attacker.example.org", 401)])
def test_without_keys_only_local_host_names(host, status):
    with TestClient(_app(_cfg())) as c:
        assert c.get("/v1/models", headers={"Host": host}).status_code == status


def test_errors_look_like_those_of_the_api():
    def h(r):
        return httpx.Response(503)
    with TestClient(_app(_cfg(fail_threshold=1, cooldown_seconds=40), h)) as c:
        for r in (c.get("/nothing"), c.get("/v1/chat/completions"), c.post("/v1/chat/completions", content=b"{")):
            assert set(r.json()["error"]) >= {"message", "type", "code"}
        c.post("/v1/chat/completions", json=MESSAGE)
        r = c.post("/v1/chat/completions", json=MESSAGE)
    assert r.status_code == 503 and 30 <= int(r.headers["retry-after"]) <= 40


def test_retry_after_of_a_backend_is_kept():
    asked = []

    def h(r):
        asked.append(r.url.host)
        if r.url.host == "a":
            return httpx.Response(429, headers={"Retry-After": "99999"})
        return httpx.Response(200, json=_answer())
    app = _app(_cfg(Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")), h)
    with TestClient(app) as c:
        c.post("/v1/chat/completions", json=MESSAGE)
        c.post("/v1/chat/completions", json=MESSAGE)
    assert asked == ["a", "b", "b"]
    assert 500 < app.state.states["a"].summary()["unavailable_for_s"] <= 600


def test_refused_stream_options_are_remembered():
    sent = []

    def h(r):
        body = json.loads(r.content)
        sent.append("stream_options" in body)
        if "stream_options" in body:
            return httpx.Response(400)
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: [DONE]\n\n')
    with TestClient(_app(_cfg(), h)) as c:
        for _ in range(2):
            assert "[DONE]" in c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True)).text
    assert sent == [True, False, False]


def test_no_probe_right_after_an_answer():
    app = _app(_cfg(health_probe_seconds=30))
    state = app.state.states["a"]
    assert app.state.probe_due(state)
    state.success(0.1)
    assert not app.state.probe_due(state)


def test_status_counts_refusals():
    with TestClient(_app(_cfg(max_body_bytes=10))) as c:
        c.post("/v1/chat/completions", json=MESSAGE)
        found = c.get("/status").json()
    assert found["refused"] == {"rate_limit": 0, "too_large": 1} and found["cancelled"] == 0
    assert found["uptime_s"] >= 0 and found["backends"][0]["external"] is False


def test_a_key_that_may_not_go_ahead_queues_as_a_batch_job():
    from sentinel_ai_gateway.config import Rights
    app = _app(_cfg(api_keys=[KEY], key_rights={KEY: Rights(interactive=False)}))
    gate, seen = app.state.states["a"].gate, []
    enter = gate.enter

    async def spy(priority, *a):
        seen.append(priority)
        await enter(priority, *a)
    gate.enter = spy
    with TestClient(app) as c:
        c.post("/v1/chat/completions", json=MESSAGE, headers={**AUTH, "X-Priority": "interactive"})
    assert seen == [1]


def test_retry_after_given_to_one_client_does_not_stop_the_others():
    def h(r):
        if b"too long" in r.content:
            return httpx.Response(429, headers={"Retry-After": "600"})
        return httpx.Response(200, json=_answer())
    keys = {"k~" * 16: "one", "l~" * 16: "two"}
    app = _app(_cfg(api_keys=list(keys), key_names=keys), h)
    with TestClient(app) as c:
        big = {"model": "", "messages": [{"role": "user", "content": "too long"}]}
        c.post("/v1/chat/completions", json=big, headers={"Authorization": "Bearer " + "k~" * 16})
        assert c.post("/v1/chat/completions", json=MESSAGE, headers={"Authorization": "Bearer " + "l~" * 16}).status_code == 200
