#!/usr/bin/env python3
"""
Multi-Profile Job Search Aggregator — Daily Automated Scraper
-------------------------------------------------------------
Reads:
  - data/profiles.json
  - data/seen_jobs.json
  - data/jobs.json

Incremental Sync Window (tracked per profile in data/seen_jobs.json):
  - First sync for a profile:  past 30 days (720h) | DDG timelimit="m" | Remote cutoff=30d
  - Every subsequent sync:     past 24 hours (24h) | DDG timelimit="d" | Remote cutoff=24h

Fetches jobs concurrently across:
  1. Job Boards via python-jobspy (LinkedIn Jobs, Indeed, Google Jobs)
  2. LinkedIn Hiring Posts via ddgs / duckduckgo-search (consolidated OR dorks)
  3. Worldwide Remote APIs & RSS (Remotive, Arbeitnow, WeWorkRemotely)

Applies:
  - Strict zero-repeat deduplication (normalized URL + composite title|company hash)
  - Hard lookback date filtering
  - Experience-level filtering
  - Learned negative keyword exclusion & downweighting
  - Adaptive scoring using core_keywords + boosted_keywords

Writes updated:
  - data/jobs.json
  - data/seen_jobs.json
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import logging
import os
import random
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

try:
    from jobspy import scrape_jobs
except ImportError:
    scrape_jobs = None  # type: ignore[assignment]

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS  # type: ignore[no-redef]
    except ImportError:
        DDGS = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
PROFILES_PATH = DATA_DIR / "profiles.json"
JOBS_PATH = DATA_DIR / "jobs.json"
SEEN_JOBS_PATH = DATA_DIR / "seen_jobs.json"

DEFAULT_TZ = os.getenv("JOB_FETCH_TZ", "Asia/Dubai")
INITIAL_LOOKBACK_HOURS = int(os.getenv("INITIAL_LOOKBACK_HOURS", "720"))  # 30 days on first run
DAILY_LOOKBACK_HOURS = int(os.getenv("DAILY_LOOKBACK_HOURS", "24"))       # 24 hours on subsequent runs
JOBSPY_RESULTS_WANTED = int(os.getenv("JOBSPY_RESULTS_WANTED", "100"))
JOBSPY_WORKERS = int(os.getenv("JOBSPY_WORKERS", "4"))
LINKEDIN_MAX_PAGES = int(os.getenv("LINKEDIN_MAX_PAGES", "3"))  # 10 jobs/page -> up to 30/query with 429 retry
LINKEDIN_MAX_SECONDS_PER_PROFILE = int(os.getenv("LINKEDIN_MAX_SECONDS_PER_PROFILE", "90"))
DDG_BACKEND = os.getenv("DDG_BACKEND", "brave,startpage,yahoo,duckduckgo")
DDG_MAX_RESULTS = int(os.getenv("DDG_MAX_RESULTS", "50"))
DDG_MAX_SECONDS_PER_PROFILE = int(os.getenv("DDG_MAX_SECONDS_PER_PROFILE", "60"))
ARBEITNOW_MAX_PAGES = int(os.getenv("ARBEITNOW_MAX_PAGES", "8"))

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, application/xml, text/xml, */*;q=0.8",
}

# Tracking query parameters stripped during URL normalization
TRACKING_PARAM_PREFIXES = ("utm_", "mc_", "fb", "gclid", "msclkid", "trk", "li_")
TRACKING_PARAMS_EXACT = {
    "ref",
    "refid",
    "referrer",
    "trackingid",
    "currentjobid",
    "ebp",
    "lipi",
    "midtoken",
    "midsig",
    "rcm",
    "source",
    "src",
    "campaign",
    "clickid",
    "gh_src",
    "lever-source",
    "lever-origin",
    "ashby_jid",
    "vjs",
    "from",
    "tk",
    "advn",
    "adid",
    "bb",
    "xkcb",
    "position",
    "pagenum",
}

# Canonicalize redundant location synonyms before issuing JobSpy queries
LOCATION_CANONICAL_SYNONYMS: dict[str, str] = {
    "uae": "United Arab Emirates",
    "u.a.e": "United Arab Emirates",
    "u.a.e.": "United Arab Emirates",
    "united arab emirates": "United Arab Emirates",
    "uk": "United Kingdom",
    "u.k": "United Kingdom",
    "u.k.": "United Kingdom",
    "united kingdom": "United Kingdom",
    "us": "United States",
    "usa": "United States",
    "u.s.a": "United States",
    "united states": "United States",
    "ksa": "Saudi Arabia",
    "saudi arabia": "Saudi Arabia",
    "remote": "Remote",
    "worldwide": "Remote",
    "anywhere": "Remote",
    "global": "Remote",
}

# Map common city / region keywords to Indeed country strings supported by python-jobspy
COUNTRY_INDEED_MAP: list[tuple[tuple[str, ...], str]] = [
    (("uae", "united arab emirates", "dubai", "abu dhabi", "sharjah", "ajman", "ras al khaimah"), "United Arab Emirates"),
    (("saudi", "riyadh", "jeddah", "dammam", "ksa"), "Saudi Arabia"),
    (("qatar", "doha"), "Qatar"),
    (("bahrain", "manama"), "Bahrain"),
    (("kuwait",), "Kuwait"),
    (("oman", "muscat"), "Oman"),
    (("uk", "united kingdom", "london", "manchester", "edinburgh", "birmingham", "bristol", "england", "scotland"), "UK"),
    (("germany", "berlin", "munich", "frankfurt", "hamburg", "deutschland"), "Germany"),
    (("netherlands", "amsterdam", "rotterdam", "utrecht", "holland"), "Netherlands"),
    (("france", "paris", "lyon", "marseille"), "France"),
    (("spain", "madrid", "barcelona", "valencia"), "Spain"),
    (("italy", "milan", "rome", "turin"), "Italy"),
    (("ireland", "dublin", "cork"), "Ireland"),
    (("switzerland", "zurich", "geneva", "basel"), "Switzerland"),
    (("sweden", "stockholm", "gothenburg"), "Sweden"),
    (("poland", "warsaw", "krakow"), "Poland"),
    (("portugal", "lisbon", "porto"), "Portugal"),
    (("austria", "vienna"), "Austria"),
    (("belgium", "brussels", "antwerp"), "Belgium"),
    (("denmark", "copenhagen"), "Denmark"),
    (("norway", "oslo"), "Norway"),
    (("finland", "helsinki"), "Finland"),
    (("canada", "toronto", "vancouver", "montreal", "ottawa", "calgary"), "Canada"),
    (("australia", "sydney", "melbourne", "brisbane", "perth"), "Australia"),
    (("new zealand", "auckland", "wellington"), "New Zealand"),
    (("singapore",), "Singapore"),
    (("india", "bangalore", "bengaluru", "mumbai", "delhi", "hyderabad", "pune", "chennai", "gurugram", "noida"), "India"),
    (("japan", "tokyo", "osaka"), "Japan"),
    (("hong kong",), "Hong Kong"),
    (("malaysia", "kuala lumpur"), "Malaysia"),
    (("philippines", "manila"), "Philippines"),
    (("indonesia", "jakarta"), "Indonesia"),
    (("south africa", "cape town", "johannesburg"), "South Africa"),
    (("brazil", "sao paulo", "rio de janeiro"), "Brazil"),
    (("mexico", "mexico city"), "Mexico"),
    (("egypt", "cairo"), "Egypt"),
    (("pakistan", "karachi", "lahore", "islamabad"), "Pakistan"),
    (("europe", "eu", "emea"), "UK"),
    (("usa", "united states", "us", "new york", "san francisco", "seattle", "austin", "boston", "chicago", "los angeles", "remote", "worldwide", "global"), "USA"),
]

# Experience level detection patterns (ordered carefully to handle compound titles)
EXPERIENCE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Internship",
        re.compile(
            r"\b(intern|internship|co-?op|working student|summer analyst|student trainee|apprentice)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Director / Executive",
        re.compile(
            r"\b(chief\s+\w+\s+officer|c[eotpmf]o|vp|vice\s+president|svp|evp|avp|"
            r"director|head\s+of|managing\s+director|executive|general\s+manager|partner)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Lead / Staff",
        re.compile(
            r"\b(staff|principal|distinguished|fellow|tech\s+lead|team\s+lead|"
            r"engineering\s+manager|group\s+product\s+manager|lead\b|architect)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Senior",
        re.compile(
            r"\b(senior|sr\.?|iii\b|level\s*3|l5\b|l6\b)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Entry Level / Junior",
        re.compile(
            r"\b(junior|jr\.?|entry[- ]?level|new\s+grad|graduate|fresher|trainee|"
            r"level\s*1|associate(?!\s+(director|vp|vice\s+president|partner)))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Mid-Senior Level",
        re.compile(
            r"\b(mid[- ]?level|mid[- ]?senior|intermediate|ii\b|level\s*2|l4\b)\b",
            re.IGNORECASE,
        ),
    ),
]

REMOTE_LOCATION_TOKENS = {"remote", "worldwide", "anywhere", "global", "work from home", "wfh"}

# Truly borderless/worldwide remote labels (no specific foreign country attached)
BORDERLESS_REMOTE_PATTERNS = re.compile(
    r"^(remote(\s+job|\s+only|\s+work)?|worldwide(\s*\(remote\))?|anywhere(\s+in\s+the\s+world)?|"
    r"global(\s+remote)?|100%\s*remote|work\s+from\s+home|wfh|unspecified)$",
    re.IGNORECASE,
)

# Regional groups & country/city hierarchies used to verify location eligibility
REGION_ALIASES: dict[str, set[str]] = {
    "uae": {
        "uae", "u.a.e", "united arab emirates", "dubai", "abu dhabi", "sharjah",
        "ajman", "ras al khaimah", "fujairah", "umm al quwain", "al ain", "emirates",
        "middle east", "mena", "gcc", "emea",
    },
    "saudi": {"saudi", "saudi arabia", "ksa", "riyadh", "jeddah", "dammam", "khobar", "middle east", "mena", "gcc", "emea"},
    "qatar": {"qatar", "doha", "middle east", "mena", "gcc", "emea"},
    "uk": {"uk", "u.k", "united kingdom", "london", "manchester", "edinburgh", "birmingham", "bristol", "glasgow", "england", "scotland", "wales", "britain", "emea", "europe"},
    "europe": {
        "europe", "eu", "emea", "germany", "berlin", "munich", "frankfurt", "hamburg",
        "netherlands", "amsterdam", "rotterdam", "france", "paris", "spain", "madrid", "barcelona",
        "italy", "milan", "rome", "ireland", "dublin", "switzerland", "zurich", "geneva",
        "sweden", "stockholm", "poland", "warsaw", "krakow", "portugal", "lisbon",
        "austria", "vienna", "belgium", "brussels", "denmark", "copenhagen", "norway", "oslo",
        "finland", "helsinki", "czech", "prague", "romania", "bucharest", "greece", "athens",
    },
    "usa": {
        "usa", "u.s.a", "u.s", "us", "united states", "america", "north america", "americas",
        "new york", "san francisco", "seattle", "austin", "boston", "chicago", "los angeles",
        "denver", "dallas", "atlanta", "miami", "tampa", "mountain view", "california", "texas",
    },
    "canada": {"canada", "toronto", "vancouver", "montreal", "ottawa", "calgary", "north america", "americas"},
    "india": {"india", "bangalore", "bengaluru", "mumbai", "delhi", "hyderabad", "pune", "chennai", "gurugram", "noida", "apac"},
    "singapore": {"singapore", "apac", "southeast asia"},
    "australia": {"australia", "sydney", "melbourne", "brisbane", "perth", "apac"},
}

# Explicit regional lockout phrases inside job titles/snippets/locations
REGIONAL_LOCKOUT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "usa",
        re.compile(
            r"\b(us[- ]only|usa[- ]only|u\.s\.?\s+only|united\s+states\s+only|"
            r"must\s+(?:be\s+located|reside|live|be\s+based)\s+in\s+(?:the\s+)?(?:us|usa|u\.s\.?|united\s+states)|"
            r"authorized\s+to\s+work\s+in\s+the\s+(?:us|usa|u\.s\.?|united\s+states)|"
            r"u\.?s\.?\s+citizens?\s+only|remote,?\s+usa?|,\s*[A-Z]{2},\s*USA)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "canada",
        re.compile(r"\b(canada[- ]only|must\s+(?:reside|be\s+based|be\s+located)\s+in\s+canada)\b", re.IGNORECASE),
    ),
    (
        "uk",
        re.compile(r"\b(uk[- ]only|u\.k\.?\s+only|united\s+kingdom\s+only|must\s+(?:reside|be\s+based)\s+in\s+the\s+uk)\b", re.IGNORECASE),
    ),
    (
        "europe",
        re.compile(
            r"\b(eu[- ]only|europe[- ]only|european\s+union\s+only|germany[- ]only|"
            r"must\s+(?:reside|be\s+based|be\s+located)\s+in\s+(?:the\s+)?(?:eu|europe|germany)|"
            r"gmbh)\b|\((?:m/w/d|m/f/d|f/m/d|m/f/x|w/m/d|d/m/w|de|germany)\)",
            re.IGNORECASE,
        ),
    ),
    (
        "latam",
        re.compile(r"\b(latam[- ]only|latin\s+america\s+only|americas[- ]only|north\s+america\s+only)\b", re.IGNORECASE),
    ),
    (
        "australia",
        re.compile(r"\b(australia[- ]only|anz[- ]only|must\s+reside\s+in\s+australia)\b", re.IGNORECASE),
    ),
]

# Foreign country/state indicators in a job's location field (reject unless user asked for that country)
US_STATE_LOCATION_RE = re.compile(r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY)(?:\s*,\s*(?:US|USA|United States))?$", re.IGNORECASE)
COMPANY_LEGAL_SUFFIX_RE = re.compile(r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|pjsc|fz-llc|fze|fzco|plc|gmbh|s\.a|co)\b\.?", re.IGNORECASE)

# Detect whether installed python-jobspy prefers `fetch_description` (v1.2+) or `linkedin_fetch_description`
_JOBSPY_SUPPORTS_FETCH_DESC = (
    scrape_jobs is not None and "fetch_description" in inspect.signature(scrape_jobs).parameters
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("job_fetcher")
# Silence verbose per-request HTTP debug logs from search libraries
for _noisy_logger in ("primp", "ddgs", "httpx", "urllib3"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Utility & Incremental Window Helpers
# ---------------------------------------------------------------------------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_utc_iso() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def today_date_str() -> str:
    try:
        tz = ZoneInfo(DEFAULT_TZ)
        return datetime.now(tz).strftime("%Y-%m-%d")
    except Exception:
        return now_utc().strftime("%Y-%m-%d")


def safe_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and (val != val):  # NaN check
        return ""
    text = str(val).strip()
    if text.lower() in {"nan", "none", "null", "nat"}:
        return ""
    return text


def clean_html(raw: str, max_len: int = 500) -> str:
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        text = soup.get_text(" ", strip=True)
    else:
        text = raw
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        logger.warning("Failed to read %s (%s); using default.", path, exc)
        return json.loads(json.dumps(default))


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp_path.replace(path)


def is_remote_location_label(loc: str) -> bool:
    low = loc.strip().lower()
    return any(tok in low for tok in REMOTE_LOCATION_TOKENS)


def deduplicate_query_locations(locations: list[str]) -> list[str]:
    """Collapse synonym locations (e.g. UAE + United Arab Emirates) for faster board queries."""
    deduped: list[str] = []
    seen_keys: set[str] = set()
    for loc in locations:
        cleaned = safe_str(loc)
        if not cleaned:
            continue
        canonical = LOCATION_CANONICAL_SYNONYMS.get(cleaned.lower(), cleaned)
        key = canonical.lower()
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(canonical)
    return deduped or ["Remote"]


def resolve_country_indeed(location: str) -> str:
    low = location.strip().lower()
    for needles, country in COUNTRY_INDEED_MAP:
        for needle in needles:
            if re.search(rf"(?:^|\b){re.escape(needle)}(?:\b|$)", low):
                return country
    return "USA"


def resolve_profile_sync_window(
    profile_seen_entry: dict[str, Any],
    override_hours: int | None = None,
) -> dict[str, Any]:
    """
    Determine incremental sync window for a profile:
      - First sync (no prior last_synced_at and no seen URLs): 30 days (720h)
      - Subsequent syncs: 24 hours (daily incremental window)
    """
    if override_hours is not None and override_hours > 0:
        hours = override_hours
        mode = f"custom_{hours}h"
    else:
        last_synced_raw = safe_str(profile_seen_entry.get("last_synced_at"))
        has_synced_before = bool(last_synced_raw) or bool(profile_seen_entry.get("urls"))
        if has_synced_before:
            hours = DAILY_LOOKBACK_HOURS
            # Auto-expand lookback if a scheduled run was skipped/delayed (gap-proof, capped at 7d)
            if last_synced_raw:
                try:
                    last_dt = datetime.fromisoformat(last_synced_raw.replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    elapsed_h = int(((now_utc() - last_dt).total_seconds() + 3599) // 3600) + 2
                    hours = max(DAILY_LOOKBACK_HOURS, min(168, elapsed_h))
                except Exception:
                    hours = DAILY_LOOKBACK_HOURS
            mode = f"daily_{hours}h"
        else:
            hours = INITIAL_LOOKBACK_HOURS
            mode = "initial_30d" if hours == 720 else f"initial_{hours}h"

    if hours <= 24:
        ddg_timelimit = "d"
        google_time_hint = "since yesterday"
    elif hours <= 168:
        ddg_timelimit = "w"
        google_time_hint = "past week"
    else:
        ddg_timelimit = "m"
        google_time_hint = "past month"

    return {
        "mode": mode,
        "lookback_hours": hours,
        "ddg_timelimit": ddg_timelimit,
        "google_time_hint": google_time_hint,
    }


def is_within_lookback_window(date_posted_str: str, lookback_hours: int) -> bool:
    """
    Check if a job's date_posted (YYYY-MM-DD or ISO timestamp) falls inside lookback_hours.
    Jobs without a posted date are allowed through (relies on board/DDG time filter + seen_jobs).
    """
    raw = safe_str(date_posted_str)
    if not raw:
        return True

    now = now_utc()
    try:
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            # Date-only string (YYYY-MM-DD): add 24h buffer for timezone boundaries
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            cutoff = (now - timedelta(hours=lookback_hours + 24)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            return dt >= cutoff
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt >= (now - timedelta(hours=lookback_hours + 6))
    except Exception:
        return True


def polite_sleep(min_s: float = 0.25, max_s: float = 0.65) -> None:
    time.sleep(random.uniform(min_s, max_s))


# ---------------------------------------------------------------------------
# Strict Zero-Repeat Deduplication
# ---------------------------------------------------------------------------


def normalize_url(url: str) -> str:
    """Normalize job/post URL by canonicalizing domains and stripping tracking params."""
    raw = safe_str(url)
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw.lstrip("/")

    try:
        parts = urlsplit(raw)
    except Exception:
        return raw.lower().strip().rstrip("/")

    scheme = "https"
    netloc = parts.netloc.lower().strip()
    path = parts.path.strip()

    # Canonicalize regional LinkedIn subdomains (e.g. ae.linkedin.com -> www.linkedin.com)
    if netloc == "linkedin.com" or netloc.endswith(".linkedin.com"):
        netloc = "www.linkedin.com"
        m_job = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
        if m_job:
            return f"https://www.linkedin.com/jobs/view/{m_job.group(1)}"
        if "/posts/" in path or "/feed/update/" in path:
            clean_path = re.sub(r"/+$", "", path)
            return f"https://www.linkedin.com{clean_path}"

    # Canonicalize Indeed viewjob URLs using the `jk` job key
    if "indeed." in netloc:
        query_dict = dict(parse_qsl(parts.query, keep_blank_values=False))
        jk = query_dict.get("jk") or query_dict.get("vjk")
        if jk:
            return f"https://www.indeed.com/viewjob?jk={jk}"

    # Strip tracking query parameters for all other URLs
    filtered_query = []
    for key, val in parse_qsl(parts.query, keep_blank_values=False):
        k_low = key.lower()
        if k_low in TRACKING_PARAMS_EXACT:
            continue
        if any(k_low.startswith(prefix) for prefix in TRACKING_PARAM_PREFIXES):
            continue
        filtered_query.append((key, val))
    filtered_query.sort()

    clean_path = re.sub(r"/+$", "", path) or "/"
    normalized_query = urlencode(filtered_query)
    return urlunsplit((scheme, netloc, clean_path, normalized_query, ""))


def normalize_text_key(text: str) -> str:
    low = safe_str(text).lower()
    low = re.sub(r"[^a-z0-9]+", " ", low)
    return re.sub(r"\s+", " ", low).strip()


def compute_composite_hash(title: str, company: str, fallback_url: str = "") -> str:
    norm_title = normalize_text_key(title)
    cleaned_company = COMPANY_LEGAL_SUFFIX_RE.sub(" ", safe_str(company))
    norm_company = normalize_text_key(cleaned_company) or normalize_text_key(company)
    if not norm_company and fallback_url:
        norm_company = normalize_text_key(fallback_url)
    raw_key = f"{norm_title}|{norm_company}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def make_job_id(profile_id: str, normalized_url: str, composite_hash: str) -> str:
    seed = f"{profile_id}|{normalized_url}|{composite_hash}"
    return "job_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Adaptive Relevance Filtering & Scoring
# ---------------------------------------------------------------------------


def detect_experience_levels(title: str, explicit_level: str = "", snippet: str = "") -> list[str]:
    """Detect seniority levels from job title (primary) and explicit metadata (secondary)."""
    detected: list[str] = []
    primary_text = f"{title} {explicit_level}".strip()

    for label, pattern in EXPERIENCE_PATTERNS:
        if pattern.search(primary_text):
            detected.append(label)

    if not detected and snippet:
        if re.search(r"\b(0[-–]1|0[-–]2|1[-–]2)\+?\s*years?\b", snippet, re.IGNORECASE):
            detected.append("Entry Level / Junior")
        elif re.search(r"\b(3[-–]5|3[-–]6|4[-–]6|2[-–]5)\+?\s*years?\b", snippet, re.IGNORECASE):
            detected.append("Mid-Senior Level")
        elif re.search(r"\b(5\+|6\+|7\+|8\+|5[-–]8|6[-–]10)\s*years?\b", snippet, re.IGNORECASE):
            detected.append("Senior")
        elif re.search(r"\b(10\+|12\+|15\+)\s*years?\b", snippet, re.IGNORECASE):
            detected.append("Lead / Staff")

    return detected


def matches_experience_level(
    title: str,
    explicit_level: str,
    snippet: str,
    allowed_levels: list[str],
) -> tuple[bool, str]:
    """Return (is_allowed, primary_detected_level)."""
    detected = detect_experience_levels(title, explicit_level, snippet)
    primary_label = detected[0] if detected else "Unspecified"

    if not allowed_levels:
        return True, primary_label

    allowed_set = set(allowed_levels)

    title_detected = detect_experience_levels(title, explicit_level, "")
    if title_detected:
        if any(lvl in allowed_set for lvl in title_detected):
            return True, title_detected[0]
        return False, title_detected[0]

    if detected:
        if any(lvl in allowed_set for lvl in detected):
            return True, detected[0]
        if "Mid-Senior Level" in allowed_set and detected[0] in {"Senior", "Entry Level / Junior"}:
            return True, detected[0]
        return False, detected[0]

    exclusive_edge_levels = {"Internship", "Director / Executive"}
    if allowed_set.issubset(exclusive_edge_levels):
        return False, primary_label
    return True, primary_label


def normalize_unicode_text(text: str) -> str:
    """Normalize fancy Unicode bold/italic fonts (e.g. 𝗥𝗲𝗮𝗰𝘁.𝗷𝘀 -> React.js) for accurate matching."""
    return unicodedata.normalize("NFKC", safe_str(text))


def contains_term(text: str, term: str) -> bool:
    clean_term = normalize_unicode_text(term).strip()
    norm_text = normalize_unicode_text(text)
    if not clean_term or not norm_text:
        return False
    escaped = re.escape(clean_term)
    prefix = r"(?<!\w)" if re.match(r"^\w", clean_term) else ""
    suffix = r"(?!\w)" if re.search(r"\w$", clean_term) else ""
    if re.search(f"{prefix}{escaped}{suffix}", norm_text, re.IGNORECASE):
        return True
    # Also match common punctuation/spacing variants: "Node.js" <-> "Nodejs", "Full Stack" <-> "Fullstack"
    compact_term = re.sub(r"[\s.\-]+", "", clean_term)
    if len(compact_term) >= 4 and compact_term.lower() != clean_term.lower():
        if re.search(rf"(?<!\w){re.escape(compact_term)}(?!\w)", norm_text, re.IGNORECASE):
            return True
    return False


def expand_profile_location_terms(profile_locations: list[str]) -> tuple[set[str], set[str], bool]:
    """
    Expand user-configured locations into:
      - allowed_terms: normalized cities/countries/regions matching user's targets
      - allowed_region_keys: high-level region keys ('uae', 'usa', 'europe', etc.)
      - wants_remote: whether user wants worldwide/remote roles
    """
    allowed_terms: set[str] = set()
    allowed_region_keys: set[str] = set()
    wants_remote = False

    for raw_loc in profile_locations:
        low = safe_str(raw_loc).lower()
        if not low:
            continue
        if is_remote_location_label(low):
            wants_remote = True
            continue
        allowed_terms.add(low)
        for region_key, aliases in REGION_ALIASES.items():
            if low in aliases or any(re.search(rf"(?:^|\b){re.escape(a)}(?:\b|$)", low) for a in aliases if len(a) > 2):
                allowed_region_keys.add(region_key)
                # Add sibling country/region labels (e.g., Abu Dhabi -> UAE, Emirates, MENA, EMEA)
                allowed_terms.update(aliases)

    return allowed_terms, allowed_region_keys, wants_remote


def is_location_eligible(job: dict[str, Any], profile_locations: list[str]) -> bool:
    """
    Strict geographic eligibility filter:
      - If no locations are selected in the profile: restricts strictly to truly borderless
        Worldwide / Anywhere / plain Remote roles (never pulls random US/EU-locked listings).
      - Accepts jobs whose location matches the profile's target cities/countries/regions.
      - Accepts truly borderless Worldwide / Anywhere / plain Remote jobs when 'Remote' is configured.
      - Rejects foreign country-locked listings (e.g., 'Remote, USA', 'Austin, TX, USA',
        'London, UK', 'Berlin, Germany (Remote)', 'US Only', 'Europe Only') unless the user
        explicitly included that country/region in profile.locations!
    """
    effective_locations = [safe_str(l) for l in (profile_locations or []) if safe_str(l)]
    if not effective_locations:
        effective_locations = ["Worldwide"]

    allowed_terms, allowed_region_keys, wants_remote = expand_profile_location_terms(effective_locations)
    job_loc = safe_str(job.get("location"))
    job_loc_low = job_loc.lower()
    title_and_snippet = f"{safe_str(job.get('title'))} {safe_str(job.get('snippet'))}"

    # 1. Check explicit regional lockouts in location/title/snippet/company (e.g. "USA Only", "EU Only", "GmbH (m/f/d)")
    check_text = f"{job_loc} {title_and_snippet} {safe_str(job.get('company'))}"
    for region_key, lockout_re in REGIONAL_LOCKOUT_PATTERNS:
        if region_key in allowed_region_keys:
            continue
        if lockout_re.search(check_text):
            return False

    # 1b. Arbeitnow is a Europe/Germany/UK/NL board — only allow its generic "Remote" jobs if user targets Europe/UK
    source_detail_low = safe_str(job.get("source_detail")).lower()
    url_low = safe_str(job.get("url")).lower()
    if source_detail_low == "arbeitnow" or "arbeitnow." in url_low:
        direct_target_hit = any(
            (re.search(rf"(?:^|\b){re.escape(t)}(?:\b|$)", job_loc_low) if len(t) <= 2 else t in job_loc_low)
            for t in allowed_terms
        )
        if not direct_target_hit and not allowed_region_keys.intersection({"europe", "uk"}):
            return False

    # 2. Check US state suffix like "Austin, TX, USA" or "Seattle, WA" unless user wants USA
    if "usa" not in allowed_region_keys:
        if US_STATE_LOCATION_RE.search(job_loc) or re.search(r"(?:^|\b)(usa|united states)(?:\b|$)", job_loc_low):
            return False

    # 3. Direct match with any of the profile's target cities/countries/regions
    for term in allowed_terms:
        if len(term) <= 2:
            if re.search(rf"(?:^|\b){re.escape(term)}(?:\b|$)", job_loc_low):
                return True
        elif term in job_loc_low:
            return True

    # 4. Truly borderless/worldwide remote check (no foreign city/country attached!)
    if wants_remote:
        cleaned_loc = re.sub(r"\s+", " ", job_loc_low).strip(" -|/,()")
        if not cleaned_loc or BORDERLESS_REMOTE_PATTERNS.match(cleaned_loc):
            return True
        # Also allow explicit multi-region remote labels that include user's broad region (e.g. "EMEA Remote")
        if "emea" in cleaned_loc and allowed_region_keys.intersection({"uae", "saudi", "qatar", "uk", "europe"}):
            return True
        if ("mena" in cleaned_loc or "middle east" in cleaned_loc) and allowed_region_keys.intersection({"uae", "saudi", "qatar"}):
            return True
        if ("worldwide" in cleaned_loc or "anywhere" in cleaned_loc or "global" in cleaned_loc):
            # Make sure it doesn't say "Worldwide except..." or pair with a foreign country lock
            return True

    return False


def evaluate_and_score_job(
    job: dict[str, Any],
    profile: dict[str, Any],
    require_keyword_match: bool = False,
) -> tuple[bool, float, list[str], str]:
    """
    Filter & score a candidate job for a profile.
    Returns (accepted, score, matched_keywords, detected_experience_level).
    """
    title = normalize_unicode_text(job.get("title"))
    company = normalize_unicode_text(job.get("company"))
    snippet = normalize_unicode_text(job.get("snippet"))
    location = normalize_unicode_text(job.get("location"))
    explicit_level = normalize_unicode_text(job.get("experience_level"))

    if not title or not safe_str(job.get("url")):
        return False, 0.0, [], "Unspecified"

    # 0. Strict geographic & remote eligibility filter
    profile_locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)]
    if not is_location_eligible(job, profile_locations):
        return False, 0.0, [], "Unspecified"

    title_and_company = f"{title} {company}"
    full_text = f"{title} {company} {snippet} {location}"

    # 1. Hard negative keyword exclusion
    for neg in profile.get("negative_keywords") or []:
        neg_clean = safe_str(neg)
        if not neg_clean:
            continue
        if contains_term(title_and_company, neg_clean):
            return False, 0.0, [], "Unspecified"
        if " " in neg_clean and contains_term(snippet, neg_clean):
            return False, 0.0, [], "Unspecified"

    # 2. Experience level filter
    allowed_levels = profile.get("experience_levels") or []
    level_ok, detected_level = matches_experience_level(title, explicit_level, snippet, allowed_levels)
    if not level_ok:
        return False, 0.0, [], detected_level

    # 3. Positive scoring
    score = 10.0
    matched_keywords: list[str] = []

    target_roles = [safe_str(r) for r in (profile.get("target_roles") or []) if safe_str(r)]
    core_keywords = [safe_str(k) for k in (profile.get("core_keywords") or []) if safe_str(k)]
    boosted_keywords: dict[str, Any] = profile.get("boosted_keywords") or {}
    downweighted_terms: dict[str, Any] = profile.get("downweighted_terms") or {}

    # Generic seniority/title noise tokens that should NOT count as a role match on their own
    generic_role_words = {"senior", "junior", "lead", "staff", "principal", "associate", "mid", "level", "manager", "specialist", "consultant", "engineer", "developer"}

    # Detect obvious non-software trades/engineering fields when profile is software/tech focused
    profile_blob = " ".join(target_roles + core_keywords).lower()
    is_tech_profile = bool(
        re.search(r"\b(software|full\s*stack|backend|frontend|java|python|react|node|cloud|devops|data|ai|ml|web|mobile|ios|android|kubernetes|aws)\b", profile_blob)
    )
    non_tech_trade_re = re.compile(
        r"\b(hvac|piping|civil|mechanical|electrical|mep|mining|hydrology|stormwater|acoustic|"
        r"chiller|ductman|land\s+surveyor|draftsman|tekla|estimation\s+engineer|procurement|"
        r"plumbing|structural\s+engineer|geotechnical|mechatronics|facade|welder|carpenter|"
        r"nurse|pharmacist|dentist|driver|waiter|housekeeping|receptionist)\b",
        re.IGNORECASE,
    )
    if is_tech_profile and non_tech_trade_re.search(title):
        return False, 0.0, [], detected_level

    role_hit = False
    for role in target_roles:
        if contains_term(title, role):
            score += 32.0
            role_hit = True
            if role not in matched_keywords:
                matched_keywords.append(role)
        else:
            role_tokens = [t for t in normalize_text_key(role).split() if len(t) > 2]
            if role_tokens:
                hits = sum(1 for t in role_tokens if contains_term(title, t))
                specific_hits = sum(
                    1 for t in role_tokens if t not in generic_role_words and contains_term(title, t)
                )
                ratio = hits / len(role_tokens)
                if (ratio >= 0.66 and specific_hits >= 1) or specific_hits >= 2:
                    score += 18.0
                    role_hit = True
                elif specific_hits >= 1:
                    score += 8.0 * specific_hits
                    # Also accept single domain-specific title match paired with 'engineer'/'developer'/'architect'
                    if re.search(r"\b(engineer|developer|architect|programmer|coder)\b", title, re.IGNORECASE):
                        role_hit = True

    core_hits = 0
    title_kw_hits = 0
    for kw in core_keywords:
        if contains_term(title, kw):
            score += 12.0
            core_hits += 1
            title_kw_hits += 1
            if kw not in matched_keywords:
                matched_keywords.append(kw)
        elif contains_term(snippet, kw):
            score += 5.0
            core_hits += 1
            if kw not in matched_keywords:
                matched_keywords.append(kw)

    boost_hits = 0
    for term, raw_weight in boosted_keywords.items():
        try:
            weight = float(raw_weight)
        except (TypeError, ValueError):
            continue
        if weight <= 0:
            continue
        if contains_term(title, term):
            score += min(weight, 5.0) * 10.0
            boost_hits += 1
            title_kw_hits += 1
            if term not in matched_keywords:
                matched_keywords.append(term)
        elif contains_term(f"{company} {snippet}", term):
            score += min(weight, 5.0) * 5.0
            boost_hits += 1

    # Strict relevance gate across ALL sources (prevents unrelated sponsored/noisy listings
    # like 'Chiller Technician', 'Land Surveyor', 'Ductman' from ever entering the feed)
    if target_roles or core_keywords:
        if require_keyword_match:
            if not role_hit and title_kw_hits == 0 and (core_hits + boost_hits) < 2:
                return False, 0.0, [], detected_level
        else:
            # Even for direct board queries, require at least a role match, a title skill match, or >=2 skill matches
            if not role_hit and title_kw_hits == 0 and (core_hits + boost_hits) < 2:
                return False, 0.0, [], detected_level

    penalty = 0.0
    for term, raw_weight in downweighted_terms.items():
        try:
            weight = float(raw_weight)
        except (TypeError, ValueError):
            continue
        if weight <= 0:
            continue
        if contains_term(title_and_company, term):
            penalty += min(weight, 5.0) * 10.0
        elif contains_term(snippet, term):
            penalty += min(weight, 5.0) * 4.0

    score -= penalty
    if penalty >= 25.0 and score < 15.0:
        return False, score, matched_keywords, detected_level

    loc_low = location.lower()
    if any(pl.lower() in loc_low for pl in profile_locations if pl):
        score += 8.0
    elif job.get("is_remote") and any(is_remote_location_label(pl) for pl in profile_locations):
        score += 6.0

    if job.get("source") == "LinkedIn Posts":
        if re.search(r"\b(hiring|looking for|dm me|reach out|apply|open role)\b", full_text, re.IGNORECASE):
            score += 6.0

    return True, round(max(score, 0.0), 1), matched_keywords[:12], detected_level


# ---------------------------------------------------------------------------
# Source 1: Job Boards via python-jobspy (Concurrent LinkedIn, Indeed, Google)
# ---------------------------------------------------------------------------


def format_salary(row: dict[str, Any]) -> str:
    min_amt = safe_str(row.get("min_amount"))
    max_amt = safe_str(row.get("max_amount"))
    currency = safe_str(row.get("currency")) or ""
    interval = safe_str(row.get("interval")) or ""
    if min_amt and max_amt:
        return f"{currency} {min_amt} - {max_amt} {interval}".strip()
    if min_amt:
        return f"{currency} {min_amt}+ {interval}".strip()
    if max_amt:
        return f"Up to {currency} {max_amt} {interval}".strip()
    return ""


def map_jobspy_source(site_val: str) -> str:
    low = safe_str(site_val).lower()
    if "linkedin" in low:
        return "LinkedIn Jobs"
    if "indeed" in low:
        return "Indeed"
    if "google" in low:
        return "Google Jobs"
    return "LinkedIn Jobs"


def _scrape_single_jobspy_task(
    site: str,
    role: str,
    location: str,
    lookback_hours: int,
    google_time_hint: str,
    force_remote: bool = False,
    country_override: str | None = None,
) -> list[dict[str, Any]]:
    is_remote_query = force_remote or is_remote_location_label(location)
    country_indeed = country_override or resolve_country_indeed(location)
    query_loc = "Remote" if is_remote_location_label(location) else location
    google_term = (
        f"{role} remote jobs in {query_loc} {google_time_hint}"
        if (is_remote_query and query_loc != "Remote")
        else (
            f"{role} remote worldwide jobs {google_time_hint}"
            if is_remote_query
            else f"{role} jobs in {query_loc} {google_time_hint}"
        )
    )

    kwargs: dict[str, Any] = {
        "site_name": [site],
        "search_term": role,
        "location": query_loc,
        "results_wanted": JOBSPY_RESULTS_WANTED,
        "hours_old": lookback_hours,
        "country_indeed": country_indeed,
        "verbose": 0,
    }
    if is_remote_query:
        kwargs["is_remote"] = True
    if site == "google":
        kwargs["google_search_term"] = google_term
    if site == "linkedin":
        if _JOBSPY_SUPPORTS_FETCH_DESC:
            kwargs["fetch_description"] = False
        else:
            kwargs["linkedin_fetch_description"] = False

    polite_sleep(0.15, 0.45)

    out: list[dict[str, Any]] = []
    try:
        df = scrape_jobs(**kwargs)
        if df is None or df.empty:
            return out
        for _, row_series in df.iterrows():
            row = row_series.to_dict()
            primary_url = safe_str(row.get("job_url")) or safe_str(row.get("job_url_direct"))
            if not primary_url:
                continue

            raw_loc = safe_str(row.get("location")) or location
            raw_remote = row.get("is_remote")
            is_remote_flag = (
                bool(raw_remote)
                if isinstance(raw_remote, bool)
                else is_remote_location_label(raw_loc)
            )
            if is_remote_query:
                is_remote_flag = True

            date_posted_val = row.get("date_posted")
            date_posted_str = ""
            if date_posted_val is not None and safe_str(date_posted_val):
                date_posted_str = safe_str(date_posted_val)[:10]

            out.append(
                {
                    "title": safe_str(row.get("title")),
                    "company": safe_str(row.get("company")) or "Unknown Company",
                    "location": raw_loc,
                    "source": map_jobspy_source(safe_str(row.get("site")) or site),
                    "source_detail": site.capitalize(),
                    "url": primary_url,
                    "date_posted": date_posted_str,
                    "salary": format_salary(row),
                    "job_type": safe_str(row.get("job_type")),
                    "is_remote": is_remote_flag,
                    "experience_level": safe_str(row.get("job_level")),
                    "snippet": clean_html(safe_str(row.get("description")), max_len=450),
                }
            )
    except Exception as exc:
        logger.warning(
            "JobSpy [%s] failed for role='%s' location='%s': %s",
            site,
            role,
            location,
            exc,
        )
    return out


def _scrape_linkedin_guest_query(
    role: str,
    location: str,
    lookback_hours: int,
    force_remote: bool = False,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """
    Direct LinkedIn Guest Jobs API scraper with polite exponential backoff on HTTP 429
    and strict wall-clock deadline support so a sync can never stall.
    """
    endpoint = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    tpr_seconds = max(86400, int(lookback_hours) * 3600)
    query_loc = "Worldwide" if is_remote_location_label(location) else location
    out: list[dict[str, Any]] = []

    for page in range(max(1, LINKEDIN_MAX_PAGES)):
        if deadline is not None and time.monotonic() >= deadline:
            break
        params: dict[str, Any] = {
            "keywords": role,
            "location": query_loc,
            "f_TPR": f"r{tpr_seconds}",
            "start": page * 10,
        }
        if force_remote or is_remote_location_label(location):
            params["f_WT"] = "2"  # LinkedIn workplace type: Remote

        page_ok = False
        cards: list[Any] = []
        for attempt in range(3):
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                resp = requests.get(
                    endpoint,
                    params=params,
                    headers={
                        "User-Agent": HTTP_HEADERS["User-Agent"],
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                    timeout=12,
                )
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    cards = soup.select("li")
                    page_ok = True
                    break
                if resp.status_code == 429:
                    time.sleep(1.2 * (attempt + 1) + random.uniform(0.2, 0.6))
                    continue
                break
            except Exception as exc:
                logger.warning("LinkedIn Guest API error (role='%s' loc='%s'): %s", role, location, exc)
                time.sleep(0.8)

        if not page_ok or not cards:
            break

        page_count = 0
        for card in cards:
            title_el = card.select_one("h3")
            link_el = card.select_one("a.base-card__full-link") or card.select_one("a[href*='/jobs/view/']")
            if not title_el or not link_el:
                continue
            href = safe_str(link_el.get("href"))
            if not href:
                continue
            comp_el = card.select_one("h4")
            loc_el = card.select_one(".job-search-card__location")
            time_el = card.select_one("time")

            raw_loc = loc_el.get_text(strip=True) if loc_el else location
            date_posted = safe_str(time_el.get("datetime"))[:10] if time_el else ""

            out.append(
                {
                    "title": title_el.get_text(strip=True),
                    "company": comp_el.get_text(strip=True) if comp_el else "Unknown Company",
                    "location": raw_loc or location,
                    "source": "LinkedIn Jobs",
                    "source_detail": "LinkedIn",
                    "url": href,
                    "date_posted": date_posted,
                    "salary": "",
                    "job_type": "",
                    "is_remote": force_remote or is_remote_location_label(raw_loc),
                    "experience_level": "",
                    "snippet": "",
                }
            )
            page_count += 1

        if page_count < 8:
            break
        polite_sleep(0.5, 1.0)

    return out


def fetch_jobspy_for_profile(
    profile: dict[str, Any],
    sync_window: dict[str, Any],
    query_watermarks: dict[str, str] | None = None,
    lookback_override: int | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    if scrape_jobs is None:
        logger.warning("python-jobspy is not installed; skipping Job Boards fetch.")
        return [], []

    roles = [safe_str(r) for r in (profile.get("target_roles") or []) if safe_str(r)]
    raw_locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)]
    if not roles:
        logger.info("Profile '%s' has no target_roles; skipping JobSpy.", profile.get("name"))
        return [], []

    # If user selected NO locations at all, skip country-locked JobSpy boards (let Remotive/WWR/DDG supply worldwide remote)
    if not raw_locations:
        logger.info(
            "Profile '%s' has no locations selected; skipping country-locked JobSpy boards and using Worldwide Remote feeds.",
            profile.get("name"),
        )
        return [], []

    watermarks = query_watermarks or {}
    executed_query_keys: list[str] = []

    # Collapse redundant synonyms like "UAE" + "United Arab Emirates"
    query_locations = deduplicate_query_locations(raw_locations)
    non_remote_locs = [l for l in query_locations if not is_remote_location_label(l)]
    wants_remote = any(is_remote_location_label(l) for l in query_locations)
    _, allowed_region_keys, _ = expand_profile_location_terms(raw_locations)

    jobspy_loc_targets: list[tuple[str, bool, str | None]] = []
    for loc in non_remote_locs:
        jobspy_loc_targets.append((loc, False, None))
    if wants_remote:
        if non_remote_locs:
            seen_countries: set[str] = set()
            for loc in non_remote_locs:
                c = resolve_country_indeed(loc)
                if c not in seen_countries:
                    seen_countries.add(c)
                    jobspy_loc_targets.append((c, True, c))
        elif "usa" in allowed_region_keys:
            jobspy_loc_targets.append(("Remote", True, "USA"))

    if not jobspy_loc_targets:
        return [], []

    def task_window(role: str, loc: str, f_rem: bool) -> tuple[int, str, str]:
        q_key = f"{role.lower()}|{loc.lower()}|{'remote' if f_rem else 'local'}"
        if lookback_override is not None and lookback_override > 0:
            hrs = lookback_override
        elif q_key in watermarks:
            hrs = DAILY_LOOKBACK_HOURS
        elif sync_window["mode"].startswith("daily_") and not watermarks:
            # Legacy profile already synced before per-query watermarks existed -> keep 24h
            hrs = sync_window["lookback_hours"]
        else:
            # Brand-new (role, location) pair -> 30-day initial backfill!
            hrs = INITIAL_LOOKBACK_HOURS
        g_hint = "since yesterday" if hrs <= 24 else ("past week" if hrs <= 168 else "past month")
        return hrs, g_hint, q_key

    sites = ["indeed", "linkedin", "google"]

    # Track consecutive empty responses on Google Jobs (often blocked on cloud runner IPs)
    google_empty_streak = 0
    google_disabled = False

    def run_site_queue(site_name: str) -> list[dict[str, Any]]:
        nonlocal google_empty_streak, google_disabled
        site_results: list[dict[str, Any]] = []
        site_tasks = [
            (role, loc, f_rem, c_ov, *task_window(role, loc, f_rem))
            for role in roles
            for (loc, f_rem, c_ov) in jobspy_loc_targets
        ]

        if site_name == "indeed":
            with ThreadPoolExecutor(max_workers=max(1, JOBSPY_WORKERS)) as indeed_pool:
                futs = [
                    indeed_pool.submit(_scrape_single_jobspy_task, "indeed", role, loc, hrs, g_hint, f_rem, c_ov)
                    for role, loc, f_rem, c_ov, hrs, g_hint, _ in site_tasks
                ]
                for fut in as_completed(futs):
                    try:
                        site_results.extend(fut.result())
                    except Exception as exc:
                        logger.warning("JobSpy [indeed] worker exception: %s", exc)
            return site_results

        if site_name == "linkedin":
            # Prioritize broad country-wide locations first across ALL target roles so every role gets covered within the time budget
            def _loc_priority(item: tuple[Any, ...]) -> tuple[int, str]:
                _, loc_val, f_rem_val, *_ = item
                if f_rem_val:
                    return (2, loc_val.lower())
                # Broad country names (e.g. United Arab Emirates) before city-level duplicates (Dubai, Abu Dhabi)
                is_country = loc_val.lower() in {c.lower() for _, c in COUNTRY_INDEED_MAP}
                return (0 if is_country else 1, loc_val.lower())

            ordered_li_tasks = sorted(site_tasks, key=_loc_priority)
            li_start = time.monotonic()
            li_deadline = li_start + LINKEDIN_MAX_SECONDS_PER_PROFILE
            for idx, (role, loc, f_rem, _, hrs, _, _) in enumerate(ordered_li_tasks, 1):
                if time.monotonic() >= li_deadline:
                    logger.info(
                        "LinkedIn Guest API reached %ds budget after %d/%d queries (%d jobs collected).",
                        LINKEDIN_MAX_SECONDS_PER_PROFILE,
                        idx - 1,
                        len(ordered_li_tasks),
                        len(site_results),
                    )
                    break
                batch = _scrape_linkedin_guest_query(role, loc, hrs, force_remote=f_rem, deadline=li_deadline)
                site_results.extend(batch)
                polite_sleep(0.35, 0.7)
            logger.info(
                "LinkedIn Guest API collected %d raw items in %.1fs.",
                len(site_results),
                time.monotonic() - li_start,
            )
            return site_results

        for role, loc, f_rem, c_ov, hrs, g_hint, _ in site_tasks:
            if google_disabled:
                break
            batch = _scrape_single_jobspy_task("google", role, loc, hrs, g_hint, f_rem, c_ov)
            if batch:
                google_empty_streak = 0
                site_results.extend(batch)
            else:
                google_empty_streak += 1
                if google_empty_streak >= 4:
                    google_disabled = True
                    logger.info("JobSpy [google] returned 0 results 4x in a row; skipping remaining Google queries for this run.")
        return site_results

    for role in roles:
        for loc, f_rem, _ in jobspy_loc_targets:
            _, _, qk = task_window(role, loc, f_rem)
            executed_query_keys.append(qk)

    total_tasks = len(roles) * len(jobspy_loc_targets) * len(sites)
    logger.info(
        "JobSpy starting up to %d queries across [indeed, linkedin, google] (default_mode=%s) for profile '%s'",
        total_tasks,
        sync_window["mode"],
        profile.get("name"),
    )

    results: list[dict[str, Any]] = []
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as site_pool:
        site_futs = [site_pool.submit(run_site_queue, s) for s in sites]
        for fut in as_completed(site_futs):
            try:
                results.extend(fut.result())
            except Exception as exc:
                logger.warning("JobSpy site pool exception: %s", exc)

    logger.info(
        "JobSpy collected %d raw items for profile '%s' in %.1fs.",
        len(results),
        profile.get("name"),
        time.monotonic() - t0,
    )
    return results, executed_query_keys


# ---------------------------------------------------------------------------
# Source 2: LinkedIn Hiring Posts via ddgs (Consolidated Fast OR Queries)
# ---------------------------------------------------------------------------


def build_linkedin_post_queries(profile: dict[str, Any]) -> list[tuple[str, str]]:
    """
    Build concise, high-yield deduplicated (query, location_hint) tuples combining
    both site:linkedin.com/posts and site:linkedin.com/feed/update in single OR queries.
    """
    queries: list[tuple[str, str]] = []
    seen_q: set[str] = set()
    site_clause = "(site:linkedin.com/posts OR site:linkedin.com/feed/update)"

    def add_query(q: str, loc_hint: str) -> None:
        q_clean = re.sub(r"\s+", " ", q).strip()
        q_key = q_clean.lower()
        if q_clean and q_key not in seen_q:
            seen_q.add(q_key)
            queries.append((q_clean, loc_hint))

    roles = [safe_str(r) for r in (profile.get("target_roles") or []) if safe_str(r)]
    core_keywords = [safe_str(k) for k in (profile.get("core_keywords") or []) if safe_str(k)]
    raw_locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)] or ["Remote"]
    locations = deduplicate_query_locations(raw_locations)
    custom_queries = [safe_str(q) for q in (profile.get("linkedin_post_queries") or []) if safe_str(q)]

    # 1. Include user / Gemini-generated linkedin_post_queries (1 combined OR query each)
    for cq in custom_queries:
        if "site:linkedin.com" in cq.lower():
            add_query(cq, locations[0])
        else:
            add_query(f"{site_clause} {cq}", locations[0])

    # 2. Group non-remote locations into a single OR clause to avoid N x M query explosion
    non_remote_locs = [l for l in locations if not is_remote_location_label(l)]
    has_remote = any(is_remote_location_label(l) for l in locations)

    loc_groups: list[tuple[str, str]] = []
    if non_remote_locs:
        # Chunk into groups of up to 4 locations so DDG query length stays well under limits
        for i in range(0, len(non_remote_locs), 4):
            chunk = non_remote_locs[i : i + 4]
            clause = "(" + " OR ".join(f'"{l}"' for l in chunk) + ")" if len(chunk) > 1 else f'"{chunk[0]}"'
            loc_groups.append((clause, ", ".join(chunk)))
    if has_remote:
        loc_groups.append(('"Remote"', "Remote"))

    for role in roles:
        for loc_clause, loc_hint in loc_groups:
            add_query(f"{site_clause} hiring {role} {loc_clause}", loc_hint)

    if core_keywords and len(roles) <= 2:
        top_kws = " ".join(core_keywords[:2])
        for loc_clause, loc_hint in loc_groups:
            add_query(f"{site_clause} hiring {top_kws} {loc_clause}", loc_hint)

    return queries


def parse_linkedin_post_title(raw_title: str, body: str) -> tuple[str, str]:
    """Extract clean title and author/company from LinkedIn search result title."""
    title = safe_str(raw_title)
    m = re.match(r"^(.+?)\s+(?:on\s+LinkedIn|posted\s+on\s+LinkedIn)\s*[:|-]\s*(.+)$", title, re.IGNORECASE)
    if m:
        author = m.group(1).strip()
        post_headline = m.group(2).strip()
        return post_headline[:160], f"{author} (LinkedIn Post)"
    cleaned = re.sub(r"\s*\|\s*LinkedIn\s*$", "", title, flags=re.IGNORECASE).strip()
    if cleaned:
        return cleaned[:160], "LinkedIn Recruiter / Founder Post"
    return (body[:120] if body else "LinkedIn Hiring Post"), "LinkedIn Post"


def run_ddg_query(query: str, max_results: int, timelimit: str | None) -> list[dict[str, Any]]:
    if DDGS is None:
        return []
    with DDGS() as ddgs:
        kwargs: dict[str, Any] = {"max_results": max_results, "backend": DDG_BACKEND}
        if timelimit:
            kwargs["timelimit"] = timelimit
        try:
            res = ddgs.text(query, **kwargs)
        except TypeError:
            kwargs.pop("backend", None)
            try:
                res = ddgs.text(query, **kwargs)
            except TypeError:
                res = ddgs.text(keywords=query, **kwargs)
        return list(res or [])


def fetch_linkedin_posts_for_profile(
    profile: dict[str, Any],
    sync_window: dict[str, Any],
) -> list[dict[str, Any]]:
    if DDGS is None:
        logger.warning("ddgs / duckduckgo-search is not installed; skipping LinkedIn Posts fetch.")
        return []

    queries = build_linkedin_post_queries(profile)
    if not queries:
        return []

    timelimit = sync_window["ddg_timelimit"]
    logger.info(
        "DDG LinkedIn Posts starting %d consolidated queries (timelimit=%s, budget=%ds) for profile '%s'",
        len(queries),
        timelimit,
        DDG_MAX_SECONDS_PER_PROFILE,
        profile.get("name"),
    )

    results: list[dict[str, Any]] = []
    t0 = time.monotonic()
    consecutive_errors = 0

    for query, loc_hint in queries:
        if (time.monotonic() - t0) >= DDG_MAX_SECONDS_PER_PROFILE:
            logger.info(
                "DDG LinkedIn Posts reached %ds time budget for profile '%s'; finishing with %d posts.",
                DDG_MAX_SECONDS_PER_PROFILE,
                profile.get("name"),
                len(results),
            )
            break

        try:
            hits = run_ddg_query(query, max_results=DDG_MAX_RESULTS, timelimit=timelimit)
            consecutive_errors = 0
        except Exception as exc:
            # ddgs v9 raises DDGSException("No results found.") when date-filtered — retry once without timelimit
            if "no results" in str(exc).lower():
                consecutive_errors = 0
                try:
                    hits = run_ddg_query(query, max_results=min(20, DDG_MAX_RESULTS), timelimit=None)
                except Exception:
                    polite_sleep(0.2, 0.45)
                    continue
            else:
                consecutive_errors += 1
                logger.warning("DDG query error (%s): %s", query, exc)
                if consecutive_errors >= 4:
                    logger.warning("Stopping DDG LinkedIn Posts early after 4 consecutive network/rate errors.")
                    break
                polite_sleep(1.0, 1.8)
                continue

        for item in hits:
            href = safe_str(item.get("href") or item.get("link") or item.get("url"))
            if "linkedin.com/posts" not in href.lower() and "linkedin.com/feed/update" not in href.lower():
                continue
            body = clean_html(safe_str(item.get("body") or item.get("snippet")), max_len=450)
            post_title, poster = parse_linkedin_post_title(safe_str(item.get("title")), body)

            is_remote_flag = is_remote_location_label(loc_hint) or bool(
                re.search(r"\b(remote|work from home|wfh|worldwide)\b", f"{post_title} {body}", re.IGNORECASE)
            )
            results.append(
                {
                    "title": post_title,
                    "company": poster,
                    "location": loc_hint,
                    "source": "LinkedIn Posts",
                    "source_detail": "LinkedIn Posts",
                    "url": href,
                    "date_posted": "",
                    "salary": "",
                    "job_type": "Direct Hiring Post",
                    "is_remote": is_remote_flag,
                    "experience_level": "",
                    "snippet": body,
                }
            )
        polite_sleep(0.35, 0.75)

    logger.info(
        "DDG collected %d raw LinkedIn posts for profile '%s' in %.1fs.",
        len(results),
        profile.get("name"),
        time.monotonic() - t0,
    )
    return results


# ---------------------------------------------------------------------------
# Source 3: Worldwide Remote APIs & RSS (Parallel + Early Cutoff)
# ---------------------------------------------------------------------------


def fetch_remotive_jobs() -> list[dict[str, Any]]:
    url = "https://remotive.com/api/remote-jobs"
    logger.info("Fetching Remotive API: %s", url)
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=25)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("Remotive API failed: %s", exc)
        return []

    jobs: list[dict[str, Any]] = []
    for item in data.get("jobs") or []:
        job_url = safe_str(item.get("url"))
        if not job_url:
            continue
        loc = safe_str(item.get("candidate_required_location")) or "Worldwide (Remote)"
        tags = item.get("tags") or []
        desc = clean_html(safe_str(item.get("description")), max_len=420)
        if tags:
            desc = f"Tags: {', '.join(str(t) for t in tags[:8])}. {desc}".strip()
        jobs.append(
            {
                "title": safe_str(item.get("title")),
                "company": safe_str(item.get("company_name")) or "Unknown Company",
                "location": loc,
                "source": "Remote Boards",
                "source_detail": "Remotive",
                "url": job_url,
                "date_posted": safe_str(item.get("publication_date"))[:10],
                "salary": safe_str(item.get("salary")),
                "job_type": safe_str(item.get("job_type")).replace("_", " ").title(),
                "is_remote": True,
                "experience_level": "",
                "snippet": desc,
            }
        )
    logger.info("Fetched %d jobs from Remotive.", len(jobs))
    return jobs


def fetch_arbeitnow_jobs(max_lookback_hours: int) -> list[dict[str, Any]]:
    base_url = "https://www.arbeitnow.com/api/job-board-api"
    cutoff_ts = (now_utc() - timedelta(hours=max_lookback_hours + 24)).timestamp()
    jobs: list[dict[str, Any]] = []

    for page in range(1, ARBEITNOW_MAX_PAGES + 1):
        url = f"{base_url}?page={page}"
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=25)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("Arbeitnow API page %d failed: %s", page, exc)
            break

        items = payload.get("data") or []
        if not items:
            break

        page_has_recent = False
        for item in items:
            job_url = safe_str(item.get("url"))
            if not job_url:
                continue
            created_ts = item.get("created_at")
            date_posted = ""
            if isinstance(created_ts, (int, float)):
                if created_ts >= cutoff_ts:
                    page_has_recent = True
                else:
                    continue
                date_posted = datetime.fromtimestamp(created_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            else:
                page_has_recent = True

            is_remote = bool(item.get("remote"))
            loc = safe_str(item.get("location")) or ("Remote" if is_remote else "Europe")
            if is_remote and "remote" not in loc.lower():
                loc = f"{loc} (Remote)"

            tags = item.get("tags") or []
            job_types = item.get("job_types") or []
            desc = clean_html(safe_str(item.get("description")), max_len=420)
            if tags:
                desc = f"Tags: {', '.join(str(t) for t in tags[:8])}. {desc}".strip()

            jobs.append(
                {
                    "title": safe_str(item.get("title")),
                    "company": safe_str(item.get("company_name")) or "Unknown Company",
                    "location": loc,
                    "source": "Remote Boards",
                    "source_detail": "Arbeitnow",
                    "url": job_url,
                    "date_posted": date_posted,
                    "salary": "",
                    "job_type": ", ".join(str(jt) for jt in job_types[:2]),
                    "is_remote": is_remote,
                    "experience_level": "",
                    "snippet": desc,
                }
            )

        links = payload.get("links") or {}
        if not links.get("next") or not page_has_recent:
            break
        polite_sleep(0.15, 0.35)

    logger.info("Fetched %d recent jobs from Arbeitnow (cutoff=%dh).", len(jobs), max_lookback_hours)
    return jobs


def fetch_weworkremotely_jobs() -> list[dict[str, Any]]:
    rss_url = "https://weworkremotely.com/remote-jobs.rss"
    logger.info("Fetching WeWorkRemotely RSS: %s", rss_url)
    try:
        resp = requests.get(rss_url, headers=HTTP_HEADERS, timeout=25)
        resp.raise_for_status()
        feed = feedparser.parse(resp.text)
    except Exception as exc:
        logger.warning("WeWorkRemotely RSS failed: %s", exc)
        return []

    jobs: list[dict[str, Any]] = []
    for entry in feed.entries or []:
        job_url = safe_str(entry.get("link"))
        if not job_url:
            continue
        raw_title = safe_str(entry.get("title"))
        if ":" in raw_title:
            company_part, title_part = raw_title.split(":", 1)
            company = company_part.strip()
            title = title_part.strip()
        else:
            company = "WeWorkRemotely Employer"
            title = raw_title

        region = safe_str(entry.get("region")) or "Worldwide (Remote)"
        published_parsed = entry.get("published_parsed")
        date_posted = ""
        if published_parsed:
            try:
                date_posted = time.strftime("%Y-%m-%d", published_parsed)
            except Exception:
                date_posted = ""

        summary = clean_html(safe_str(entry.get("summary") or entry.get("description")), max_len=450)
        jobs.append(
            {
                "title": title,
                "company": company,
                "location": region,
                "source": "Remote Boards",
                "source_detail": "WeWorkRemotely",
                "url": job_url,
                "date_posted": date_posted,
                "salary": "",
                "job_type": safe_str(entry.get("type")) or "Remote",
                "is_remote": True,
                "experience_level": "",
                "snippet": summary,
            }
        )
    logger.info("Fetched %d jobs from WeWorkRemotely.", len(jobs))
    return jobs


def fetch_himalayas_jobs() -> list[dict[str, Any]]:
    """Fetch recent remote jobs from Himalayas free public API with explicit locationRestrictions."""
    jobs: list[dict[str, Any]] = []
    for offset in (0, 20, 40):
        url = f"https://himalayas.app/jobs/api?limit=20&offset={offset}"
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            resp.raise_for_status()
            items = resp.json().get("jobs") or []
        except Exception as exc:
            logger.warning("Himalayas API failed (offset=%d): %s", offset, exc)
            break
        if not items:
            break
        for item in items:
            job_url = safe_str(item.get("applicationLink") or item.get("guid"))
            if not job_url:
                continue
            restrictions = item.get("locationRestrictions") or []
            loc = ", ".join(str(r) for r in restrictions) if restrictions else "Worldwide (Remote)"
            pub_ts = item.get("pubDate")
            date_posted = ""
            if isinstance(pub_ts, (int, float)):
                date_posted = datetime.fromtimestamp(pub_ts, tz=timezone.utc).strftime("%Y-%m-%d")
            min_s = safe_str(item.get("minSalary"))
            max_s = safe_str(item.get("maxSalary"))
            curr = safe_str(item.get("currency")) or "USD"
            salary = f"{curr} {min_s} - {max_s}".strip() if (min_s and max_s) else ""
            seniority_list = item.get("seniority") or []
            jobs.append(
                {
                    "title": safe_str(item.get("title")),
                    "company": safe_str(item.get("companyName")) or "Unknown Company",
                    "location": loc,
                    "source": "Remote Boards",
                    "source_detail": "Himalayas",
                    "url": job_url,
                    "date_posted": date_posted,
                    "salary": salary,
                    "job_type": safe_str(item.get("employmentType")) or "Full Time",
                    "is_remote": True,
                    "experience_level": ", ".join(str(s) for s in seniority_list[:2]),
                    "snippet": clean_html(safe_str(item.get("excerpt") or item.get("description")), max_len=450),
                }
            )
    logger.info("Fetched %d jobs from Himalayas.", len(jobs))
    return jobs


def fetch_jobicy_jobs() -> list[dict[str, Any]]:
    """Fetch recent remote jobs from Jobicy free public API."""
    url = "https://jobicy.com/api/v2/remote-jobs?count=50"
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        resp.raise_for_status()
        items = resp.json().get("jobs") or []
    except Exception as exc:
        logger.warning("Jobicy API failed: %s", exc)
        return []

    jobs: list[dict[str, Any]] = []
    for item in items:
        job_url = safe_str(item.get("url"))
        if not job_url:
            continue
        loc = safe_str(item.get("jobGeo")) or "Worldwide (Remote)"
        min_s = safe_str(item.get("salaryMin"))
        max_s = safe_str(item.get("salaryMax"))
        curr = safe_str(item.get("salaryCurrency")) or "USD"
        salary = f"{curr} {min_s} - {max_s}".strip() if (min_s and max_s) else ""
        jobs.append(
            {
                "title": safe_str(item.get("jobTitle")),
                "company": safe_str(item.get("companyName")) or "Unknown Company",
                "location": loc,
                "source": "Remote Boards",
                "source_detail": "Jobicy",
                "url": job_url,
                "date_posted": safe_str(item.get("pubDate"))[:10],
                "salary": salary,
                "job_type": ", ".join(item.get("jobType") or []) if isinstance(item.get("jobType"), list) else safe_str(item.get("jobType")),
                "is_remote": True,
                "experience_level": safe_str(item.get("jobLevel")),
                "snippet": clean_html(safe_str(item.get("jobExcerpt") or item.get("jobDescription")), max_len=450),
            }
        )
    logger.info("Fetched %d jobs from Jobicy.", len(jobs))
    return jobs


def fetch_all_remote_feeds(max_lookback_hours: int) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    combined: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = [
            pool.submit(fetch_remotive_jobs),
            pool.submit(fetch_arbeitnow_jobs, max_lookback_hours),
            pool.submit(fetch_weworkremotely_jobs),
            pool.submit(fetch_himalayas_jobs),
            pool.submit(fetch_jobicy_jobs),
        ]
        for fut in as_completed(futs):
            try:
                combined.extend(fut.result())
            except Exception as exc:
                logger.warning("Remote feed worker failed: %s", exc)
    logger.info("Total raw remote feed items fetched: %d in %.1fs.", len(combined), time.monotonic() - t0)
    return combined


def remote_job_matches_profile_location(job: dict[str, Any], profile_locations: list[str]) -> bool:
    return is_location_eligible(job, profile_locations)


# ---------------------------------------------------------------------------
# Main Orchestrator
# ---------------------------------------------------------------------------


def run_fetch(
    profile_filter: str | None = None,
    lookback_hours_override: int | None = None,
    skip_jobspy: bool = False,
    skip_ddg: bool = False,
    skip_remote: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    start_ts = time.monotonic()
    profiles_data = load_json(
        PROFILES_PATH,
        {"schema_version": 1, "updated_at": None, "profiles": []},
    )
    jobs_data = load_json(
        JOBS_PATH,
        {
            "schema_version": 1,
            "last_synced_at": None,
            "sync_stats": {
                "last_run_new_jobs": 0,
                "last_run_skipped_duplicates": 0,
                "last_run_filtered_out": 0,
                "profile_sync_modes": {},
            },
            "jobs_by_date": {},
        },
    )
    seen_data = load_json(
        SEEN_JOBS_PATH,
        {"schema_version": 1, "updated_at": None, "profiles": {}},
    )

    profiles = profiles_data.get("profiles") or []
    if profile_filter:
        profiles = [p for p in profiles if p.get("id") == profile_filter or p.get("name") == profile_filter]

    if not profiles:
        logger.info("No profiles found in %s. Nothing to fetch.", PROFILES_PATH)
        jobs_data["last_synced_at"] = now_utc_iso()
        if not dry_run:
            save_json(JOBS_PATH, jobs_data)
        return {"new_jobs": 0, "skipped_duplicates": 0, "filtered_out": 0}

    seen_profiles: dict[str, dict[str, Any]] = seen_data.setdefault("profiles", {})

    # Pre-compute each profile's incremental sync window (30d first run vs 24h subsequent runs)
    profile_windows: dict[str, dict[str, Any]] = {}
    for profile in profiles:
        pid = safe_str(profile.get("id"))
        if not pid:
            continue
        entry = seen_profiles.setdefault(pid, {"last_synced_at": None, "last_sync_mode": None, "urls": [], "composite_hashes": []})
        profile_windows[pid] = resolve_profile_sync_window(entry, override_hours=lookback_hours_override)

    max_lookback_hours = max(
        (w["lookback_hours"] for w in profile_windows.values()),
        default=DAILY_LOOKBACK_HOURS,
    )

    # Fetch shared remote feeds once in parallel
    remote_feed_jobs: list[dict[str, Any]] = []
    if not skip_remote:
        remote_feed_jobs = fetch_all_remote_feeds(max_lookback_hours)

    today_key = today_date_str()
    run_timestamp = now_utc_iso()

    jobs_by_date: dict[str, list[dict[str, Any]]] = jobs_data.get("jobs_by_date") or {}
    existing_today_jobs = jobs_by_date.get(today_key) or []

    total_new = 0
    total_dupes = 0
    total_filtered = 0
    newly_accepted_today: list[dict[str, Any]] = []
    profile_sync_modes: dict[str, str] = {}

    for profile in profiles:
        profile_id = safe_str(profile.get("id"))
        profile_name = safe_str(profile.get("name")) or profile_id
        if not profile_id:
            continue

        sync_window = profile_windows[profile_id]
        lookback_hours = sync_window["lookback_hours"]
        profile_sync_modes[profile_name] = sync_window["mode"]

        logger.info("====================================================")
        logger.info(
            "Processing profile: %s (%s) | mode=%s (lookback=%dh, ddg=%s)",
            profile_name,
            profile_id,
            sync_window["mode"],
            lookback_hours,
            sync_window["ddg_timelimit"],
        )
        logger.info("====================================================")

        profile_seen_entry = seen_profiles.setdefault(
            profile_id,
            {"last_synced_at": None, "last_sync_mode": None, "query_watermarks": {}, "urls": [], "composite_hashes": []},
        )
        seen_urls: set[str] = set(profile_seen_entry.get("urls") or [])
        seen_hashes: set[str] = set(profile_seen_entry.get("composite_hashes") or [])
        query_watermarks: dict[str, str] = dict(profile_seen_entry.get("query_watermarks") or {})

        for date_jobs in jobs_by_date.values():
            for existing_job in date_jobs:
                if existing_job.get("profile_id") == profile_id:
                    if existing_job.get("normalized_url"):
                        seen_urls.add(existing_job["normalized_url"])
                    if existing_job.get("composite_hash"):
                        seen_hashes.add(existing_job["composite_hash"])

        # Run JobSpy and LinkedIn Posts (DDG) concurrently for this profile
        jobspy_jobs: list[dict[str, Any]] = []
        executed_qkeys: list[str] = []
        ddg_jobs: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=2) as source_pool:
            fut_jobspy = (
                source_pool.submit(fetch_jobspy_for_profile, profile, sync_window, query_watermarks, lookback_hours_override)
                if not skip_jobspy
                else None
            )
            fut_ddg = (
                source_pool.submit(fetch_linkedin_posts_for_profile, profile, sync_window)
                if not skip_ddg
                else None
            )
            if fut_jobspy is not None:
                jobspy_jobs, executed_qkeys = fut_jobspy.result()
            if fut_ddg is not None:
                ddg_jobs = fut_ddg.result()

        # Check whether any newly added (role, location) query ran a 30d backfill
        effective_post_filter_hours = (
            max(lookback_hours, INITIAL_LOOKBACK_HOURS)
            if (executed_qkeys and any(qk not in query_watermarks for qk in executed_qkeys) and bool(query_watermarks))
            else lookback_hours
        )

        candidate_batches: list[tuple[list[dict[str, Any]], bool]] = [
            (jobspy_jobs, False),
            (ddg_jobs, True),
        ]

        if not skip_remote and remote_feed_jobs:
            profile_locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)]
            loc_matched_remote = [
                j for j in remote_feed_jobs if remote_job_matches_profile_location(j, profile_locations)
            ]
            candidate_batches.append((loc_matched_remote, True))

        profile_new = 0
        profile_dupes = 0
        profile_filtered = 0

        for batch, require_kw_match in candidate_batches:
            for raw_job in batch:
                # Enforce lookback date filter (30d on first run / new query, 24h on daily runs)
                if not is_within_lookback_window(raw_job.get("date_posted", ""), effective_post_filter_hours):
                    profile_filtered += 1
                    continue

                norm_url = normalize_url(raw_job.get("url", ""))
                if not norm_url:
                    profile_filtered += 1
                    continue

                comp_hash = compute_composite_hash(
                    raw_job.get("title", ""),
                    raw_job.get("company", ""),
                    fallback_url=norm_url,
                )

                # Strict zero-repeat deduplication check
                if norm_url in seen_urls or comp_hash in seen_hashes:
                    profile_dupes += 1
                    continue

                accepted, score, matched_kws, detected_level = evaluate_and_score_job(
                    raw_job,
                    profile,
                    require_keyword_match=require_kw_match,
                )
                if not accepted:
                    profile_filtered += 1
                    continue

                seen_urls.add(norm_url)
                seen_hashes.add(comp_hash)

                job_record = {
                    "id": make_job_id(profile_id, norm_url, comp_hash),
                    "profile_id": profile_id,
                    "date_fetched": today_key,
                    "fetched_at": run_timestamp,
                    "date_posted": safe_str(raw_job.get("date_posted")),
                    "title": safe_str(raw_job.get("title")),
                    "company": safe_str(raw_job.get("company")) or "Unknown Company",
                    "location": safe_str(raw_job.get("location")) or "Unspecified",
                    "source": safe_str(raw_job.get("source")) or "LinkedIn Jobs",
                    "source_detail": safe_str(raw_job.get("source_detail")),
                    "url": safe_str(raw_job.get("url")),
                    "normalized_url": norm_url,
                    "composite_hash": comp_hash,
                    "salary": safe_str(raw_job.get("salary")),
                    "job_type": safe_str(raw_job.get("job_type")),
                    "is_remote": bool(raw_job.get("is_remote")),
                    "experience_level": detected_level,
                    "snippet": safe_str(raw_job.get("snippet")),
                    "matched_keywords": matched_kws,
                    "relevance_score": score,
                    "relevance_status": "unrated",
                    "feedback_updated_at": None,
                    "applied": False,
                    "applied_at": None,
                }
                newly_accepted_today.append(job_record)
                profile_new += 1

        # Record per-profile + per-query watermarks so future runs only fetch 24h for existing queries
        for qk in executed_qkeys:
            query_watermarks[qk] = run_timestamp

        seen_profiles[profile_id] = {
            "last_synced_at": run_timestamp,
            "last_sync_mode": sync_window["mode"],
            "query_watermarks": dict(sorted(query_watermarks.items())),
            "urls": sorted(seen_urls),
            "composite_hashes": sorted(seen_hashes),
        }

        logger.info(
            "Profile '%s' (%s) -> new: %d, duplicates skipped: %d, filtered out: %d",
            profile_name,
            sync_window["mode"],
            profile_new,
            profile_dupes,
            profile_filtered,
        )
        total_new += profile_new
        total_dupes += profile_dupes
        total_filtered += profile_filtered

    merged_today = existing_today_jobs + newly_accepted_today
    if merged_today:
        merged_today.sort(
            key=lambda j: (
                1 if j.get("relevance_status") == "relevant" else (-1 if j.get("relevance_status") == "not_relevant" else 0),
                float(j.get("relevance_score") or 0.0),
            ),
            reverse=True,
        )
        jobs_by_date[today_key] = merged_today

    ordered_jobs_by_date = {
        date_k: jobs_by_date[date_k]
        for date_k in sorted(jobs_by_date.keys(), reverse=True)
    }

    jobs_data["schema_version"] = 1
    jobs_data["last_synced_at"] = run_timestamp
    jobs_data["sync_stats"] = {
        "last_run_new_jobs": total_new,
        "last_run_skipped_duplicates": total_dupes,
        "last_run_filtered_out": total_filtered,
        "profile_sync_modes": profile_sync_modes,
    }
    jobs_data["jobs_by_date"] = ordered_jobs_by_date

    seen_data["schema_version"] = 1
    seen_data["updated_at"] = run_timestamp
    seen_data["profiles"] = seen_profiles

    elapsed = time.monotonic() - start_ts
    if dry_run:
        logger.info(
            "[DRY RUN] Finished in %.1fs -> would save %d new jobs (%d dupes skipped, %d filtered out).",
            elapsed,
            total_new,
            total_dupes,
            total_filtered,
        )
    else:
        save_json(JOBS_PATH, jobs_data)
        save_json(SEEN_JOBS_PATH, seen_data)
        logger.info(
            "Finished in %.1fs -> saved %d new jobs (%d dupes skipped, %d filtered out).",
            elapsed,
            total_new,
            total_dupes,
            total_filtered,
        )

    return {
        "new_jobs": total_new,
        "skipped_duplicates": total_dupes,
        "filtered_out": total_filtered,
        "profile_sync_modes": profile_sync_modes,
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch daily multi-profile jobs into GitHub JSON files.")
    parser.add_argument("--profile", type=str, default=None, help="Run only for a specific profile id or name.")
    parser.add_argument(
        "--lookback-hours",
        type=int,
        default=None,
        help="Override lookback window in hours (default: 720h on first run per profile, 24h on subsequent runs).",
    )
    parser.add_argument("--skip-jobspy", action="store_true", help="Skip LinkedIn/Indeed/Google jobspy scraping.")
    parser.add_argument("--skip-ddg", action="store_true", help="Skip LinkedIn hiring posts DuckDuckGo scraping.")
    parser.add_argument("--skip-remote", action="store_true", help="Skip Remotive/Arbeitnow/WeWorkRemotely feeds.")
    parser.add_argument("--dry-run", action="store_true", help="Run without writing data/jobs.json or data/seen_jobs.json.")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args(sys.argv[1:])
    run_fetch(
        profile_filter=args.profile,
        lookback_hours_override=args.lookback_hours,
        skip_jobspy=args.skip_jobspy,
        skip_ddg=args.skip_ddg,
        skip_remote=args.skip_remote,
        dry_run=args.dry_run,
    )
