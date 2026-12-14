# Morning Brief

A daily job scraper with a morning email briefing. Every morning it searches a
major job board's public listings for your keywords, dedupes against
everything it has seen before, drops listings that stopped accepting
applications, and gives you:

- an **email** with the day's new listings ranked by how promising they are
  (sent from your own Gmail via Google Apps Script, so it pops a notification
  on your phone)
- a searchable, filterable **HTML shortlist** (`shortlist.html`)
- a **Google Sheet** with "all listings" and "active listings" tabs, with
  sortable/filterable columns
- markdown files: a daily briefing, active listings, and full history

No API keys, no logins, no dependencies: plain Python 3 standard library. It
reads only public, logged-out listing pages, so no account of yours is ever
involved.

## Quick start (macOS)

```sh
git clone <this-repo> && cd <this-repo>
./install.sh          # schedules a daily 8:00 AM run via launchd
python3 settings_app.py   # opens the settings page in your browser
```

`./install.sh 07:30` schedules a different time. If the Mac is asleep at the
scheduled time, the run happens as soon as it wakes; if it's powered off, that
day is skipped (the 48h search window means nothing is missed).

Not on macOS? Everything works except the scheduler: run
`python3 scraper.py` daily via cron (Linux) or Task Scheduler (Windows).

## Configure

`python3 settings_app.py` (or double-click `Settings.command`) opens a local
settings page:

- **Discipline preset** - Software/Tech, Mechanical, Electrical,
  Civil/Structural, or no filter. Fills in the search queries and
  include/exclude terms, which you can then tweak. If your discipline isn't
  listed, screenshot the page and ask an AI to write you a custom preset.
- **Search queries** - one per line; results are merged and deduped. The
  search is literal keyword matching, so several phrasings catch more.
- **Location** - e.g. `Australia`, `United States`, a city, or empty for none.
- **Include / exclude terms** - regex filters that keep listings on-topic.
  Titles matching *exclude* are dropped; generic titles ("Engineering Intern")
  are kept only if the title or fetched description matches *include*.
  Changing these self-cleans the saved history on the next run.
- **Drop companies matching** - regex on the company name. The default drops
  recruitment agencies and anonymous ("Confidential", "Stealth") postings.
- **Red flags** - regex checked against the full job description once it is
  fetched: unpaid, commission-only, equity-only, training fees and so on.
- **Seniority levels** - regex on the title so graduate and junior searches
  don't pull in senior, lead or manager roles.
- **Google Sheets webhook URL + email toggle** - see below.

Settings live in `config.json` (gitignored - your webhook URL is effectively a
write-password to your sheet, never commit or share it).

Note for Australians: listings are grouped by state (NSW first) in the
briefing and shortlist. Other countries still work fine; everything just lands
in one group. Grouping rules are `STATE_ORDER` / `STATE_MARKERS` in
`scraper.py`.

## Google Sheets + email setup (~10 minutes, optional)

This uses a Google Apps Script owned by *you*, so no credentials are stored
anywhere and the email comes from your own address.

1. Create (or open) a Google Sheet.
2. **Extensions → Apps Script**, delete the default code, paste the entire
   contents of `google-apps-script.js`, save.
3. In the function dropdown next to Run, select **`testEmail`** and click
   **Run**. Approve the authorization prompt. If Google warns "Google hasn't
   verified this app", click **Advanced → Go to (project) (unsafe)** - it's
   your own script, this is normal. You should receive a test email.
4. **Deploy → New deployment → type: Web app**, set **Execute as: Me** and
   **Who has access: Anyone**, then Deploy.
5. Copy the web app URL (ends in `/exec`) into the settings page and save.

Common pitfalls:

- After editing the script code later, saving is not enough: go to
  **Deploy → Manage deployments → pencil → Version: New version → Deploy**.
  The URL stays the same. Creating a *new* deployment instead mints a new URL.
- "Execute as: User accessing the web app" breaks everything - it must be
  **Me**.
- If email doesn't arrive, re-run `testEmail` from the editor to grant the
  Gmail permission, then deploy a new version.
- "Anyone with the link" access means anyone holding the URL can write to the
  two tabs - treat the URL like a password. The sheet itself stays private.

The script only rewrites the "all listings" and "active listings" tabs; your
other tabs are untouched. Rewrites reset any manual sorting in those two tabs,
so build custom views in your own tab, e.g.
`=FILTER(SORT('active listings'!A2:K, 7, FALSE), 'active listings'!C2:C="NSW")`.

## Application drafting and dashboard (optional)

Morning Brief can also draft your applications. It uses
[Aside](https://aside.com), an AI browser that drives your own signed-in
browser, through its `aside` CLI.

1. `python3 applier.py init` creates `private/` (gitignored) with a profile,
   preferences and voice profile to fill in, and an application account with
   a generated password. Put your resume at `private/resume.pdf`.
2. Open the dashboard: `python3 dashboard.py` (or `Dashboard.command`;
   `install.sh` also keeps it running at http://localhost:8766). Under
   **Profile & settings**, set your Aside account, application email, and turn
   on drafting and inbox checks.

After each morning scrape, an Aside agent opens the application form for each
of the top new listings, creates an account on the job site if it needs one,
reads every question and drafts an answer from your profile. It never submits
at this stage. The questions and answers are stored locally, so it doesn't
matter if the site logs you out before you look.

In the dashboard you review each draft, edit answers in place and press
**Submit application**. A new Aside agent signs in, fills in your approved
answers, uploads your resume and submits, and the listing moves to Applied.
Each run also scans your inbox for updates from those companies (received,
assessment, interview, offer, rejected) and moves each application along.

It learns from you: facts you fill in are remembered for future forms, and
rewritten free-text answers are folded into `private/voice.md` (using the
`claude` CLI) so later drafts sound more like you. Drafts only use facts in
your profile; anything missing is flagged for you instead of guessed.

## Output files

- `briefings/YYYY-MM-DD.md` - the morning briefing
- `shortlist.html` - browsable shortlist: search, state/type filters, sort,
  per-job description snippets
- `active-listings.md` / `full-history.md` - markdown views
- `data/history.json` - dedup store (don't edit)
- `data/run.log` - run output

## How it works / caveats

- Scrapes public, logged-out listing and job-view pages (endpoints are in
  `scraper.py`), with 2-4s delays between requests and backoff on rate limits.
- Dedup is by the board's numeric job posting ID.
- "Promisingness" ranking for the email is the `score()` function in
  `scraper.py`: freshness, posting recency, state priority, internship or
  graduate level, and title relevance. Tweak the weights to taste.
- The endpoints are unofficial and scraping is against the site's terms of
  service; this tool is for personal use, one run per day. The site can change
  its HTML at any time, which may require updating the regexes in `scraper.py`.
- First run: `python3 scraper.py --backfill-days 30` seeds the history with
  the last month of listings instead of the default 48-hour window.
