#!/usr/bin/env python3
"""Daily LinkedIn job briefing.

Scrapes LinkedIn's public guest jobs endpoint for new postings matching
KEYWORDS, dedupes against data/history.json, checks tracked jobs for expiry,
and writes: briefings/YYYY-MM-DD.md, active-listings.md, full-history.md.

Stdlib only - no pip dependencies.
"""

import html
import http.client
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

# ---------------------------------------------------------------- config

BASE_DEFAULTS = {
    # guest search is plain keyword match (not LinkedIn's semantic search),
    # so run several queries and merge results to widen the net
    "keyword_queries": [
        "software intern",
        "software engineering internship",
        "developer intern",
        "technology summer intern",
        "computer science internship",
        "machine learning intern",
        "graduate software engineer",
        "graduate developer",
        "technology graduate program",
        "junior software engineer",
    ],
    "location": "Australia",  # empty means no location filter
    # Discipline filter. Titles matching exclude_terms are dropped outright;
    # generic titles (e.g. "Engineering Intern") are kept only if the title or
    # the fetched job description matches include_terms. Empty = keep everything.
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
    # Company filter: listings whose company name matches are dropped. Aimed at
    # recruitment agencies and anonymous postings. Empty = keep every company.
    "exclude_companies": (
        r"recruit|staffing|talent|\bpeople\b|personnel|workforce|placement|"
        r"\bhays\b|randstad|robert half|michael page|page personnel|"
        r"hudson (?:global|recruitment|rpo)|adecco|manpower|chandler macleod|"
        r"peoplebank|finite (?:it|recruitment)|davidson (?:recruitment|wa)|"
        r"talent ?international|\bgreythorn\b|\blorien\b|hamilton james|"
        r"confidential|stealth|undisclosed|^\(unknown company\)$|"
        r"alignerr|outlier|data ?annotation|mercor|\bturing\b|remotasks"
    ),
    # Red flags: checked against the full job description once it is fetched.
    # A match drops the listing. Empty = no description check.
    "red_flag_terms": (
        r"\bunpaid\b|commission[- ]only|commission based|equity[- ]only|"
        r"volunteer (?:role|position|internship)|no salary|without pay|training fee|course fee|"
        r"pay (?:a|the) (?:fee|deposit)|placement fee|6 days a week|six days a week|"
        r"guaranteed (?:job|placement)|internship program fee"
    ),
    # Seniority filter on the title, so grad/junior queries don't pull in
    # senior roles. Empty = keep every level.
    "exclude_levels": (
        r"\bsenior\b|\bsr\.?\b|\blead\b|\bprincipal\b|\bstaff\b|\bmanager\b|"
        r"\bhead of\b|\bdirector\b|\barchitect\b|\bmid[- ]level\b|\bexperienced\b"
    ),
    "sheets_webhook_url": "",
    "email_briefing": True,  # email top 10 picks via the Sheets webhook each run
    # Application drafting (see applier.py). Off unless you set it up.
    "auto_draft": False,
    "auto_draft_limit": 10,  # how many of each morning's top picks to draft
    "check_email": False,    # scan your inbox for application updates each run
}

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
_cfg = dict(BASE_DEFAULTS)
if CONFIG_PATH.exists():
    _cfg.update(json.loads(CONFIG_PATH.read_text()))

KEYWORD_QUERIES = _cfg["keyword_queries"]
LOCATION = _cfg["location"]
TECH_RE = re.compile(_cfg["include_terms"], re.I) if _cfg["include_terms"] else None
NON_TECH_RE = re.compile(_cfg["exclude_terms"], re.I) if _cfg["exclude_terms"] else None


def _opt_re(key):
    return re.compile(_cfg[key], re.I) if _cfg.get(key) else None


COMPANY_BLOCK_RE = _opt_re("exclude_companies")
RED_FLAG_RE = _opt_re("red_flag_terms")
LEVEL_BLOCK_RE = _opt_re("exclude_levels")

