#!/usr/bin/env python3
"""Application drafter for Morning Brief.

Takes listings the scraper found, has an Aside browser agent open each
application form and draft an answer to every question (without submitting),
and stores the questions and answers locally so they can be reviewed and
edited in the dashboard (dashboard.py) days later. When a listing is approved
in the dashboard, an Aside agent signs in, fills the form with the approved
answers and submits it. A daily inbox scan moves each application along
(assessment, interview, offer, rejected).

Everything personal lives in private/ (gitignored): your profile, voice
profile, resume, account login and the applications database.

Usage:
  python3 applier.py init               create private/ with template files
  python3 applier.py draft <job-id>...  queue listings from data/history.json
  python3 applier.py work               process the queue (drafts, submits, inbox)
  python3 applier.py check-email        queue an inbox scan and process it
  python3 applier.py fold-voice         fold your recent edits into voice.md

Stdlib only.
"""

import json
import os
import re
import secrets
import shutil
import sqlite3
import string
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
PRIVATE = BASE / "private"
DB_PATH = PRIVATE / "applications.db"
ACCOUNT_PATH = PRIVATE / "account.json"
PROFILE_PATH = PRIVATE / "profile.md"
PREFS_PATH = PRIVATE / "preferences.md"
VOICE_PATH = PRIVATE / "voice.md"
KNOWN_PATH = PRIVATE / "known_answers.json"
RESUME_PATH = PRIVATE / "resume.pdf"
LOCK_PATH = PRIVATE / "worker.lock"
LOG_PATH = PRIVATE / "applier.log"
HISTORY_PATH = BASE / "data" / "history.json"

# statuses, in the order an application moves through them
PIPELINE = ["new", "queued", "drafting", "drafted", "submit_queued", "submitting",
            "applied", "assessment", "interview", "offer"]
SIDE = ["draft_failed", "submit_failed", "closed", "rejected", "skipped"]
RANK = {s: i for i, s in enumerate(PIPELINE)}

