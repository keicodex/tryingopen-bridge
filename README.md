<p align="center">
  <img src="assets/banner.png" alt="tryingopen-bridge — from a browser window to an API" width="100%">
</p>

<h1 align="center">tryingopen-bridge</h1>

<p align="center">
  <em>Kimi K3.1 and DeepSeek V4.1 Flash — out of a browser-only chat, over an OpenAI-compatible API.</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-7c3aed" alt="License: MIT"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+"></a>
  <a href="https://playwright.dev/"><img src="https://img.shields.io/badge/playwright-Chromium-2EAD33?logo=playwright&logoColor=white" alt="Playwright / Chromium"></a>
  <img src="https://img.shields.io/badge/API-OpenAI--compatible-412991?logo=openai&logoColor=white" alt="OpenAI-compatible API">
  <a href="https://www.tryingopen.com/"><img src="https://img.shields.io/badge/models-Kimi%20K3.1%20%C2%B7%20DeepSeek%20V4.1%20Flash-7c3aed" alt="Models: Kimi K3.1 · DeepSeek V4.1 Flash"></a>
</p>

[TryingOpen](https://www.tryingopen.com/) offers its models free in a web chat — but the chat endpoint sits behind **Vercel BotID**, which rejects every plain HTTP client with a 403. The only way in is through the page itself. This bridge keeps a real Chromium page open on the site, issues each request from inside it, and re-exposes the chat as a standard `POST /v1/chat/completions` endpoint (streaming and non-streaming) that any OpenAI client or router can use.

## 🤖 Models

| Bridge model name | Upstream picker id |
| --- | --- |
| `kimi-k3.1` | `moonshotai/kimi-k3.1` |
| `deepseek-v4.1-flash` | `deepseek/deepseek-v4.1-flash-1017` |

## 🔀 How it works

```mermaid
flowchart LR
    A["OpenAI client / router"] -->|"POST /v1/chat/completions"| B["tryingopen-bridge<br/>FastAPI · serialized queue"]
    B -->|"page.evaluate"| C["Persistent Chromium page<br/>tryingopen.com"]
    C -->|"in-page fetch /api/open<br/>BotID token attached by the page"| D["TryingOpen"]
```

The response — a Vercel AI SDK UI-message stream — travels back along the same path, re-emitted as OpenAI Chat Completions chunks.

1. **One persistent Chromium page** stays open on `tryingopen.com` in a persistent browser profile, launched with `--disable-blink-features=AutomationControlled` and `navigator.webdriver` masked. After each page load it dwells briefly and dismisses the site's promo dialog, which lets BotID settle.
2. **Requests are issued from inside the page context** — `page.evaluate(fetch('/api/open', ...))` — so the site's own BotID-protected fetch wrapper attaches the short-lived `x-is-human` token itself. The bridge never calls the endpoint from the server side.
3. **The stream is relayed line by line** through a Playwright binding and re-emitted as OpenAI chunks: reasoning deltas surface as `reasoning_content`, and upstream token usage is passed through.
4. **Everything is serialized** through a single worker thread — at most one request in flight, with a configurable minimum interval (default 2 s) between upstream calls. A watchdog checks page liveness before every job and rebuilds the browser after a failure. There are no retry loops against the upstream.

### Upstream quirks it handles

All three were found by probing the live site:

| Quirk | Bridge handling |
| --- | --- |
| `strict: true` selects the site's zero-retention "Self Chat" mode, which refuses gateway-only models (both models above) with a 400 | Always sends **`strict: false`** |
| `role: "system"` messages break the upstream gateway call (the site answers with a generic error event) | **Folds system text** into the first user message as a preamble |
| A different model could silently answer in place of the requested one | **Enforces served-model attribution**: the first stream event's `messageMetadata.modelId` must match the requested model, or the job fails with a 502. Upstream error events and contentless streams also surface as 502s — never as empty completions |

## 🚀 Quickstart

**Requirements:** Python 3.10+ · Playwright's Chromium build · Xvfb on headless Linux (the browser runs headful under `xvfb-run`) · network access to `www.tryingopen.com`

```bash
git clone https://github.com/keicodex/tryingopen-bridge.git
cd tryingopen-bridge
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/playwright install chromium
```

Configure the bridge key — the bridge refuses to start without one. Either set an environment variable:

```bash
export BRIDGE_KEY="$(head -c 32 /dev/urandom | base64)"
```

or copy the example config and fill it in (`config.json` is git-ignored):

```bash
cp config.example.json config.json   # then edit bridge_key
```

Run it:

```bash
xvfb-run -a ./venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 18624
```

A systemd unit is provided as `tryingopen-bridge.service.example` — adjust the user, paths and port, then copy it to `/etc/systemd/system/`.

> [!NOTE]
> **First run — warm the profile.** BotID trusts a *warmed* profile, and the bridge's persistent profile warms up through normal page use. If `/health` reports `botid_403` counts on a brand-new profile, open the chat once in that same profile, send a message by hand, then let the bridge take over.

## ⚙️ Configuration

Via `config.json` (see `config.example.json`) or environment variables:

| Key | Env var | Default | Meaning |
| --- | --- | --- | --- |
| `bridge_key` | `BRIDGE_KEY` | — (required) | Bearer key clients must present |
| `profile` | `BRIDGE_PROFILE` | `./pw_profile` | Persistent Chromium profile directory |
| `min_interval_s` | — | `2` | Minimum seconds between upstream calls |
| `job_timeout_s` | — | `240` | Per-request timeout in seconds |

The listen port is chosen by the uvicorn command line (18624 in the examples).

## 💬 Usage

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

`GET /v1/models` lists the two models. `GET /health` (no auth) reports the worker state plus counters: `ok`, `errors`, `botid_403`, `mismatch`, `jobs`.

## ⚠️ Limitations

- **BotID is a single point of failure.** The lane works because a real, warmed browser profile passes Vercel BotID. If the profile is wiped or Vercel tightens its checks, requests degrade into counted 403s (visible at `/health`) and jobs fail cleanly with 502s. There is no fallback.
- **The upstream injects its own system prompt** — ~1,000–1,200 prompt tokens per request, visible in the usage block — so every request costs more than the visible message.
- **System prompts are folded, not native** — a semantic approximation of a true system role.
- **Throughput is deliberately low:** one request at a time with a polite interval. TryingOpen is a small team's free service whose programmatic gate explicitly points API users elsewhere; this bridge exists to make a browser chat reachable from OpenAI-compatible tooling at human cadence. Keep the rate limits as they are and be a good citizen.
- **Text only:** the upstream chat has no tool calling, and only the two models above are wired up.

*This project was made using [REA Bridge](https://github.com/keicodex/rea-bridge).*

---

<p align="center">
  Released under the <a href="LICENSE">MIT License</a> · One browser tab, faithfully proxied 🌉
</p>
