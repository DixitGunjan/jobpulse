# JobPulse — Infrastructure & Operations Handbook

> **Living Document Policy:** Update this handbook on every functional, architectural, security, or scraper change, and record each release in the [Changelog](#8-living-changelog) at the bottom.

- **Repository:** `https://github.com/DixitGunjan/jobpulse` (Branch: `main`)
- **Production URL (GitHub Pages):** `https://dixitgunjan.github.io/jobpulse/`
- **Runtime Cost:** \$0 / month (GitHub Pages + GitHub Actions Free Tier + Gemini Free Tier + Public Job APIs)
- **Last Updated:** `2026-12-15`

---

## 1. System Architecture

```mermaid
flowchart LR
    User["Browser SPA<br/>(GitHub Pages: index.html + app.js)"]
    Gemini["Gemini API<br/>(Dynamic High -> Low Fallback)"]
    GHAPI["GitHub REST API<br/>(Contents, Blobs, Actions)"]
    Repo["GitHub Repo: DixitGunjan/jobpulse<br/>(data/profiles.json, jobs.json, seen_jobs.json)"]
    GHA["GitHub Actions Runner<br/>(daily_job_fetch.yml: 04:17 & 12:37 UTC + dispatch)"]
    Scraper["Python Scraper<br/>(scripts/fetch_jobs.py)"]
    Sources["Job Sources<br/>(LinkedIn Guest API, Indeed, Google,<br/>DDGS LinkedIn Posts, Remotive, WWR,<br/>Himalayas, Jobicy, Arbeitnow)"]

    User -->|"1. Drop PDF/DOCX resume"| Gemini
    User -->|"2. Read/Write data/*.json<br/>& Trigger Sync Now"| GHAPI
    GHAPI <--> Repo
    GHAPI -->|"workflow_dispatch"| GHA
    GHA --> Scraper
    Scraper <--> Repo
    Scraper --> Sources
```

### Component Inventory

| Component | Path | Responsibility |
|---|---|---|
| **Web Frontend** | `index.html`, `app.js` | Responsive Tailwind CSS + Vanilla JS SPA hosted on GitHub Pages. No build step. |
| **Multi-Source Scraper** | `scripts/fetch_jobs.py`, `requirements.txt` | Incremental concurrent job fetcher, deduplicator, location/relevance filter, and adaptive scorer. |
| **Daily Automation** | `.github/workflows/daily_job_fetch.yml` | Scheduled twice daily off-minute at `04:17 UTC` (`08:17 AM Asia/Dubai`) and `12:37 UTC` (`04:37 PM Asia/Dubai`) + `workflow_dispatch`, with lossless JSON conflict merge. |
| **Local Runner** | `run_local.sh` | Single-command local setup: selects Python `3.11`–`3.13`, manages `.venv`, installs deps, runs scraper and/or no-cache local HTTP server. |
| **State Files** | `data/profiles.json`, `data/jobs.json`, `data/seen_jobs.json` | 100% of application state persisted strictly in GitHub (no database, no `localStorage` for jobs/profiles). |

---

## 2. Hosting, Caching & Automation Infrastructure

### 2.1 GitHub Pages (Frontend)
- **Source:** `main` branch, `/ (root)` directory, HTTPS enforced.
- **Cache-Busting Strategy:**
  - `index.html` sets `Cache-Control: no-cache, no-store, must-revalidate` meta tags.
  - `index.html` dynamically loads `app.js?v=<Date.now()>` on every page load so code updates take effect on a normal browser refresh without manual cache clearing.
  - All GitHub Contents API reads append `?_t=<Date.now()>` and `fetch(..., { cache: "no-store" })`.
  - Files exceeding GitHub Contents API's 1 MB inline limit automatically fall back to the **Git Blobs API** (`/repos/{owner}/{repo}/git/blobs/{sha}`, supporting up to 100 MB).

### 2.2 GitHub Actions (Backend Automation)
- **Workflow:** `.github/workflows/daily_job_fetch.yml` (`Daily Job Fetch`)
- **Triggers:**
  - `schedule`: `cron: '17 4 * * *'` (`08:17 AM UAE`) and `cron: '37 12 * * *'` (`04:37 PM UAE`) — off-minute dual slots avoid GitHub Actions' `:00` top-of-the-hour cron drop spikes and provide automatic same-day redundancy.
  - `workflow_dispatch`: accepts optional `profile` and `lookback_hours` inputs (used by the UI **Sync Now** button)
- **Permissions:** `contents: write` via built-in `GITHUB_TOKEN` (no repository secrets required).
- **Concurrency:** Group `daily-job-fetch` with `cancel-in-progress: false` (queues overlapping syncs cleanly).
- **Lossless Conflict Merge:** If a user clicks 👍/👎/`Applied` in the UI while the Action is running, the push step detects the non-fast-forward rejection, fetches `origin/main`, performs a Python JSON merge preserving **100% of UI feedback & `applied` ticks** alongside newly scraped jobs and unioned `seen_jobs.json` sets, and commits cleanly with `[skip ci]`.

### 2.3 Local Development (`./run_local.sh`)
- Automatically prefers `python3.11` / `python3.12` / `python3.13` (avoiding bleeding-edge Python versions without prebuilt binary wheels for `pandas`/`curl_cffi`/`lxml`).
- Verifies imports and tracks `requirements.txt` via `.venv/.requirements.sha256`.
- Runs an embedded `NoCacheHandler` HTTP server sending `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` on every response.
- **Note on Residential IP Advantage:** Running `./run_local.sh --fetch` from a residential Wi-Fi IP faces significantly less LinkedIn `429` throttling than shared GitHub Actions Azure datacenter IPs.

---

## 3. Data Storage & Schemas (`data/*.json`)

### 3.1 `data/profiles.json`
Stores candidate profiles, editable criteria, ownership metadata, and adaptive learning memory:
```json
{
  "schema_version": 1,
  "updated_at": "2026-12-13T17:27:05Z",
  "profiles": [
    {
      "id": "prof_...",
      "name": "Candidate Name",
      "owner_id": "own_...",
      "owner_pin_hash": "<optional SHA-256 hex>",
      "created_at": "ISO-8601",
      "updated_at": "ISO-8601",
      "resume_filename": "resume.pdf",
      "summary": "Extracted 1-2 sentence summary",
      "target_roles": ["Senior Software Engineer"],
      "core_keywords": ["Java", "Spring Boot", "AWS"],
      "locations": ["Abu Dhabi", "Dubai", "UAE", "Remote"],
      "experience_levels": ["Mid-Senior Level", "Senior"],
      "linkedin_post_queries": ["\"hiring\" \"Java\" \"Dubai\""],
      "boosted_keywords": { "fintech": 2 },
      "negative_keywords": ["php", "agency"],
      "downweighted_terms": { "wordpress": 1 }
    }
  ]
}
```

### 3.2 `data/jobs.json`
Stores all active jobs strictly grouped by `date_fetched` (`YYYY-MM-DD`, descending) and sorted within each day by rating tier (`relevant` > `unrated` > `not_relevant`) then `relevance_score` descending:
```json
{
  "schema_version": 1,
  "last_synced_at": "ISO-8601",
  "sync_stats": {
    "last_run_new_jobs": 0,
    "last_run_skipped_duplicates": 0,
    "last_run_filtered_out": 0,
    "profile_sync_modes": { "ProfileName": "daily_24h" }
  },
  "jobs_by_date": {
    "2026-12-13": [
      {
        "id": "job_<16-hex>",
        "profile_id": "prof_...",
        "date_fetched": "2026-12-13",
        "fetched_at": "ISO-8601",
        "date_posted": "2026-12-12",
        "title": "Senior Software Engineer",
        "company": "Example Corp",
        "location": "Dubai, United Arab Emirates",
        "source": "LinkedIn Jobs | LinkedIn Posts | Indeed | Google Jobs | Remote Boards",
        "source_detail": "LinkedIn | Indeed | Remotive | WeWorkRemotely | Himalayas | Jobicy | Arbeitnow",
        "url": "https://...",
        "normalized_url": "https://...",
        "composite_hash": "<sha256>",
        "salary": "",
        "job_type": "",
        "is_remote": false,
        "experience_level": "Senior",
        "snippet": "",
        "matched_keywords": ["Java", "AWS"],
        "relevance_score": 82.0,
        "relevance_status": "unrated | relevant | not_relevant",
        "feedback_updated_at": null,
        "learned_feedback": null,
        "applied": false,
        "applied_at": null
      }
    ]
  }
}
```

### 3.3 `data/seen_jobs.json`
Permanent deduplication & incremental sync watermark index (never pruned even if old jobs are archived from `jobs.json`):
```json
{
  "schema_version": 1,
  "updated_at": "ISO-8601",
  "profiles": {
    "prof_...": {
      "last_synced_at": "ISO-8601",
      "last_sync_mode": "initial_30d | daily_24h",
      "query_watermarks": {
        "senior software engineer|united arab emirates|local": "ISO-8601"
      },
      "urls": ["https://..."],
      "composite_hashes": ["<sha256>"]
    }
  }
}
```

---

## 4. Scraper Pipeline & Filtering Architecture (`scripts/fetch_jobs.py`)

### 4.1 Incremental Lookback Window
- **First sync for a profile** (or any brand-new `(role, location)` pair added later): **30 days (`720h`)**, DDG `timelimit="m"`, Google hint `"past month"`.
- **Every subsequent sync** for already-indexed pairs: **24 hours (`24h`)** dynamically expanded to `min(168h, elapsed_hours_since_last_sync + 2h)` if a previous scheduled run was ever delayed/dropped (gap-proof!), DDG `timelimit="d"` (or `"w"` if gap > 24h), Google hint `"since yesterday"`, Arbeitnow stops early once postings are older than the window.
- Overrideable via `--lookback-hours <N>` or GitHub Actions `lookback_hours` input.

### 4.2 Multi-Source Fetchers & Resilience

| Source | Engine | Concurrency & Rate-Limit Safeguards |
|---|---|---|
| **LinkedIn Jobs** | Direct LinkedIn Guest Jobs API (`seeMoreJobPostings/search`) | Country-wide queries prioritized first across all target roles; polite exponential backoff on `HTTP 429`; `f_TPR` & `f_WT=2` (Remote) filters; hard `90s` per-profile budget (`LINKEDIN_MAX_SECONDS_PER_PROFILE`). |
| **Indeed** | `python-jobspy` | `4` concurrent workers (`JOBSPY_WORKERS=4`); automatic `country_indeed` mapping; `"Remote"` scoped to user's target countries (never defaults to US Indeed for non-US profiles). |
| **Google Jobs** | `python-jobspy` | Circuit-breaks after 4 consecutive empty responses (common on cloud runner IPs) so runs don't waste time. |
| **LinkedIn Posts** | `ddgs` (`brave,startpage,yahoo,duckduckgo`) | Consolidated OR dorks combining `/posts` + `/feed/update` + grouped locations; handles `ddgs v9` `"No results found."` cleanly with single non-timelimited retry; hard `60s` per-profile budget (`DDG_MAX_SECONDS_PER_PROFILE`). |
| **Remote Boards** | 5 parallel HTTP/RSS threads | **Remotive API**, **WeWorkRemotely RSS**, **Himalayas API**, **Jobicy API**, and **Arbeitnow API** (Arbeitnow gated to Europe/UK profiles unless location matches directly). |

### 4.3 Deduplication, Geography & Relevance Gates
1. **3-Layer Zero-Repeat Deduplication:**
   - Canonical URL normalization (strips `utm_*`, `refId`, `trackingId`, `trk`, regional LinkedIn subdomains, normalizes LinkedIn `/jobs/view/<id>` and Indeed `?jk=<id>`).
   - Cross-site composite hash: `SHA-256(normalized_title | normalized_company)` with legal suffixes (`LLC`, `Inc`, `Ltd`, `PJSC`, `FZ-LLC`, `GmbH`, `Corp`) stripped.
   - Checked in `O(1)` against `seen_jobs.json` both within the same run and across all past runs.
2. **Strict Geographic & Remote Eligibility (`is_location_eligible`):**
   - Accepts jobs matching configured cities/countries/parent regions (e.g., `Abu Dhabi`, `Dubai`, `UAE` → UAE/EMEA/MENA).
   - Accepts truly borderless remote labels (`Worldwide`, `Anywhere in the World`, plain `Remote`) when `Remote` is configured (or when `locations` is empty).
   - Rejects country/region-locked remotes (`Remote, USA`, `*, TX, USA`, `US Only`, `EU Only`, German `GmbH` / `(m/w/d)` / `Arbeitnow` DE/UK/NL) unless that region is explicitly listed in `profile.locations`.
3. **Strict Role/Skill Relevance Gate & Unicode Normalization:**
   - Normalizes fancy Unicode bold/italic fonts via `NFKC` and compact forms (`Node.js` ↔ `Nodejs`, `Full Stack` ↔ `Fullstack`).
   - Blocks obvious non-software trades (`HVAC`, `Piping`, `Mechanical`, `Electrical`, `Civil`, `Mining`, `Chiller`, `Ductman`, `Land Surveyor`, etc.) on tech profiles.
   - Generic seniority words (`Senior`, `Engineer`, `Developer`, `Manager`) cannot qualify a job alone — requires a domain-specific role match, a core/boosted skill in the title, or `>= 2` skill matches.
4. **Adaptive Relevance Learning:**
   - Clicking **👍 Relevant** boosts distinguishing tokens in `boosted_keywords`.
   - Clicking **👎 Not Relevant** increments `downweighted_terms` and promotes strong/repeated tokens to `negative_keywords` (protecting the profile's own `target_roles` and `core_keywords`).

---

## 5. Frontend Architecture (`index.html` & `app.js`)

- **Homepage Flow:**
  1. Collapsible **3-Step Quick-Start Guide** (always accessible at the top, live `✓ Connected` badge).
  2. **Select Profile** hub (`All Profiles` + individual tabs + clickable Profile Overview Cards + `+ Drop Resume / New Profile`).
  3. **Per-Profile Search Criteria Panel** (editable for owners, read-only locked for viewers).
  4. **Filter Bar** (100% read-only safe: full-text search, Profile switcher, **Multi-Select** checkboxes for Source, Location with live search, and Relevance/Applied Status, `Hide Applied`, `Hide Not Relevant`, and **Per Page** selector: `20` / `30` / `50` / `All`).
  5. **Indexed Paginated Date-Grouped Feed** (`#1`, `#2`, ... numbering, Prev/Next + page numbers, `👍 Relevant`, `👎 Not Relevant`, and `✓ Applied` tick box).
- **Gemini Resume Parsing:**
  - Parses `.pdf` (`pdf.js` 3.11) and `.docx` (`mammoth.js` 1.8) entirely in-browser.
  - Calls `GET /v1beta/models` to dynamically discover models enabled for the user's API key, ranks them **High → Low** (`Pro` → `Flash` → `Flash-Lite`), merges with a curated fallback chain (`gemini-3.8-pro` → `gemini-3.6-flash` → `gemini-3.5-flash-lite` → `gemini-2.5-flash`), skips Gemini 3+ `thought` parts, and automatically falls back on `403`/`404`/`429`/`503`.
- **Conflict-Safe Commit Queue (`enqueueGitHubJsonMutation`):**
  - Serializes all GitHub Contents API `PUT`s, re-fetches latest SHA before each write, and automatically retries up to 3 times on `409`/`422`.

---

## 6. Security, Ownership & Data-Loss Threat Model

### 6.1 Credential & Privacy Boundaries
- **Stored in Browser Only (`localStorage` key `jobpulse_auth_config`):** `repo`, `branch`, `GitHub Fine-Grained PAT`, `Gemini API Key`. Never committed to GitHub.
- **Stored in Browser Cookies (`SameSite=Lax`, 1-year expiry):** `jobpulse_owner_id` and `jobpulse_unlocked_owners` (used to lock criteria editing & feedback per profile to the creator's browser, with optional SHA-256 `owner_pin_hash` to unlock on a second device).
- **Public Repo Visibility Notice:** While `DixitGunjan/jobpulse` is **Public** (for free GitHub Pages), `data/profiles.json` and `data/jobs.json` are publicly readable (read-only). Raw `.pdf`/`.docx` resume files are never uploaded.
- **Planned/Optional Future Upgrade (100% Private, \$0):** Switch repo to **Private** + deploy a free **Cloudflare Worker** proxy holding `GITHUB_PAT` and `GEMINI_API_KEY` as encrypted server-side secrets behind Cloudflare Access email OTP.

### 6.2 Threat Matrix & Recovery

| Threat | Mitigation | Recovery Procedure |
|---|---|---|
| Concurrent UI rating/applied click + GitHub Actions push | Lossless JSON merge in `daily_job_fetch.yml` preserves all ratings, `applied` ticks, new jobs, and `seen_jobs` unions. | If ever needed: `git log -p data/jobs.json` and merge via Python. |
| Accidental bad edit or delete in `data/*.json` | Every write is a Git commit with full history. | `git checkout <commit-sha> -- data/profiles.json` then commit & push. |
| Leaked Fine-Grained PAT | PAT scoped strictly to `DixitGunjan/jobpulse` (`Contents` + `Actions` R/W). | Revoke immediately at `https://github.com/settings/personal-access-tokens` and generate a new token. |
| Cleared browser cookies / switching devices | Zero GitHub data is lost; only local auth & owner cookie clear. | Re-enter PAT/Gemini key in Settings; click **Unlock with Owner PIN** on owned profiles. |
| Remote repo accidental deletion | Periodic local clone sync (`git pull`) acts as an offline backup. | Re-push local repo to a fresh GitHub repository. |

---

## 7. Configuration & Troubleshooting Runbook

### Environment Variables (`scripts/fetch_jobs.py`)

| Variable | Default | Purpose |
|---|---|---|
| `JOB_FETCH_TZ` | `Asia/Dubai` | Timezone for `YYYY-MM-DD` date group keys |
| `INITIAL_LOOKBACK_HOURS` | `720` (30d) | First-run / new-query lookback window |
| `DAILY_LOOKBACK_HOURS` | `24` (24h) | Daily incremental lookback window |
| `JOBSPY_RESULTS_WANTED` | `100` | Max listings requested per Indeed/Google query |
| `JOBSPY_WORKERS` | `4` | Concurrent Indeed worker threads |
| `LINKEDIN_MAX_PAGES` | `3` | Max pages (10 jobs/page) per LinkedIn Guest API query |
| `LINKEDIN_MAX_SECONDS_PER_PROFILE` | `90` | Hard wall-clock budget for LinkedIn Guest API per profile |
| `DDG_BACKEND` | `brave,startpage,yahoo,duckduckgo` | Search backends used for LinkedIn Hiring Posts |
| `DDG_MAX_RESULTS` | `50` | Max results per consolidated LinkedIn Posts query |
| `DDG_MAX_SECONDS_PER_PROFILE` | `60` | Hard wall-clock budget for LinkedIn Posts per profile |
| `ARBEITNOW_MAX_PAGES` | `8` | Max Arbeitnow pages (early cutoff on lookback date) |

### Common Troubleshooting
- **`403: Resource not accessible by personal access token`:** Edit your Fine-Grained PAT at `https://github.com/settings/personal-access-tokens` → confirm `DixitGunjan/jobpulse` is selected under Repository Access and both **Contents** and **Actions** are set to **Read and write**.
- **Low LinkedIn yield on GitHub Actions:** GitHub Azure IPs get throttled more heavily by LinkedIn than residential IPs; run `./run_local.sh --fetch-only` locally for an extra residential-IP backfill whenever needed.
- **Gemini model retired error:** Handled automatically by live `GET /v1beta/models` High → Low discovery; ensure your Gemini API key is valid in Google AI Studio.

---

## 8. Living Changelog

| Date | Commit | Summary of Functional / Infrastructure Changes |
|---|---|---|
| 2026-12-13 | `53c9b7f` | Initial build: GitHub-only persistence (`profiles.json`, `jobs.json`, `seen_jobs.json`), Tailwind/Vanilla JS SPA, `python-jobspy` + `ddgs` + Remotive/Arbeitnow/WWR scraper, daily GitHub Actions workflow (`0 4 * * *` + `workflow_dispatch`), and `run_local.sh`. |
| 2026-12-13 | `7ef199e` | Replaced hardcoded `gemini-2.5-flash` with live `GET /v1beta/models` discovery + curated High → Low Gemini fallback chain (`gemini-3.8-pro` down to `gemini-3.5-flash-lite` / `2.5`) and Gemini 3+ `thought` part filtering. |
| 2026-12-13 | `af8f678` | Added automatic `app.js?v=<timestamp>` cache-busting, no-cache HTML meta tags, safe `readyState` boot, and `NoCacheHandler` in `run_local.sh`. |
| 2026-12-13 | `f0862d1` | Added per-profile incremental sync window (`initial_30d` 720h first run → `daily_24h` subsequent runs), concurrent `ThreadPoolExecutor` fetching, location synonym collapsing, and consolidated DDG OR dorks. |
| 2026-12-13 | `d49357c` | Fixed `ddgs v9` `"No results found."` exception handling, softened LinkedIn post queries, and added per-profile DDG wall-clock time budget. |
| 2026-12-13 | `6afc7b0` | Isolated per-site JobSpy worker pools, silenced verbose `primp`/`ddgs` HTTP logs, and added 4-empty circuit breaker for Google Jobs. |
| 2026-12-13 | `a780189` | Upgraded Source/Location/Status filters to read-only-safe **multi-select** checkbox dropdowns; added per-profile **Owner Cookie** (`jobpulse_owner_id`) + optional Owner PIN criteria lock; added strict `is_location_eligible()` regional/remote filtering (eliminating foreign US/EU/Arbeitnow DE-locked remote jobs). |
| 2026-12-13 | `1dbe544` | Added per-query watermark index (`query_watermarks`) in `seen_jobs.json`, strict domain-specific role/skill relevance gate + Unicode NFKC normalization (eliminating non-software trades like HVAC/Piping/Civil), and borderless-worldwide default when `locations` is empty. |
| 2026-12-13 | `83211af` | Added **indexed pagination** (`20`/`30`/`50`/`All` per page), **`Applied` tick box** persisted to GitHub (`Hide Applied` + Status filter + counter), resilient direct **LinkedIn Guest API** with `429` exponential backoff + country-first ordering + `90s` budget, fixed DDG backends (`brave,startpage,yahoo,duckduckgo`), added **Himalayas** & **Jobicy** APIs, and added **lossless JSON merge** to `daily_job_fetch.yml`. |
| 2026-12-13 | `3102ce5` | Reordered homepage to show collapsible **3-Step Quick-Start Guide** first, followed by **Select Profile** (`All Profiles`, profile tabs, and clickable Profile Overview Cards). |
| 2026-12-13 | `1ca9412` | Created living `INFRA_HANDBOOK.md` documenting full architecture, schemas, scraper pipeline, security/threat model, runbook, and changelog. |
| 2026-12-14 | `645489f` | Switched GitHub Actions schedule from `:00` (`0 4 * * *`, dropped under top-of-the-hour load) to dual off-minute slots (`17 4 * * *` = 08:17 AM UAE and `37 12 * * *` = 04:37 PM UAE) and made incremental lookback gap-proof (`max(24h, elapsed_since_last_sync + 2h)` capped at 168h). |
| 2026-12-15 | *(this commit)* | Diagnosed stale GitHub cron scheduler registration (`updated_at` frozen at repo creation `2026-12-13`): force-resynced workflow via disable/enable, removed unnecessary `[skip ci]` commit tags on `main` (no `on: push` workflow exists), and added **Smart Auto-Sync on Stale Visit** in `app.js` (auto-triggers Sync Now once/day if `last_synced_at` is >18h old from a prior day). |
