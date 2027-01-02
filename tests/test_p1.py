"""Model names, reasoning blocks, the configuration check, request bodies and wrong keys."""
import asyncio
import json
import logging
import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sentinel_ai_gateway import app as gateway  # noqa: E402
from sentinel_ai_gateway import quirks  # noqa: E402
from sentinel_ai_gateway.app import create  # noqa: E402
from sentinel_ai_gateway.config import Backend, Config, ConfigError, load  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESSAGE = {"model": "", "messages": [{"role": "user", "content": "hello"}]}
KEY = "k" * 32


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(gateway, "WRONG_KEY_DELAY", 0, raising=False)


def _answer(text="ok"):
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


def _app(cfg, handler=lambda r: httpx.Response(200, json=_answer())):
    return create(cfg, transport=httpx.MockTransport(handler))


def _one(**kw):
    return Config(backends=[Backend("a", "http://a/v1", "m", embeddings=True)], health_probe_seconds=0, **kw)


# ── the model the client asked for ──────────────────────────────
@pytest.mark.parametrize("asked", ["llama3.2:latest", "LLama3.2", "llama3.2"])
def test_another_spelling_of_a_configured_model_keeps_it(asked):
    b = Backend("a", "http://a/v1", "qwen", models=["llama3.2"])
    assert quirks.request(dict(MESSAGE, model=asked), b)["model"] == "llama3.2"


# ── only a reasoning block at the start is removed ──────────────
QUOTED = "Log says <think> here. Verdict: attack."


@pytest.mark.parametrize("answer, clean", [
    (QUOTED, QUOTED),
    ("The log holds <think>x</think> twice.", "The log holds <think>x</think> twice."),
    ("\n<think>a</think>\n<think>b</think>\n" + QUOTED, QUOTED),
    ("<|x|><think>a</think>done", "done"),
    ("  <think>cut off", ""),
])
def test_only_a_leading_reasoning_block_is_removed(answer, clean):
    b = Backend("a", "http://a/v1", "m")
    assert quirks.text(answer, b) == clean
    for size in (1, 3, 7, len(answer)) if "<|" not in answer else (len(answer),):   # control tokens: per chunk only
        f = quirks.StreamFilter(b)
        got = "".join(f.chunk(answer[i:i + size]) for i in range(0, len(answer), size)) + f.flush()
        assert got == clean, size


def test_every_choice_of_a_stream_has_its_own_filter():
    def piece(index, text):
        return "data: %s\n\n" % json.dumps({"choices": [{"index": index, "delta": {"content": text}}]})
    body = piece(0, "answer") + piece(1, "<think>secret</think>other") + "data: [DONE]\n\n"
    with TestClient(_app(_one(), lambda r: httpx.Response(200, content=body.encode()))) as c:
        r = c.post("/v1/chat/completions", json=dict(MESSAGE, stream=True))
    assert "other" in r.text and "secret" not in r.text


# ── the configuration ───────────────────────────────────────────
def _load(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    return load(str(p))


BACKEND = "backends: [{name: a, url: http://a/v1, %s}]\n"


@pytest.mark.parametrize("text, word", [
    (BACKEND % "timeout: soon", "timeout"),
    (BACKEND % "timeout: 0", "timeout"),
    (BACKEND % "timeout: true", "timeout"),
    (BACKEND % "embeddings: 'false'", "embeddings"),
    (BACKEND % "no_stream: 1", "no_stream"),
    (BACKEND % "max_token_cap: 5", "max_token_cap"),
    (BACKEND % "max_concurrency: two", "max_concurrency"),
    (BACKEND % "models: llama3.2", "models"),
    (BACKEND % "extra_body: [1]", "extra_body"),
    (BACKEND % "api_key: [1]", "api_key"),
    (BACKEND % "model: 3", "model"),
    ("backends: {name: a}\n", "backends"),
    (BACKEND % "model: m" + "port: abc\n", "port"),
    (BACKEND % "model: m" + "port: 70000\n", "port"),
    (BACKEND % "model: m" + "cooldown_second: 5\n", "cooldown_second"),
    (BACKEND % "model: m" + "cooldown_seconds: [1]\n", "cooldown_seconds"),
    (BACKEND % "model: m" + "api_keys: abcdefgh\n", "api_keys"),
    (BACKEND % "model: m" + "api_keys: [{key: abcdefgh, nmae: x}]\n", "nmae"),
    (BACKEND % "model: m" + "routes: [a]\n", "routes"),
    (BACKEND % "model: m" + "routes: {chat: a}\n", "routes"),
])
def test_a_wrong_type_or_unknown_name_is_reported(tmp_path, text, word):
    with pytest.raises(ConfigError, match=word):
        _load(tmp_path, text)


def test_numbers_in_quotes_and_empty_values_still_load(tmp_path):
    cfg = _load(tmp_path, "port: '5058'\napi_keys:\nroutes:\nbackends:\n"
                          "  - {name: a, url: http://a/v1, timeout: '300', model: m, api_key: , models: , external: }\n")
    b = cfg.backends[0]
    assert (cfg.port, b.timeout, b.api_key, b.models, b.external) == (5058, 300.0, "", [], False)


def test_example_configuration_loads():
    assert load(os.path.join(ROOT, "config.example.yaml")).backends


# ── request bodies ──────────────────────────────────────────────
def _scope(path, key=KEY):
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"authorization", b"Bearer " + key.encode())], "client": ("192.0.2.1", 1), "server": ("a", 80)}