# briefing/active listings are grouped by state, in this order
STATE_ORDER = ["NSW", "VIC", "QLD", "ACT", "WA", "SA", "TAS", "NT", "Other"]
STATE_MARKERS = {
    "NSW": ["New South Wales", "NSW", "Sydney", "Newcastle", "Wollongong"],
    "VIC": ["Victoria", "VIC", "Melbourne", "Geelong"],
    "QLD": ["Queensland", "QLD", "Brisbane", "Gold Coast", "Townsville", "Cairns"],
    "ACT": ["Australian Capital Territory", "ACT", "Canberra"],
    "WA": ["Western Australia", "WA", "Perth"],
    "SA": ["South Australia", "SA", "Adelaide"],
    "TAS": ["Tasmania", "TAS", "Hobart", "Launceston"],
    "NT": ["Northern Territory", "Darwin"],
}
TIME_RANGE_SECONDS = 172800  # only fetch jobs posted in the last 48h (dedup handles overlap)
MAX_PAGES = 10         # 10 results per page
REQUEST_DELAY = (2.0, 4.0)   # polite random delay between requests, seconds
EXPIRY_CHECK_MAX = 250       # safety cap on per-job expiry checks per run

BASE = Path(__file__).resolve().parent
HISTORY_PATH = BASE / "data" / "history.json"
BRIEFINGS_DIR = BASE / "briefings"
ACTIVE_MD = BASE / "active-listings.md"
FULL_MD = BASE / "full-history.md"

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
VIEW_URL = "https://www.linkedin.com/jobs/view/{id}"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

# ---------------------------------------------------------------- http


