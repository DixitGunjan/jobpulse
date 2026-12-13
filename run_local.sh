#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# JobPulse — Single Local Setup & Runner Script
# -----------------------------------------------------------------------------
# Checks Python & dependencies, creates .venv, installs anything missing from
# requirements.txt, and runs the local web UI and/or Python job scraper.
#
# Usage:
#   ./run_local.sh                  # Check/install deps & start web UI (port 8000)
#   ./run_local.sh --fetch          # Check/install deps, run scraper, then start UI
#   ./run_local.sh --fetch-only     # Check/install deps & run scraper only
#   ./run_local.sh --install-only   # Check & install dependencies only
#   ./run_local.sh --port 8080      # Use custom HTTP port
#   ./run_local.sh --no-open        # Do not auto-open browser
#   ./run_local.sh --reinstall      # Force reinstall of requirements.txt
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="$SCRIPT_DIR/.venv"
REQ_FILE="$SCRIPT_DIR/requirements.txt"
REQ_STAMP="$VENV_DIR/.requirements.sha256"

PORT=8000
DO_FETCH=false
FETCH_ONLY=false
INSTALL_ONLY=false
AUTO_OPEN=true
FORCE_REINSTALL=false
SCRAPER_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --fetch)
      DO_FETCH=true
      shift
      ;;
    --fetch-only)
      DO_FETCH=true
      FETCH_ONLY=true
      shift
      ;;
    --install-only)
      INSTALL_ONLY=true
      shift
      ;;
    --port)
      PORT="${2:?Missing value for --port}"
      shift 2
      ;;
    --no-open)
      AUTO_OPEN=false
      shift
      ;;
    --reinstall)
      FORCE_REINSTALL=true
      shift
      ;;
    -h|--help)
      sed -n '3,19p' "$0"
      exit 0
      ;;
    *)
      SCRAPER_ARGS+=("$1")
      shift
      ;;
  esac
done

log()  { printf "\033[1;34m[JobPulse]\033[0m %s\n" "$*"; }
ok()   { printf "\033[1;32m[OK]\033[0m %s\n" "$*"; }
warn() { printf "\033[1;33m[WARN]\033[0m %s\n" "$*"; }
err()  { printf "\033[1;31m[ERROR]\033[0m %s\n" "$*" >&2; }

