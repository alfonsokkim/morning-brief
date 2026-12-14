#!/usr/bin/env python3
"""Settings GUI for the LinkedIn job briefing scraper.

Serves a small local web page (http://localhost:8765) to edit config.json
(search queries, location, discipline filter, Sheets URL) and trigger runs.
Stdlib only. Launch with:  python3 settings_app.py  (or Settings.command)
"""

import json
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
SCRAPER = BASE / "scraper.py"
PORT = 8765

# Discipline presets: selecting one fills queries + include/exclude terms.
PRESETS = {
    "Software / Tech": {
        "keyword_queries": [
            "software intern", "software engineering internship",
            "developer intern", "technology summer intern",
            "computer science internship", "machine learning intern",
            "graduate software engineer", "graduate developer",
            "technology graduate program", "junior software engineer",
        ],
        "include_terms": (
            r"software|developer|program(?:mer|ming)|devops|\bdata\b|technolog|computer|"
            r"machine learning|artificial intelligence|\bAI\b|\bML\b|cyber|cloud|"
            r"full[ -]?stack|front[ -]?end|back[ -]?end|\bweb\b|\bapp\b|mobile|\bIT\b|"
            r"information (?:technology|systems)|digital|coding|java|python"
        ),
        "exclude_terms": (
            r"mechanical|electrical|civil|chemical|structural|mining|geotech|metallurg|"
            r"environmental|hydraul|piping|hvac|construction|surveyor|estimat|renewable|"
            r"sustainab|mechatronic|aerospace|maritime|naval|process engineer|"
            r"project engineer|site engineer|\bsales\b|business development|"
            r"account (?:executive|manager)|marketing|customer success|recruiter"
        ),
    },
    "Mechanical": {
        "keyword_queries": [
            "mechanical engineer intern", "mechanical engineering internship",
            "mechatronics intern", "manufacturing engineering intern",
            "engineering vacation program",
        ],
        "include_terms": (
            r"mechanical|mechatronic|manufactur|automotive|aerospace|thermal|"
            r"HVAC|CAD|solidworks|maintenance engineer|plant engineer"
        ),
        "exclude_terms": r"software|developer|civil|chemical",
    },
    "Electrical": {
        "keyword_queries": [
            "electrical engineer intern", "electrical engineering internship",
            "power engineering intern", "electronics intern",
            "engineering vacation program",
        ],
        "include_terms": (
            r"electrical|electronic|power system|energy|renewable|grid|"
            r"embedded|circuit|instrumentation|control system"
        ),
        "exclude_terms": r"software developer|civil|chemical",
    },
    "Civil / Structural": {
        "keyword_queries": [
            "civil engineer intern", "civil engineering internship",
            "structural engineering intern", "site engineer intern",
            "engineering vacation program",
        ],
        "include_terms": (
            r"civil|structural|geotech|construction|infrastructure|transport|"
            r"water|highways|rail|site engineer|project engineer"
        ),
        "exclude_terms": r"software|developer|electrical|chemical|mechanical",
    },
    "No filter (everything)": {
        "keyword_queries": ["engineer intern", "engineering internship"],
        "include_terms": "",
        "exclude_terms": "",
    },
}

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Job Briefing Settings</title>
<style>
  :root {
    --bg: #f8f9fb; --card: #ffffff; --border: #e5e8ee;
    --ink: #16213a; --ink-2: #47536b; --muted: #8a94a6;
    --btn-bg: #16213a; --btn-ink: #ffffff; --ok: #1e6b43;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #11151d; --card: #1a202c; --border: #2b3342;
      --ink: #e8ebf2; --ink-2: #aab3c5; --muted: #77808f;
      --btn-bg: #e8ebf2; --btn-ink: #16213a; --ok: #7fd0a2;
    }
  }
  * { box-sizing: border-box; margin: 0; }
  body { background: var(--bg); color: var(--ink);
         font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         padding: 40px 20px; }
  .wrap { max-width: 660px; margin: 0 auto; }
  h1 { font-family: Georgia, serif; font-size: 28px; margin-bottom: 4px; }
  .sub { color: var(--muted); margin-bottom: 24px; font-size: 14px; }
  label { display: block; font-weight: 600; font-size: 13.5px; margin: 18px 0 6px; }
  label small { font-weight: 400; color: var(--muted); }
  input, textarea, select {
    width: 100%; background: var(--card); color: var(--ink);
    border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; font: inherit; font-size: 14px;
  }
  textarea { resize: vertical; }
  .btns { display: flex; gap: 10px; margin-top: 26px; }
  button {
    background: var(--btn-bg); color: var(--btn-ink); border: none;
    border-radius: 9px; padding: 11px 20px; font: inherit;
    font-weight: 600; font-size: 14px; cursor: pointer;
  }
  button.ghost { background: transparent; color: var(--ink); border: 1px solid var(--border); }
  #status { margin-top: 16px; font-size: 14px; color: var(--ok); min-height: 20px; }
  .hint { font-size: 13px; color: var(--muted); margin-top: 8px; line-height: 1.5; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Job Briefing Settings</h1>
  <div class="sub">Saved to config.json &middot; the daily 8&thinsp;AM run picks up changes automatically</div>

  <label>Discipline preset <small>- fills the fields below, then tweak freely</small></label>
  <select id="preset"><option value="">Custom (current settings)</option></select>
  <div class="hint">Discipline not listed here? Take a screenshot of this page and ask an
  AI to write you a custom preset (search queries plus the include/exclude terms),
  then paste it in and tweak as needed.</div>

  <label>Search queries <small>- one per line, results are merged</small></label>
  <textarea id="queries" rows="6"></textarea>

  <label>Location</label>
  <input id="location">

  <label>Keep only jobs matching <small>(regex on title/description; empty = keep all)</small></label>
  <textarea id="include" rows="3"></textarea>

  <label>Always drop titles matching <small>(regex)</small></label>
  <textarea id="exclude" rows="3"></textarea>

  <label>Drop companies matching <small>(regex on company name, e.g. recruiters; empty = keep all)</small></label>
  <textarea id="companies" rows="3"></textarea>

  <label>Drop listings whose description mentions <small>(regex red flags; empty = no check)</small></label>
  <textarea id="redflags" rows="3"></textarea>

  <label>Drop seniority levels in the title <small>(regex; empty = keep all levels)</small></label>
  <textarea id="levels" rows="2"></textarea>

  <label>Google Sheets webhook URL <small>(empty = no sheet sync)</small></label>
  <input id="sheets">

  <label style="display:flex;align-items:center;gap:8px;margin-top:16px">
    <input type="checkbox" id="emailchk" style="width:auto">
    Email me the morning briefing (top 10 picks, sent via the webhook)
  </label>

  <div class="btns">
    <button onclick="save(false)">Save</button>
    <button onclick="save(true)">Save &amp; Run Now</button>
    <button class="ghost" onclick="quit()">Close</button>
  </div>
  <div id="status"></div>
</div>
<script>
const PRESETS = __PRESETS__;
const CFG = __CFG__;
const $ = id => document.getElementById(id);
for (const name of Object.keys(PRESETS)) {
  const o = document.createElement("option");
  o.value = name; o.textContent = name;
  $("preset").appendChild(o);
}
function fill(cfg) {
  $("queries").value = cfg.keyword_queries.join("\\n");
  if ("location" in cfg) $("location").value = cfg.location;
  $("include").value = cfg.include_terms;
  $("exclude").value = cfg.exclude_terms;
  if ("exclude_companies" in cfg) $("companies").value = cfg.exclude_companies;
  if ("red_flag_terms" in cfg) $("redflags").value = cfg.red_flag_terms;
  if ("exclude_levels" in cfg) $("levels").value = cfg.exclude_levels;
  if ("sheets_webhook_url" in cfg) $("sheets").value = cfg.sheets_webhook_url;
  if ("email_briefing" in cfg) $("emailchk").checked = cfg.email_briefing !== false;
}
fill(CFG);
$("preset").addEventListener("change", e => {
  if (e.target.value) fill(PRESETS[e.target.value]);
});
async function save(run) {
  const cfg = {
    keyword_queries: $("queries").value.split("\\n").map(s => s.trim()).filter(Boolean),
    location: $("location").value.trim(),
    include_terms: $("include").value.trim(),
    exclude_terms: $("exclude").value.trim(),
    exclude_companies: $("companies").value.trim(),
    red_flag_terms: $("redflags").value.trim(),
    exclude_levels: $("levels").value.trim(),
    sheets_webhook_url: $("sheets").value.trim(),
    email_briefing: $("emailchk").checked,
  };
  if (!cfg.keyword_queries.length) { $("status").textContent = "At least one query needed."; return; }
  const r = await fetch(run ? "/save-run" : "/save", {method: "POST", body: JSON.stringify(cfg)});
  $("status").textContent = await r.text();
}
async function quit() {
  await fetch("/quit", {method: "POST"}).catch(() => {});
  document.body.innerHTML = "<div class='wrap'><h1>Closed</h1><div class='sub'>You can close this tab.</div></div>";
}
</script>
</body>
</html>
"""


def load_config():
    from scraper import BASE_DEFAULTS  # one source of truth for defaults
    cfg = dict(BASE_DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


class Handler(BaseHTTPRequestHandler):
    def _send(self, text, ctype="text/plain"):
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/":
            self.send_error(404)
            return
        page = (PAGE
                .replace("__PRESETS__", json.dumps(PRESETS))
                .replace("__CFG__", json.dumps(load_config())))
        self._send(page, "text/html")

    def do_POST(self):
        if self.path == "/quit":
            self._send("bye")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        length = int(self.headers.get("Content-Length", 0))
        cfg = json.loads(self.rfile.read(length))
        # keep keys this page doesn't edit (e.g. the applier settings)
        current = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
        cfg = {**current, **cfg}
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")
        if self.path == "/save-run":
            with open(BASE / "data" / "run.log", "a") as logf:
                subprocess.Popen([sys.executable, str(SCRAPER)],
                                 stdout=logf, stderr=subprocess.STDOUT)
            self._send("Saved - scraper running in the background (takes a few "
                       "minutes). Progress: data/run.log")
        else:
            self._send("Saved. The next run will use these settings.")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    url = f"http://localhost:{PORT}"
    try:
        server = HTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Settings page is already running - opening {url}")
        webbrowser.open(url)
        sys.exit(0)
    print(f"Settings: {url}  (Ctrl+C or the Close button to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