FOLD_EVERY = 3        # fold edits into voice.md after this many new ones
DRAFT_TIMEOUT = "40m"
SUBMIT_TIMEOUT = "40m"
EMAIL_TIMEOUT = "20m"


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        PRIVATE.mkdir(exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def now():
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- config

def load_cfg():
    cfg = {}
    p = BASE / "config.json"
    if p.exists():
        cfg = json.loads(p.read_text())
    return cfg


def aside_account():
    # which Aside account/profile drives the browser (u0, u3, u3:<profile>...)
    return load_cfg().get("aside_account", "")


def find_bin(name):
    found = shutil.which(name)
    if found:
        return found
    for d in ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.aside/bin"):
        p = Path(d).expanduser() / name
        if p.exists():
            return str(p)
    return name


def read(path, default=""):
    return path.read_text() if path.exists() else default


def load_account():
    if ACCOUNT_PATH.exists():
        return json.loads(ACCOUNT_PATH.read_text())
    return {"email": "", "password": ""}


def make_password():
    # meets the usual ATS rules: upper, lower, digit, symbol, 16 chars
    alphabet = string.ascii_letters + string.digits
    core = "".join(secrets.choice(alphabet) for _ in range(12))
    return (secrets.choice(string.ascii_uppercase) + secrets.choice(string.ascii_lowercase)
            + secrets.choice(string.digits) + "!" + core)


def load_known():
    if KNOWN_PATH.exists():
        return json.loads(KNOWN_PATH.read_text())
    return {}


def remember_answer(question, answer):
    known = load_known()
    known[question.strip()] = answer.strip()
    KNOWN_PATH.write_text(json.dumps(known, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
  id TEXT PRIMARY KEY, company TEXT, title TEXT, location TEXT, url TEXT,
  posted TEXT, status TEXT, apply_url TEXT, apply_type TEXT, ats TEXT,
  account TEXT, notes TEXT, confirmation TEXT, error TEXT, session TEXT,
  created_at TEXT, updated_at TEXT, drafted_at TEXT, applied_at TEXT
);
CREATE TABLE IF NOT EXISTS questions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, app_id TEXT, idx INTEGER,
  question TEXT, qtype TEXT, options TEXT, required INTEGER,
  answer TEXT, draft_answer TEXT, needs_input INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS edits (
  id INTEGER PRIMARY KEY AUTOINCREMENT, app_id TEXT, company TEXT,
  question TEXT, before TEXT, after TEXT, at TEXT, folded INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, app_id TEXT, at TEXT, kind TEXT, text TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def db():
    PRIVATE.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def meta_get(con, key, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))
    con.commit()


def add_event(con, app_id, kind, text):
    con.execute("INSERT INTO events(app_id, at, kind, text) VALUES(?,?,?,?)",
                (app_id, now(), kind, text))
    con.commit()


def set_status(con, app_id, status, **fields):
    fields["status"] = status
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    con.execute(f"UPDATE apps SET {cols} WHERE id=?", (*fields.values(), app_id))
    con.commit()


def get_app(con, app_id):
    row = con.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
    return dict(row) if row else None


def get_questions(con, app_id):
    rows = con.execute("SELECT * FROM questions WHERE app_id=? ORDER BY idx", (app_id,))
    out = []
    for r in rows:
        q = dict(r)
        q["options"] = json.loads(q["options"] or "[]")
        out.append(q)
    return out


def history_jobs():
    if HISTORY_PATH.exists():
        return json.loads(HISTORY_PATH.read_text()).get("jobs", {})
    return {}


def enqueue(con, job, status="queued"):
    """Add a scraped listing to the drafting queue (no-op if already tracked
    and past the drafting stage)."""
    row = get_app(con, job["id"])
    if row and row["status"] not in ("new", "draft_failed", "closed", "skipped"):
        return False
    t = now()
    con.execute(
        "INSERT OR REPLACE INTO apps(id, company, title, location, url, posted, status,"
        " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (job["id"], job.get("company", ""), job.get("title", ""), job.get("location", ""),
         job.get("url", ""), job.get("posted", ""), status,
         (row or {}).get("created_at") or t, t))
    con.commit()
    add_event(con, job["id"], "queued", "Queued for drafting")
    return True


# ---------------------------------------------------------------- aside

def extract_json(text):
    """Last ```json block in an agent answer, else the outermost {...}."""
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    for cand in reversed(blocks):
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            continue
    s, e = (text or "").find("{"), (text or "").rfind("}")
    if s != -1 and e > s:
        try:
            return json.loads(text[s:e + 1])
        except json.JSONDecodeError:
            pass
    return None


def run_aside(prompt, title, timeout, files=False):
    cmd = [find_bin("aside"), "exec", "--agent", "other", "--title", title,
           "--json", "--timeout", timeout]
    if aside_account():
        cmd += ["--account", aside_account()]
    if files:
        cmd += ["--permission", "full-access"]  # needed to upload the resume
    cmd.append(prompt)
    log(f"aside: {title}")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=3 * 3600)
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "answer": "", "error": "aside did not return", "session": {}}
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"outcome": "failed", "answer": p.stdout[-2000:],
                "error": (p.stderr or "")[-1500:] or f"exit {p.returncode}", "session": {}}


