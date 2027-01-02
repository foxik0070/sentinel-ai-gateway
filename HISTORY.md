# Change history

## 2027.01.003

### New

- A client key may have `from` (source addresses), `expires` (warned 14 days before), `models` and `max_tokens`.
- `--status`, `--drain` and `--undrain` for the running gateway; `/health?route=`.
- Backends: `aliases`, `max_prompt_chars`, `extra_body_force`. A `shadow` backend gets a copy of some batch requests.
- `/status` and `/metrics` count fallbacks and requests dropped by a full queue or a long wait.
- `--check-config` lists the rights of keys and queue limits and warns about keys written in plain text.
- README in Czech, examples of connecting a client, priorities explained.

### Security

- Limits of one request (`max_messages`, `max_text_chars`, `max_inputs`), of a backend's answer
  (`max_response_bytes`), of connections (`limit_concurrency`) and of delayed refusals of wrong keys.
- A backend's error reaches the client without addresses and file paths, in one shape.
- `--drain` and `--undrain` need a key with `admin: true` written in the configuration.
- With `audit_log` every `403` is written down.
- An empty item in `api_keys` stops the start (it was a key "None").

### Changes

- `request_timeout` may limit a whole request with all its queues and backends.
- After a cooldown one request tries the backend first, the others wait for its answer.
- The probe says when a configured model is gone; the start says when the embedding model is not listed.
- A mistyped setting is reported with its line and the nearest right name.

### Fixes

- A stream that ends with `finish_reason` but without `[DONE]` gets `[DONE]`.
- `sentinel-ai-gateway --config ./file.yaml` reads the file of the current directory.

## 2027.01.002

### Security

- A request with text that is no valid UTF-8 (a lone surrogate) or nested too deeply is refused with 400. Before, it counted as a failure of every backend in turn and three such requests took them all out for a minute.

### Fixes

- A wrong `url` of a backend (no `http://` or `https://`, no host, a wrong port) stops the start with a message. So does a non-ASCII `api_key` or an `extra_body` value JSON cannot carry.
- A control token split between two pieces of a stream is removed too.
- A broken answer of a backend (very deep JSON, a number out of range, a lone surrogate) goes to the next backend instead of ending with 500; in the middle of a stream it ends with `stream_interrupted`.
- A client that leaves while sending its request no longer writes a traceback to the log.

## 2027.01.001

### Security

- A wrong key sent to `/health` is slowed, counted and limited like on the other paths. Before, the version in the answer let keys be guessed there without a limit.

## 2026.12.025

### Documentation

- README: the settings type, models and strip_control_tokens of a backend.

## 2026.12.024

### Fixes

- A backend's answer of an unexpected shape counts as its failure and the next backend is asked, also with streaming.
- A streamed answer that stops without `finish_reason` and `[DONE]` ends with `stream_interrupted`.
- A request that succeeds no longer ends the wait a `Retry-After` of the backend asked for.
- `/v1/models` lists external backends only to a key that may use them.

## 2026.12.023

### Security

- A client key can be configured as its SHA-256 (`sha256`), so the file does not hold the key.
- Without keys, a request with a foreign domain name in `Host` is refused (DNS rebinding).
- `/health` tells the version only to a request with a key; the `Server` header is no longer sent.
- A key with `interactive: false` never goes ahead of batch jobs.

### Improvements

- `--check-config` lists the backends and routes; new `--new-key` and `--version`.
- A `Retry-After` of a backend (429, 503) is respected, at most 10 minutes; `503` from the gateway tells when to try again.
- Errors have the shape of the OpenAI API (`message`, `type`, `code`), also for unknown addresses.
- `/status` shows uptime, refused and cancelled requests and which backend is external; `/metrics` has `build_info`,
  `running` and `# HELP` lines.
- A backend that has just answered is not probed, and one that refused `stream_options` is not asked with them again.
- A request is no longer copied whole for every attempt.

### Fixes

- A client that asked for usage gets it also from a backend that cannot stream.
- A quote in a backend's name no longer breaks `/metrics`.
- A key without a name no longer gets a name given to another key.

## 2026.12.022

### Security