def fetch(url, retries=3):
    """GET url, returning (status_code, body_text). Retries on 429/5xx."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return e.code, ""
            if e.code in (429, 500, 502, 503) and attempt < retries - 1:
                wait = 30 * (attempt + 1)
                log(f"  HTTP {e.code}, backing off {wait}s")
                time.sleep(wait)
                continue
            return e.code, ""
        except (OSError, http.client.HTTPException) as e:
            # covers URLError, timeouts, and mid-read drops like ConnectionResetError
            if attempt < retries - 1:
                time.sleep(10)
                continue
            log(f"  network error: {e}")
            return 0, ""
    return 0, ""


def polite_sleep():
    time.sleep(random.uniform(*REQUEST_DELAY))


# ---------------------------------------------------------------- parsing

CARD_RE = re.compile(r'data-entity-urn="urn:li:jobPosting:(\d+)"')
TITLE_RE = re.compile(r'base-search-card__title">\s*(.*?)\s*</h3>', re.S)
COMPANY_RE = re.compile(r'base-search-card__subtitle">\s*(?:<a[^>]*>)?\s*(.*?)\s*(?:</a>)?\s*</h4>', re.S)
LOCATION_RE = re.compile(r'job-search-card__location">\s*(.*?)\s*</span>', re.S)
POSTED_RE = re.compile(r'datetime="(\d{4}-\d{2}-\d{2})"')


def clean(text):
    text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
    # no em/en dashes anywhere in output files; plain hyphens only
    return text.replace("—", "-").replace("–", "-")


def parse_search_page(body):
    """Split page into job cards and extract fields from each."""
    jobs = []
    pieces = CARD_RE.split(body)
    # pieces = [pre, id1, chunk1, id2, chunk2, ...]
    for i in range(1, len(pieces) - 1, 2):
        job_id, chunk = pieces[i], pieces[i + 1]
        title = TITLE_RE.search(chunk)
        company = COMPANY_RE.search(chunk)
        loc = LOCATION_RE.search(chunk)
        posted = POSTED_RE.search(chunk)
        jobs.append({
            "id": job_id,
            "title": clean(title.group(1)) if title else "(unknown title)",
            "company": clean(company.group(1)) if company else "(unknown company)",
            "location": clean(loc.group(1)) if loc else "",
            "posted": posted.group(1) if posted else "",
            "url": VIEW_URL.format(id=job_id),
        })
    return jobs


def search_new_jobs(time_range_seconds):
    """Run every keyword query through the guest endpoint, merge by job ID."""
    all_jobs = {}
    for query in KEYWORD_QUERIES:
        log(f"  query: '{query}'")
        for page in range(MAX_PAGES):
            params = {"keywords": query, "start": page * 10}
            if LOCATION:
                params["location"] = LOCATION
            if time_range_seconds:
                params["f_TPR"] = f"r{time_range_seconds}"
            url = f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"
            status, body = fetch(url)
            if status != 200 or not CARD_RE.search(body):
                log(f"    page {page}: status {status}, no more results")
                break
            page_jobs = parse_search_page(body)
            fresh = [j for j in page_jobs if j["id"] not in all_jobs]
            log(f"    page {page}: {len(page_jobs)} jobs ({len(fresh)} unseen)")
            if not fresh:
                break  # LinkedIn repeats the first page once results run out
            for j in fresh:
                all_jobs[j["id"]] = j
            polite_sleep()
    return list(all_jobs.values())


# ---------------------------------------------------------------- expiry

CLOSED_MARKERS = ("No longer accepting applications", "closed-job")
DESC_RE = re.compile(r"show-more-less-html__markup[^>]*>(.*?)</div>", re.S)
CRITERIA_RE = re.compile(
    r'description__job-criteria-subheader">\s*(.*?)\s*</h3>.*?'
    r'description__job-criteria-text[^"]*">\s*(.*?)\s*</span>',
    re.S,
)


def extract_details(body):
    """Pull employment type / seniority / description snippet from a view page."""
    details = {"details_fetched": True}
    for k, v in CRITERIA_RE.findall(body):
        k, v = clean(k), clean(v)
        if k == "Seniority level":
            details["seniority"] = v
        elif k == "Employment type":
            details["employment_type"] = v
    m = DESC_RE.search(body)
    if m:
        text = re.sub(r"</(?:p|li|div|h\d)>|<br[^>]*>", "\n", m.group(1))
        text = re.sub(r"\s*\n\s*", "\n", clean(text)).strip()
        text = re.sub(r"[ \t]+", " ", text)
        flag = RED_FLAG_RE.search(text) if RED_FLAG_RE else None
        details["red_flag"] = flag.group(0) if flag else ""
        if len(text) > 550:
            text = text[:550].rsplit(" ", 1)[0] + "…"
        details["description"] = text
    return details


def check_job_page(job_id):
    """Fetch a job's view page once. Returns (verdict, details_or_None)
    where verdict is 'expired', 'active', or 'unknown' (authwall/network)."""
    status, body = fetch(VIEW_URL.format(id=job_id))
    if status in (404, 410):
        return "expired", None
    if status != 200:
        return "unknown", None
    if any(m in body for m in CLOSED_MARKERS):
        return "expired", extract_details(body)
    if "authwall" in body[:2000] or "topcard" not in body:
        return "unknown", None  # got an auth wall, can't tell - keep it
    return "active", extract_details(body)


# ---------------------------------------------------------------- storage


def load_history():
    if HISTORY_PATH.exists():
        return json.loads(HISTORY_PATH.read_text())
    return {"jobs": {}}


def save_history(history):
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(json.dumps(history, indent=2, sort_keys=True))


# ---------------------------------------------------------------- reports


def drop_reason(job):
    """Why a listing should be dropped, or None to keep it."""
    if COMPANY_BLOCK_RE and COMPANY_BLOCK_RE.search(job.get("company", "")):
        return "company"
    if LEVEL_BLOCK_RE and LEVEL_BLOCK_RE.search(job.get("title", "")):
        return "seniority"
    if job.get("red_flag"):
        return "red flag"
    if not is_tech(job):
        return "discipline"
    return None


def is_tech(job):
    """True if the job matches the configured discipline filter."""
    title = job.get("title", "")
    if NON_TECH_RE and NON_TECH_RE.search(title):
        return False
    if TECH_RE is None or TECH_RE.search(title):
        return True
    # generic engineering title - judge by the description if we have it
    desc = job.get("description", "")
    if desc:
        return bool(TECH_RE.search(desc)) and not (NON_TECH_RE and NON_TECH_RE.search(desc[:200]))
    return not job.get("details_fetched")  # undecided until the description arrives


def state_of(job):
    loc = job.get("location", "")
    for state, markers in STATE_MARKERS.items():
        for m in markers:
            # whole-word match so e.g. "WA" doesn't hit inside other words
            if re.search(rf"\b{re.escape(m)}\b", loc, re.IGNORECASE):
                return state
    return "Other"


def grouped_lines(job_list):
    """Markdown lines for jobs grouped into state sections, STATE_ORDER first."""
    lines = []
    for state in STATE_ORDER:
        section = [j for j in job_list if state_of(j) == state]
        if not section:
            continue
        lines += [f"### {state}", ""]
        lines += [job_line(j) for j in sorted(section, key=lambda j: j.get("posted", ""), reverse=True)]
        lines.append("")
    return lines


def job_line(j):
    loc = f" - {j['location']}" if j.get("location") else ""
    posted = f" (posted {j['posted']})" if j.get("posted") else ""
    return f"- **[{j['title']}]({j['url']})** at {j['company']}{loc}{posted}"


def write_briefing(today, new_jobs, expired_today, active_count):
    BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
    path = BRIEFINGS_DIR / f"{today}.md"
    queries = ", ".join(f"`{q}`" for q in KEYWORD_QUERIES)
    lines = [
        f"# Job Briefing - {today}",
        "",
        f"Search: {queries}" + (f" in {LOCATION}" if LOCATION else ""),
        "",
        f"**{len(new_jobs)} new** · **{len(expired_today)} expired** · "
        f"**{active_count} active** listings tracked",
        "",
        "## New postings",
        "",
    ]
    if new_jobs:
        lines += grouped_lines(new_jobs)
    else:
        lines.append("_Nothing new since the last run._")
    if expired_today:
        lines += ["", "## Expired since last run", ""]
        lines += [f"- ~~{j['title']}~~ at {j['company']}" for j in expired_today]
    path.write_text("\n".join(lines) + "\n")
    return path


def write_active(jobs):
    active = [j for j in jobs.values() if j["status"] == "active"]
    lines = [
        "# Active Listings",
        "",
        f"_Last updated {datetime.now():%Y-%m-%d %H:%M}_ · {len(active)} listings",
        "",
    ] + grouped_lines(active)
    ACTIVE_MD.write_text("\n".join(lines) + "\n")


def write_full_history(jobs):
    entries = sorted(jobs.values(), key=lambda j: j.get("first_seen", ""), reverse=True)
    lines = [
        "# Full History",
        "",
        f"_{len(entries)} listings ever seen_",
        "",
    ]
    for j in entries:
        status = "" if j["status"] == "active" else f" - **expired {j.get('expired_on', '')}**"
        lines.append(job_line(j) + f" - first seen {j['first_seen']}{status}")
    FULL_MD.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------- html report

HTML_PATH = BASE / "shortlist.html"

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Engineering Internship Shortlist</title>
<style>
  :root {
    --bg: #f8f9fb; --card: #ffffff; --border: #e5e8ee;
    --ink: #16213a; --ink-2: #47536b; --muted: #8a94a6;
    --accent-bg: #e8edf8; --accent-ink: #2f4b9e;
    --new-bg: #e3f3ea; --new-ink: #1e6b43;
    --btn-bg: #16213a; --btn-ink: #ffffff;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #11151d; --card: #1a202c; --border: #2b3342;
      --ink: #e8ebf2; --ink-2: #aab3c5; --muted: #77808f;
      --accent-bg: #263557; --accent-ink: #a9bdf0;
      --new-bg: #1d3a2b; --new-ink: #7fd0a2;
      --btn-bg: #e8ebf2; --btn-ink: #16213a;
    }
  }
  * { box-sizing: border-box; margin: 0; }
  body {
    background: var(--bg); color: var(--ink);
    font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    padding: 48px 24px;
  }
  .wrap { max-width: 1060px; margin: 0 auto; }
  .eyebrow {
    font-size: 12px; font-weight: 600; letter-spacing: .12em;
    text-transform: uppercase; color: var(--muted); margin-bottom: 10px;
  }
  h1 {
    font-family: Georgia, "Times New Roman", serif;
    font-size: 40px; line-height: 1.15; margin-bottom: 14px;
  }
  .intro { max-width: 640px; color: var(--ink-2); margin-bottom: 28px; }
  .tiles { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 28px; }
  .tile {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 16px 22px; min-width: 104px;
  }
  .tile b { font-family: Georgia, serif; font-size: 26px; display: block; }
  .tile span { font-size: 13px; color: var(--muted); }
  .controls {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
    padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 20px;
  }
  .controls input, .controls select {
    background: var(--card); color: var(--ink); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 12px; font: inherit; font-size: 14px;
  }
  .controls input { flex: 1 1 260px; }
  #shown { font-size: 13px; color: var(--muted); margin-left: auto; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 22px 24px; margin-bottom: 14px;
  }
  .card-head { display: flex; gap: 16px; align-items: flex-start; }
  .card-head h2 { font-size: 18px; line-height: 1.3; }
  .company { color: var(--ink-2); font-size: 14px; margin-top: 2px; }
  .view {
    margin-left: auto; flex-shrink: 0; background: var(--btn-bg); color: var(--btn-ink);
    text-decoration: none; font-size: 13.5px; font-weight: 600;
    padding: 9px 16px; border-radius: 9px; white-space: nowrap;
  }
  .badges { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 2px; }
  .badge {
    font-size: 12.5px; padding: 4px 11px; border-radius: 999px;
    background: var(--bg); border: 1px solid var(--border); color: var(--ink-2);
  }
  .badge.type { background: var(--accent-bg); color: var(--accent-ink); border: none; font-weight: 600; }
  .badge.new { background: var(--new-bg); color: var(--new-ink); border: none; font-weight: 600; }
  .sec { font-size: 11px; font-weight: 700; letter-spacing: .1em; text-transform: uppercase;
         color: var(--muted); margin: 14px 0 4px; }
  .desc { color: var(--ink-2); font-size: 14px; white-space: pre-line; }
  .empty { color: var(--muted); text-align: center; padding: 40px 0; }
</style>
</head>
<body>
<div class="wrap">
  <div class="eyebrow">LinkedIn Jobs &middot; Australia &middot; Engineering Internships</div>
  <h1>Engineering Internship Shortlist</h1>
  <p class="intro">__INTRO__</p>
  <div class="tiles">__TILES__</div>
  <div class="controls">
    <input id="q" type="search" placeholder="Search title, company, location&hellip;">
    <select id="state"><option value="">All states</option>__STATE_OPTS__</select>
    <select id="type"><option value="">All types</option>__TYPE_OPTS__</select>
    <select id="sort">
      <option value="posted">Sort: Newest</option>
      <option value="company">Sort: Company A-Z</option>
      <option value="state">Sort: State</option>
    </select>
    <span id="shown"></span>
  </div>
  <div id="list"></div>
</div>
<script>
const JOBS = __JOBS_JSON__;
const TODAY = __TODAY_JSON__;
const STATE_ORDER = __STATE_ORDER_JSON__;
const esc = s => (s || "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function card(j) {
  const badges = [];
  if (j.seniority) badges.push(`<span class="badge type">${esc(j.seniority)}</span>`);
  if (j.first_seen === TODAY) badges.push(`<span class="badge new">New today</span>`);
  if (j.location) badges.push(`<span class="badge">&#128205; ${esc(j.location)}</span>`);
  if (j.employment_type) badges.push(`<span class="badge">&#128337; ${esc(j.employment_type)}</span>`);
  if (j.posted) badges.push(`<span class="badge">Posted ${esc(j.posted)}</span>`);
  const desc = j.description
    ? `<div class="sec">About the role</div><div class="desc">${esc(j.description)}</div>` : "";
  return `<div class="card">
    <div class="card-head">
      <div><h2>${esc(j.title)}</h2><div class="company">${esc(j.company)}</div></div>
      <a class="view" href="${esc(j.url)}" target="_blank" rel="noopener">View job &#8599;</a>
    </div>
    <div class="badges">${badges.join("")}</div>${desc}</div>`;
}
function render() {
  const q = document.getElementById("q").value.trim().toLowerCase();
  const st = document.getElementById("state").value;
  const ty = document.getElementById("type").value;
  const sort = document.getElementById("sort").value;
  let rows = JOBS.filter(j =>
    (!st || j.state === st) &&
    (!ty || j.seniority === ty) &&
    (!q || (j.title + " " + j.company + " " + j.location + " " + (j.description || ""))
      .toLowerCase().includes(q)));
  if (sort === "company") rows.sort((a, b) => a.company.localeCompare(b.company));
  else if (sort === "state") rows.sort((a, b) =>
    STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state) || (a.posted < b.posted ? 1 : -1));
  else rows.sort((a, b) => (a.posted < b.posted ? 1 : -1));
  document.getElementById("list").innerHTML =
    rows.map(card).join("") || `<div class="empty">No listings match.</div>`;
  document.getElementById("shown").textContent = `${rows.length} of ${JOBS.length} shown`;
}
for (const id of ["q", "state", "type", "sort"])
  document.getElementById(id).addEventListener(id === "q" ? "input" : "change", render);
render();
</script>
</body>
</html>
"""


