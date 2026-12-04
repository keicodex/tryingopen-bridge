# tryingopen-bridge

An OpenAI-compatible bridge for the [TryingOpen](https://www.tryingopen.com/)
web chat. It drives the site's own chat page in a persistent Chromium browser
and exposes the models behind it through a standard
`POST /v1/chat/completions` endpoint (streaming and non-streaming), so any
OpenAI client or router can talk to them.

Exposed models:

| Bridge model name     | Upstream picker id                    |
| --------------------- | ------------------------------------- |
| `kimi-k3.1`           | `moonshotai/kimi-k3.1`                |
| `deepseek-v4.1-flash` | `deepseek/deepseek-v4.1-flash-1017`   |

## How it works

TryingOpen's chat endpoint (`/api/open`) is protected by Vercel BotID: the
page's own JavaScript attaches a short-lived `x-is-human` token to its fetch
calls, and plain HTTP clients are rejected with a 403. This bridge therefore
never calls the endpoint from the server side. Instead it:

1. Keeps **one persistent Chromium page** open on `tryingopen.com`, using a
   persistent browser profile, launched with
   `--disable-blink-features=AutomationControlled` and `navigator.webdriver`
   masked. After each page load it dwells briefly and dismisses the site's
   promo dialog, which lets BotID settle.
2. Issues each chat request **from inside the page context**
   (`page.evaluate(fetch('/api/open', ...))`), so the site's BotID-protected
   fetch wrapper attaches the token itself.
3. Streams the response — a Vercel AI SDK UI-message stream — back line by
   line through a Playwright binding and re-emits it as OpenAI Chat
   Completions chunks (reasoning deltas are exposed as `reasoning_content`;
   upstream token usage is passed through).

Requests are **serialized** through a single worker thread: at most one
request in flight, with a configurable minimum interval (default 2 s) between
upstream calls. A watchdog checks page liveness before every job and rebuilds
the browser after a failure. There are no retry loops against the upstream.

Three upstream behaviours the bridge handles, all found by probing the live
site:

- **The request body must send `strict: false`.** `strict: true` selects the
  site's zero-retention "Self Chat" mode, which refuses gateway-only models
  (both models above) with a 400.
- **`role: "system"` messages break the upstream gateway call** (the site
  answers with a generic error event), so system text is folded into the
  first user message as a preamble instead of being sent as its own role.
- **Served-model attribution is enforced.** The first stream event carries
  `messageMetadata.modelId` — the model that actually answered. If it differs
  from the requested model, the job fails with a 502 rather than silently
  passing the answer through. Upstream error events and contentless streams
  also surface as 502s, never as empty completions.

## Requirements

- Python 3.10+
- Playwright with its Chromium build (`playwright install chromium`)
- On headless Linux: Xvfb (the browser runs headful under `xvfb-run`)
- Network access to `www.tryingopen.com`

## Setup

```bash
git clone https://github.com/keicodex/tryingopen-bridge.git
cd tryingopen-bridge
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/playwright install chromium
```

Configure the bridge key — the bridge refuses to start without one. Either
set an environment variable:

```bash
export BRIDGE_KEY="$(head -c 32 /dev/urandom | base64)"
```

or copy the example config and fill it in:

```bash
cp config.example.json config.json
# edit bridge_key; config.json is git-ignored
```

Run it:

```bash
xvfb-run -a ./venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 18624
```

A systemd unit is provided as `tryingopen-bridge.service.example` — adjust
the user, paths and port, then copy it to `/etc/systemd/system/`.

**First-run note:** BotID trusts a *warmed* profile. The bridge's persistent
profile warms up through normal page use; if `/health` reports `botid_403`
counts on a brand-new profile, open the chat once in that same profile and
send a message by hand, then let the bridge take over.

## Configuration

Via `config.json` (see `config.example.json`) or environment variables:

| Key              | Env var         | Default          | Meaning                                  |
| ---------------- | --------------- | ---------------- | ---------------------------------------- |
| `bridge_key`     | `BRIDGE_KEY`    | — (required)     | Bearer key clients must present          |
| `profile`        | `BRIDGE_PROFILE`| `./pw_profile`   | Persistent Chromium profile directory    |
| `min_interval_s` | —               | `2`              | Minimum seconds between upstream calls   |
| `job_timeout_s`  | —               | `240`            | Per-request timeout in seconds           |

The listen port is chosen by the uvicorn command line (18624 in the examples).

## Usage

```bash
curl http://127.0.0.1:18624/v1/chat/completions \
  -H "Authorization: Bearer $BRIDGE_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "kimi-k3.1",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

`GET /v1/models` lists the two models; `GET /health` (no auth) reports the
worker state plus counters (`ok`, `errors`, `botid_403`, `mismatch`, `jobs`).

## Limitations

- **BotID is a single point of failure.** The lane works because a real,
  warmed browser profile passes Vercel BotID. If the profile is wiped or
  Vercel tightens its checks, requests degrade into counted 403s (visible at
  `/health`) and jobs fail cleanly with 502s. There is no fallback.
- **The upstream injects its own system prompt** (~1,000–1,200 prompt tokens
  per request, visible in the usage block), so every request costs the
  operator more than the visible message.
- **System prompts are folded, not native** — a semantic approximation of a
  true system role.
- **Throughput is deliberately low**: one request at a time with a polite
  interval. TryingOpen is a small team's free service whose programmatic
  gate explicitly points API users elsewhere; this bridge exists to make a
  browser chat reachable from OpenAI-compatible tooling at human cadence.
  Keep the rate limits as they are and be a good citizen.
- Text only: the upstream chat has no tool calling, and only the two models
  above are wired up.

## License

MIT — see [LICENSE](LICENSE).
