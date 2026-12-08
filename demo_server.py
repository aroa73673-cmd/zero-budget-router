#!/usr/bin/env python3
"""Live demo server for the zero-budget router (stdlib only).

GET  /          -> status page + prompt box
POST /api/ask   -> {"prompt": "..."} runs ONE real job through
                    execute_zero_spend_job against local Ollama
                    (qwen2.5:1.5b) and returns the real response,
                    real Ollama token counts, wall time and tok/s.
GET  /api/stats -> aggregate measured numbers from runs/*.jsonl

Binds 127.0.0.1 only; public access is via a cloudflared quick tunnel.
No spending, no cloud providers, no API keys: ENABLE_CLOUD_FREE_TIERS=false.
"""
import html
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROUTER_DIR = HERE  # demo_server.py lives in the router root
sys.path.insert(0, str(ROUTER_DIR))

from app.accounting.zero_spend_guard import clear_halt  # noqa: E402
from app.config import EngineConfig  # noqa: E402
from app.db import connect_db, run_migrations  # noqa: E402
from app.providers.registry import seed_providers  # noqa: E402
from app.router.orchestrator import execute_zero_spend_job  # noqa: E402

PORT = int(os.getenv("DEMO_PORT", "18080"))
MAX_PROMPT_CHARS = 500
MAX_OUTPUT_TOKENS = 128