def context_block(include_voice=True):
    acct = load_account()
    known = load_known()
    parts = [
        "=== Candidate profile (the ONLY source of facts) ===\n" + read(PROFILE_PATH),
        "=== What he is looking for ===\n" + read(PREFS_PATH),
    ]
    if known:
        parts.append("=== Answers he has given before (reuse when the same question comes up) ===\n"
                     + "\n".join(f"- {q}: {a}" for q, a in known.items()))
    if include_voice:
        parts.append("=== Voice profile for anything written (cover letters, why-us, short answers) ===\n"
                     + read(VOICE_PATH))
        with db() as con:
            rows = con.execute("SELECT * FROM edits ORDER BY id DESC LIMIT 8").fetchall()
        if rows:
            parts.append("=== His most recent corrections to drafted answers (match this style) ===\n"
                         + "\n\n".join(f"Q: {r['question']}\nDRAFT: {r['before']}\nHIS VERSION: {r['after']}"
                                       for r in rows))
    parts.append(f"=== Application account ===\nEmail: {acct['email']}\nPassword: {acct['password']}\n"
                 f"Resume file to upload: {RESUME_PATH}")
    return "\n\n".join(parts)


DRAFT_PROMPT = """Draft a job application for the candidate below. DO NOT SUBMIT ANYTHING.

Job: {title} at {company} ({location})
LinkedIn listing: {url}

1. Open the listing. Find how to apply: LinkedIn "Easy Apply", or the "Apply" button that leads to the company's own careers site or applicant tracking system. If the listing says it is no longer accepting applications, stop and report status "closed".
2. Work through the application form page by page. If the site needs an account before you can see the questions, sign in with the application account below, or create one with that email and password if none exists. If it needs email verification, open Gmail for that email in this browser, find the verification email and complete it. If a step needs a resume to continue, upload the resume file below.
3. Record every question on every page: free text, dropdowns, radio buttons, checkboxes, dates, file uploads and screening questions. You may fill fields in to reach the next page, but NEVER click the final Submit / Send application button. Stop at the review page. Do not log out.
4. Draft an answer for every question:
   - Use ONLY facts from the candidate profile and his previous answers. Never invent experience, grades, dates, visa status, salary or numbers. If the profile does not cover it, leave the answer empty and set needs_input to true.
   - For dropdown, radio and checkbox questions, the answer must be exactly one of the options (checkboxes: options separated by "; ").
   - For written answers, write in his voice using the voice profile, specific to this company. Look at the listing and the company's site for what they actually do.
   - Diversity and equal opportunity questions: use the profile's stated answers, otherwise "Prefer not to say" if it is offered.
   - File uploads: answer with the file you would attach (e.g. "resume.pdf").

Finish with a short summary, then one ```json block exactly like this:
{{"status": "drafted" | "closed" | "blocked",
  "apply_url": "URL of the first page of the application form",
  "apply_type": "easy_apply" | "external",
  "ats": "LinkedIn | Workday | Greenhouse | Lever | SmartRecruiters | other",
  "account": "created" | "existing" | "none",
  "questions": [{{"question": "...", "type": "text | textarea | select | radio | checkbox | date | number | file",
                 "options": ["..."], "required": true, "answer": "...", "needs_input": false,
                 "note": "where the answer came from, or what is missing"}}],
  "notes": "anything he should know: deadline, extra documents, captcha, why it was blocked"}}

{context}
"""

SUBMIT_PROMPT = """Submit this job application. The candidate has reviewed the answers below and approved submitting it.

Job: {title} at {company} ({location})
LinkedIn listing: {url}
Application form: {apply_url}

1. Open the application form (or the listing's apply button if the form link no longer works). Sign in with the application account below, or create the account if it does not exist. If it needs email verification, open Gmail for that email in this browser and complete it.
2. Fill in every question using EXACTLY the approved answers below, matching by question wording. Upload the resume file wherever a resume or CV is asked for.
3. If a question appears that is not in the approved list, answer it from the candidate profile. If it is REQUIRED and the profile cannot answer it truthfully, STOP without submitting and report it with status "needs_input".
4. Check every page, then click the final Submit button and wait for the confirmation page or message.

Finish with a short summary, then one ```json block exactly like this:
{{"status": "applied" | "needs_input" | "failed",
  "confirmation": "the confirmation text or reference number shown",
  "new_questions": [{{"question": "...", "answer": "...", "needs_input": false}}],
  "notes": "anything he should know"}}

Approved answers:
{answers}

{context}
"""

