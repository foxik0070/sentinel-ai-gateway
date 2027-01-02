"""Priority 2 of the 2027-01 list."""
import asyncio
import datetime
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway import __main__ as cli
from sentinel_ai_gateway import app as app_module
from sentinel_ai_gateway import quirks
from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, ConfigError, Rights, load
from sentinel_ai_gateway.state import BackendState

KEY = {"Authorization": "Bearer key-a"}
SSE = {"content-type": "text/event-stream"}
CHAT = {"messages": [{"role": "user", "content": "hello"}]}
GOOD = {"choices": [{"index": 0, "message": {"content": "ok"}, "finish_reason": "stop"}]}


@pytest.fixture(autouse=True)
def _no_delay(monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_KEY_DELAY", 0)


def _app(handler=None, backends=None, rights=None, **more):
    seen = []

    def answer(req):
        seen.append((req.url.host, json.loads(req.content) if req.content else None))
        return handler(req) if handler else httpx.Response(200, json=GOOD)
    cfg = Config(backends=backends or [Backend("a", "http://a/v1", "m")], api_keys=["key-a"],
                 key_names={"key-a": "one"}, key_rights={"key-a": rights or Rights()}, health_probe_seconds=0, **more)
    app = create(cfg, transport=httpx.MockTransport(answer))
    return TestClient(app, client=("192.0.2.5", 1)), app, seen


def _chat(c, headers=KEY, **body):
    return c.post("/v1/chat/completions", headers=headers, json={**CHAT, **body})


def _write(tmp_path, data):
    path = tmp_path / "gw.yaml"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return str(path)


BASE = {"backends": [{"name": "a", "url": "http://localhost:1/v1", "model": "m"}]}


@pytest.mark.parametrize("item", [None, ""])
def test_an_empty_key_item_is_refused(tmp_path, item):
    with pytest.raises(ConfigError, match="key is missing"):
        load(_write(tmp_path, {**BASE, "api_keys": [item]}))


def test_done_is_added_to_a_stream_that_ends_without_it():
    body = 'data: {"choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": "stop"}]}\n\n'
    c, _, _ = _app(lambda r: httpx.Response(200, content=body.encode(), headers=SSE))
    assert _chat(c, stream=True).text.endswith("data: [DONE]\n\n")


def test_a_relative_config_path_is_of_the_caller(tmp_path, monkeypatch, capsys):
    _write(tmp_path, BASE)
    monkeypatch.setenv("SENTINEL_AI_GATEWAY_CALLER_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["x", "--config", "gw.yaml", "--check-config"])
    cli.main()
    assert "configuration OK" in capsys.readouterr().out


def test_a_key_only_from_its_networks(tmp_path):
    cfg = load(_write(tmp_path, {**BASE, "api_keys": [{"key": "key-a", "from": ["192.0.2.0/24"]}]}))
    assert str(cfg.key_rights["key-a"].networks[0]) == "192.0.2.0/24"
    c, app, _ = _app(rights=cfg.key_rights["key-a"])
    assert _chat(c).status_code == 200
    assert _chat(TestClient(app, client=("198.51.100.1", 1))).status_code == 401
    assert _chat(TestClient(app, client=("::ffff:192.0.2.9", 1))).status_code == 200


def test_an_expired_key_is_refused_and_an_expiring_one_said(caplog, tmp_path):
    today = datetime.date.today()
    cfg = load(_write(tmp_path, "api_keys: [{key: key-a, expires: 2001-01-01}]\n"
                                "backends: [{name: a, url: 'http://localhost:1/v1', model: m}]\n"))
    c, _, _ = _app(rights=cfg.key_rights["key-a"])
    assert _chat(c).status_code == 401
    with caplog.at_level(logging.WARNING):
        c, _, _ = _app(rights=Rights(expires=today + datetime.timedelta(days=3)))
        assert _chat(c).status_code == 200
    assert "expires in 3 day(s)" in caplog.text
    assert any("expired" in w for w in cli.warnings(cfg, "/nonexistent"))


def test_a_key_may_use_only_its_models():
    backends = [Backend("a", "http://a/v1", "small"), Backend("b", "http://b/v1", "big")]
    c, _, seen = _app(backends=backends, rights=Rights(models=("small",)))
    assert _chat(c).status_code == 200 and _chat(c, model="small").status_code == 200
    assert _chat(c, model="big").status_code == 403
    assert {h for h, _ in seen} == {"a"}
    assert [m["id"] for m in c.get("/v1/models", headers=KEY).json()["data"]] == ["small"]


def test_the_key_limits_max_tokens():
    c, _, seen = _app(backends=[Backend("a", "http://a/v1", "m", max_tokens_cap=500)], rights=Rights(max_tokens=100))
    _chat(c, max_tokens=4000)
    _chat(c)
    assert [b["max_tokens"] for _, b in seen] == [100, 100]


def test_limits_of_one_request():
    c, _, seen = _app(max_messages=2, max_text_chars=10, max_inputs=2,
                      backends=[Backend("a", "http://a/v1", "m", embeddings=True)])
    assert _chat(c, messages=[{"content": "a"}] * 3).status_code == 413
    assert _chat(c, messages=[{"content": [{"type": "text", "text": "a" * 11}]}]).status_code == 413
    assert c.post("/v1/embeddings", headers=KEY, json={"input": ["a"] * 3}).status_code == 413
    assert not seen


def test_forced_extra_body_wins():
    extra = {"chat_template_kwargs": {"enable_thinking": False}, "num_ctx": 2048}
    asked = {**CHAT, "num_ctx": 99999, "chat_template_kwargs": {"enable_thinking": True, "x": 1}}
    loose = quirks.request(asked, Backend("a", "http://a/v1", "m", extra_body=extra))
    assert loose["num_ctx"] == 99999
    forced = quirks.request(asked, Backend("a", "http://a/v1", "m", extra_body=extra, extra_body_force=True))
    assert forced["num_ctx"] == 2048 and forced["chat_template_kwargs"] == {"enable_thinking": False, "x": 1}


SECRET = "failed at https://api.example.org/v1 (198.51.100.5:8000, fe80::1) in /srv/models/x.bin for ops@example.org"


def test_a_backend_error_says_no_addresses_or_paths():
    def refuse(req):
        return httpx.Response(400, json={"error": {"message": SECRET, "code": "context_length_exceeded", "extra": "y"}})
    c, _, _ = _app(refuse)
    for stream in (False, True):
        error = _chat(c, stream=stream).json()["error"]
        assert error["code"] == "context_length_exceeded" and error["type"] == "invalid_request_error"
        for part in ("example.org", "198.51.100.5", "fe80", "/srv"):
            assert part not in error["message"]
    body = ('data: {"choices": [{"index": 0, "delta": {"content": "x"}}]}\n\n'
            'data: %s\n\n' % json.dumps({"error": SECRET}))
    c, _, _ = _app(lambda r: httpx.Response(200, content=body.encode(), headers=SSE))
    text = _chat(c, stream=True).text
    assert "backend_error" in text and "example.org" not in text and "/srv" not in text
    assert quirks.scrub("at 12:30 model org/name is 2.5x", Backend("a", "http://a/v1")) \
        == "at 12:30 model org/name is 2.5x"


def test_a_forbidden_request_is_audited(caplog):
    c, _, _ = _app(rights=Rights(routes=("batch",)), audit_log=True)
    with caplog.at_level(logging.INFO):
        assert _chat(c, stream=True).status_code == 403
    assert "audit client=one result=forbidden" in caplog.text


def test_delayed_refusals_are_limited(monkeypatch):
    monkeypatch.setattr(app_module, "MAX_SLEEPING_REFUSALS", 0)
    c, _, _ = _app()
    assert _chat(c, headers={"Authorization": "Bearer wrong"}).status_code == 429


@pytest.mark.parametrize("stream", [False, True])
def test_a_too_large_answer_goes_to_the_next_backend(stream):
    good = 'data: {"choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": "stop"}]}\n\n'

    def handler(req):
        if req.url.host == "a":
            return httpx.Response(200, content=b"data: " + b"x" * 5000)
        return httpx.Response(200, content=good.encode(), headers=SSE) if stream else httpx.Response(200, json=GOOD)
    c, _, _ = _app(handler, [Backend("a", "http://a/v1", "m"), Backend("b", "http://b/v1", "m")],
                   max_response_bytes=1000)
    r = _chat(c, stream=stream)
    assert r.status_code == 200 and r.headers["x-sentinel-backend"] == "b"


def test_connection_limits_are_given_to_uvicorn(tmp_path, monkeypatch):
    import uvicorn
    given = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: given.update(kw))
    monkeypatch.setattr("sys.argv", ["x", "--config",
                                     _write(tmp_path, {**BASE, "limit_concurrency": 7, "keep_alive_seconds": 2})])
    cli.main()
    assert given["limit_concurrency"] == 7 and given["timeout_keep_alive"] == 2


def test_request_timeout_covers_the_whole_request():
    async def slow(req):
        await asyncio.sleep(5)
    cfg = Config(backends=[Backend("a", "http://a/v1", "m")], api_keys=["key-a"], health_probe_seconds=0,
                 request_timeout=0.2)
    app = create(cfg, transport=httpx.MockTransport(slow))
    assert _chat(TestClient(app)).status_code == 504
    assert app.state.states["a"].gate.running == 0


def test_after_a_cooldown_one_request_tries_first():
    s = BackendState(Backend("a", "http://a/v1", "m", max_concurrency=3), 1, 60)

    async def run():
        s.failure("x")
        s.out_until = 0
        await s.gate.enter(0)
        others = [asyncio.create_task(s.gate.enter(0)) for _ in range(2)]
        await asyncio.sleep(0)
        assert s.gate.running == 1 and s.gate.queued == 2
        s.success(1.0)
        await asyncio.gather(*others)
        assert s.gate.running == 3
        for _ in range(3):
            s.gate.leave()
        assert s.gate.running == 0
    asyncio.run(run())


def test_an_alias_is_the_model_on_the_backend():
    c, _, seen = _app(backends=[Backend("a", "http://a/v1", "m", aliases={"sentinel-chat": "big"}, embeddings=True)])
    _chat(c, model="sentinel-chat")
    c.post("/v1/embeddings", headers=KEY, json={"model": "sentinel-chat", "input": "x"})
    assert [b["model"] for _, b in seen] == ["big", "big"]
    assert "sentinel-chat" in [m["id"] for m in c.get("/v1/models", headers=KEY).json()["data"]]


def test_a_long_prompt_skips_the_small_backend():
    backends = [Backend("npu", "http://npu/v1", "m", max_prompt_chars=10), Backend("cpu", "http://cpu/v1", "m")]
    c, _, seen = _app(backends=backends)
    _chat(c, messages=[{"content": "x" * 11}])
    assert [h for h, _ in seen] == ["cpu"]
    c, _, _ = _app(backends=backends[:1])
    assert _chat(c, messages=[{"content": "x" * 11}]).json()["error"]["type"] == "context_length_exceeded"


def test_drain_and_fallbacks_and_health_by_route():
    backends = [Backend("a", "http://a/v1", "m", embeddings=True), Backend("b", "http://b/v1", "m")]
    c, _, seen = _app(backends=backends, rights=Rights(maintain=True))
    assert c.post("/drain/a", headers=KEY).json()["drained"]
    assert _chat(c).headers["x-sentinel-backend"] == "b"
    assert c.get("/health?route=embeddings").status_code == 503
    assert c.get("/health?route=chat").json()["backends_available"] == 1
    assert c.get("/health?route=other").status_code == 400
    status = c.get("/status", headers=KEY).json()
    assert status["fallbacks"] == [{"from": "a", "to": "b", "count": 1}]
    assert 'fallbacks_total{from="a",to="b"} 1' in c.get("/metrics", headers=KEY).text
    assert c.post("/undrain/a", headers=KEY).status_code == 200
    assert _chat(c).headers["x-sentinel-backend"] == "a"
    assert c.post("/drain/a").status_code == 401
    assert c.post("/drain/nothing", headers=KEY).status_code == 404


def test_drain_needs_admin_written_in_the_configuration(tmp_path):
    keys = ["key-plain", {"name": "none", "key": "key-none"}, {"name": "boss", "key": "key-boss", "admin": True}]
    cfg = load(_write(tmp_path, {**BASE, "api_keys": keys, "health_probe_seconds": 0}))
    c = TestClient(create(cfg, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=GOOD))))
    for key in ("key-plain", "key-none"):
        headers = {"Authorization": f"Bearer {key}"}
        assert c.get("/status", headers=headers).status_code == 200
        assert c.get("/metrics", headers=headers).status_code == 200
        for path in ("/drain/a", "/undrain/a"):
            assert c.post(path, headers=headers).status_code == 403
    boss = {"Authorization": "Bearer key-boss"}
    assert c.post("/drain/a", headers=boss).status_code == 200
    assert c.post("/undrain/a", headers=boss).status_code == 200
    with pytest.raises(ConfigError, match="unknown setting maintain"):
        load(_write(tmp_path, {**BASE, "api_keys": [{"key": "k", "maintain": True}]}))


