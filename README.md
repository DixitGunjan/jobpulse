# JobPulse — Zero-Cost Automated Multi-Profile Job Search Aggregator

A 100% free, serverless, multi-profile job search aggregator hosted on **GitHub Pages** and automated daily by **GitHub Actions**.

All application data — candidate profiles, search criteria, fetched jobs, permanent deduplication history, and learned relevance preferences — is stored exclusively as JSON inside this GitHub repository (`data/profiles.json`, `data/jobs.json`, `data/seen_jobs.json`).

> **Infrastructure & Operations Reference:** See [`INFRA_HANDBOOK.md`](./INFRA_HANDBOOK.md) for the living architecture diagram, data schemas, scraper pipeline & rate-limit details, security/threat model, runbook, and full functional changelog.

---

## Architecture Overview

| Component | File(s) | Role |
|---|---|---|
| **Frontend SPA** | `index.html`, `app.js` | Responsive Tailwind CSS + Vanilla JS web app hosted on GitHub Pages. Parses `.pdf` / `.docx` resumes in-browser (`pdf.js` & `mammoth.js`), calls Gemini 2.5 Flash, commits changes via GitHub Contents API, and triggers/polls GitHub Actions on demand. |
| **Daily Scraper** | `scripts/fetch_jobs.py`, `requirements.txt` | Fetches jobs with no artificial result cap from LinkedIn Jobs, Indeed, Google Jobs (`python-jobspy`), LinkedIn Hiring Posts (`ddgs`), Remotive API, Arbeitnow API, and WeWorkRemotely RSS. |
| **Automation** | `.github/workflows/daily_job_fetch.yml` | Runs twice daily off-minute at **08:17 AM & 04:37 PM UAE time (`17 4 * * *` & `37 12 * * *` UTC)** and on-demand via `workflow_dispatch` ("Sync Now" button). |
| **GitHub Data Store** | `data/profiles.json` | Multi-profile search criteria, custom target locations, experience levels, and learned boosted/negative keywords. |
| **GitHub Data Store** | `data/jobs.json` | Active jobs strictly grouped by date fetched (`YYYY-MM-DD`) descending, with `relevance_status` (`unrated`, `relevant`, `not_relevant`). |
| **Deduplication Ledger** | `data/seen_jobs.json` | Permanent per-profile ledger of normalized URLs and `(normalized_title \| normalized_company)` SHA-256 hashes so no job is ever repeated across days. |

---

## Step-by-Step Setup Guide (5 Minutes, Zero Cost)

### 1. Create Your GitHub Repository & Push These Files
1. Create a new repository on GitHub (public or private — note: GitHub Pages on private repos requires GitHub Pro; use a **Public** repo for completely free GitHub Pages hosting, or deploy privately if you have Pro).
2. Push this project to your `main` branch:
   ```bash
   git init
   git add .
   git commit -m "feat: initialize JobPulse multi-profile job search aggregator"
   git branch -M main
   git remote add origin https://github.com/<your-username>/<your-repo>.git
   git push -u origin main
   ```

### 2. Enable GitHub Pages
1. Open your repository on GitHub and go to **Settings → Pages**.
2. Under **Build and deployment → Source**, choose **Deploy from a branch**.
3. Select branch **`main`** and folder **`/ (root)`**, then click **Save**.
4. Wait ~1 minute and open your live app at:
   `https://<your-username>.github.io/<your-repo>/`

### 3. Enable GitHub Actions Write Permissions
1. In your repository, go to **Settings → Actions → General**.
2. Under **Workflow permissions**, ensure **Read and write permissions** is selected (the workflow also explicitly declares `permissions: contents: write`).
3. Click **Save**.

### 4. Generate a GitHub Fine-Grained Personal Access Token (PAT)
This token lets the web UI commit updates to `data/*.json` and trigger the **Sync Now** workflow directly from your browser.

1. Go to **GitHub → Settings (your account) → Developer settings → Personal access tokens → Fine-grained tokens**.
2. Click **Generate new token**.
3. Give it a name (e.g., `JobPulse Web App`) and set an expiration.
4. Under **Repository access**, select **Only select repositories** and pick your JobPulse repository.
5. Under **Repository permissions**, grant:
   - **Contents:** `Read and write`
   - **Actions:** `Read and write`
   - *(Metadata: `Read-only` is selected automatically)*