EMAIL_PROMPT = """READ-ONLY task. Do not send, reply, delete, archive, label or move anything. If you open an unread email, mark it as unread again afterwards.

In Gmail for {email} (open in this browser), look at every email received on or after {since}.
Find emails about job applications to any of these companies (also emails from their hiring systems such as Workday, Greenhouse, Lever, SmartRecruiters, HackerRank or Codility that are about one of them):
{companies}

Ignore account verification codes and marketing newsletters.

For each relevant email, report the company exactly as written in the list above, the role if mentioned, the date received (YYYY-MM-DD), the subject, and a kind:
- "received": confirmation that the application was received
- "assessment": an online test, coding challenge or recorded video interview
- "interview": an invitation to (or scheduling of) a live interview
- "offer": a job offer
- "rejected": not progressing / unsuccessful
- "other": anything else relevant
plus a one sentence summary and any deadline.

Finish with one ```json block exactly like this:
{{"updates": [{{"company": "...", "role": "...", "date": "YYYY-MM-DD", "subject": "...",
               "kind": "received", "summary": "...", "deadline": ""}}]}}
"""


# ---------------------------------------------------------------- tasks

def do_draft(con, app):
    set_status(con, app["id"], "drafting", error="")
    res = run_aside(DRAFT_PROMPT.format(context=context_block(), **app),
                    f"Draft application: {app['company']} - {app['title']}"[:80],
                    DRAFT_TIMEOUT, files=True)
    sid = (res.get("session") or {}).get("id", "")
    data = extract_json(res.get("answer", ""))
    if res.get("outcome") != "completed" or not data:
        set_status(con, app["id"], "draft_failed", session=sid,
                   error=(res.get("error") or "No structured answer") + "\n" + (res.get("answer") or "")[-800:])
        add_event(con, app["id"], "error", "Drafting failed")
        return
    if data.get("status") == "closed":
        set_status(con, app["id"], "closed", session=sid, notes=data.get("notes", ""))
        add_event(con, app["id"], "closed", "Listing no longer accepting applications")
        return
    con.execute("DELETE FROM questions WHERE app_id=?", (app["id"],))
    for i, q in enumerate(data.get("questions") or []):
        ans = str(q.get("answer") or "")
        con.execute(
            "INSERT INTO questions(app_id, idx, question, qtype, options, required, answer,"
            " draft_answer, needs_input, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (app["id"], i, q.get("question", ""), q.get("type", "text"),
             json.dumps(q.get("options") or []), int(bool(q.get("required"))), ans, ans,
             int(bool(q.get("needs_input")) or (bool(q.get("required")) and not ans)),
             q.get("note", "")))
    status = "drafted" if data.get("status") != "blocked" else "draft_failed"
    set_status(con, app["id"], status, session=sid, apply_url=data.get("apply_url", ""),
               apply_type=data.get("apply_type", ""), ats=data.get("ats", ""),
               account=data.get("account", ""), notes=data.get("notes", ""),
               drafted_at=now(), error="" if status == "drafted" else data.get("notes", ""))
    n = len(data.get("questions") or [])
    add_event(con, app["id"], status, f"Drafted {n} answers" if status == "drafted" else "Blocked: " + data.get("notes", ""))


