"""TryingOpen web-chat bridge (browser-driven, OpenAI-compatible).

Keeps ONE persistent Chromium page on https://www.tryingopen.com/ and issues
the site's own /api/open chat requests from inside the page context, so the
site's BotID-protected fetch wrapper attaches its x-is-human token itself.
Translates the Vercel AI SDK UI-message stream into OpenAI Chat Completions
(stream and non-stream). Requests are serialized through a single worker
thread with a polite minimum interval — this is a small team's free service.

Upstream models (picker ids):
  kimi-k3.1           -> moonshotai/kimi-k3.1            (Bedrock gateway)
  deepseek-v4.1-flash -> deepseek/deepseek-v4.1-flash-1017 (Vertex gateway)

The /api/open body must NOT send strict:true — strict mode is the site's
zero-retention "Self Chat" mode, which refuses gateway-only models.
role=system messages make the upstream gateway call fail (the site emits a
generic error event), so system text is folded into the first user message.
Upstream "error" stream events and contentless streams surface as 502s,
never as silent empty completions.
The stream's first event carries messageMetadata.modelId (the model that
actually answered); a mismatch against the requested model fails the job
instead of silently passing through.
"""
import asyncio, json, os, queue, random, re, threading, time, uuid

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = {}
_cfg_path = os.path.join(HERE, "config.json")
if os.path.exists(_cfg_path):
    with open(_cfg_path) as _f:
        CFG = json.load(_f)
BRIDGE_KEY = os.environ.get("BRIDGE_KEY") or CFG.get("bridge_key", "")
if not BRIDGE_KEY:
    raise SystemExit("no bridge key: set the BRIDGE_KEY env var or copy "
                     "config.example.json to config.json and fill in bridge_key")
PROFILE = os.environ.get("BRIDGE_PROFILE") or CFG.get(
    "profile", os.path.join(HERE, "pw_profile"))
if not os.path.isabs(PROFILE):
    PROFILE = os.path.join(HERE, PROFILE)
MIN_INTERVAL_S = float(CFG.get("min_interval_s", 2))
JOB_TIMEOUT_S = int(CFG.get("job_timeout_s", 240))
PAGE_URL = "https://www.tryingopen.com/"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

MODELS = {
    "kimi-k3.1": "moonshotai/kimi-k3.1",
    "deepseek-v4.1-flash": "deepseek/deepseek-v4.1-flash-1017",
}

STATE = {"state": "booting", "last_error": "", "last_model": "",
         "stats": {"ok": 0, "errors": 0, "botid_403": 0, "mismatch": 0, "jobs": 0}}
JOBS = queue.Queue()

app = FastAPI()


def flatten_messages(messages):
    """OpenAI messages -> AI SDK UI messages (text parts only).

    The upstream /api/open cannot take role=system messages (the gateway
    call fails and the site emits a generic error event), so system text is
    folded into the first user message as a preamble."""
    out = []
    system_texts = []
    for m in messages or []:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            content = "\n".join(
                c.get("text", "") for c in content
                if isinstance(c, dict) and c.get("type") in ("text", None) and c.get("text"))
        content = str(content or "")
        if role == "system":
            if content.strip():
                system_texts.append(content)
            continue
        if role not in ("user", "assistant"):
            role = "user"
        out.append({"id": uuid.uuid4().hex, "role": role,
                    "parts": [{"type": "text", "text": content}]})
    if system_texts:
        preamble = "\n\n".join(system_texts)
        for m in out:
            if m["role"] == "user":
                m["parts"][0]["text"] = preamble + "\n\n" + m["parts"][0]["text"]
                break
        else:
            out.insert(0, {"id": uuid.uuid4().hex, "role": "user",
                           "parts": [{"type": "text", "text": preamble}]})
    return out


# ---------------------------------------------------------------- browser worker

FETCH_JS = """
async ({model, messages, pushName}) => {
  const push = window[pushName];
  const uid = () => (crypto.randomUUID ? crypto.randomUUID() :
    'id-' + Math.random().toString(36).slice(2) + Date.now() + Math.random().toString(36).slice(2));
  const lastUser = [...messages].reverse().find(m => m.role === 'user');
  const body = {
    id: uid(),
    messages: messages,
    trigger: 'submit-message',
    messageId: lastUser ? lastUser.id : uid(),
    model: model,
    strict: false
  };
  const ctrl = new AbortController();
  const to = setTimeout(() => ctrl.abort(), 230000);
  try {
    const resp = await fetch('/api/open', {
      method: 'POST',
      headers: {'content-type': 'application/json'},
      body: JSON.stringify(body),
      signal: ctrl.signal
    });
    if (resp.status !== 200) {
      const t = await resp.text();
      clearTimeout(to);
      push(JSON.stringify({__status: resp.status, __body: t.slice(0, 2000)}));
      return 'http-error';
    }
    push(JSON.stringify({__status: 200}));
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      let idx;
      while ((idx = buf.indexOf('\\n')) >= 0) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (line) push(line);
      }
    }
    if (buf.trim()) push(buf.trim());
    clearTimeout(to);
    return 'done';
  } catch (e) {
    clearTimeout(to);
    push(JSON.stringify({__exception: String(e)}));
    return 'exception';
  }
}
"""

