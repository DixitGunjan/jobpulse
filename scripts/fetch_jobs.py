#!/usr/bin/env python3
"""
Multi-Profile Job Search Aggregator — Daily Automated Scraper
-------------------------------------------------------------
Reads:
  - data/profiles.json
  - data/seen_jobs.json
  - data/jobs.json

Fetches jobs with no arbitrary result cap across:
  1. Job Boards via python-jobspy (LinkedIn Jobs, Indeed, Google Jobs)
  2. LinkedIn Hiring Posts via ddgs / duckduckgo-search
  3. Worldwide Remote APIs & RSS (Remotive, Arbeitnow, WeWorkRemotely)

Applies:
  - Strict zero-repeat deduplication (normalized URL + composite title|company hash)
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
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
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
JOBSPY_RESULTS_WANTED = int(os.getenv("JOBSPY_RESULTS_WANTED", "100"))
JOBSPY_HOURS_OLD = int(os.getenv("JOBSPY_HOURS_OLD", "168"))  # 7 days; seen_jobs prevents repeats
DDG_MAX_RESULTS = int(os.getenv("DDG_MAX_RESULTS", "50"))
DDG_TIMELIMIT = os.getenv("DDG_TIMELIMIT", "m")  # past month; seen_jobs prevents repeats
ARBEITNOW_MAX_PAGES = int(os.getenv("ARBEITNOW_MAX_PAGES", "8"))

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, application/xml, text/xml, */*;q=0.8",
}

STANDARD_EXPERIENCE_LEVELS = [
    "Internship",
    "Entry Level / Junior",
    "Mid-Senior Level",
    "Senior",
    "Lead / Staff",
    "Director / Executive",
]

# Tracking query parameters stripped during URL normalization
TRACKING_PARAM_PREFIXES = ("utm_", "mc_", "fb", "gclid", "msclkid", "trk", "li_")
TRACKING_PARAMS_EXACT = {
    "ref",
    "refid",
    "referrer",
    "trackingid",
    "currentjobid",
    "eBP",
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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("job_fetcher")


# ---------------------------------------------------------------------------
# Utility Helpers
# ---------------------------------------------------------------------------


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_date_str() -> str:
    try:
        tz = ZoneInfo(DEFAULT_TZ)
        return datetime.now(tz).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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


def resolve_country_indeed(location: str) -> str:
    low = location.strip().lower()
    for needles, country in COUNTRY_INDEED_MAP:
        for needle in needles:
            if re.search(rf"(?:^|\b){re.escape(needle)}(?:\b|$)", low):
                return country
    return "USA"


def polite_sleep(min_s: float = 1.0, max_s: float = 2.4) -> None:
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
        # Canonicalize LinkedIn Job URLs: /jobs/view/some-title-1234567890/ -> /jobs/view/1234567890
        m_job = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
        if m_job:
            return f"https://www.linkedin.com/jobs/view/{m_job.group(1)}"
        # Canonicalize LinkedIn Posts / Feed updates: strip all query params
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
    norm_company = normalize_text_key(company)
    if not norm_company and fallback_url:
        # Avoid false collisions when a LinkedIn post lacks an explicit company name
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

    # Check snippet years-of-experience hints only if title had no explicit seniority signal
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

    # If the title itself strongly names a seniority level, enforce it strictly
    title_detected = detect_experience_levels(title, explicit_level, "")
    if title_detected:
        if any(lvl in allowed_set for lvl in title_detected):
            return True, title_detected[0]
        return False, title_detected[0]

    # If no explicit seniority in title, check snippet-inferred level if any
    if detected:
        if any(lvl in allowed_set for lvl in detected):
            return True, detected[0]
        # Allow Mid-Senior/Senior overlap gently when only inferred from snippet
        if "Mid-Senior Level" in allowed_set and detected[0] in {"Senior", "Entry Level / Junior"}:
            return True, detected[0]
        return False, detected[0]

    # Unspecified seniority title (e.g. "Software Engineer"): allow unless user ONLY wants Internship or Director/Executive
    exclusive_edge_levels = {"Internship", "Director / Executive"}
    if allowed_set.issubset(exclusive_edge_levels):
        return False, primary_label
    return True, primary_label


def contains_term(text: str, term: str) -> bool:
    clean_term = safe_str(term).strip()
    if not clean_term:
        return False
    # Handle short symbols like C++, C#, .NET, AI, UI/UX safely
    escaped = re.escape(clean_term)
    prefix = r"(?<!\w)" if re.match(r"^\w", clean_term) else ""
    suffix = r"(?!\w)" if re.search(r"\w$", clean_term) else ""
    return bool(re.search(f"{prefix}{escaped}{suffix}", text, re.IGNORECASE))


def evaluate_and_score_job(
    job: dict[str, Any],
    profile: dict[str, Any],
    require_keyword_match: bool = False,
) -> tuple[bool, float, list[str], str]:
    """
    Filter & score a candidate job for a profile.
    Returns (accepted, score, matched_keywords, detected_experience_level).
    """
    title = safe_str(job.get("title"))
    company = safe_str(job.get("company"))
    snippet = safe_str(job.get("snippet"))
    location = safe_str(job.get("location"))
    explicit_level = safe_str(job.get("experience_level"))

    if not title or not safe_str(job.get("url")):
        return False, 0.0, [], "Unspecified"

    title_and_company = f"{title} {company}"
    full_text = f"{title} {company} {snippet} {location}"

    # 1. Hard negative keyword exclusion (built from past "Not Relevant" clicks or manual blocks)
    negative_keywords = profile.get("negative_keywords") or []
    for neg in negative_keywords:
        neg_clean = safe_str(neg)
        if not neg_clean:
            continue
        if contains_term(title_and_company, neg_clean):
            return False, 0.0, [], "Unspecified"
        # Multi-word negative phrases also filter snippet matches
        if " " in neg_clean and contains_term(snippet, neg_clean):
            return False, 0.0, [], "Unspecified"

    # 2. Experience level filter
    allowed_levels = profile.get("experience_levels") or []
    level_ok, detected_level = matches_experience_level(title, explicit_level, snippet, allowed_levels)
    if not level_ok:
        return False, 0.0, [], detected_level

    # 3. Positive scoring: target_roles, core_keywords, boosted_keywords
    score = 10.0  # Base score for query-matched board results
    matched_keywords: list[str] = []

    target_roles = [safe_str(r) for r in (profile.get("target_roles") or []) if safe_str(r)]
    core_keywords = [safe_str(k) for k in (profile.get("core_keywords") or []) if safe_str(k)]
    boosted_keywords: dict[str, Any] = profile.get("boosted_keywords") or {}
    downweighted_terms: dict[str, Any] = profile.get("downweighted_terms") or {}
    profile_locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)]

    role_hit = False
    for role in target_roles:
        if contains_term(title, role):
            score += 32.0
            role_hit = True
            if role not in matched_keywords:
                matched_keywords.append(role)
        else:
            # Partial multi-word role overlap in title
            role_tokens = [t for t in normalize_text_key(role).split() if len(t) > 2]
            if role_tokens:
                hits = sum(1 for t in role_tokens if contains_term(title, t))
                ratio = hits / len(role_tokens)
                if ratio >= 0.66:
                    score += 18.0
                    role_hit = True
                elif hits >= 1:
                    score += 6.0 * hits

    core_hits = 0
    for kw in core_keywords:
        if contains_term(title, kw):
            score += 12.0
            core_hits += 1
            if kw not in matched_keywords:
                matched_keywords.append(kw)
        elif contains_term(snippet, kw):
            score += 5.0
            core_hits += 1
            if kw not in matched_keywords:
                matched_keywords.append(kw)

    # For broad feeds (Remote Boards / RSS), require explicit relevance to roles or core keywords
    if require_keyword_match and not role_hit and core_hits < 2:
        return False, 0.0, [], detected_level

    # Boosted keywords learned from "Relevant" clicks
    for term, raw_weight in boosted_keywords.items():
        try:
            weight = float(raw_weight)
        except (TypeError, ValueError):
            continue
        if weight <= 0:
            continue
        if contains_term(title, term):
            score += min(weight, 5.0) * 10.0
            if term not in matched_keywords:
                matched_keywords.append(term)
        elif contains_term(f"{company} {snippet}", term):
            score += min(weight, 5.0) * 5.0

    # Downweighted terms learned from "Not Relevant" clicks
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

    # Discard strongly penalized jobs
    if penalty >= 25.0 and score < 15.0:
        return False, score, matched_keywords, detected_level

    # Location match bonus
    loc_low = location.lower()
    if any(pl.lower() in loc_low for pl in profile_locations if pl):
        score += 8.0
    elif job.get("is_remote") and any(is_remote_location_label(pl) for pl in profile_locations):
        score += 6.0

    # Slight bonus for LinkedIn Posts with direct recruiter/founder hiring intent
    if job.get("source") == "LinkedIn Posts":
        if re.search(r"\b(hiring|looking for|dm me|reach out|apply|open role)\b", full_text, re.IGNORECASE):
            score += 6.0

    return True, round(max(score, 0.0), 1), matched_keywords[:12], detected_level


# ---------------------------------------------------------------------------
# Source 1: Job Boards via python-jobspy (LinkedIn Jobs, Indeed, Google Jobs)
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


def fetch_jobspy_for_profile(profile: dict[str, Any]) -> list[dict[str, Any]]:
    if scrape_jobs is None:
        logger.warning("python-jobspy is not installed; skipping Job Boards fetch.")
        return []

    roles = [safe_str(r) for r in (profile.get("target_roles") or []) if safe_str(r)]
    locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)]
    if not roles:
        logger.info("Profile '%s' has no target_roles; skipping JobSpy.", profile.get("name"))
        return []
    if not locations:
        locations = ["Remote"]

    results: list[dict[str, Any]] = []
    sites_to_query = ["linkedin", "indeed", "google"]

    for role in roles:
        for location in locations:
            is_remote_query = is_remote_location_label(location)
            country_indeed = resolve_country_indeed(location)
            google_term = f"{role} jobs {location}" if not is_remote_query else f"{role} remote jobs"

            for site in sites_to_query:
                logger.info(
                    "JobSpy [%s] profile='%s' role='%s' location='%s' (results_wanted=%d)",
                    site,
                    profile.get("name"),
                    role,
                    location,
                    JOBSPY_RESULTS_WANTED,
                )
                kwargs: dict[str, Any] = {
                    "site_name": [site],
                    "search_term": role,
                    "location": "Remote" if is_remote_query else location,
                    "results_wanted": JOBSPY_RESULTS_WANTED,
                    "hours_old": JOBSPY_HOURS_OLD,
                    "country_indeed": country_indeed,
                    "verbose": 0,
                }
                if is_remote_query:
                    kwargs["is_remote"] = True
                if site == "google":
                    kwargs["google_search_term"] = google_term
                if site == "linkedin":
                    kwargs["linkedin_fetch_description"] = False

                try:
                    df = scrape_jobs(**kwargs)
                    if df is None or df.empty:
                        continue
                    for _, row_series in df.iterrows():
                        row = row_series.to_dict()
                        url = safe_str(row.get("job_url_direct")) or safe_str(row.get("job_url"))
                        # Prefer canonical job_url for LinkedIn/Indeed when direct is empty or messy
                        primary_url = safe_str(row.get("job_url")) or url
                        if not primary_url:
                            continue

                        raw_loc = safe_str(row.get("location")) or location
                        raw_remote = row.get("is_remote")
                        is_remote_flag = bool(raw_remote) if isinstance(raw_remote, bool) else is_remote_location_label(raw_loc)
                        if is_remote_query:
                            is_remote_flag = True

                        date_posted_val = row.get("date_posted")
                        date_posted_str = ""
                        if date_posted_val is not None and safe_str(date_posted_val):
                            date_posted_str = safe_str(date_posted_val)[:10]

                        results.append(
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
                polite_sleep(1.2, 2.5)

    logger.info("JobSpy collected %d raw items for profile '%s'.", len(results), profile.get("name"))
    return results


# ---------------------------------------------------------------------------
# Source 2: LinkedIn Hiring Posts via ddgs / duckduckgo-search
# ---------------------------------------------------------------------------


def build_linkedin_post_queries(profile: dict[str, Any]) -> list[tuple[str, str]]:
    """Build deduplicated (query, target_location) tuples across posts and feed/update."""
    queries: list[tuple[str, str]] = []
    seen_q: set[str] = set()

    def add_query(q: str, loc_hint: str) -> None:
        q_clean = re.sub(r"\s+", " ", q).strip()
        q_key = q_clean.lower()
        if q_clean and q_key not in seen_q:
            seen_q.add(q_key)
            queries.append((q_clean, loc_hint))

    roles = [safe_str(r) for r in (profile.get("target_roles") or []) if safe_str(r)]
    core_keywords = [safe_str(k) for k in (profile.get("core_keywords") or []) if safe_str(k)]
    locations = [safe_str(l) for l in (profile.get("locations") or []) if safe_str(l)] or ["Remote"]
    custom_queries = [safe_str(q) for q in (profile.get("linkedin_post_queries") or []) if safe_str(q)]

    # 1. Include user / Gemini-generated linkedin_post_queries across both LinkedIn post paths
    for cq in custom_queries:
        if "site:linkedin.com" in cq.lower():
            add_query(cq, locations[0])
        else:
            add_query(f"site:linkedin.com/posts {cq}", locations[0])
            add_query(f"site:linkedin.com/feed/update {cq}", locations[0])

    # 2. Construct role + location dorks across both /posts and /feed/update
    for role in roles:
        for loc in locations:
            add_query(f'site:linkedin.com/posts ("hiring" OR "looking for") "{role}" "{loc}"', loc)
            add_query(f'site:linkedin.com/feed/update ("hiring" OR "looking for") "{role}" "{loc}"', loc)

    # 3. Also combine top core_keywords with hiring intent if roles list is small
    if core_keywords and len(roles) <= 2:
        top_kws = " ".join(f'"{kw}"' for kw in core_keywords[:2])
        for loc in locations:
            add_query(f'site:linkedin.com/posts "hiring" {top_kws} "{loc}"', loc)

    return queries


def parse_linkedin_post_title(raw_title: str, body: str) -> tuple[str, str]:
    """Extract clean title and author/company from LinkedIn search result title."""
    title = safe_str(raw_title)
    # Typical pattern: "Jane Doe on LinkedIn: We are hiring a Senior Engineer..."
    m = re.match(r"^(.+?)\s+(?:on\s+LinkedIn|posted\s+on\s+LinkedIn)\s*[:|-]\s*(.+)$", title, re.IGNORECASE)
    if m:
        author = m.group(1).strip()
        post_headline = m.group(2).strip()
        return post_headline[:160], f"{author} (LinkedIn Post)"
    # Fallback pattern: "... | LinkedIn"
    cleaned = re.sub(r"\s*\|\s*LinkedIn\s*$", "", title, flags=re.IGNORECASE).strip()
    if cleaned:
        return cleaned[:160], "LinkedIn Recruiter / Founder Post"
    return (body[:120] if body else "LinkedIn Hiring Post"), "LinkedIn Post"


def run_ddg_query(query: str, max_results: int, timelimit: str) -> list[dict[str, Any]]:
    if DDGS is None:
        return []
    # Support both newer `ddgs` (`text(query, ...)`) and older `duckduckgo_search` (`text(keywords=...)`)
    with DDGS() as ddgs:
        try:
            res = ddgs.text(query, max_results=max_results, timelimit=timelimit)
        except TypeError:
            res = ddgs.text(keywords=query, max_results=max_results, timelimit=timelimit)
        return list(res or [])


def fetch_linkedin_posts_for_profile(profile: dict[str, Any]) -> list[dict[str, Any]]:
    if DDGS is None:
        logger.warning("ddgs / duckduckgo-search is not installed; skipping LinkedIn Posts fetch.")
        return []

    queries = build_linkedin_post_queries(profile)
    if not queries:
        return []

    results: list[dict[str, Any]] = []
    for query, loc_hint in queries:
        logger.info("DDG LinkedIn Posts profile='%s' query=%s", profile.get("name"), query)
        try:
            hits = run_ddg_query(query, max_results=DDG_MAX_RESULTS, timelimit=DDG_TIMELIMIT)
        except Exception as exc:
            logger.warning("DDG query failed (%s): %s", query, exc)
            polite_sleep(2.5, 4.5)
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
        polite_sleep(1.5, 3.2)

    logger.info("DDG collected %d raw LinkedIn posts for profile '%s'.", len(results), profile.get("name"))
    return results


# ---------------------------------------------------------------------------
# Source 3: Worldwide Remote APIs & RSS (Remotive, Arbeitnow, WeWorkRemotely)
# ---------------------------------------------------------------------------


def fetch_remotive_jobs() -> list[dict[str, Any]]:
    url = "https://remotive.com/api/remote-jobs"
    logger.info("Fetching Remotive API: %s", url)
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=30)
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


def fetch_arbeitnow_jobs() -> list[dict[str, Any]]:
    base_url = "https://www.arbeitnow.com/api/job-board-api"
    jobs: list[dict[str, Any]] = []

    for page in range(1, ARBEITNOW_MAX_PAGES + 1):
        url = f"{base_url}?page={page}"
        logger.info("Fetching Arbeitnow API page %d", page)
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=30)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("Arbeitnow API page %d failed: %s", page, exc)
            break

        items = payload.get("data") or []
        if not items:
            break

        for item in items:
            job_url = safe_str(item.get("url"))
            if not job_url:
                continue
            created_ts = item.get("created_at")
            date_posted = ""
            if isinstance(created_ts, (int, float)):
                date_posted = datetime.fromtimestamp(created_ts, tz=timezone.utc).strftime("%Y-%m-%d")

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
        if not links.get("next"):
            break
        polite_sleep(0.4, 0.9)

    logger.info("Fetched %d jobs from Arbeitnow.", len(jobs))
    return jobs


def fetch_weworkremotely_jobs() -> list[dict[str, Any]]:
    rss_url = "https://weworkremotely.com/remote-jobs.rss"
    logger.info("Fetching WeWorkRemotely RSS: %s", rss_url)
    try:
        resp = requests.get(rss_url, headers=HTTP_HEADERS, timeout=30)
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
        # WWR format is typically "Company Name: Job Title"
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


def fetch_all_remote_feeds() -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    combined.extend(fetch_remotive_jobs())
    combined.extend(fetch_arbeitnow_jobs())
    combined.extend(fetch_weworkremotely_jobs())
    logger.info("Total raw remote feed items fetched: %d", len(combined))
    return combined


def remote_job_matches_profile_location(job: dict[str, Any], profile_locations: list[str]) -> bool:
    if not profile_locations:
        return True
    wants_remote = any(is_remote_location_label(loc) for loc in profile_locations)
    job_loc_low = safe_str(job.get("location")).lower()

    # Check direct location match (e.g., "Europe", "Germany", "UAE", "UK")
    for pl in profile_locations:
        pl_low = pl.strip().lower()
        if pl_low and pl_low in job_loc_low:
            return True

    if wants_remote and job.get("is_remote"):
        # If the job explicitly restricts to USA-only and user didn't ask for USA, still check cleanly
        us_only = bool(re.search(r"\b(usa only|us only|united states only)\b", job_loc_low))
        user_wants_us = any(
            re.search(r"\b(us|usa|united states|america)\b", pl.lower()) for pl in profile_locations
        )
        if us_only and not user_wants_us:
            return False
        return True

    return False


# ---------------------------------------------------------------------------
# Main Orchestrator
# ---------------------------------------------------------------------------


def run_fetch(
    profile_filter: str | None = None,
    skip_jobspy: bool = False,
    skip_ddg: bool = False,
    skip_remote: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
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

    # Fetch remote feeds once and share across all profiles
    remote_feed_jobs: list[dict[str, Any]] = []
    if not skip_remote:
        remote_feed_jobs = fetch_all_remote_feeds()

    today_key = today_date_str()
    run_timestamp = now_utc_iso()

    jobs_by_date: dict[str, list[dict[str, Any]]] = jobs_data.get("jobs_by_date") or {}
    existing_today_jobs = jobs_by_date.get(today_key) or []

    seen_profiles: dict[str, dict[str, list[str]]] = seen_data.setdefault("profiles", {})

    total_new = 0
    total_dupes = 0
    total_filtered = 0
    newly_accepted_today: list[dict[str, Any]] = []

    for profile in profiles:
        profile_id = safe_str(profile.get("id"))
        profile_name = safe_str(profile.get("name")) or profile_id
        if not profile_id:
            continue

        logger.info("====================================================")
        logger.info("Processing profile: %s (%s)", profile_name, profile_id)
        logger.info("====================================================")

        profile_seen_entry = seen_profiles.setdefault(profile_id, {"urls": [], "composite_hashes": []})
        seen_urls: set[str] = set(profile_seen_entry.get("urls") or [])
        seen_hashes: set[str] = set(profile_seen_entry.get("composite_hashes") or [])

        # Also index any jobs already in jobs.json for this profile as extra safety
        for date_jobs in jobs_by_date.values():
            for existing_job in date_jobs:
                if existing_job.get("profile_id") == profile_id:
                    if existing_job.get("normalized_url"):
                        seen_urls.add(existing_job["normalized_url"])
                    if existing_job.get("composite_hash"):
                        seen_hashes.add(existing_job["composite_hash"])

        candidate_batches: list[tuple[list[dict[str, Any]], bool]] = []

        if not skip_jobspy:
            candidate_batches.append((fetch_jobspy_for_profile(profile), False))

        if not skip_ddg:
            candidate_batches.append((fetch_linkedin_posts_for_profile(profile), False))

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

                # Mark seen immediately so same-run cross-source duplicates are skipped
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
                }
                newly_accepted_today.append(job_record)
                profile_new += 1

        # Save sorted deterministic ledger lists for clean git diffs
        seen_profiles[profile_id] = {
            "urls": sorted(seen_urls),
            "composite_hashes": sorted(seen_hashes),
        }

        logger.info(
            "Profile '%s' summary -> new: %d, duplicates skipped: %d, filtered out: %d",
            profile_name,
            profile_new,
            profile_dupes,
            profile_filtered,
        )
        total_new += profile_new
        total_dupes += profile_dupes
        total_filtered += profile_filtered

    # Merge today's existing jobs + newly fetched jobs and sort descending by relevance_score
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

    # Order jobs_by_date strictly descending by YYYY-MM-DD date key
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
    }
    jobs_data["jobs_by_date"] = ordered_jobs_by_date

    seen_data["schema_version"] = 1
    seen_data["updated_at"] = run_timestamp
    seen_data["profiles"] = seen_profiles

    if dry_run:
        logger.info(
            "[DRY RUN] Would save %d new jobs (%d dupes skipped, %d filtered out).",
            total_new,
            total_dupes,
            total_filtered,
        )
    else:
        save_json(JOBS_PATH, jobs_data)
        save_json(SEEN_JOBS_PATH, seen_data)
        logger.info(
            "Saved data/jobs.json and data/seen_jobs.json -> %d new jobs (%d dupes skipped, %d filtered out).",
            total_new,
            total_dupes,
            total_filtered,
        )

    return {
        "new_jobs": total_new,
        "skipped_duplicates": total_dupes,
        "filtered_out": total_filtered,
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch daily multi-profile jobs into GitHub JSON files.")
    parser.add_argument("--profile", type=str, default=None, help="Run only for a specific profile id or name.")
    parser.add_argument("--skip-jobspy", action="store_true", help="Skip LinkedIn/Indeed/Google jobspy scraping.")
    parser.add_argument("--skip-ddg", action="store_true", help="Skip LinkedIn hiring posts DuckDuckGo scraping.")
    parser.add_argument("--skip-remote", action="store_true", help="Skip Remotive/Arbeitnow/WeWorkRemotely feeds.")
    parser.add_argument("--dry-run", action="store_true", help="Run without writing data/jobs.json or data/seen_jobs.json.")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args(sys.argv[1:])
    run_fetch(
        profile_filter=args.profile,
        skip_jobspy=args.skip_jobspy,
        skip_ddg=args.skip_ddg,
        skip_remote=args.skip_remote,
        dry_run=args.dry_run,
    )
