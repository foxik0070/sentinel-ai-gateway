# sentinel-ai-gateway

![Sentinel AI Gateway](assets/banner.gif)

Česky: [README.cs.md](README.cs.md)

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

Signed packages (the last three versions) are in the package repository <https://repo.foxik-iot.cz/sentinel>.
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
sudo sentinel-ai-gateway --check-config        # the configuration, the rights of keys, warnings
sudo sentinel-ai-gateway --probe               # and every backend, once
sudo systemctl enable --now sentinel-ai-gateway
curl -s http://127.0.0.1:5057/health
```

`--probe` asks `GET <url>/models` of every backend and prints one line each: whether it is reachable, its key accepted
and its models listed. It exits with 1 when one fails. A backend without a list of models is reported as reachable only.

`--check-config --config ./new.yaml` checks another file; a relative path is of the directory you are in.

## Connecting a client

The address is `http://127.0.0.1:5057/v1` (or that of your reverse proxy), the key one of `api_keys`.

Sentinel (`config.yaml`; chat, analyses and knowledge base embeddings then go through the gateway):

```yaml
ai_gateway:
  enabled: true
  url: http://127.0.0.1:5057
  api_key: "<key>"
```

curl:

```bash
curl -s http://127.0.0.1:5057/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -d '{"messages": [{"role": "user", "content": "hello"}]}'
```

Python (`openai`):

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:5057/v1", api_key="<key>")
answer = client.chat.completions.create(model="sentinel-chat",   # any name or alias of a backend
                                        messages=[{"role": "user", "content": "hello"}])