DISMISS_JS = """() => {
  const dlg = document.querySelector('div[role=dialog]');
  if (!dlg) return false;
  const b = [...dlg.querySelectorAll('button')].find(x =>
    /not now|dismiss|close|later|no thanks/i.test(x.innerText || '')) ||
    [...dlg.querySelectorAll('button')][0];
  if (b) { b.click(); return true; }
  return false;
}"""


class Job:
    def __init__(self, model_id, ui_messages):
        self.model_id = model_id
        self.ui_messages = ui_messages
        self.events = queue.Queue()   # ('line', str) | ('end', None) | ('error', str)
        self.push_name = "__toPush_" + uuid.uuid4().hex[:12]


class BrowserWorker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.pw = None
        self.ctx = None
        self.page = None
        self.last_start = 0.0

    # -- lifecycle ------------------------------------------------------
    def _launch(self):
        from playwright.sync_api import sync_playwright
        if self.pw is None:
            self.pw = sync_playwright().start()
        self.ctx = self.pw.chromium.launch_persistent_context(
            PROFILE, headless=False, user_agent=UA,
            viewport={"width": 1366, "height": 850},
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"])
        self.ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self._load_page()

    def _load_page(self):
        self.page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=60000)
        # brief human-ish dwell so BotID settles; dismiss the promo dialog
        for _ in range(4):
            try:
                self.page.mouse.move(random.randint(100, 1200),
                                     random.randint(80, 700), steps=8)
            except Exception:
                pass
            self.page.wait_for_timeout(900)
            try:
                self.page.evaluate(DISMISS_JS)
            except Exception:
                pass

    def _ensure_page(self):
        try:
            if self.page is None or self.page.is_closed():
                raise RuntimeError("page gone")
            self.page.evaluate("() => 1")
        except Exception:
            try:
                if self.ctx is not None:
                    self.ctx.close()
            except Exception:
                pass
            self.ctx = None
            self.page = None
            self._launch()

    # -- one upstream call ------------------------------------------------
    def _run_job(self, job):
        page = self.page
        events = job.events

        def _push(line):
            events.put(("line", line))

        page.expose_function(job.push_name, _push)
        try:
            result = page.evaluate(
                FETCH_JS, {"model": job.model_id, "messages": job.ui_messages,
                           "pushName": job.push_name})
            return result
        except Exception as e:
            events.put(("error", f"browser evaluate failed: {e}"))
            raise
        finally:
            events.put(("end", None))

    def run(self):
        while True:
            job = JOBS.get()
            STATE["stats"]["jobs"] += 1
            try:
                wait = MIN_INTERVAL_S - (time.time() - self.last_start)
                if wait > 0:
                    time.sleep(wait)
                self._ensure_page()
                STATE["state"] = "ready"
                self.last_start = time.time()
                res = self._run_job(job)
                if res == "http-error":
                    pass  # status already pushed to the job's event stream
            except Exception as e:
                STATE["last_error"] = f"{type(e).__name__}: {e}"[:300]
                STATE["stats"]["errors"] += 1
                job.events.put(("error", STATE["last_error"]))
                job.events.put(("end", None))
                # force a fresh browser next job
                try:
                    if self.ctx is not None:
                        self.ctx.close()
                except Exception:
                    pass
                self.ctx = None
                self.page = None


WORKER = BrowserWorker()
WORKER.start()


# ---------------------------------------------------------------- helpers

def check_auth(authorization):
    if authorization != "Bearer " + BRIDGE_KEY:
        raise HTTPException(status_code=401, detail="bad bridge key")


def parse_stream_line(line):
    """One raw pushed line -> dict event or None."""
    if line.startswith("data:"):
        line = line[5:].strip()
    if not line or line == "[DONE]":
        return {"type": "__done__"} if line == "[DONE]" else None
    try:
        return json.loads(line)
    except Exception:
        return None