def test_the_command_drains_with_the_admin_key_of_the_configuration(tmp_path):
    keys = ["key-plain", {"key": "key-boss", "admin": True}]
    cfg = load(_write(tmp_path, {**BASE, "api_keys": keys}))
    sent = []

    def answer(req):
        sent.append(req.headers["authorization"])
        return httpx.Response(200, json={})
    cli.call(cfg, "POST", "/drain/a", transport=httpx.MockTransport(answer))
    assert sent == ["Bearer key-boss"]


def test_dropped_requests_are_counted():
    c, app, _ = _app(backends=[Backend("a", "http://a/v1", "m", queue_timeout=0.05)])
    app.state.states["a"].gate.running = 1
    assert _chat(c).status_code == 503
    assert app.state.states["a"].dropped == {"queue_full": 0, "queue_timeout": 1}
    assert 'reason="queue_timeout"} 1' in c.get("/metrics", headers=KEY).text


def test_the_probe_says_a_model_is_gone():
    c, app, _ = _app(lambda r: httpx.Response(200, json={"data": [{"id": "other"}]}))
    asyncio.run(app.state.probe_once())
    assert app.state.states["a"].probe_warning == "model not there: m"
    assert app.state.states["a"].available


def test_missing_embedding_model_is_said_at_start(caplog):
    _, app, _ = _app(backends=[Backend("a", "http://a/v1", "llama", embeddings=True)])
    with caplog.at_level(logging.WARNING), TestClient(app):
        pass
    assert "does not name the embedding model" in caplog.text