```

## Priorities and the queue

Every backend runs at most `max_concurrency` requests; the others wait in its queue. A request is **interactive** when it is
streamed, or says `X-Priority: interactive`; everything else is **batch**. Interactive requests go first, in the order
they came. A request already running is never interrupted.

With Sentinel: its chat is streamed, so it is interactive; analyses are not streamed, so they are batch. Example with a
CPU backend with `max_concurrency: 1`: an analysis runs for two minutes, three more wait and then a person writes in the
chat. The chat waits only for the running analysis and overtakes the three. To keep the chat from waiting at all, give it
its own backend (`routes`) or raise `max_concurrency`; to send a chat elsewhere rather than let it wait, set `max_queue`
or `queue_timeout`. `/status` shows `running`, `queued` and the average wait.

## Update and removal

```bash
sudo apt update && sudo apt install --only-upgrade sentinel-ai-gateway     # or: sudo dnf upgrade sentinel-ai-gateway
sudo sentinel-ai-gateway --check-config
systemctl status sentinel-ai-gateway
```

The update restarts the service. A newer version may refuse a setting an older one ignored: check the configuration
after every update. The repository keeps the last three versions (`apt list -a sentinel-ai-gateway`,
`dnf list --showduplicates sentinel-ai-gateway`), so you can go back; remove settings the older version does not know.

Removal: `sudo apt remove sentinel-ai-gateway` (or `dnf remove`). `/etc/sentinel/ai-gateway.yaml` holds keys; delete it
yourself when you no longer need it.

## Running gateway

```bash
sudo sentinel-ai-gateway --status              # backends, queues, errors, fallbacks
sudo sentinel-ai-gateway --drain cpu           # maintenance: nothing new goes to the backend, running requests finish
sudo sentinel-ai-gateway --undrain cpu
```

They ask the running gateway with a key from the configuration. `--drain` and `--undrain` need a key with `admin: true`
written in its entry (`- {name: operator, key: "<key>", admin: true}`); without one nobody can drain, also when there
are no keys at all. `--status` works with any key that does not say `admin: false`. When the configuration holds only
SHA-256 hashes, give the key in a file: `--key-file admin.key`. A drained backend is in use again after a restart.

After an update of Ollama, `python3 tools/ollama_check.py --model <model> --embedding-model <model>` (from a source
checkout) sends a chat, a streamed chat and an embedding through a temporary gateway.

## Behind a reverse proxy

The gateway has no TLS. For use from the network keep it on `127.0.0.1` behind a proxy on the same machine:
[service/nginx.example.conf](service/nginx.example.conf) has TLS, limits per address, the body size and timeouts that
match the gateway, and streaming without buffering. Set `api_keys` in that case too.

## Troubleshooting

`journalctl -u sentinel-ai-gateway` shows a backend taken out and back, a failed call that was passed on, a full queue
and refused requests (each at most once a minute).

| What you see | What to do |
|---|---|
| the service does not start, exit code 78 | the configuration is wrong: `--check-config` says where |
| `no backend answered` (503) | `attempts` in the answer says why for each backend; try `--probe` |
| `queue full` | the backend is busier than `max_queue` / `queue_timeout` allow; try again later |
| `401` / `429` for wrong keys | check the key of the client |
| `429 too many concurrent requests` | `max_concurrent_per_key` |
| `413` / `408` | the body is over `max_body_bytes` (or `max_messages`, `max_text_chars`, `max_inputs`), or did not arrive within 60 s |
| `401` with a right key | its `expires` has passed, or the address is not in its `from` (the journal says which) |
| `403 may not use this model` | the model is not in the key's `models` |
| `context_length_exceeded` | the prompt is over `max_prompt_chars` of every backend of the route |
| `504 no answer within request_timeout` | queues and backends together took too long |
| `model_not_in_route`, `model_not_found` | add the model to `models` of a backend |

## Configuration

See [`config.example.yaml`](config.example.yaml). Main keys:

| Key | Meaning |
|---|---|
| `host`, `port` | listen address (default `127.0.0.1:5057`); a non-loopback address requires `api_keys` |
| `api_keys` | client keys (`Authorization: Bearer <key>`). Each is a string or `{name: sentinel, key: ...}`; the name appears in `/status` and `/metrics` (`client` label). On a non-loopback address a key must have at least 16 characters (`openssl rand -hex 24`) |
| `api_keys[]` rights | in the `{name, key}` form also `allow_external: false` (never sent to an `external` backend), `routes: [chat, batch, embeddings]` (kinds of requests the key may send; `chat` = interactive priority, `batch` = the rest) `admin: false` (no `/status`, `/metrics`), `admin: true` (may also drain and undrain backends; not a default) and `interactive: false` (its requests never go ahead of batch jobs in a queue). Without them a key may do everything except drain and undrain. Instead of `key` the file may hold `sha256` (the hex SHA-256 of the key); `sentinel-ai-gateway --new-key` prints a new key with such a line. Two keys with the same name are one client: they share the limit |
| `api_keys[]` limits | `from: [192.0.2.0/24]` (the key works only from these addresses), `expires: 2027-03-31` (last day; warned 14 days before in the journal and by `--check-config`), `models: [...]` (the only models it may use; without a model name it gets a backend whose default is listed), `max_tokens: 1024` (the most it may ask to generate, besides the backend's cap) |
| `max_messages`, `max_text_chars`, `max_inputs` | limits of one request (2000 messages, 1,000,000 characters of one text, 2048 embedding inputs; `0` = none); over them `413` |
| `max_response_bytes` | the largest answer of a backend, and line of its stream (64 MiB); a bigger one counts as a failure of the backend |
| `request_timeout` | seconds for a whole request, all queues and backends included (`0` = none); for a stream until its first piece. Keep it above the backends' `timeout`: a request cut by it does not count against the backend |
| `limit_concurrency`, `keep_alive_seconds` | connections and requests at once (256, over it `503`; `0` = none) and how long an idle connection is kept (5 s) |
| `shadow` | `{backend: new, percent: 5}`: a copy of that share of non-streamed batch chat requests also goes to this backend, one at a time and only when it is free; the answer is thrown away. The backend serves nothing else meanwhile. Compare it in `/status`. An external one receives those texts |
| `max_body_bytes` | largest accepted request body (default 4 MiB, `0` = no limit); a bigger one gets `413` |
| `health_probe_seconds` | every backend is asked `GET <url>/models` this often (default 30, `0` = never). A backend that has just answered a request is not probed. Failures count like failed requests; a good answer ends at once a cooldown caused by a failed connection or probe, not one caused by requests that timed out or were refused. Any HTTP answer below 500 counts as up |
| `max_concurrent_per_key` | requests a single API key may have running at once, across all backends (default 8, `0` = no limit); a key over this gets `429` with `Retry-After` right away instead of being queued, so one key cannot starve every other client sharing a backend |
| `backends[]` | `name`, `type` (`openai`, the default, or `ollama`), `url` (OpenAI-compatible base URL), `model`, `models` (other names it serves), `api_key`, `max_concurrency`, `timeout` (one connect or read), `total_timeout`, `allowed_params`, `allow_http`, `embeddings`, `extra_body`, `no_response_format`, `no_stream` (answer sent as one stream chunk), `strip_think` (removes a `<think>` block at the start of an answer), `strip_control_tokens` (removes `<\|…\|>` tokens); both on by default |
| `routes` | optional backend order per request kind: `chat`, `batch`, `embeddings`. Another name is refused at start; an empty list means the order of `backends` |
| `audit_log` | `true` writes one line to the journal for every call of a backend: client, backend, whether external, endpoint, result, seconds, tokens. Never the text. Default `false` |
| `fail_threshold`, `cooldown_seconds` | after how many consecutive failures a backend is skipped, and for how long |

A mistyped or unknown setting and a value of the wrong type stop the start; `--check-config` reports them.

Per-backend limits and options (in `backends[]`):

| Key | Meaning |
|---|---|
| `max_tokens_default` | used when the client sends no `max_tokens` (or `max_completion_tokens`); `0` = none |
| `max_tokens_cap` | the largest value passed on; a bigger request is clamped, and without a default the cap is also the default; `0` = none |
| `external` | `true` = another provider, which never gets a request naming a model that only other backends serve (see below). Default by the address: a public IP address or a full domain name is external; loopback, a private address, a name without a dot and `.local`, `.lan`, `.internal`, `.home.arpa` are not. Set `false` for your own server with a full domain name |
| `total_timeout` | seconds for one whole answer, however slowly it arrives (default 1800, `0` = no limit); the time waiting in the queue does not count |
| `allowed_params` | when not empty, only these parameters of a client are passed on, besides `model`, `messages`, `input`, `stream`, `stream_options` and the two `max_tokens` fields. Useful for external backends |
| `max_queue`, `queue_timeout` | how many requests may wait for this backend, and for how many seconds (default `0` = no limit). Over it the next backend of the route is tried; with none left the answer is `503` with `Retry-After`. Interactive requests are not counted against batch jobs |
| `extra_body_force` | `true`: what `extra_body` sets wins over what the client sent (of a mapping only the named keys) |
| `aliases` | `{sentinel-chat: llama3.2}`: names a client may ask for; change the model here, not in the clients |
| `max_prompt_chars` | a request with more characters of text skips this backend (`0` = none) |
| `allow_http` | an `external` backend must use `https` and needs a `model`; `true` allows plain `http` |
| `stream_usage` | ask streaming backends for token usage (`stream_options.include_usage`) so streamed answers are counted (default on). A backend that rejects the option is asked again without it. The extra usage chunk is never forwarded to a client that did not ask for it |

### Which backend gets a request

- The backends of the route are tried in their order. The next one is tried after a failed connection (at most 10 s),
  a timeout, HTTP 5xx, and also 401, 403, 404, 408 and 429, which concern the backend (the gateway's key there, a
  missing model, a quota). Other 4xx answers go to the client. A wrong client key is refused by the gateway itself.
- A model named in the request does not change the order; a backend that does not serve it uses its own `model`.
  Exception: when the name is a `model` or in `models` of some backend, an `external` backend without that name is left
  out. When the route has no other backend, the request is refused with HTTP 400 (`model_not_in_route`).
  An unknown or empty model name goes to the whole route, external backends included.
- `/v1/embeddings` takes only a configured name (`model` or `models` of an embeddings backend) and sends it only to
  backends that list it; any other name is refused with HTTP 404 (`model_not_found`). Without a name the backend's
  `model` is used. **List your embedding model in `models`.**
- A `Retry-After` of a backend with 429 or 503 keeps it out for that long (at most 10 minutes).
- After a cooldown one request tries the backend first; the others wait in its queue until it answers.
- A backend's error text reaches the client without addresses and file paths, as
  `{"error": {"message", "type", "code"}}`.
- A request can fail because of its content. After `fail_threshold` failures (an error status, a timeout, a broken
  answer) of one client, only that client skips the backend for the cooldown; it is taken out for everybody when two
  clients fail, when it cannot be connected to, when a probe fails or when it refuses the gateway's key. With a single
  client (or without keys) that client's failures take it out.
- Embeddings without a model name go only to backends whose `model` is the same as that of the first one, so vectors
  of two models never mix.
- A request whose client has hung up is cancelled at the backend too.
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
| `GET /health` | none | `200` while at least one backend is available, otherwise `503`; `?route=chat`, `batch` or `embeddings` looks only at the backends of that kind; the version is told only to a request with a key |
| `POST /drain/<backend>`, `/undrain/<backend>` | key with `admin: true` written | maintenance of a backend |

The response header `X-Sentinel-Backend` names the backend that answered.

## Security

- The package runs it as a throwaway user of systemd (`DynamicUser`); the configuration stays `root:root` 0600 and is handed over as a credential.
- It listens on `127.0.0.1` unless you say otherwise. On another address it refuses to start without `api_keys`; it has no TLS of its own, so put a reverse proxy in front of it.
- Without `api_keys` a request whose `Host` is a domain name with a dot (not `localhost`, an IP address or a single word) is refused: a web page cannot reach the gateway by pointing its own domain at this machine (DNS rebinding).
- A wrong key is answered after a second; more than 10 a minute from one address get `429`. They are counted (`/status`, `/metrics`) and logged at most once a minute. A valid key is not affected. Behind a proxy the address comes from `X-Forwarded-For`, which is believed only from 127.0.0.1.
- A request body has 60 seconds to arrive (`408`), and the per-key limit counts a request from before its body is read.
- An `external` backend receives the text of the requests. List only backends you are willing to send them to.

## Limits

- It passes requests on, it does not check what is in them and does not run tools.
- The queue and the counters are in memory: a restart starts them again.
- Two backends give different answers. After a failover the answer may come from a weaker model; `X-Sentinel-Backend` says from which.

## License

[PolyForm Noncommercial 1.0.0](LICENSE). You may use, study and modify the software for any noncommercial purpose (personal use, research, education, public institutions). Commercial use, including selling it or offering it as a paid service, requires written permission from the author.

Contributions are welcome as pull requests; the author decides what is merged.

Copyright © 2026 foxik0070.