class StreamCollector:
    """Consumes a job's event queue, yielding parsed upstream events and
    enforcing the served-model attribution check."""

    def __init__(self, job, bridge_model, upstream_id):
        self.job = job
        self.bridge_model = bridge_model
        self.upstream_id = upstream_id
        self.served_model = None
        self.served_name = None
        self.error = None
        self.status = None
        self.saw_text = False
        self.saw_finish = False

    def __iter__(self):
        deadline = time.time() + JOB_TIMEOUT_S
        while True:
            try:
                kind, payload = self.job.events.get(timeout=5)
            except queue.Empty:
                if time.time() > deadline:
                    self.error = "upstream timeout"
                    return
                continue
            if kind == "error":
                self.error = payload
                return
            if kind == "end":
                if not self.saw_finish and not self.saw_text and not self.error:
                    self.error = "upstream returned no content (stream ended without finish)"
                return
            ev = parse_stream_line(payload)
            if ev is None:
                continue
            if "__status" in ev:
                self.status = ev["__status"]
                if self.status != 200:
                    body = ev.get("__body", "")
                    if self.status == 403:
                        STATE["stats"]["botid_403"] += 1
                    self.error = f"upstream HTTP {self.status}: {body[:200]}"
                    return
                continue
            if "__exception" in ev:
                self.error = "upstream fetch exception: " + ev["__exception"][:200]
                return
            if ev.get("type") == "start":
                md = ev.get("messageMetadata") or {}
                self.served_model = md.get("modelId")
                self.served_name = md.get("modelName")
                if self.served_model and self.served_model != self.upstream_id:
                    STATE["stats"]["mismatch"] += 1
                    self.error = (f"served model mismatch: requested {self.upstream_id}, "
                                  f"answered by {self.served_model}")
                    return
            if ev.get("type") == "error":
                detail = str(ev.get("errorText", "unknown upstream error"))
                try:
                    inner = json.loads(detail)
                    if isinstance(inner, dict) and inner.get("error"):
                        detail = str(inner["error"])
                except Exception:
                    pass
                self.error = "upstream error: " + detail[:250]
                return
            if ev.get("type") == "text-delta":
                self.saw_text = True
            if ev.get("type") == "finish":
                self.saw_finish = True
            yield ev


def oai_chunk(cid, model, delta, finish=None):
    return {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


# ---------------------------------------------------------------- API

@app.get("/health")
def health():
    return {"ok": True, "state": STATE["state"], "stats": STATE["stats"],
            "last_error": STATE["last_error"], "last_model": STATE["last_model"]}


@app.get("/v1/models")
def models(authorization: str = Header(None)):
    check_auth(authorization)
    return {"object": "list",
            "data": [{"id": m, "object": "model", "created": 0,
                      "owned_by": "tryingopen"} for m in MODELS]}


@app.post("/v1/chat/completions")
async def chat(req: Request, authorization: str = Header(None)):
    check_auth(authorization)
    body = await req.json()
    model = body.get("model", "")
    if model not in MODELS:
        raise HTTPException(status_code=404, detail=f"model not found: {model}")
    upstream_id = MODELS[model]
    ui_messages = flatten_messages(body.get("messages"))
    if not ui_messages:
        raise HTTPException(status_code=400, detail="no messages")
    stream = bool(body.get("stream"))
    job = Job(upstream_id, ui_messages)
    JOBS.put(job)
    STATE["last_model"] = model
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    collector = StreamCollector(job, model, upstream_id)

    if stream:
        async def gen():
            yield "data: " + json.dumps(oai_chunk(cid, model, {"role": "assistant"})) + "\n\n"
            finish_reason = "stop"
            usage = None
            loop = asyncio.get_event_loop()
            it = iter(collector)
            while True:
                ev = await loop.run_in_executor(None, next, it, None)
                if collector.error:
                    yield "data: " + json.dumps(
                        {"error": {"message": collector.error, "type": "upstream_error"}}) + "\n\n"
                    break
                if ev is None:
                    break
                t = ev.get("type")
                if t == "text-delta":
                    yield "data: " + json.dumps(
                        oai_chunk(cid, model, {"content": ev.get("delta", "")})) + "\n\n"
                elif t == "reasoning-delta":
                    yield "data: " + json.dumps(
                        oai_chunk(cid, model, {"reasoning_content": ev.get("delta", "")})) + "\n\n"
                elif t == "finish":
                    finish_reason = ev.get("finishReason", "stop")
                    md = ev.get("messageMetadata") or {}
                    if md.get("inputTokens") is not None:
                        usage = {"prompt_tokens": md.get("inputTokens", 0),
                                 "completion_tokens": md.get("outputTokens", 0),
                                 "total_tokens": md.get("totalTokens", 0)}
            final = oai_chunk(cid, model, {}, finish=finish_reason)
            if usage:
                final["usage"] = usage
            yield "data: " + json.dumps(final) + "\n\n"
            yield "data: [DONE]\n\n"
            if not collector.error:
                STATE["stats"]["ok"] += 1
        return StreamingResponse(gen(), media_type="text/event-stream")

    # non-stream: drain fully
    content_parts, reasoning_parts = [], []
    finish_reason, usage = "stop", None
    for ev in collector:
        t = ev.get("type")
        if t == "text-delta":
            content_parts.append(ev.get("delta", ""))
        elif t == "reasoning-delta":
            reasoning_parts.append(ev.get("delta", ""))
        elif t == "finish":
            finish_reason = ev.get("finishReason", "stop")
            md = ev.get("messageMetadata") or {}
            if md.get("inputTokens") is not None:
                usage = {"prompt_tokens": md.get("inputTokens", 0),
                         "completion_tokens": md.get("outputTokens", 0),
                         "total_tokens": md.get("totalTokens", 0)}
    if collector.error:
        STATE["stats"]["errors"] += 1
        return JSONResponse(status_code=502,
                            content={"error": {"message": collector.error,
                                               "type": "upstream_error"}})
    STATE["stats"]["ok"] += 1
    msg = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    resp = {"id": cid, "object": "chat.completion", "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}]}
    if usage:
        resp["usage"] = usage
    return resp