# -----------------------------------------------------------------------------
# 1. Locate compatible Python interpreter (prefer 3.11 / 3.12 / 3.13 for wheels)
# -----------------------------------------------------------------------------
find_python() {
  local candidates=(
    "python3.11"
    "python3.12"
    "python3.13"
    "/opt/homebrew/bin/python3.11"
    "/opt/homebrew/bin/python3.12"
    "/opt/homebrew/bin/python3.13"
    "python3.10"
    "python3"
  )
  for bin in "${candidates[@]}"; do
    if command -v "$bin" >/dev/null 2>&1; then
      if "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        command -v "$bin"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN=""
if ! PYTHON_BIN="$(find_python)"; then
  warn "No Python 3.10+ interpreter found."
  if command -v brew >/dev/null 2>&1; then
    log "Installing python@3.13 via Homebrew..."
    brew install python@3.13
    PYTHON_BIN="$(find_python)"
  else
    err "Please install Python 3.11–3.13 (e.g. via Homebrew or python.org) and re-run."
    exit 1
  fi
fi

PY_VER="$("$PYTHON_BIN" --version)"
ok "Using $PY_VER ($PYTHON_BIN)"

# -----------------------------------------------------------------------------
# 2. Create / validate virtual environment
# -----------------------------------------------------------------------------
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  log "Creating virtual environment in .venv..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
  ok "Created .venv"
fi

VENV_PY="$VENV_DIR/bin/python"
VENV_PIP="$VENV_DIR/bin/pip"

# -----------------------------------------------------------------------------
# 3. Check & install Python dependencies from requirements.txt
# -----------------------------------------------------------------------------
compute_req_hash() {
  "$VENV_PY" -c "import hashlib, pathlib; print(hashlib.sha256(pathlib.Path('$REQ_FILE').read_bytes()).hexdigest())"
}

check_imports() {
  "$VENV_PY" -c "
import jobspy
import requests
import feedparser
import bs4
import pandas
try:
    import ddgs
except ImportError:
    import duckduckgo_search
" 2>/dev/null
}

CURRENT_HASH="$(compute_req_hash)"
STORED_HASH=""
if [[ -f "$REQ_STAMP" ]]; then
  STORED_HASH="$(cat "$REQ_STAMP")"
fi

if [[ "$FORCE_REINSTALL" == true ]] || [[ "$CURRENT_HASH" != "$STORED_HASH" ]] || ! check_imports; then
  log "Installing / verifying Python dependencies from requirements.txt..."
  "$VENV_PY" -m pip install --upgrade pip
  "$VENV_PIP" install -r "$REQ_FILE"
  if check_imports; then
    printf "%s\n" "$CURRENT_HASH" > "$REQ_STAMP"
    ok "All Python dependencies verified and installed."
  else
    err "Dependency verification failed after pip install."
    exit 1
  fi
else
  ok "All Python dependencies already installed and up to date."
fi

# -----------------------------------------------------------------------------
# 4. Ensure data JSON files exist
# -----------------------------------------------------------------------------
mkdir -p "$SCRIPT_DIR/data"
[[ -f "$SCRIPT_DIR/data/profiles.json" ]] || printf '{\n  "schema_version": 1,\n  "updated_at": null,\n  "profiles": []\n}\n' > "$SCRIPT_DIR/data/profiles.json"
[[ -f "$SCRIPT_DIR/data/jobs.json" ]] || printf '{\n  "schema_version": 1,\n  "last_synced_at": null,\n  "sync_stats": {\n    "last_run_new_jobs": 0,\n    "last_run_skipped_duplicates": 0,\n    "last_run_filtered_out": 0\n  },\n  "jobs_by_date": {}\n}\n' > "$SCRIPT_DIR/data/jobs.json"
[[ -f "$SCRIPT_DIR/data/seen_jobs.json" ]] || printf '{\n  "schema_version": 1,\n  "updated_at": null,\n  "profiles": {}\n}\n' > "$SCRIPT_DIR/data/seen_jobs.json"

if [[ "$INSTALL_ONLY" == true ]]; then
  ok "Setup complete (--install-only). Run ./run_local.sh to start the app."
  exit 0
fi

# -----------------------------------------------------------------------------
# 5. Optionally run the Python job scraper
# -----------------------------------------------------------------------------
if [[ "$DO_FETCH" == true ]]; then
  log "Running scripts/fetch_jobs.py ${SCRAPER_ARGS[*]:-}..."
  "$VENV_PY" "$SCRIPT_DIR/scripts/fetch_jobs.py" "${SCRAPER_ARGS[@]}"
  ok "Job scraper finished."
  if [[ "$FETCH_ONLY" == true ]]; then
    exit 0
  fi
fi

# -----------------------------------------------------------------------------
# 6. Pick an available port & start local HTTP server
# -----------------------------------------------------------------------------
find_open_port() {
  "$VENV_PY" - "$1" <<'PY'
import socket, sys
start = int(sys.argv[1])
for p in range(start, start + 50):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", p))
            print(p)
            sys.exit(0)
        except OSError:
            continue
sys.exit(1)
PY
}

SELECTED_PORT="$(find_open_port "$PORT")"
if [[ "$SELECTED_PORT" != "$PORT" ]]; then
  warn "Port $PORT is in use; switching to port $SELECTED_PORT."
fi

URL="http://localhost:${SELECTED_PORT}"
log "Starting local JobPulse server at $URL"
log "Press Ctrl+C to stop. Run './run_local.sh --fetch' anytime to scrape locally."

if [[ "$AUTO_OPEN" == true ]] && command -v open >/dev/null 2>&1; then
  (sleep 1 && open "$URL") >/dev/null 2>&1 &
fi

exec "$VENV_PY" - "$SELECTED_PORT" <<'PY'
import http.server
import socketserver
import sys

port = int(sys.argv[1])

class NoCacheHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

socketserver.TCPServer.allow_reuse_address = True
with socketserver.TCPServer(("127.0.0.1", port), NoCacheHandler) as httpd:
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
PY