def test_shadow_copies_batch_requests_only(tmp_path):
    data = {"backends": [{"name": n, "url": f"http://localhost:{i}/v1", "model": "m"} for i, n in
                         enumerate(("a", "new"), 1)], "shadow": {"backend": "new", "percent": 100}}
    cfg = load(_write(tmp_path, data))
    assert [b.name for b in cfg.order("chat")] == ["a"]
    seen = []

    def handler(req):
        seen.append(req.url.port)
        return httpx.Response(200, json=GOOD)
    cfg.health_probe_seconds = 0
    with TestClient(create(cfg, transport=httpx.MockTransport(handler))) as c:
        c.post("/v1/chat/completions", json=CHAT, headers={"X-Priority": "interactive", "Host": "localhost"})
        assert seen == [1]
        c.post("/v1/chat/completions", json=CHAT, headers={"Host": "localhost"})
        c.get("/health")
    assert sorted(seen) == [1, 1, 2]


def test_a_mistyped_setting_gets_a_hint_and_a_line(tmp_path):
    with pytest.raises(ConfigError, match=r"did you mean max_concurrency\?.*\(line 3\)"):
        load(_write(tmp_path, "backends:\n  - name: a\n    max_concurency: 2\n    url: http://localhost:1/v1\n"))


def test_check_config_lists_rights_and_warns_of_raw_keys(tmp_path):
    path = _write(tmp_path, {**BASE, "api_keys": [{"name": "sentinel", "key": "secret-value", "admin": False}]})
    cfg = load(path)
    text = cli.summary(cfg)
    assert "sentinel" in text and "secret-value" not in text and "admin" not in text.split("sentinel")[1]
    found = cli.warnings(cfg, path)
    assert any("SHA-256" in w for w in found) and any("chmod 600" in w for w in found)
    assert "secret-value" not in " ".join(found)