def do_submit(con, app):
    set_status(con, app["id"], "submitting", error="")
    answers = [{"question": q["question"], "answer": q["answer"]} for q in get_questions(con, app["id"])]
    fmt = dict(app, apply_url=app.get("apply_url") or app["url"])
    res = run_aside(SUBMIT_PROMPT.format(answers=json.dumps(answers, indent=1, ensure_ascii=False),
                                         context=context_block(), **fmt),
                    f"Submit application: {app['company']} - {app['title']}"[:80],
                    SUBMIT_TIMEOUT, files=True)
    sid = (res.get("session") or {}).get("id", "")
    data = extract_json(res.get("answer", "")) or {}
    if res.get("outcome") == "completed" and data.get("status") == "applied":
        set_status(con, app["id"], "applied", session=sid, applied_at=now(),
                   confirmation=data.get("confirmation", ""), notes=data.get("notes", "") or app.get("notes", ""))
        add_event(con, app["id"], "applied", "Submitted. " + data.get("confirmation", ""))
    else:
        for q in data.get("new_questions") or []:
            idx = con.execute("SELECT COALESCE(MAX(idx), -1) + 1 FROM questions WHERE app_id=?",
                              (app["id"],)).fetchone()[0]
            con.execute("INSERT INTO questions(app_id, idx, question, qtype, options, required, answer,"
                        " draft_answer, needs_input, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (app["id"], idx, q.get("question", ""), "text", "[]", 1, q.get("answer", ""),
                         q.get("answer", ""), int(bool(q.get("needs_input"))), "New at submit time"))
        con.commit()
        why = data.get("notes") or res.get("error") or "No structured answer"
        set_status(con, app["id"], "submit_failed", session=sid, error=why)
        add_event(con, app["id"], "error", "Submit did not finish: " + why)


def do_check_email(con):
    apps = [dict(r) for r in con.execute(
        "SELECT * FROM apps WHERE status IN ('applied','assessment','interview','submitting','drafted','submit_failed')")]
    if not apps:
        log("Inbox check: no active applications to look for")
        meta_set(con, "last_email_check", str(date.today()))
        return
    since = meta_get(con, "last_email_check") or str(date.today() - timedelta(days=14))
    companies = "\n".join(sorted({f"- {a['company']} ({a['title']})" for a in apps}))
    res = run_aside(EMAIL_PROMPT.format(email=load_account()["email"], since=since, companies=companies),
                    "Check inbox for application updates", EMAIL_TIMEOUT)
    data = extract_json(res.get("answer", ""))
    if res.get("outcome") != "completed" or data is None:
        log(f"Inbox check failed: {res.get('error')}")
        return
    kind_to_status = {"received": "applied", "assessment": "assessment",
                      "interview": "interview", "offer": "offer", "rejected": "rejected"}
    for u in data.get("updates") or []:
        app = match_app(apps, u.get("company", ""), u.get("role", ""))
        if not app:
            continue
        text = f"{u.get('date', '')} {u.get('subject', '')}: {u.get('summary', '')}"
        if u.get("deadline"):
            text += f" (deadline {u['deadline']})"
        add_event(con, app["id"], "email", text.strip())
        new = kind_to_status.get(u.get("kind"))
        cur = get_app(con, app["id"])["status"]
        if new == "rejected" and cur != "offer":
            set_status(con, app["id"], "rejected")
        elif new and new in RANK and RANK.get(cur, 0) < RANK[new]:
            set_status(con, app["id"], new, **({"applied_at": now()} if new == "applied" else {}))
    meta_set(con, "last_email_check", str(date.today()))
    log(f"Inbox check: {len(data.get('updates') or [])} updates")


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def match_app(apps, company, role):
    c = norm(company)
    same = [a for a in apps if norm(a["company"]) == c] or \
           [a for a in apps if c and (c in norm(a["company"]) or norm(a["company"]) in c)]
    if len(same) > 1 and role:
        r = set(norm(role).split())
        same.sort(key=lambda a: -len(r & set(norm(a["title"]).split())))
    return same[0] if same else None


# ---------------------------------------------------------------- voice

FOLD_PROMPT = """Below is a voice profile describing how a job applicant writes his application answers, followed by edits he made to answers an assistant drafted for him. Update the profile so future drafts need fewer edits.

Rules: keep everything in the profile that the edits don't contradict. Add or sharpen rules for patterns the edits show (word choice, length, tone, structure, things he removes or adds). Only record how he writes, never facts about a specific company. Keep it concise, as markdown bullet points under the existing headings. Never use em dashes. Output ONLY the full updated profile, nothing else.

=== Current profile ===
{voice}

=== Edits (draft, then his version) ===
{edits}
"""


