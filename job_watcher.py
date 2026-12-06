import requests
import json
import os
import time
from bs4 import BeautifulSoup
from datetime import datetime
import re
import psycopg2
from psycopg2.extras import execute_values

# ============================================================
#  CONFIG — all values come from Railway environment variables
# ============================================================
TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
DATABASE_URL     = os.environ.get("DATABASE_URL", "")   # Neon connection string

LOCATION            = "Egypt"
TIME_FILTER_SECONDS = 3600   # only jobs posted in the last 1 hour
# ============================================================

# Keywords that MUST appear somewhere in the job title or description
KEYWORDS_REQUIRED = [
    ".net", ".net core", "c#", "dotnet",
    "asp.net", "asp .net", "entity framework", "ef core"
]

# Job titles we care about — anything else is skipped immediately
TITLE_KEYWORDS = [
    "developer",
    "engineer",
    "specialist",
    "architect",
    "programmer",
    "analyst",
    "consultant",
    "lead",
    "officer",
    "technician",
    "application",
    "software",
    "backend",
    "fullstack",
    "full stack",
    "full-stack",
]

# Words in the title that flag a posting as an internship — skip these
INTERNSHIP_KEYWORDS = ["intern", "internship", "training", "trainee", "graduate"]

# Search terms sent to LinkedIn
SEARCH_TERMS = [
    "software developer",
    "software engineer",
    "backend developer",
    "backend engineer",
    ".net developer",
    ".net engineer",
    ".net specialist",
    "application developer",
    "application development",
    "software specialist",
]

# ── Blocked companies (exact match, lowercase) ───────────────
BLOCKED_COMPANIES = {
    "bairesdev",
    "micro1",
    "jobs ai",
}

# ── Blocked description phrases ──────────────────────────────
BLOCKED_DESCRIPTION_PHRASES = [
    "joveo",
    "recruitment advertising platform",
    "real-time bidding",
    "jobsai",
    "jobs-ai",
]