def write_html(jobs, new_today_count):
    active = [dict(j, state=state_of(j)) for j in jobs.values() if j["status"] == "active"]
    states = {}
    for j in active:
        states[j["state"]] = states.get(j["state"], 0) + 1
    tiles = [(len(active), "active roles"), (new_today_count, "new today")]
    tiles += [(states[s], s) for s in STATE_ORDER if states.get(s)]
    tiles_html = "".join(f'<div class="tile"><b>{n}</b><span>{label}</span></div>'
                         for n, label in tiles[:7])
    state_opts = "".join(f'<option value="{s}">{s} ({states[s]})</option>'
                         for s in STATE_ORDER if states.get(s))
    types = sorted({j.get("seniority") for j in active if j.get("seniority")})
    type_opts = "".join(f'<option value="{html.escape(t)}">{html.escape(t)}</option>' for t in types)
    queries = ", ".join(KEYWORD_QUERIES)
    intro = (
        f"{len(active)} active engineering internship &amp; early-career listings across "
        f"Australia, pooled from {len(KEYWORD_QUERIES)} keyword searches ({html.escape(queries)}), "
        f"deduplicated, grouped by state, and refreshed daily with expired listings removed. "
        f"Last updated {datetime.now():%d %B %Y, %-I:%M %p}."
    )
    page = (HTML_TEMPLATE
            .replace("__INTRO__", intro)
            .replace("__TILES__", tiles_html)
            .replace("__STATE_OPTS__", state_opts)
            .replace("__TYPE_OPTS__", type_opts)
            .replace("__JOBS_JSON__", json.dumps(active).replace("</", "<\\/"))
            .replace("__TODAY_JSON__", json.dumps(str(date.today())))
            .replace("__STATE_ORDER_JSON__", json.dumps(STATE_ORDER)))
    HTML_PATH.write_text(page)


