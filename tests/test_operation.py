"""Running the gateway: the check of the backends, what gets into the log, the queue limit, reasons of refusals."""
import asyncio
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_ai_gateway.__main__ import probe
from sentinel_ai_gateway.app import create
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load
from sentinel_ai_gateway.state import PriorityGate, QueueFull

A = {"Authorization": "Bearer key-a"}
MSG = [{"role": "user", "content": "a~secret~text"}]
SSE = {"content-type": "text/event-stream"}


def client(handler, *backends, **kw):
    cfg = Config(backends=list(backends) or [Backend("local", "http://localhost:1/v1", "m")], api_keys=["key-a"],
                 key_names={"key-a": "alice"}, health_probe_seconds=0, **kw)
    app = create(cfg, transport=httpx.MockTransport(handler))
    return TestClient(app), app


def chat(c, stream=False):
    return c.post("/v1/chat/completions", headers=A, json={"messages": MSG, "stream": stream})


def answer(req):
    usage = {"prompt_tokens": 3, "completion_tokens": 5}
    if json.loads(req.content).get("stream"):
        pieces = [{"choices": [{"index": 0, "delta": {"content": "ok"}}]}, {"choices": [], "usage": usage}]
        body = "".join("data: %s\n\n" % json.dumps(p) for p in pieces) + "data: [DONE]\n\n"
        return httpx.Response(200, content=body.encode(), headers=SSE)
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": usage})


@pytest.mark.parametrize("stream", [False, True])
def test_audit_log_says_who_and_where_but_not_what(caplog, stream):
    c, _ = client(answer, audit_log=True)
    with caplog.at_level(logging.INFO, "uvicorn.error"):
        chat(c, stream)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit ")]
    assert len(lines) == 1 and "client=alice backend=local external=no" in lines[0]
    assert "result=ok" in lines[0] and "prompt_tokens=3 completion_tokens=5" in lines[0]
    assert "a~secret~text" not in caplog.text and "key-a" not in caplog.text


@pytest.mark.parametrize("stream", [False, True])
def test_audit_log_is_off_and_records_failures_when_on(caplog, stream):
    for on in (False, True):
        caplog.clear()
        c, _ = client(lambda req: httpx.Response(500), audit_log=on)
        with caplog.at_level(logging.INFO, "uvicorn.error"):
            chat(c, stream)
        assert ("result=failed" in caplog.text) is on


@pytest.mark.parametrize("stream", [False, True])
def test_the_reason_of_a_refused_request_reaches_the_client(stream):
    c, _ = client(lambda req: httpx.Response(400, json={"error": {"message": "context too long " + "x" * 900}}))
    r = chat(c, stream)
    assert r.status_code == 400 and r.json()["error"]["message"].startswith("context too long")
    if stream:
        assert len(r.json()["error"]["message"]) == 500


def test_taken_out_and_back_are_each_written_once(caplog):
    down = [True]
    c, app = client(lambda req: httpx.Response(500) if down[0] else answer(req), cooldown_seconds=60)
    state = app.state.states["local"]
    with caplog.at_level(logging.INFO, "uvicorn.error"):
        for _ in range(3):
            chat(c)
        state.out_until, state.client_out = 0, {}
        chat(c)                             # fails again after the cooldown
        state.out_until, state.client_out, down[0] = 0, {}, False
        chat(c)
    assert caplog.text.count("backend local taken out") == 1
    assert caplog.text.count("backend local is back") == 1
    assert caplog.text.count("backend local answered HTTP 500") == 1      # once a minute


def test_a_full_queue_passes_to_the_next_backend_or_says_when_to_come_back():
    async def run(backends):
        gate = asyncio.Event()

        async def handler(req):
            if req.url.host == "localhost":
                await gate.wait()
            return answer(req)
        _, app = client(handler, *backends)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as http:
            def ask():
                return asyncio.ensure_future(http.post("/v1/chat/completions", headers=A, json={"messages": MSG}))
            waiting = [ask(), ask()]
            while app.state.states["local"].gate.queued < 1:
                await asyncio.sleep(0.01)
            third = await ask()
            gate.set()
            await asyncio.gather(*waiting)
            assert app.state.states["local"].available and app.state.states["local"].gate.running == 0
            return third

    local = Backend("local", "http://localhost:1/v1", "m", max_queue=1)
    full = asyncio.run(run([local]))
    assert full.status_code == 503 and full.headers["retry-after"] == "5"
    assert full.json()["error"]["attempts"] == ["local: queue full"]
    other = asyncio.run(run([local, Backend("other", "http://127.0.0.2:1/v1", "m")]))
    assert other.status_code == 200 and other.headers["x-sentinel-backend"] == "other"


def test_queue_limits_of_the_gate():
    async def run():
        gate = PriorityGate(1)
        await gate.enter(0)
        with pytest.raises(QueueFull):
            await gate.enter(0, timeout=0.01)
        assert gate.queued == 0 and gate.running == 1
        batch = asyncio.ensure_future(gate.enter(1, max_queue=1))
        await asyncio.sleep(0)
        with pytest.raises(QueueFull):
            await gate.enter(1, max_queue=1)
        chat_ = asyncio.ensure_future(gate.enter(0, max_queue=1))       # a batch job does not turn a chat away
        await asyncio.sleep(0)
        assert gate.queued == 2
        gate.leave()
        await chat_
        gate.leave()
        await batch
        gate.leave()
        assert gate.running == 0
    asyncio.run(run())


def test_probe_reports_every_backend(capsys):
    def handler(req):
        host = req.url.host
        if host == "down.local":
            raise httpx.ConnectError("no", request=req)
        if host == "key.local":
            return httpx.Response(401)
        if host == "plain.local":
            return httpx.Response(404)
        return httpx.Response(200, json={"data": [{"id": "m:latest"}]})
    names = ["good", "down", "key", "plain"]
    cfg = Config(backends=[Backend(n, f"http://{n}.local/v1", "M") for n in names]
                 + [Backend("other", "http://good.local/v1", "absent")])
    assert probe(cfg, httpx.MockTransport(handler)) is False
    out = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in out] == ["OK", "ERROR", "ERROR", "OK", "ERROR"]
    assert "absent" in out[4]
    cfg.backends = cfg.backends[:1]
    assert probe(cfg, httpx.MockTransport(handler)) is True


def test_an_unreadable_configuration_is_an_error_not_a_traceback(tmp_path, monkeypatch):
    def refuse(*a, **kw):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr("builtins.open", refuse)
    with pytest.raises(ConfigError, match="sudo"):
        load(str(tmp_path / "c.yaml"))


@pytest.mark.parametrize("line", ["audit_log: yes please", "max_queue: x", "queue_timeout: -1"])
def test_new_settings_are_checked(tmp_path, line):
    top = line if line.startswith("audit") else ""
    own = "" if top else "    " + line
    (tmp_path / "c.yaml").write_text(f"{top}\nbackends:\n  - name: a\n    url: http://localhost:1/v1\n{own}\n")
    with pytest.raises(ConfigError):
        load(str(tmp_path / "c.yaml"))
