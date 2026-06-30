#!/usr/bin/env python3
"""
District Demand Monitor — Pacific Workforce Group
=================================================
Watches EdJoin for behavior-staffing postings in target South Bay districts,
tracks how long each posting has been open, scans district board-agenda pages
for staffing-contract keywords, and writes a Markdown digest of outreach
triggers.

Usage:
    python monitor.py                # live run against EdJoin
    python monitor.py --mock         # run against bundled sample data (pipeline test)
    python monitor.py --report-only  # rebuild report from existing state, no fetching

Schedule it daily (cron example at bottom of README.md).
"""

import argparse
import csv
import io
import json
import os
import re
import sys
import threading
import time
from urllib.parse import urlencode
from datetime import date, datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
STATE_PATH = BASE / "state.json"
REPORT_PATH = BASE / "report.md"
CSV_PATH = BASE / "report.csv"
DEBUG_DIR = BASE / "debug"


# ---------------------------------------------------------------- utilities

def load_json(path, default):
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)


def norm(text):
    return re.sub(r"\s+", " ", (text or "")).strip()


def match_district(employer_name, districts):
    """Return the configured district dict matching an EdJoin employer string, or None."""
    e = norm(employer_name).lower()
    if not e:
        return None
    for d in districts:
        names = [d["name"].lower()] + [a.lower() for a in d.get("aliases", [])]
        if any(n in e or e in n for n in names):
            return d
    return None


# ---------------------------------------------------------------- date helpers

def parse_posted_date(raw):
    """Try to parse an EdJoin posted-date string into a date object. Returns None if unparseable."""
    if not raw:
        return None
    raw = raw.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%B %d, %Y", "%b %d, %Y",
                "%m-%d-%Y", "%Y/%m/%d", "%b. %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    return None


def fetch_job_posted_date(url, session, user_agent):
    """
    Visit an EdJoin job detail page and return the posted-date string found there,
    or an empty string if not found or the request fails.
    Only used for target-district jobs whose search result had no posted date.
    """
    if not url or "edjoin.org" not in url:
        return ""
    try:
        resp = session.get(url, headers={"User-Agent": user_agent}, timeout=20)
        resp.raise_for_status()
        text = BeautifulSoup(resp.text, "html.parser").get_text(" ")
        m = re.search(
            r'(?:Date\s+Posted|Posting\s+Date|Posted\s+Date|Posted)[:\s]+'
            r'(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}|\w+\.?\s+\d{1,2},?\s*\d{4})',
            text, re.IGNORECASE
        )
        if m:
            return norm(m.group(1))
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------- EdJoin fetch

def build_edjoin_search_url(ej, keyword):
    """Build the same public search URL the browser uses."""
    params = {
        "rows": 10,
        "page": 1,
        "sort": "postingDate",
        "order": "DESC",
        "keywords": keyword,
        "location": "null",
        "searchType": "",
        "states": "",
        "regions": "",
        "jobTypes": "",
        "days": 0,
        "empType": "",
        "catID": 0,
        "onlineApps": "null",
        "recruitmentCenterID": 0,
        "stateID": 0,
        "regionID": 0,
        "districtID": 0,
        "countyID": 0,
        "searchID": 0,
    }
    return ej["search_url"] + "?" + urlencode(params)