def fold_voice(force=False):
    with db() as con:
        rows = con.execute("SELECT * FROM edits WHERE folded=0 ORDER BY id").fetchall()
        if not rows or (len(rows) < FOLD_EVERY and not force):
            return False
        edits = "\n\n".join(f"Q: {r['question']}\nDRAFT: {r['before']}\nHIS VERSION: {r['after']}" for r in rows)
        prompt = FOLD_PROMPT.format(voice=read(VOICE_PATH), edits=edits)
        try:
            p = subprocess.run([find_bin("claude"), "-p", "--tools", ""], input=prompt, capture_output=True,
                               text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f"Voice fold failed: {e}")
            return False
        out = (p.stdout or "").strip().replace("—", ", ")
        if p.returncode != 0 or len(out) < 200:
            log(f"Voice fold failed: {p.stderr[-500:]}")
            return False
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (PRIVATE / "voice-history").mkdir(exist_ok=True)
        if VOICE_PATH.exists():
            shutil.copy(VOICE_PATH, PRIVATE / "voice-history" / f"voice-{stamp}.md")
        VOICE_PATH.write_text(out + "\n")
        con.execute(f"UPDATE edits SET folded=1 WHERE id IN ({','.join(str(r['id']) for r in rows)})")
        con.commit()
        log(f"Voice profile updated from {len(rows)} edits")
        return True


def save_answer(app_id, qid, answer):
    """Store an edited answer; learn from it."""
    with db() as con:
        q = con.execute("SELECT * FROM questions WHERE id=? AND app_id=?", (qid, app_id)).fetchone()
        if not q:
            return False
        con.execute("UPDATE questions SET answer=?, needs_input=? WHERE id=?",
                    (answer, int(bool(q["required"]) and not answer.strip()), qid))
        con.commit()
        prev = q["answer"] or ""
        if answer.strip() == prev.strip():
            return True
        app = get_app(con, app_id)
        long_form = q["qtype"] in ("textarea", "text") and len(answer) > 60
        if long_form and prev.strip():
            # written answer rewritten: a voice lesson (prev = what was there before)
            con.execute("INSERT INTO edits(app_id, company, question, before, after, at) VALUES(?,?,?,?,?,?)",
                        (app_id, app["company"], q["question"], prev, answer, now()))
            con.commit()
        elif answer.strip() and (q["needs_input"] or not long_form):
            # a fact he filled in or corrected: reuse it on future forms
            remember_answer(q["question"], answer)
    return True


# ---------------------------------------------------------------- worker

def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def worker_running():
    try:
        return pid_alive(int(LOCK_PATH.read_text().strip()))
    except (OSError, ValueError):
        return False


def work():
    """Process the queue until empty. Only one worker runs at a time."""
    PRIVATE.mkdir(exist_ok=True)
    if worker_running():
        log("Worker already running")
        return
    LOCK_PATH.write_text(str(os.getpid()))
    try:
        with db() as con:
            # anything left mid-flight by a crash goes back in the queue
            con.execute("UPDATE apps SET status='queued' WHERE status='drafting'")
            con.execute("UPDATE apps SET status='submit_failed', error='Interrupted while submitting. "
                        "Check the site before retrying.' WHERE status='submitting'")
            con.commit()
            while True:
                row = con.execute("SELECT * FROM apps WHERE status='submit_queued' ORDER BY updated_at LIMIT 1").fetchone() \
                    or con.execute("SELECT * FROM apps WHERE status='queued' ORDER BY updated_at LIMIT 1").fetchone()
                if row:
                    app = dict(row)
                    try:
                        (do_submit if app["status"] == "submit_queued" else do_draft)(con, app)
                    except Exception as e:  # keep going with the rest of the queue
                        failed = "submit_failed" if app["status"] == "submit_queued" else "draft_failed"
                        set_status(con, app["id"], failed, error=f"{type(e).__name__}: {e}")
                        log(f"Task failed for {app['id']}: {e}")
                    continue
                if meta_get(con, "email_check_requested") == "1":
                    meta_set(con, "email_check_requested", "0")
                    do_check_email(con)
                    continue
                break
        fold_voice()
    finally:
        try:
            LOCK_PATH.unlink()
        except OSError:
            pass