async def _request(app, receive, path="/v1/chat/completions"):
    sent = []

    async def send(message):
        sent.append(message)
    await asyncio.wait_for(app(_scope(path), receive, send), 5)
    return sent[0]["status"]


async def _never():
    await asyncio.sleep(3600)


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/embeddings"])
def test_a_body_that_does_not_arrive_is_given_up(monkeypatch, path):
    monkeypatch.setattr(gateway, "BODY_TIMEOUT", 0.05)
    app = _app(_one(api_keys=[KEY]))
    assert asyncio.run(_request(app, _never, path)) == 408


def test_the_key_limit_counts_requests_still_sending_their_body():
    app = _app(_one(api_keys=[KEY], max_concurrent_per_key=1))

    async def run():
        slow = asyncio.create_task(_request(app, _never))
        await asyncio.sleep(0.05)
        second = await _request(app, _never)          # refused before a byte of its body is read
        slow.cancel()
        await asyncio.wait({slow})

        async def whole():
            return {"type": "http.request", "body": b"[]", "more_body": False}
        return second, await _request(app, whole)     # the slot of the abandoned one is free again
    assert asyncio.run(run()) == (429, 400)


# ── wrong keys ──────────────────────────────────────────────────
def test_wrong_keys_are_slowed_counted_and_logged(caplog, monkeypatch):
    waits = []
    real = asyncio.sleep

    async def sleep(seconds, *a):
        waits.append(seconds)
        await real(0)
    monkeypatch.setattr(gateway, "WRONG_KEY_DELAY", 1.0)
    monkeypatch.setattr(gateway.asyncio, "sleep", sleep)
    cfg = _one(api_keys=[KEY])
    wrong = {"Authorization": "Bearer wrong~key"}
    with caplog.at_level(logging.WARNING), TestClient(_app(cfg)) as c:
        codes = [c.get("/v1/models", headers=wrong).status_code for _ in range(gateway.WRONG_KEY_LIMIT + 2)]
        assert codes == [401] * gateway.WRONG_KEY_LIMIT + [429] * 2
        assert waits.count(1.0) == len(codes)
        good = {"Authorization": "Bearer " + KEY}
        assert c.get("/v1/models", headers=good).status_code == 200      # a valid key never pays for the others
        assert c.get("/status", headers=good).json()["refused_keys"] == len(codes)
        assert f"sentinel_ai_gateway_refused_keys_total {len(codes)}" in c.get("/metrics", headers=good).text
    lines = [r.getMessage() for r in caplog.records if "wrong key" in r.getMessage()]
    assert len(lines) == 1 and "testclient" in lines[0] and "wrong~key" not in caplog.text


def test_the_table_of_addresses_is_bounded():
    from sentinel_ai_gateway.state import WrongKeys
    w = WrongKeys(2, entries=3)
    for i in range(10):
        w.hit(f"192.0.2.{i}")
    assert len(w.hits) == 3
    assert w.hit("2001:db8::1") and w.hit("2001:db8::2") and not w.hit("2001:db8::3")   # one /64


def test_health_counts_and_limits_wrong_keys(monkeypatch):
    monkeypatch.setattr(gateway, "WRONG_KEY_DELAY", 0)
    wrong = {"Authorization": "Bearer wrong~key"}
    with TestClient(_app(_one(api_keys=[KEY]))) as c:
        codes = [c.get("/health", headers=wrong).status_code for _ in range(gateway.WRONG_KEY_LIMIT + 2)]
        assert codes == [200] * gateway.WRONG_KEY_LIMIT + [429] * 2
        assert c.get("/health").status_code == 200                      # monitoring without a key is not affected
        good = c.get("/health", headers={"Authorization": "Bearer " + KEY})
        assert good.status_code == 200 and "version" in good.json()
        assert c.get("/status", headers={"Authorization": "Bearer " + KEY}).json()["refused_keys"] == len(codes)