# ── Egypt location validation ─────────────────────────────────
# LinkedIn's guest API now injects promoted/sponsored listings regardless
# of the location parameter — these terms guard against that.
EGYPT_LOCATION_TERMS = [
    "egypt",
    "cairo",
    "giza",
    "alexandria",
    "heliopolis",
    "nasr city",
    "new cairo",
    "6th of october",
    "sixth of october",
    "zamalek",
    "maadi",
    "obour",
    "dokki",
    "mohandessin",
    "agouza",
    "mansoura",
    "tanta",
    "suez",
    "ismailia",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

# ── Neon persistence ─────────────────────────────────────────

def get_db():
    return psycopg2.connect(DATABASE_URL)


def ensure_table():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS seen_jobs (
                    job_id TEXT PRIMARY KEY,
                    seen_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
        conn.commit()


def load_seen_jobs():
    ensure_table()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT job_id FROM seen_jobs")
            return set(row[0] for row in cur.fetchall())


def save_seen_jobs(new_ids):
    """Inserts only the new job IDs; existing ones are ignored via ON CONFLICT."""
    if not new_ids:
        return
    with get_db() as conn:
        with conn.cursor() as cur:
            execute_values(
                cur,
                "INSERT INTO seen_jobs (job_id) VALUES %s ON CONFLICT DO NOTHING",
                [(job_id,) for job_id in new_ids],
            )
        conn.commit()
    print(f"  [Neon] {len(new_ids)} job ID(s) saved ✅")



# ── Telegram ──────────────────────────────────────────────────

def send_telegram(message, chat_id=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id"                 : chat_id or TELEGRAM_CHAT_ID,
        "text"                    : message,
        "parse_mode"              : "HTML",
        "disable_web_page_preview": False,
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        r.raise_for_status()
    except Exception as e:
        print(f"[Telegram error] {e}")


# ── LinkedIn scraping ─────────────────────────────────────────

def search_jobs(keyword, location):
    url    = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    params = {
        "keywords": keyword,
        "location": location,
        "f_TPR"   : f"r{TIME_FILTER_SECONDS}",
        "start"   : 0,
        "count"   : 25,
    }
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=15)
        if r.status_code == 429:
            print("[LinkedIn] Rate-limited, waiting 60s...")
            time.sleep(60)
            return []
        r.raise_for_status()
        soup  = BeautifulSoup(r.text, "html.parser")
        cards = soup.find_all("li")
        jobs  = []
        for card in cards:
            job_id_tag = card.find("div", {"data-entity-urn": True})
            if not job_id_tag:
                continue
            job_id = job_id_tag["data-entity-urn"].split(":")[-1]

            title_tag   = card.find("h3")
            company_tag = card.find("h4")
            loc_tag     = card.find("span", class_=re.compile("job-search-card__location"))

            jobs.append({
                "id"      : job_id,
                "title"   : title_tag.get_text(strip=True)   if title_tag   else "Unknown Title",
                "company" : company_tag.get_text(strip=True) if company_tag else "Unknown Company",
                "location": loc_tag.get_text(strip=True)     if loc_tag     else "",
                "url"     : f"https://www.linkedin.com/jobs/view/{job_id}",
            })
        return jobs
    except Exception as e:
        print(f"[Search error] {e}")
        return []


def get_job_description(job_id):
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        tag  = soup.find("div", class_=re.compile("description|show-more-less-html"))
        return tag.get_text(" ", strip=True).lower() if tag else r.text.lower()
    except Exception as e:
        print(f"[Description error for {job_id}] {e}")
        return ""


def clean_description(text):
    """Strip URLs so domain extensions like .net inside links don't trigger keyword matches."""
    return " ".join(w for w in text.split() if "://" not in w and not w.startswith("www."))


def is_spam_description(description):
    return any(phrase in description for phrase in BLOCKED_DESCRIPTION_PHRASES)


def is_egypt_job(job):
    """
    Validates that the job is actually located in Egypt.
    LinkedIn's guest API injects promoted listings that ignore the location
    parameter, so we must check the scraped location field ourselves.
    """
    loc = job["location"].lower()
    return any(term in loc for term in EGYPT_LOCATION_TERMS)


def job_matches(job, description):
    title    = job["title"].lower()
    combined = (title + " " + clean_description(description)).lower()

    # Skip internships / training programs entirely
    if any(kw in title for kw in INTERNSHIP_KEYWORDS):
        return False

    # Must be a relevant role by title
    if not any(kw in title for kw in TITLE_KEYWORDS):
        return False

    # Must mention .NET or C# somewhere in title or description
    return any(kw in combined for kw in KEYWORDS_REQUIRED)


# ── Main loop ─────────────────────────────────────────────────

def check_jobs(silent=False):
    timestamp = datetime.now().strftime("%H:%M:%S")
    if silent:
        print(f"[{timestamp}] First run — seeding seen jobs (no notifications)...")
    else:
        print(f"[{timestamp}] Checking for new jobs...")

    seen = load_seen_jobs()

    all_jobs = {}
    for term in SEARCH_TERMS:
        jobs = search_jobs(term, LOCATION)
        for job in jobs:
            all_jobs[job["id"]] = job
        time.sleep(2)

    print(f"  {len(all_jobs)} recent listing(s) found.")

    new_jobs_found = False

    for job_id, job in all_jobs.items():
        if job_id in seen:
            continue

        seen.add(job_id)
        new_jobs_found = True

        if silent:
            print(f"  (seed) {job['title']} @ {job['company']}")
            continue

        # Block known spammy companies before any HTTP call
        if job["company"].strip().lower() in BLOCKED_COMPANIES:
            print(f"  ✗ Blocked company: {job['company']} — {job['title']}")
            continue

        title_lower = job["title"].lower()

        # Reject jobs LinkedIn served outside Egypt (promoted listings bypass
        # the location filter on LinkedIn's side — we enforce it ourselves)
        if not is_egypt_job(job):
            print(f"  ✗ Location skip: {job['title']} @ {job['company']} ({job['location']})")
            continue

        # Skip internships immediately, no HTTP call needed
        if any(kw in title_lower for kw in INTERNSHIP_KEYWORDS):
            print(f"  ✗ Internship skip: {job['title']}")
            continue

        # Skip irrelevant titles without making any HTTP call
        if not any(kw in title_lower for kw in TITLE_KEYWORDS):
            print(f"  ✗ Title skip: {job['title']}")
            continue

        description = get_job_description(job_id)
        time.sleep(1.5)

        # Block spam aggregators by description fingerprint
        if is_spam_description(description):
            print(f"  ✗ Blocked spam: {job['title']} @ {job['company']}")
            continue

        if job_matches(job, description):
            msg = (
                f"🚨 <b>New .NET / C# Job in Egypt!</b>\n\n"
                f"📌 <b>{job['title']}</b>\n"
                f"🏢 {job['company']}\n"
                f"📍 {job['location']}\n"
                f"🕐 Posted within the last hour\n\n"
                f"🔗 <a href='{job['url']}'>View on LinkedIn</a>"
            )
            print(f"  ✅ MATCH → {job['title']} @ {job['company']}")
            send_telegram(msg)
        else:
            print(f"  ✗ No match: {job['title']}")

    if new_jobs_found:
        save_seen_jobs(seen)
    else:
        print("  No new jobs this cycle.")



if __name__ == "__main__":
    print("LinkedIn Job Watcher — Egypt | .NET & C# jobs only")
    print("Mode: GitHub Actions + Neon (single run)\n")

    first_run = (load_seen_jobs() == set())
    check_jobs(silent=first_run)

    print("Run complete.")
