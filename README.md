# sentinel-ai-gateway

An AI gateway for [Sentinel](https://github.com/foxik0070/Sentinel): one OpenAI-compatible endpoint in front of several language-model backends.

> **Status:** first release (2026.12.001).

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
- **Health and metrics** — `/health` and Prometheus `/metrics` with latency and token counts per backend.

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
| `api_keys` | client keys (`Authorization: Bearer <key>`) |
| `backends[]` | `name`, `url` (OpenAI-compatible base URL), `model`, `api_key`, `max_concurrency`, `timeout`, `embeddings`, `extra_body`, `no_response_format`, `no_stream` (answer sent as one stream chunk), `strip_think` |
| `routes` | optional backend order per request kind: `chat`, `batch`, `embeddings` |
| `fail_threshold`, `cooldown_seconds` | after how many consecutive failures a backend is skipped, and for how long |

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
