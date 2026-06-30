# District Demand Monitor — Pacific Workforce Group

Watches EdJoin daily for behavior-staffing postings (BT, RBT, BCBA, behavior
para) across your 17 target South Bay districts, tracks how long each posting
has stayed open, scans board-agenda pages for staffing-contract keywords, and
writes `report.md` — a digest of outreach triggers.

The core insight it operationalizes: **a behavior posting that's been open 30+
days is a district in pain**, and that's exactly when your pitch ("credentialed
BTs already working in the SJUSD area, available within weeks") lands hardest.

## Quick start

```bash
pip install requests beautifulsoup4
python monitor.py --mock     # verify the pipeline with sample data
python monitor.py            # live run against EdJoin
```

Each run updates `state.json` (the posting history) and rewrites `report.md`.
Day counts come from *your* run history, so the tool gets smarter every day it
runs — schedule it daily from day one even if you only read the report weekly.

## Files

| File          | What it is                                                    |
|---------------|---------------------------------------------------------------|
| `config.json` | Target districts, keywords, stale threshold, polite-scraping settings |
| `monitor.py`  | The monitor itself                                            |
| `state.json`  | Posting history (auto-created — don't delete or you lose day counts) |
| `report.md`   | The daily digest you actually read                            |

## Schedule it daily

**Mac/Linux (cron):** `crontab -e`, then:
```
0 7 * * 1-5 cd /path/to/district-monitor && /usr/bin/python3 monitor.py >> run.log 2>&1
```
(7:00 AM weekdays.)

**Windows:** Task Scheduler → Create Basic Task → Daily → Start a program →
`python` with arguments `monitor.py`, "Start in" set to this folder.

## Before your first live run

1. **Set your contact email** in `config.json` → `edjoin.user_agent`. This is
   polite-scraping practice: low frequency (once daily), identified requests,
   3-second delays between calls. EdJoin postings are public data, but be a
   good citizen — don't crank the frequency up.
2. **Add board agenda URLs** (optional but valuable). For each district in
   `config.json`, fill `board_url` with its agenda page. Most Santa Clara
   County districts use BoardDocs — google "`<district name>` boarddocs" and
   paste the agenda URL. The monitor then flags any mention of "nonpublic
   agency", "staffing services", etc. — i.e., when staffing contracts hit the
   board, which tells you who they use and when renewals happen.

## Troubleshooting: "No jobs parsed"

I couldn't hit edjoin.org from the environment where this was built, so the
HTML parser targets EdJoin's stable posting-URL pattern but may need a
one-time adjustment if their search results render via JavaScript. If a live
run reports parse errors:

**The 2-minute fix — capture the real API URL:**
1. Open edjoin.org in Chrome, search "behavior technician".
2. Open DevTools (F12) → **Network** tab → filter by **Fetch/XHR** → re-run
   the search.
3. Click the request that returns the job results as JSON. Copy its full URL.
4. Paste it into `config.json` → `edjoin.api_url_override`, replacing your
   search term with the literal placeholder `{keyword}`. Example shape:
   `https://www.edjoin.org/api/jobs/search?keywords={keyword}&page=1`
5. Re-run. The script prefers this URL automatically and parses the JSON
   defensively (it handles several common field-name schemes).

Failing that: the script saves the raw response to `debug/`. Open this folder
in **Claude Code** and say "the EdJoin parser in monitor.py returns nothing —
here's the raw response in debug/, fix the parser." That's a five-minute fix.

## Reading the report

- **🔥 Outreach triggers** — postings open ≥30 days (tune via `stale_days`).
  These are your call list, ranked by days open.
- **✦ New today** — fresh demand; early outreach beats the pile of applicants.
- **✓ Recently disappeared** — likely filled. Useful for timing: note who
  filled fast (don't pitch) vs. who churns postings repeatedly (pitch hard).
- **📋 Board agenda hits** — competitor contracts and renewal timing.

## What this tool deliberately does NOT do

It does not send email. With ~17 targets, the relationship is the product —
this tool tells you *who* to contact and *when*, and gives you the specific
posting to reference in your first line. You (or your co-owner, whose school
credibility is the differentiator) write and send.

## Extending it

Natural next steps, all easy to bolt on with Claude Code:
- Email/Slack yourself the report each morning instead of opening the file.
- Push triggers into your Airtable/CRM via their API.
- Add a `--draft` mode that generates a personalized outreach email for each
  🔥 trigger using the Claude API.