def spawn_worker():
    """Start a detached worker unless one is already running."""
    if worker_running():
        return
    PRIVATE.mkdir(exist_ok=True)
    with open(LOG_PATH, "a") as logf:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "work"],
                         stdout=logf, stderr=subprocess.STDOUT, start_new_session=True, cwd=BASE)


def after_scrape(picks, check_email=False):
    """Called by scraper.py at the end of each run (blocking)."""
    if not PROFILE_PATH.exists():
        log("Applier: private/profile.md missing, run 'python3 applier.py init' first")
        return
    with db() as con:
        added = sum(enqueue(con, j) for j in picks)
        if check_email:
            meta_set(con, "email_check_requested", "1")
    log(f"Applier: queued {added} new listings for drafting")
    work()


# ---------------------------------------------------------------- init

PROFILE_TEMPLATE = """# Candidate profile

Facts the drafting agent may use. Anything not written here is treated as
unknown and gets flagged for you instead of guessed. Write UNKNOWN to force a
question to be flagged.

## Basics
- Full name:
- Preferred name:
- Email (applications):
- Phone:
- Location:
- LinkedIn:
- GitHub:
- Portfolio:

## Work rights
- Citizenship / visa:
- Needs sponsorship:

## Education
- University, degree, expected graduation:
- WAM / GPA:

## Experience
(paste your resume here, or the parts you want used)

## Standard answers
- Earliest start date:
- Notice period:
- Salary expectation:
- Willing to relocate:
- Gender / pronouns / Indigenous status / disability / veteran: Prefer not to say
- How did you hear about us: LinkedIn
"""

PREFS_TEMPLATE = """# What I'm looking for

- Roles:
- Areas I'm interested in:
- Locations:
- Company types I like:
- Things to avoid:
"""

VOICE_TEMPLATE = """# Voice profile for application answers

## Tone
- Plain and specific. States what he built and what it did, without selling adjectives.

## Structure
- Short paragraphs, one idea each.

## Never
- No em dashes.
"""


def init():
    PRIVATE.mkdir(exist_ok=True)
    for path, text in ((PROFILE_PATH, PROFILE_TEMPLATE), (PREFS_PATH, PREFS_TEMPLATE),
                       (VOICE_PATH, VOICE_TEMPLATE)):
        if not path.exists():
            path.write_text(text)
            print(f"created {path.relative_to(BASE)}")
    if not ACCOUNT_PATH.exists():
        ACCOUNT_PATH.write_text(json.dumps({"email": "", "password": make_password()}, indent=2) + "\n")
        print(f"created {ACCOUNT_PATH.relative_to(BASE)} (add your email; a password was generated)")
    db().close()
    if not RESUME_PATH.exists():
        print(f"put your resume at {RESUME_PATH.relative_to(BASE)}")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "init":
        init()
    elif cmd == "work":
        work()
    elif cmd == "draft":
        jobs = history_jobs()
        with db() as con:
            for jid in argv[2:]:
                if jid in jobs:
                    enqueue(con, jobs[jid])
                else:
                    print(f"{jid}: not in data/history.json")
        work()
    elif cmd == "check-email":
        with db() as con:
            meta_set(con, "email_check_requested", "1")
        work()
    elif cmd == "fold-voice":
        print("updated" if fold_voice(force=True) else "nothing to fold")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