# ---------------------------------------------------------------- google sheets

# Apps Script web-app URL for the Sheets sync - set via config.json or the
# settings app (setup steps in README.md). Empty = skip.
SHEETS_WEBHOOK_URL = _cfg["sheets_webhook_url"]


def sheet_row(j):
    return [
        j["title"], j["company"], state_of(j), j.get("location", ""),
        j.get("seniority", ""), j.get("employment_type", ""),
        j.get("posted", ""), j.get("first_seen", ""), j["status"],
        j.get("expired_on", ""), j["url"],
    ]


def top_picks(candidates, today, n=10):
    """Rank the given listings by how promising they look."""
    def score(j):
        s = 0
        if j.get("first_seen") == today:
            s += 3  # brand new this morning
        try:
            days_old = (date.fromisoformat(today) - date.fromisoformat(j["posted"])).days
            s += 2 if days_old <= 3 else (1 if days_old <= 7 else 0)
        except (KeyError, ValueError):
            pass
        s += max(0, 2 - STATE_ORDER.index(state_of(j)))  # NSW +2, VIC +1
        if j.get("seniority") in ("Internship", "Entry level"):
            s += 2
        title = j.get("title", "")
        if TECH_RE and TECH_RE.search(title):
            s += 2
        if re.search(r"intern|graduate|\bgrad\b|junior|entry", title, re.I):
            s += 1
        return s
    return sorted(candidates, key=lambda j: (score(j), j.get("posted", "")), reverse=True)[:n]


