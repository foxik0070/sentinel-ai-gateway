# sentinel-ai-gateway

An AI gateway for [Sentinel](https://github.com/foxik0070/Sentinel): one OpenAI-compatible endpoint in front of several language-model backends.

## What it does

```
Sentinel / other clients ──► sentinel-ai-gateway ──► Ollama (CPU / GPU)
        (OpenAI API)                 │            ──► hailo-ollama (NPU)
                                     │            ──► external OpenAI-compatible API
                                     └── queue · fallback · metrics
```

- **OpenAI-compatible API** — `/v1/chat/completions` (including streaming) and `/v1/embeddings`.
  A client only changes its model URL; nothing else.
- **Backend selection and fallback** — tries backends in the configured order per request kind (chat, batch, embeddings) and moves on to the next one when a backend is down; a backend that keeps failing is skipped for a cooldown period.
- **Queue and concurrency limits** per backend (an NPU card typically serves one request at a time); interactive chat goes before batch jobs.
- **Backend quirks handled in one place** — e.g. backends that ignore `response_format`, control tokens in output, disabling `<think>` blocks of reasoning models.
- **Generation limits** — `max_tokens_default` and `max_tokens_cap` per backend: a client that sends no limit cannot make a CPU model generate without end.
- **Health and metrics** — `/health`, `/status` and Prometheus `/metrics`: latency, time to the first token, queue wait, tokens (streamed answers too) and requests per backend and per client. Backends are probed actively, so a dead one is noticed before a request finds out.

## Installation

Packages (`.deb`, `.rpm`) are attached to every release. The package installs to
`/opt/sentinel-ai-gateway`, builds a Python virtual environment (needs network
access to PyPI) and creates `/etc/sentinel/ai-gateway.yaml` from the example when it
does not exist yet.

```bash
sudo apt install ./sentinel-ai-gateway_<version>-1_all.deb     # or: sudo dnf install ./sentinel-ai-gateway-<version>-1.noarch.rpm
sudoedit /etc/sentinel/ai-gateway.yaml
/opt/sentinel-ai-gateway/venv/bin/python3 -m sentinel_ai_gateway --check-config
sudo systemctl enable --now sentinel-ai-gateway
curl -s http://127.0.0.1:5057/health
```

## Configuration

See [`config.example.yaml`](config.example.yaml). Main keys:

| Key | Meaning |
|---|---|
| `host`, `port` | listen address (default `127.0.0.1:5057`); a non-loopback address requires `api_keys` |
| `api_keys` | client keys (`Authorization: Bearer <key>`). Each is a string or `{name: sentinel, key: ...}`; the name appears in `/status` and `/metrics` (`client` label). On a non-loopback address a key must have at least 16 characters (`openssl rand -hex 24`) |
| `max_body_bytes` | largest accepted request body (default 4 MiB, `0` = no limit); a bigger one gets `413` |
| `health_probe_seconds` | every backend is asked `GET <url>/models` this often (default 30, `0` = never). Failures count like failed requests; a good answer ends a cooldown at once. Any HTTP answer below 500 counts as up |
| `backends[]` | `name`, `url` (OpenAI-compatible base URL), `model`, `api_key`, `max_concurrency`, `timeout`, `embeddings`, `extra_body`, `no_response_format`, `no_stream` (answer sent as one stream chunk), `strip_think` |
| `routes` | optional backend order per request kind: `chat`, `batch`, `embeddings` |
| `fail_threshold`, `cooldown_seconds` | after how many consecutive failures a backend is skipped, and for how long |

Per-backend limits and options (in `backends[]`):

| Key | Meaning |
|---|---|
| `max_tokens_default` | used when the client sends no `max_tokens` (or `max_completion_tokens`); `0` = none |
| `max_tokens_cap` | the largest value passed on; a bigger request is clamped, and without a default the cap is also the default; `0` = none |
| `stream_usage` | ask streaming backends for token usage (`stream_options.include_usage`) so streamed answers are counted (default on). A backend that rejects the option is asked again without it. The extra usage chunk is never forwarded to a client that did not ask for it |

Request priority: header `X-Priority: interactive` or `batch`; without it, streamed
requests are interactive and the rest is batch. Interactive requests go first in a
backend's queue.

## Endpoints

| Endpoint | Auth | |
|---|---|---|
| `POST /v1/chat/completions` | key | OpenAI chat API, `stream: true` supported |
| `POST /v1/embeddings` | key | only backends with `embeddings: true` |
| `GET /v1/models` | key | models of all backends |
| `GET /status` | key | per-backend state, queue, latency, tokens, last error |
| `GET /metrics` | key | Prometheus metrics |
| `GET /health` | none | `200` while at least one backend is available, otherwise `503` |

The response header `X-Sentinel-Backend` names the backend that answered.

## License

[PolyForm Noncommercial 1.0.0](LICENSE). You may use, study and modify the software for any noncommercial purpose (personal use, research, education, public institutions). Commercial use, including selling it or offering it as a paid service, requires written permission from the author.

Contributions are welcome as pull requests; the author decides what is merged.

Copyright © 2026 foxik0070.