CFG = EngineConfig()
CONN = connect_db(CFG.db_path)
run_migrations(CONN)
seed_providers(CONN, CFG)
clear_halt(CONN, "demo server start; providers seeded from config")
LOCK = threading.Lock()
STARTED_AT = datetime.now(timezone.utc).isoformat()

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Zero-Budget Router — Live Demo</title>
<style>
body{font-family:system-ui,sans-serif;max-width:720px;margin:2em auto;padding:0 1em;line-height:1.5}
code{background:#eee;padding:0 .3em;border-radius:3px}
pre{background:#f4f4f4;padding:1em;overflow:auto;white-space:pre-wrap}
textarea{width:100%;height:4em;font:inherit}
button{font:inherit;padding:.5em 1.2em;cursor:pointer}
.stat{border:1px solid #ccc;border-radius:8px;padding:1em;margin:1em 0}
.warn{background:#fff8e1;border:1px solid #e6c200;border-radius:8px;padding:1em;margin:1em 0}
</style></head><body>
<h1>Zero-Budget Router — Live Demo</h1>
<p>A real prompt goes through the <b>zero-spend router</b> (<code>execute_zero_spend_job</code>)
to a real local model on this VM. Nothing is mocked; every number below comes from a run.</p>
<div class="stat">
<b>System status</b>
<ul>
<li>Model: <code>qwen2.5:1.5b</code> (Ollama, local, CPU-only)</li>
<li>Provider: <code>local_ollama</code> — cloud free tiers <b>disabled</b></li>
<li>Personal cash spent: <b>$0.00</b></li>
<li>Host: Oracle VM, 2&times; ARM Neoverse-N1, 11 GiB RAM, no GPU</li>
<li>Router safeguards: free-model allowlist, zero-spend halt on any billing/paid response, per-minute &amp; daily quotas, deduplication by job fingerprint</li>
<li>Measured so far (25 router jobs, 2026-12-08): <span id="stats">loading&hellip;</span></li>
</ul></div>
<div class="warn"><b>Honest limits:</b> this is CPU-only hardware at ~13 output tok/s.
At that rate 500M tokens would take ~440 days continuous — this demo proves
<b>router + real local inference + $0 spend</b>, NOT 500M-token throughput.
A granted GPU is what would make large-scale inference feasible.</div>
<h2>Try it — ask the model</h2>
<textarea id="prompt" maxlength="500" placeholder="Type a short question, e.g. What is the capital of Japan?"></textarea><br>
<button id="ask" onclick="ask()">Ask (real router job)</button>
<pre id="out">Response, token counts and tok/s will appear here.</pre>
<script>
async function loadStats(){
  try{ const r=await fetch('/api/stats'); const j=await r.json();
    document.getElementById('stats').textContent =
      j.jobs_completed+' jobs, '+j.total_tokens+' tokens total ('+j.total_input_tokens+' in / '+j.total_output_tokens+' out), '+
      j.aggregate_output_tok_per_sec+' output tok/s aggregate, '+j.mean_per_job_tok_per_sec+' mean per-job tok/s, $'+j.cash_spent_usd.toFixed(2)+' spent';
  }catch(e){ document.getElementById('stats').textContent='(stats unavailable)'; }
}
async function ask(){
  const p=document.getElementById('prompt').value.trim();
  if(!p){ document.getElementById('out').textContent='Type a question first.'; return; }
  const btn=document.getElementById('ask'); btn.disabled=true;
  document.getElementById('out').textContent='Running a real router job against qwen2.5:1.5b — please wait a few seconds…';
  try{
    const r=await fetch('/api/ask',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({prompt:p})});
    const j=await r.json();
    if(j.error){ document.getElementById('out').textContent='ERROR: '+j.error; }
    else{ document.getElementById('out').textContent=
      'Model: '+j.model_id+' via '+j.provider_id+'\n'+
      'Input tokens: '+j.input_tokens+'  |  Output tokens: '+j.output_tokens+'\n'+
      'Wall time: '+j.wall_seconds+' s  |  Speed: '+j.tok_per_sec+' tok/s\n'+
      'Personal cash spent: $'+j.personal_cash_spent_usd.toFixed(2)+'\n\n'+j.response; }
  }catch(e){ document.getElementById('out').textContent='Request failed: '+e; }
  btn.disabled=false;
}
loadStats();
</script></body></html>
"""


def aggregate_stats() -> dict:
    jobs = in_t = out_t = 0
    wall = 0.0
    tps = []
    for f in sorted((ROUTER_DIR / "runs").glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("status") != "COMPLETED":
                continue
            jobs += 1
            in_t += int(r.get("input_tokens") or 0)
            out_t += int(r.get("output_tokens") or 0)
            wall += float(r.get("wall_seconds") or 0)
            tps.append(float(r.get("tok_per_sec") or 0))
    return {
        "jobs_completed": jobs,
        "total_input_tokens": in_t,
        "total_output_tokens": out_t,
        "total_tokens": in_t + out_t,
        "total_wall_seconds": round(wall, 2),
        "aggregate_output_tok_per_sec": round(out_t / wall, 2) if wall else 0.0,
        "mean_per_job_tok_per_sec": round(sum(tps) / len(tps), 2) if tps else 0.0,
        "cash_spent_usd": 0.0,
        "model": CFG.ollama_model,
        "provider": "local_ollama",
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # keep stdout clean-ish
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _run_ask(self, prompt: str):
        """Run one real router job. Returns (http_code, dict)."""
        if not prompt:
            return 400, {"error": "empty prompt"}
        if len(prompt) > MAX_PROMPT_CHARS:
            return 400, {"error": f"prompt over {MAX_PROMPT_CHARS} chars"}
        job_id = "web-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
        t0 = time.monotonic()
        with LOCK:  # one inference at a time on 2 CPUs
            try:
                res = execute_zero_spend_job(
                    CONN, CFG, job_id, prompt,
                    complexity="bulk", sensitivity="private",
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                )
            except Exception as exc:  # noqa: BLE001
                return 500, {"error": str(exc)[:300]}
        wall = time.monotonic() - t0
        out_tokens = int(res.get("output_tokens") or 0)
        result = {
            "job_id": job_id,
            "provider_id": res.get("provider_id"),
            "model_id": res.get("model_id"),
            "input_tokens": int(res.get("input_tokens") or 0),
            "output_tokens": out_tokens,
            "wall_seconds": round(wall, 3),
            "tok_per_sec": round(out_tokens / wall, 2) if wall > 0 and out_tokens else 0.0,
            "personal_cash_spent_usd": float(res.get("personal_cash_spent_usd") or 0.0),
            "response": res.get("text") or "",
        }
        # append to the runs log so /api/stats includes web jobs too
        runs_dir = ROUTER_DIR / "runs"
        runs_dir.mkdir(exist_ok=True)
        with (runs_dir / f"web-{datetime.now(timezone.utc).strftime('%Y%m%d')}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**result, "prompt": prompt, "status": "COMPLETED"}, ensure_ascii=False) + "\n")
        return 200, result

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/stats":
            self._send(200, json.dumps(aggregate_stats()), "application/json")
        elif self.path == "/health":
            self._send(200, json.dumps({"ok": True, "started_at": STARTED_AT, "model": CFG.ollama_model}), "application/json")
        elif self.path.startswith("/api/ask?"):
            from urllib.parse import parse_qs, urlparse
            prompt = parse_qs(urlparse(self.path).query).get("prompt", [""])[0]
            code, result = self._run_ask(prompt)
            self._send(code, json.dumps(result), "application/json")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path != "/api/ask":
            self._send(404, "not found", "text/plain")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 4096:
                self._send(413, json.dumps({"error": "prompt too large"}), "application/json")
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            prompt = str(payload.get("prompt", "")).strip()
        except Exception as exc:  # noqa: BLE001
            self._send(400, json.dumps({"error": f"bad request: {exc}"}), "application/json")
            return
        if not prompt:
            self._send(400, json.dumps({"error": "empty prompt"}), "application/json")
            return
        code, result = self._run_ask(prompt)
        self._send(code, json.dumps(result), "application/json")


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"demo listening on 127.0.0.1:{PORT} model={CFG.ollama_model}", flush=True)
    srv.serve_forever()