def build_email(picks, new_count, active_count, today):
    s = "" if new_count == 1 else "s"
    subject = f"Morning job briefing - {new_count} new listing{s}"
    rows = []
    for i, j in enumerate(picks, 1):
        bits = [b for b in (state_of(j), j.get("seniority"), f"posted {j.get('posted')}"
                            if j.get("posted") else "") if b]
        new = " &#183; NEW" if j.get("first_seen") == today else ""
        rows.append(
            f'<p style="margin:0 0 14px"><b>{i}. '
            f'<a href="{j["url"]}" style="color:#2f4b9e">{html.escape(j["title"])}</a></b><br>'
            f'{html.escape(j["company"])} &#183; {" &#183; ".join(map(html.escape, bits))}{new}</p>'
        )
    picks_html = (" Ranked:</p>" + "".join(rows)) if rows else " Nothing new since the last run.</p>"
    body = (
        f'<div style="font-family:-apple-system,Segoe UI,sans-serif;max-width:560px">'
        f'<h2 style="margin:0 0 4px">Job briefing - {today}</h2>'
        f'<p style="color:#667;margin:0 0 18px">{new_count} new listing{s}, '
        f'{active_count} active total.{picks_html}'
        f'<p style="color:#99a;font-size:13px">Full list: shortlist.html or the '
        f'"active listings" tab in your sheet.</p></div>'
    )
    return {"subject": subject, "html": body}