6. Click **Generate token** and copy the `github_pat_...` token.

### 5. Generate a Free Gemini API Key
Used only client-side in your browser when you drop a `.pdf` or `.docx` resume to extract roles, skills, seniority, and LinkedIn post queries (automatically discovers available Gemini models and falls back from high to low capability down to `gemini-3.5-flash-lite`).

1. Visit [Google AI Studio](https://aistudio.google.com/apikey).
2. Sign in and click **Create API key**.
3. Copy the `AIza...` key.

### 6. Connect & Start Fetching Jobs
1. Open your GitHub Pages URL and click **Settings** in the top-right corner.
2. Enter:
   - **GitHub Repo:** `<your-username>/<your-repo>`
   - **Branch:** `main`
   - **GitHub Fine-Grained PAT:** your `github_pat_...` token
   - **Gemini API Key:** your `AIza...` key
3. Click **Test & Save** (credentials stay strictly in your local browser; never committed to GitHub).
4. Click **+ Drop Resume / New Profile**, drag in a `.pdf` or `.docx` resume (e.g., *Wife's Profile*, *Primary Profile*), review/customize **Target Locations**, **Experience Levels**, **Target Roles**, and **Core Keywords**, and save to GitHub.
5. Click **⚡ Sync Now** in the header! The UI triggers GitHub Actions immediately, tracks live run progress, and auto-reloads `data/jobs.json` when finished.

---

## How Adaptive Relevance Learning Works

Every job card includes two buttons that immediately commit to `data/jobs.json` and `data/profiles.json`:

- **👍 Relevant:** Highlights the job and increments its distinguishing title & skill tokens inside the profile's `boosted_keywords`. Future runs score and surface similar jobs at the top of each date group.
- **👎 Not Relevant:** Marks and dims the job, extracts distinguishing non-core title/company/domain tokens (never blacklisting your own `target_roles` or `core_keywords`), adds them to `downweighted_terms`, and blocks strong/repeated terms via `negative_keywords`. Future daily runs automatically exclude or penalize similar irrelevant listings.

You can inspect, add, or remove any learned **Boosted**, **Blocked Negative**, or **Downweighted** term inside each profile's **Search Criteria** panel.

---

## Running Locally (Single Command)

Use the included `run_local.sh` script — it automatically detects a compatible Python (`3.11`–`3.13`), creates `.venv`, installs any missing dependencies from `requirements.txt`, and launches the app:

```bash
# Check/install dependencies and launch web UI at http://localhost:8000
./run_local.sh

# Check/install dependencies, run the job scraper, then launch web UI
./run_local.sh --fetch

# Run only the Python scraper locally (supports extra flags like --dry-run, --profile)
./run_local.sh --fetch-only
./run_local.sh --fetch-only --dry-run
./run_local.sh --fetch-only --profile "Primary Profile" --skip-jobspy

# Only verify & install Python dependencies
./run_local.sh --install-only

# Custom port / disable auto-opening browser
./run_local.sh --port 8080 --no-open
```

### Environment Variables (Optional)

| Variable | Default | Description |
|---|---|---|
| `JOB_FETCH_TZ` | `Asia/Dubai` | Timezone used to compute the `YYYY-MM-DD` date group key. |
| `INITIAL_LOOKBACK_HOURS` | `720` (30 days) | Lookback window used on a profile's **first** sync. |
| `DAILY_LOOKBACK_HOURS` | `24` (24 hours) | Incremental lookback window used on every **subsequent** sync for that profile. |
| `JOBSPY_RESULTS_WANTED` | `100` | Max jobs requested per `(site, role, location)` query in `python-jobspy`. |
| `JOBSPY_WORKERS` | `6` | Concurrent worker threads used for JobSpy scraping. |
| `DDG_MAX_RESULTS` | `50` | Max LinkedIn hiring posts fetched per consolidated DuckDuckGo OR query. |
| `ARBEITNOW_MAX_PAGES` | `8` | Max Arbeitnow API pages (stops early once postings are older than the lookback window). |