def test_status_of_the_running_gateway():
    _, app, _ = _app()
    found = TestClient(app).get("/status", headers=KEY).json()

    def handler(req):
        assert req.headers["authorization"] == "Bearer key-a" and str(req.url) == "http://127.0.0.1:5057/status"
        return httpx.Response(200, json=found)
    cfg = Config(host="0.0.0.0", backends=[Backend("a", "http://a/v1", "m")], api_keys=["key-a"])
    text = cli.status_table(cli.call(cfg, "GET", "/status", transport=httpx.MockTransport(handler)))
    assert "BACKEND" in text and " up " in text


def test_the_ollama_check_script():
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).resolve().parents[1] / "tools" / "ollama_check.py"
    spec = importlib.util.spec_from_file_location("ollama_check", path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    def handler(req):
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        if json.loads(req.content).get("stream"):
            body = 'data: {"choices": [{"index": 0, "delta": {"content": "ready"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=body.encode(), headers=SSE)
        return httpx.Response(200, json=GOOD)
    cfg = Config(backends=[Backend("ollama", "http://a/v1", "m", embeddings=True, models=["e"])],
                 health_probe_seconds=0)
    with TestClient(create(cfg, transport=httpx.MockTransport(handler)), base_url="http://localhost") as c:
        assert all(passed for _, passed, _ in tool.check(c, "m", "e"))


def test_an_empty_messages_list_does_not_lift_the_limits_of_embeddings():
    c, _, seen = _app(max_inputs=2, max_text_chars=10, backends=[Backend("a", "http://a/v1", "m", embeddings=True)])
    for given in (["a"] * 3, ["a" * 11]):
        assert c.post("/v1/embeddings", headers=KEY, json={"input": given, "messages": []}).status_code == 413
    assert not seen