def push_to_sheets(jobs, email=None):
    if not SHEETS_WEBHOOK_URL:
        return
    header = ["Title", "Company", "State", "Location", "Level", "Type",
              "Posted", "First seen", "Status", "Expired on", "URL"]
    ordered = sorted(jobs.values(), key=lambda j: j.get("posted", ""), reverse=True)
    payload = json.dumps({
        "header": header,
        "all": [sheet_row(j) for j in ordered],
        "active": [sheet_row(j) for j in ordered if j["status"] == "active"],
        "email": email,
    }).encode()
    req = urllib.request.Request(
        SHEETS_WEBHOOK_URL, data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            log(f"Sheets sync: HTTP {resp.status}")
    except Exception as e:
        log(f"Sheets sync failed: {e}")


# ---------------------------------------------------------------- main


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def main():
    today = str(date.today())
    history = load_history()
    jobs = history["jobs"]

    # `--backfill-days N` widens the search window for a one-off seeding run
    time_range = TIME_RANGE_SECONDS
    if "--backfill-days" in sys.argv:
        days = int(sys.argv[sys.argv.index("--backfill-days") + 1])
        time_range = days * 86400
        log(f"Backfill mode: searching the last {days} days")

    log(f"Searching {len(KEYWORD_QUERIES)} queries...")
    found = search_new_jobs(time_range)
    found = [j for j in found if drop_reason(j) is None]
    new_jobs = []
    for j in found:
        if j["id"] not in jobs:
            j["first_seen"] = today
            j["status"] = "active"
            jobs[j["id"]] = j
            new_jobs.append(j)
    log(f"Found {len(found)} listings, {len(new_jobs)} new.")

    # fetch view pages for expiry checks and/or missing details
    # (jobs first seen today were just confirmed live, so only fetch for details)
    active_ids = [
        jid for jid, j in jobs.items()
        if j["status"] == "active"
        and (j.get("first_seen") != today or not j.get("details_fetched"))
    ]
    expired_today = []
    log(f"Checking {len(active_ids)} active listings (expiry + details)...")
    for jid in active_ids[:EXPIRY_CHECK_MAX]:
        verdict, details = check_job_page(jid)
        if details:
            jobs[jid].update(details)
        if verdict == "expired":
            jobs[jid]["status"] = "expired"
            jobs[jid]["expired_on"] = today
            expired_today.append(jobs[jid])
        polite_sleep()
    if len(active_ids) > EXPIRY_CHECK_MAX:
        log(f"  note: only checked first {EXPIRY_CHECK_MAX} of {len(active_ids)}")
    log(f"{len(expired_today)} listings expired.")

    # drop anything that turned out unwanted (also self-cleans old history
    # whenever the filters above are tightened)
    reasons = {}
    for jid, j in list(jobs.items()):
        why = drop_reason(j)
        if why:
            reasons[why] = reasons.get(why, 0) + 1
            del jobs[jid]
    if reasons:
        log("Filtered out " + ", ".join(f"{n} ({why})" for why, n in reasons.items()) + ".")
    new_jobs = [j for j in new_jobs if j["id"] in jobs]
    expired_today = [j for j in expired_today if j["id"] in jobs]

    save_history(history)
    active_count = sum(1 for j in jobs.values() if j["status"] == "active")
    briefing = write_briefing(today, new_jobs, expired_today, active_count)
    write_active(jobs)
    write_full_history(jobs)
    write_html(jobs, len(new_jobs))
    email = None
    if _cfg["email_briefing"]:
        email = build_email(top_picks(new_jobs, today), len(new_jobs), active_count, today)
    push_to_sheets(jobs, email)
    if _cfg.get("auto_draft") or _cfg.get("check_email"):
        try:
            import applier
            picks = top_picks(new_jobs, today, n=int(_cfg.get("auto_draft_limit", 10)))
            applier.after_scrape(picks if _cfg.get("auto_draft") else [],
                                 check_email=bool(_cfg.get("check_email")))
        except Exception as e:
            log(f"Applier step failed: {e}")
    log(f"Done. Briefing: {briefing}")
    log(f"HTML shortlist: {HTML_PATH}")


def send_failure_email(error_text):
    """Best-effort crash alert through the same webhook. Re-pushes the last
    saved data alongside it so the sheet tabs are never cleared."""
    try:
        history = load_history()
        error_text = error_text.replace("—", "-").replace("–", "-")
        email = {
            "subject": f"Job briefing FAILED - {date.today()}",
            "html": (
                '<div style="font-family:-apple-system,Segoe UI,sans-serif;max-width:560px">'
                "<h2>The morning scrape crashed</h2>"
                "<p>No briefing was generated. Error:</p>"
                f'<pre style="background:#f4f4f6;padding:12px;border-radius:8px;'
                f'white-space:pre-wrap;font-size:12px">{html.escape(error_text)}</pre>'
                "<p>Full log: data/run.log. Retry with: python3 scraper.py</p></div>"
            ),
        }
        push_to_sheets(history["jobs"], email)
    except Exception as e:
        log(f"could not send failure email: {e}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        err = traceback.format_exc()
        log("RUN FAILED:\n" + err)
        send_failure_email(err[-1500:])
        sys.exit(1)