def fetch_edjoin_jobs(cfg, keyword, session):
    """
    Fetch EdJoin search results for one keyword. Tries, in order:
      1. An explicit JSON API URL if set in config (edjoin.api_url_override).
      2. The public HTML search page.
      3. A Playwright/Chromium browser fallback for Replit, because EdJoin often
         renders search results with JavaScript.
    Returns a list of dicts: {title, employer, url, posted, deadline}.
    """
    ej = cfg["edjoin"]
    headers = {"User-Agent": ej["user_agent"]}

    # --- Strategy 1: explicit JSON API (most reliable if available) --------
    if ej.get("api_url_override"):
        url = ej["api_url_override"].replace("{keyword}", requests.utils.quote(keyword))
        resp = session.get(url, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        jobs = parse_edjoin_json(data)
        if jobs:
            return jobs

    # --- Strategy 2: HTML search page --------------------------------------
    search_url = build_edjoin_search_url(ej, keyword)
    resp = session.get(search_url, headers=headers, timeout=30)
    resp.raise_for_status()
    jobs = parse_edjoin_html(resp.text)
    if jobs:
        return jobs

    # --- Strategy 3: browser fallback for JavaScript-rendered results -------
    try:
        jobs = fetch_edjoin_jobs_browser(search_url)
        if jobs:
            return jobs
    except Exception as e:
        browser_error = str(e)
    else:
        browser_error = "browser fallback returned no parseable jobs"

    # Save the raw HTML so it is easy to inspect if everything fails.
    DEBUG_DIR.mkdir(exist_ok=True)
    dump = DEBUG_DIR / f"edjoin_{re.sub(r'[^a-z0-9]+', '_', keyword.lower())}.html"
    dump.write_text(resp.text)
    raise RuntimeError(
        f"No jobs parsed for '{keyword}'. Static HTML returned no job links and "
        f"the browser fallback did not succeed: {browser_error}. Raw response saved "
        f"to {dump}. In Replit, run: python -m playwright install chromium"
    )


def fetch_edjoin_jobs_browser(search_url):
    """Render EdJoin in Chromium and parse the finished DOM."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "Playwright is not installed. Add playwright to requirements.txt, then run "
            "python -m playwright install chromium"
        ) from e

    import shutil
    system_chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
    if system_chromium:
        launch_kwargs["executable_path"] = system_chromium

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        page = browser.new_page()
        page.goto(search_url, wait_until="domcontentloaded", timeout=60000)
        # EdJoin loads jobs asynchronously; give it multiple chances.
        try:
            page.wait_for_selector('a[href*="JobPosting"], a[href*="DistrictJobPosting"]', timeout=30000)
        except Exception:
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
        html = page.content()
        browser.close()
    return parse_edjoin_html(html)


def parse_edjoin_json(data):
    """
    Parse a JSON payload from EdJoin's search API. Field names are normalized
    defensively since the exact schema may vary.
    """
    items = None
    if isinstance(data, dict):
        for key in ("data", "jobs", "results", "items", "jobPostings", "jobPostingList"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        if items is None:
            for val in data.values():
                if isinstance(val, dict):
                    for key in ("data", "jobs", "results", "items", "jobPostings", "jobPostingList"):
                        if isinstance(val.get(key), list):
                            items = val[key]
                            break
                if items is not None:
                    break
    elif isinstance(data, list):
        items = data
    if items is None:
        raise RuntimeError("JSON API responded but no job list found — schema changed?")

    jobs = []
    for it in items:
        if not isinstance(it, dict):
            continue
        job_id = (it.get("jobID") or it.get("jobId") or it.get("id") or
                  it.get("postingID") or it.get("jobPostingID") or it.get("JobPostingID"))
        raw_url = norm(it.get("url") or it.get("jobUrl") or it.get("postingUrl") or "")
        if raw_url.startswith("/"):
            raw_url = "https://www.edjoin.org" + raw_url
        if not raw_url and job_id:
            raw_url = f"https://www.edjoin.org/Home/JobPosting/{job_id}"
        jobs.append({
            "title": norm(it.get("jobTitle") or it.get("title") or it.get("position") or it.get("Name")),
            "employer": norm(it.get("districtName") or it.get("employer") or it.get("district") or
                             it.get("organization") or it.get("organizationName") or it.get("OrganizationName")),
            "url": raw_url,
            "posted": norm(str(it.get("datePosted") or it.get("postingDate") or it.get("DatePosted") or "")),
            "deadline": norm(str(it.get("deadline") or it.get("deadlineDate") or it.get("ApplicationDeadline") or "")),
        })
    return [j for j in jobs if j["title"]]


def parse_edjoin_html(html):
    """Parse EdJoin HTML/DOM for posting links."""
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    # EdJoin has used both /Home/JobPosting/{id} and /Home/DistrictJobPosting/{id}.
    selector = 'a[href*="/Home/JobPosting/"], a[href*="/Home/DistrictJobPosting/"], a[href*="JobPosting"]'
    for a in soup.select(selector):
        title = norm(a.get_text(" "))
        if not title or title.lower() in {"view job", "apply", "quick apply", "add to wishlist"}:
            continue
        url = a.get("href", "")
        if not url:
            continue
        if url.startswith("/"):
            url = "https://www.edjoin.org" + url
        if "edjoin.org" not in url and url.startswith("Home/"):
            url = "https://www.edjoin.org/" + url

        # Walk up to the result card/container to find the employer/district line.
        employer = ""
        card = a
        for _ in range(8):
            card = card.parent
            if card is None:
                break
            text = norm(card.get_text(" "))
            m = re.search(r"([A-Z][\w\.\- &']+(?:School District|Unified School District|"
                          r"High School District|County Office of Education|"
                          r"Elementary School District|Union School District|School|Academy|Charter))", text)
            if m:
                employer = norm(m.group(1))
                break
        jobs.append({"title": title, "employer": employer, "url": url,
                     "posted": "", "deadline": ""})
    # De-duplicate by URL/title.
    seen, out = set(), []
    for j in jobs:
        key = j["url"] or j["title"]
        if key not in seen:
            seen.add(key)
            out.append(j)
    return out


# ---------------------------------------------------------------- board agendas

def fetch_board_agenda_browser(url):
    """Render a board-agenda page in Chromium and return its visible text (lowercase)."""
    import shutil
    from playwright.sync_api import sync_playwright

    system_chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
    if system_chromium:
        launch_kwargs["executable_path"] = system_chromium

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        html = page.content()
        browser.close()
    return norm(BeautifulSoup(html, "html.parser").get_text(" ")).lower()


def scan_board_agendas(cfg, session, use_browser=False):
    """Fetch each district's board-agenda page and report keyword hits with snippets."""
    hits = []
    headers = {"User-Agent": cfg["edjoin"]["user_agent"]}
    kws = [k.lower() for k in cfg["board_agenda_keywords"]]
    for d in cfg["target_districts"]:
        url = d.get("board_url", "").strip()
        if not url:
            continue
        text = None
        try:
            resp = session.get(url, headers=headers, timeout=30)
            resp.raise_for_status()
            text = norm(BeautifulSoup(resp.text, "html.parser").get_text(" ")).lower()
        except Exception as e:
            if use_browser:
                print(f"  [{d['name']}] HTTP fetch failed ({e}), retrying with browser…")
                try:
                    text = fetch_board_agenda_browser(url)
                except Exception as be:
                    hits.append({"district": d["name"], "keyword": "(fetch failed)",
                                 "snippet": f"HTTP: {e} | Browser: {be}", "url": url})
                    time.sleep(cfg["edjoin"]["request_delay_seconds"])
                    continue
            else:
                hits.append({"district": d["name"], "keyword": "(fetch failed)",
                             "snippet": str(e), "url": url})
                continue
        for kw in kws:
            idx = text.find(kw)
            if idx >= 0:
                snippet = text[max(0, idx - 80): idx + 120]
                hits.append({"district": d["name"], "keyword": kw,
                             "snippet": "…" + snippet + "…", "url": url})
        time.sleep(cfg["edjoin"]["request_delay_seconds"])
    return hits


# ---------------------------------------------------------------- mock data

MOCK_JOBS = [
    {"title": "Registered Behavior Technician (RBT)", "employer": "Oak Grove School District",
     "url": "https://www.edjoin.org/Home/DistrictJobPosting/900001", "posted": "", "deadline": ""},
    {"title": "Behavior Intervention Aide", "employer": "Franklin-McKinley School District",
     "url": "https://www.edjoin.org/Home/DistrictJobPosting/900002", "posted": "", "deadline": ""},
    {"title": "BCBA - Special Education", "employer": "Santa Clara Unified School District",
     "url": "https://www.edjoin.org/Home/DistrictJobPosting/900003", "posted": "", "deadline": ""},
    {"title": "Behavior Technician", "employer": "Fremont Unified School District",  # outside target list
     "url": "https://www.edjoin.org/Home/DistrictJobPosting/900004", "posted": "", "deadline": ""},
]


# ---------------------------------------------------------------- core run

def run(mock=False, report_only=False, board_browser=False):
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        sys.exit("config.json not found next to monitor.py")
    state = load_json(STATE_PATH, {"jobs": {}})
    today = date.today().isoformat()
    session = requests.Session()
    errors = []
    board_hits = []
    found = {}
    keyword_tally = {}

    if not report_only:
        if mock:
            raw_jobs = MOCK_JOBS
        else:
            raw_jobs_with_kw = []  # list of (job_dict, keyword) for tally tracking
            for kw in cfg["keywords"]:
                try:
                    for j in fetch_edjoin_jobs(cfg, kw, session):
                        raw_jobs_with_kw.append((j, kw))
                except Exception as e:
                    errors.append(f"[{kw}] {e}")
                time.sleep(cfg["edjoin"]["request_delay_seconds"])
            raw_jobs = [j for j, _ in raw_jobs_with_kw]

        # Keep only jobs in target districts, keyed by URL.
        # For live runs, also tally which keywords produced target-district hits.
        keyword_tally = {}  # keyword -> count of unique target-district URLs found this run
        if mock:
            for j in raw_jobs:
                d = match_district(j["employer"], cfg["target_districts"])
                if d is None:
                    continue
                key = j["url"] or f"{d['name']}|{j['title']}"
                found[key] = {**j, "district": d["name"], "district_status": d["status"]}
        else:
            seen_url_per_kw = set()
            for j, kw in raw_jobs_with_kw:
                d = match_district(j["employer"], cfg["target_districts"])
                if d is None:
                    continue
                key = j["url"] or f"{d['name']}|{j['title']}"
                found[key] = {**j, "district": d["name"], "district_status": d["status"]}
                if (key, kw) not in seen_url_per_kw:
                    seen_url_per_kw.add((key, kw))
                    keyword_tally[kw] = keyword_tally.get(kw, 0) + 1

        # For target-district jobs missing a posted date, try the detail page once.
        if not mock:
            ua = cfg["edjoin"]["user_agent"]
            for key, j in found.items():
                if not j.get("posted"):
                    fetched = fetch_job_posted_date(j["url"], session, ua)
                    if fetched:
                        found[key] = {**j, "posted": fetched}
                    time.sleep(1)

        # Diff against state: first_seen / last_seen tracking.
        for key, j in found.items():
            if key in state["jobs"]:
                state["jobs"][key]["last_seen"] = today
                state["jobs"][key]["title"] = j["title"]
                # Update posted date if we now have one and state doesn't.
                if j.get("posted") and not state["jobs"][key].get("posted"):
                    state["jobs"][key]["posted"] = j["posted"]
            else:
                state["jobs"][key] = {**j, "first_seen": today, "last_seen": today}

        # Board agenda scan (skipped in mock mode).
        if not mock:
            board_hits = scan_board_agendas(cfg, session, use_browser=board_browser)

        save_json(STATE_PATH, state)

    # ------------------------------------------------------------ report helpers

    def posting_age_str(j):
        """
        Return a compact age string for one posting.
        Prefers actual posted date from EdJoin; falls back to days_tracked.
        """
        posted_d = parse_posted_date(j.get("posted", ""))
        today_d = date.fromisoformat(today)
        if posted_d:
            posted_age = (today_d - posted_d).days
            return (f"posted {j['posted']} ({posted_age} days ago) · "
                    f"tracked {j['days_tracked']} days")
        return f"tracked {j['days_tracked']} days · posted date unavailable"

    def stale_age(j):
        """Return the primary age value used for stale sorting (posted age if known, else tracked)."""
        posted_d = parse_posted_date(j.get("posted", ""))
        if posted_d:
            return (date.fromisoformat(today) - posted_d).days
        return j["days_tracked"]

    # ------------------------------------------------------------ report
    active, closed_recently = [], []
    for key, j in state["jobs"].items():
        days_tracked = (date.fromisoformat(today) - date.fromisoformat(j["first_seen"])).days
        j2 = {**j, "days_tracked": days_tracked, "key": key}
        if j["last_seen"] == today or report_only:
            active.append(j2)
        elif (date.fromisoformat(today) - date.fromisoformat(j["last_seen"])).days <= 7:
            closed_recently.append(j2)

    stale = sorted([j for j in active if stale_age(j) >= cfg["stale_days"]],
                   key=lambda x: -stale_age(x))
    fresh = [j for j in active if j["first_seen"] == today]

    lines = [f"# District Demand Report — {today}", ""]
    lines.append(f"**{len(active)}** active target-district postings tracked · "
                 f"**{len(stale)}** stale (≥{cfg['stale_days']} days) · "
                 f"**{len(fresh)}** new to monitor today")
    lines.append("")

    if keyword_tally:
        lines.append("## 📊 Search terms with target-district hits")
        lines.append("")
        lines.append("| Search term | Postings found |")
        lines.append("|---|---|")
        for kw, count in sorted(keyword_tally.items(), key=lambda x: -x[1]):
            lines.append(f"| {kw} | {count} |")
        lines.append("")

    if stale:
        lines.append(f"## 🔥 Outreach triggers — ≥{cfg['stale_days']} days old")
        lines.append("Age is based on the actual EdJoin posted date where available, "
                     "otherwise days tracked by this monitor. "
                     "These districts have struggled to fill a behavior role. "
                     "Lead with: *credentialed BTs already working in the SJUSD area, "
                     "available within weeks.*")
        lines.append("")
        for j in stale:
            posted_d = parse_posted_date(j.get("posted", ""))
            if posted_d:
                age_days = (date.fromisoformat(today) - posted_d).days
                age_note = f"posted {j['posted']} — **{age_days} days old**"
            else:
                age_note = f"tracked **{j['days_tracked']} days** (actual post date unavailable)"
            lines.append(f"- **{j['district']}** — [{j['title']}]({j['url']}) — "
                         f"{age_note} (first seen {j['first_seen']})")
        lines.append("")

    if fresh:
        lines.append("## ✦ New to monitor today")
        lines.append("_These appeared in today's EdJoin scan. "
                     "Actual post date shown where available._")
        lines.append("")
        for j in fresh:
            posted_d = parse_posted_date(j.get("posted", ""))
            if posted_d:
                posted_age = (date.fromisoformat(today) - posted_d).days
                date_note = f" · posted {j['posted']} ({posted_age} days ago)"
            else:
                date_note = " · posted date unavailable"
            lines.append(f"- **{j['district']}** — [{j['title']}]({j['url']}){date_note}")
        lines.append("")

    if closed_recently:
        lines.append("## ✓ Recently disappeared (filled or pulled — last 7 days)")
        for j in closed_recently:
            lines.append(f"- {j['district']} — {j['title']} "
                         f"(tracked {j['days_tracked']} days)")
        lines.append("")

    lines.append("## All active postings by district")
    by_district = {}
    for j in active:
        by_district.setdefault(j["district"], []).append(j)
    if not by_district:
        lines.append("_None tracked yet — run the script daily to build history._")
    for dname in sorted(by_district):
        lines.append(f"### {dname}")
        for j in sorted(by_district[dname], key=lambda x: -stale_age(x)):
            lines.append(f"- [{j['title']}]({j['url']}) — {posting_age_str(j)}")
        lines.append("")

    if board_hits:
        lines.append("## 📋 Board agenda keyword hits")
        for h in board_hits:
            lines.append(f"- **{h['district']}** — `{h['keyword']}` — {h['snippet']} "
                         f"([agenda]({h['url']}))")
        lines.append("")

    if errors:
        lines.append("## ⚠️ Fetch errors")
        for e in errors:
            lines.append(f"- {e}")
        lines.append("")

    lines.append(f"_Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} by "
                 f"District Demand Monitor._")
    REPORT_PATH.write_text("\n".join(lines))

    # ------------------------------------------------------------ CSV export
    today_d = date.fromisoformat(today)
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow([
        "district", "title", "url",
        "posted_date", "posted_age_days",
        "days_tracked", "first_seen",
        "stale", "new_to_monitor"
    ])
    for j in sorted(active, key=lambda x: (x["district"], -stale_age(x))):
        posted_d = parse_posted_date(j.get("posted", ""))
        posted_age = (today_d - posted_d).days if posted_d else ""
        writer.writerow([
            j["district"],
            j["title"],
            j["url"],
            j.get("posted", ""),
            posted_age,
            j["days_tracked"],
            j["first_seen"],
            "yes" if stale_age(j) >= cfg["stale_days"] else "no",
            "yes" if j["first_seen"] == today else "no",
        ])
    CSV_PATH.write_text(csv_buf.getvalue())

    print(f"Report written to {REPORT_PATH}")
    print(f"CSV written to {CSV_PATH}")
    print(f"  active: {len(active)} | stale: {len(stale)} | new: {len(fresh)} "
          f"| errors: {len(errors)}")
    if errors:
        print("  ⚠ some fetches failed — see report and README troubleshooting")

    # ------------------------------------------------------------ Google Sheets upload
    upload_to_sheets(active, stale, today, cfg)


# ---------------------------------------------------------------- Google Sheets

def upload_to_sheets(active, stale, today, cfg):
    """
    Upload the active postings to the configured Google Sheet.
    Requires two environment variables:
      GOOGLE_SERVICE_ACCOUNT_JSON  — full JSON key file contents (set as Replit secret)
      GOOGLE_SHEET_ID              — the spreadsheet ID from the Sheet URL
    Silently skips if either variable is missing.
    """
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    if not sa_json or not sheet_id:
        return

    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError:
        print("  ⚠ gspread not installed — skipping Sheets upload")
        return

    try:
        creds_dict = json.loads(sa_json)
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(sheet_id)

        # Use or create a worksheet named after today's date.
        ws_title = today
        try:
            ws = sh.worksheet(ws_title)
            ws.clear()
        except gspread.exceptions.WorksheetNotFound:
            ws = sh.add_worksheet(title=ws_title, rows=500, cols=10)

        header = [
            "District", "Title", "URL",
            "Posted Date", "Posted Age (days)",
            "Days Tracked", "First Seen",
            "Stale (≥30d)", "New to Monitor"
        ]

        def stale_age_local(j):
            posted_d = parse_posted_date(j.get("posted", ""))
            if posted_d:
                return (date.fromisoformat(today) - posted_d).days
            return j["days_tracked"]

        today_d = date.fromisoformat(today)
        rows = [header]
        for j in sorted(active, key=lambda x: (x["district"], -stale_age_local(x))):
            posted_d = parse_posted_date(j.get("posted", ""))
            posted_age = (today_d - posted_d).days if posted_d else ""
            rows.append([
                j["district"],
                j["title"],
                j["url"],
                j.get("posted", ""),
                posted_age,
                j["days_tracked"],
                j["first_seen"],
                "yes" if stale_age_local(j) >= cfg["stale_days"] else "no",
                "yes" if j["first_seen"] == today else "no",
            ])

        ws.update(rows, value_input_option="USER_ENTERED")
        print(f"  ✓ Google Sheet updated: {len(rows)-1} rows written to tab '{ws_title}'")

    except Exception as e:
        print(f"  ⚠ Google Sheets upload failed: {e}")


# ---------------------------------------------------------------- webhook server

def start_webhook_server(port, webhook_secret, board_browser):
    """
    Start a tiny HTTP server that accepts POST /run-monitor requests.
    Used by external cron services (e.g. cron-job.org) to trigger daily runs.
    Requests must include the header  X-Webhook-Secret: <WEBHOOK_SECRET>.
    """
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            print(f"[webhook] {fmt % args}")

        def do_GET(self):
            if self.path == "/healthz":
                self._respond(200, "ok")
            else:
                self._respond(404, "not found")

        def do_POST(self):
            if self.path != "/run-monitor":
                self._respond(404, "not found")
                return
            secret = self.headers.get("X-Webhook-Secret", "")
            if webhook_secret and secret != webhook_secret:
                self._respond(403, "forbidden")
                return
            self._respond(202, "accepted — running monitor in background")
            # Run in a background thread so the HTTP response returns immediately.
            threading.Thread(
                target=run,
                kwargs={"board_browser": board_browser},
                daemon=True
            ).start()

        def _respond(self, code, body):
            encoded = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = HTTPServer(("0.0.0.0", port), Handler)
    print(f"Webhook server listening on port {port}  (POST /run-monitor)")
    print(f"  Health check: GET /healthz")
    server.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="run with bundled sample data")
    ap.add_argument("--report-only", action="store_true",
                    help="rebuild report from state.json without fetching")
    ap.add_argument("--board-browser", action="store_true",
                    help="use Chromium browser as fallback for board agenda pages that "
                         "block plain HTTP requests (e.g. BoardDocs 403s)")
    ap.add_argument("--serve", action="store_true",
                    help="start webhook server for external cron triggers instead of "
                         "running immediately (use with --board-browser as needed)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8090)),
                    help="port for the webhook server (default: $PORT or 8090)")
    args = ap.parse_args()

    if args.serve:
        secret = os.environ.get("WEBHOOK_SECRET", "")
        if not secret:
            print("⚠  WEBHOOK_SECRET env var not set — server will accept unauthenticated requests")
        start_webhook_server(args.port, secret, board_browser=args.board_browser)
    else:
        run(mock=args.mock, report_only=args.report_only, board_browser=args.board_browser)