- Wrong keys are slowed down, counted and logged; more than 10 a minute from one address get `429`.
- A request body has 60 seconds to arrive, and the per-key limit applies before it is read.
- An external backend needs `https` (or `allow_http: true`) and a `model`.
- A key can be kept from external backends, limited to some kinds of requests and from `/status` and `/metrics`.
- `total_timeout` (default 30 minutes) ends an answer that drips without end.
- `allowed_params` passes only the listed parameters of a client on to a backend.
- `/openapi.json` is no longer served.

### Changes

- The configuration is checked for unknown settings and wrong types and the gateway refuses to start with them. Check
  with `--check-config` before the upgrade.
- A failed probe is counted in `probe_failures_total`, no longer as a failed request.
- A wrong configuration ends the program with code 78.

### Improvements

- `--probe` checks every backend once: reachable, key accepted, models there.
- The journal tells when a backend is taken out and back, when a call fails and is passed on, when a queue is full and
  when requests are refused (at most once a minute each).
- Optional `audit_log`: one line per call of a backend, without any of the text.
- Optional `max_queue` and `queue_timeout` per backend; over them the next backend is tried, or `503` with `Retry-After`.
- A streamed request refused by the backend (4xx) now says why.
- A configuration that cannot be read ends with a message instead of a traceback.
- README: update, removal, troubleshooting and an nginx example with TLS and limits.
- Dependency lock for Python 3.14.

### Fixes

- A model named in another spelling (`llama3.2:latest`, other case) is no longer replaced by the backend's default model.
- Only a reasoning block at the start of an answer is removed: `<think>` quoted further in no longer cuts the answer.
- `/v1/models` lists the default model of a backend that also has `models`.
- Embeddings without a model name no longer fall back to a backend with another model.
- An error sent in the middle of a stream counts as a failure of the backend; a line that is not an object is skipped.

## 2026.12.021

### Security

- Failing requests of one client no longer take a model away from the others or send their requests to another backend.
- `/v1/embeddings` accepts only configured models.
- A request abandoned by its client is cancelled and frees its place in the queue.

### Changes

- The embedding model has to be listed in `models` (or `model`) of an embeddings backend, otherwise the request is refused.

### Fixes

- A very deeply nested request body is answered as a bad request.

## 2026.12.020

### Security

- A request naming a model of one of your own backends is no longer sent to an external one, not even as a fallback.
  External is decided by the address; your own server with a full domain name needs `external: false`.
- An unknown name in `routes` (such as `Chat` or `embedding`) is refused at start instead of being ignored. Check with
  `--check-config` before the upgrade.

### Changes

- A streamed request with `X-Priority: batch` uses the `batch` route.

### Fixes

- HTTP 401, 403, 404, 408 and 429 from a backend (a wrong gateway key, a missing model, a quota) move on to the next one.
- A backend that answers the probe but not the requests is taken out, and requests waiting for it move on to the next one.
  A dead host is recognised within 10 seconds.
- An empty stream, or an error page instead of a stream, moves on to the next backend. An answer cut in the middle ends
  with an error event, so it no longer looks complete.
- A client that leaves before the first piece of a stream no longer keeps the backend's slot.

## 2026.12.019

### Fixes

- A request with a number out of range (such as `max_tokens: 1e999`) is refused with HTTP 400 instead of ending in
  HTTP 500.
- A streamed answer ending in text that looks like the start of a tag (`<`, `<th`) is no longer cut off.

## 2026.12.018

- An answer with `"content": null` (tool calls, some reasoning models) no longer ends in HTTP 500; for a backend without
  streaming the streamed answer keeps the tool calls.

## 2026.12.017

- **Requires Python 3.11 or newer** (3.9 and 3.10 dropped). RHEL 8/9 use the `python3.11` or `python3.12` package;
  Ubuntu 22.04 is no longer supported. An upgrade rebuilds an environment made with an older Python.

## 2026.12.016

- The packaged service unit is world-readable (0644): systemd no longer warns about it on every reload.

## 2026.12.015

- **Security:** with a token cap configured, a second limit field (`max_completion_tokens` next to `max_tokens`) or
  `n` > 1 no longer gets past it; without client keys a POST carrying a browser `Origin` is refused; a client that
  drops a stream releases its slot also on newer ASGI servers.
- `/status` says which rights the gateway runs with (`root`, `limited`, `none`), measured; Sentinel 163 shows it.

