# sentinel-ai-gateway

![Sentinel AI Gateway](assets/banner.gif)

An AI gateway for [Sentinel](https://github.com/foxik0070/Sentinel-Commander): one OpenAI-compatible endpoint in front of several language-model backends.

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

The package installs to
`/opt/sentinel-ai-gateway`, needs Python 3.11 or newer (on RHEL 8/9 `python3.11` or `python3.12`), builds a Python virtual environment (needs network
access to PyPI) and creates `/etc/sentinel/ai-gateway.yaml` from the example when it
does not exist yet.

Signed packages, all versions, are in the package repository <https://repo.foxik-iot.cz/sentinel>.
Add it once; updates then come with the usual system upgrade.

```bash
# RHEL and derivatives
curl -fsSLO https://repo.foxik-iot.cz/sentinel-release.asc
gpg --show-keys --fingerprint sentinel-release.asc       # must match the fingerprint below
sudo install -m 644 sentinel-release.asc /etc/pki/rpm-gpg/RPM-GPG-KEY-sentinel-release
sudo curl -fsSo /etc/yum.repos.d/sentinel.repo https://repo.foxik-iot.cz/sentinel.repo
sudo dnf install sentinel-ai-gateway

# Debian and Ubuntu
curl -fsSLO https://repo.foxik-iot.cz/sentinel-release.asc
gpg --show-keys --fingerprint sentinel-release.asc       # must match the fingerprint below
sudo install -D -m 644 sentinel-release.asc /etc/apt/keyrings/sentinel-release.asc
echo "deb [signed-by=/etc/apt/keyrings/sentinel-release.asc] https://repo.foxik-iot.cz/sentinel/deb stable main" \
  | sudo tee /etc/apt/sources.list.d/sentinel.list
sudo apt update && sudo apt install sentinel-ai-gateway
```

Fingerprint of the release key:

```
A221 EB81 4566 FCCE 99B1  9EBF 240E E2E1 1D07 03AC
```

Then configure and start:

```bash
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
| `health_probe_seconds` | every backend is asked `GET <url>/models` this often (default 30, `0` = never). Failures count like failed requests; a good answer ends at once a cooldown caused by a failed connection or probe, not one caused by requests that timed out or were refused. Any HTTP answer below 500 counts as up |
| `max_concurrent_per_key` | requests a single API key may have running at once, across all backends (default 8, `0` = no limit); a key over this gets `429` with `Retry-After` right away instead of being queued, so one key cannot starve every other client sharing a backend |
| `backends[]` | `name`, `url` (OpenAI-compatible base URL), `model`, `api_key`, `max_concurrency`, `timeout`, `embeddings`, `extra_body`, `no_response_format`, `no_stream` (answer sent as one stream chunk), `strip_think` |
| `routes` | optional backend order per request kind: `chat`, `batch`, `embeddings`. Another name is refused at start; an empty list means the order of `backends` |
| `fail_threshold`, `cooldown_seconds` | after how many consecutive failures a backend is skipped, and for how long |

Per-backend limits and options (in `backends[]`):

| Key | Meaning |
|---|---|
| `max_tokens_default` | used when the client sends no `max_tokens` (or `max_completion_tokens`); `0` = none |
| `max_tokens_cap` | the largest value passed on; a bigger request is clamped, and without a default the cap is also the default; `0` = none |
| `external` | `true` = another provider, which never gets a request naming a model that only other backends serve (see below). Default by the address: a public IP address or a full domain name is external; loopback, a private address, a name without a dot and `.local`, `.lan`, `.internal`, `.home.arpa` are not. Set `false` for your own server with a full domain name |
| `stream_usage` | ask streaming backends for token usage (`stream_options.include_usage`) so streamed answers are counted (default on). A backend that rejects the option is asked again without it. The extra usage chunk is never forwarded to a client that did not ask for it |

### Which backend gets a request

- The backends of the route are tried in their order. The next one is tried after a failed connection (at most 10 s),
  a timeout, HTTP 5xx, and also 401, 403, 404, 408 and 429, which concern the backend (the gateway's key there, a
  missing model, a quota). Other 4xx answers go to the client. A wrong client key is refused by the gateway itself.
- A model named in the request does not change the order; a backend that does not serve it uses its own `model`.
  Exception: when the name is a `model` or in `models` of some backend, an `external` backend without that name is left
  out. When the route has no other backend, the request is refused with HTTP 400 (`model_not_in_route`).
  An unknown or empty model name goes to the whole route, external backends included.
- A stream changes backend only before the first piece of the answer. When a backend breaks off later, the stream ends
  with `data: {"error": ...}` and without `[DONE]`.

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