## 2026.12.014

- **Security:** a streamed request that failed inside the gateway could keep its backend slot until restart. The
  slot is now always released, and a `stream_options` that is not an object is refused with 400. Update recommended.

## 2026.12.013

- **New per-API-key concurrency limit.** The existing limit capped concurrency per BACKEND, not per key; a
  single valid (or leaked) key could fill the shared queue and starve every other client of the gateway, the
  only publicly exposed component. New `max_concurrent_per_key` (default 8, 0 disables it); over the limit,
  429 with `Retry-After`. Checked only after the key itself is authenticated.

## 2026.12.012

- **Systemd unit (package):** `Nice=5`, `CPUWeight=50`, `IOWeight=50`, `MemoryHigh=25%`, `MemoryMax=40%`, `TasksMax=256`, `CPUQuota=100%`.

## 2026.12.011

- **Runs as a throwaway user** (`DynamicUser`); the config stays `root:root 0600` and is handed over as a credential. `systemd-analyze security` 1.9 → 1.5. Needs systemd 247 or newer.

## 2026.12.010

- **Stronger systemd unit** (`systemd-analyze security` 7.3 → 1.9): no capabilities, only network and Unix sockets, no namespaces, the `@system-service` syscall set without `@privileged` and `@resources`, hidden `/proc` of other processes, private IPC.

## 2026.12.009

- **Request body limit also for chunked bodies**: the body is read in pieces and refused with 413 at `max_body_bytes`, instead of being read whole first.
- **Short keys refused on a network address**: an API key shorter than 16 characters is a configuration error when the gateway listens on anything but loopback.

## 2026.12.008

- **Fixed:** a bearer token with a non-ASCII character (e.g. `Authorization: Bearer café`) ended as a 500 error because the key comparison raised `TypeError`; it is now a normal 401. Keys are compared as bytes, still in constant time.

## 2026.12.007

- **Generation limits:** `max_tokens_default` and `max_tokens_cap` per backend (also `max_completion_tokens`, also for streams). Without them a client that sends no limit lets a CPU model generate without end.
- **Streamed answers are counted:** the gateway asks the backend for token usage and hides the extra chunk from clients that did not ask for it; a backend that rejects `stream_options` is asked again without them (`stream_usage: false` turns it off). `/status` and `/metrics` also show the time to the first token and the queue wait.
- **Active probe:** every backend is asked `GET <url>/models` every `health_probe_seconds` (30): a dead backend leaves rotation before a request finds out, and a good answer ends its cooldown at once.
- **Client names:** `api_keys` entries may be `{name, key}`; requests are counted per client in `/status` and in `/metrics`. Plain string keys still work. The key comparison no longer stops at the first match.
- **Request size limit** (`max_body_bytes`, default 4 MiB) answered with `413` before the body is parsed.
- Reasoning cut off by the token limit (an opening `<think>` with no closing tag) is removed from non-streamed answers, as it already was from streamed ones.
- Tests 17 → 41.

## 2026.12.006

- Dependencies are installed from hash-locked files per Python version (`requirements-py39.lock` … `py313.lock`, `pip --require-hashes`): a package swapped on PyPI after the release is refused. `SENTINEL_ALLOW_UNLOCKED=1` turns the check off on purpose. Each release carries an SBOM and is audited before publishing.

## 2026.12.005

- The packaged unit is sandboxed: NoNewPrivileges, ProtectSystem=strict, ProtectHome, PrivateTmp, kernel/cgroup/clock protection. The gateway only reads its config, so nothing changes in behaviour.

## 2026.12.004

- Code, comments, messages and tests in English. Configuration keys, API fields and metric names are unchanged.

## 2026.12.003

- License changed from MIT to PolyForm Noncommercial 1.0.0.

## 2026.12.002

- Backend without streaming (`no_stream`): a streamed request gets the finished answer as one chunk; on an outage the next backend is tried.

## 2026.12.001

- First release: OpenAI-compatible /v1/chat/completions (including streaming) and /v1/embeddings, backend order per kind of request with fallback, temporary removal of a failing backend, priority queue with a concurrency limit, stripping of <think> and control tokens, a replacement of response_format for backends that ignore it, /health, /status, /metrics.
