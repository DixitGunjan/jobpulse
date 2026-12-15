(() => {
  "use strict";

  // ---------------------------------------------------------------------------
  // Constants & Application State
  // ---------------------------------------------------------------------------

  const AUTH_STORAGE_KEY = "jobpulse_auth_config"; // Browser auth ONLY (repo, branch, PAT, Gemini key)
  const OWNER_COOKIE_NAME = "jobpulse_owner_id";
  const UNLOCKED_COOKIE_NAME = "jobpulse_unlocked_owners";
  const WORKFLOW_FILE = "daily_job_fetch.yml";
  const PROFILES_PATH = "data/profiles.json";
  const JOBS_PATH = "data/jobs.json";

  const SOURCE_OPTIONS = [
    "LinkedIn Jobs",
    "LinkedIn Posts",
    "Indeed",
    "Google Jobs",
    "Remote Boards",
  ];

  const STATUS_OPTIONS = [
    { value: "unrated", label: "Unrated" },
    { value: "relevant", label: "👍 Relevant" },
    { value: "not_relevant", label: "👎 Not Relevant" },
    { value: "applied", label: "✓ Applied" },
    { value: "not_applied", label: "Not Applied" },
  ];

  const EXPERIENCE_LEVELS = [
    "Internship",
    "Entry Level / Junior",
    "Mid-Senior Level",
    "Senior",
    "Lead / Staff",
    "Director / Executive",
  ];

  // Generic words never extracted as distinguishing relevance feedback tokens
  const STOPWORDS = new Set([
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have",
    "in", "is", "it", "of", "on", "or", "that", "the", "to", "with", "we", "you",
    "your", "our", "this", "will", "can", "all", "new", "more", "about", "into",
    "job", "jobs", "role", "roles", "position", "opening", "opportunity", "career",
    "hiring", "looking", "team", "company", "work", "working", "remote", "hybrid",
    "onsite", "full", "part", "time", "contract", "permanent", "apply", "now",
    "senior", "junior", "mid", "lead", "staff", "principal", "director", "head",
    "manager", "engineer", "developer", "specialist", "analyst", "consultant",
    "associate", "intern", "internship", "level", "years", "experience", "global",
    "worldwide", "unknown", "linkedin", "post", "posts", "recruiter", "founder",
    "dubai", "abu", "dhabi", "uae", "london", "europe", "usa", "uk", "inc", "llc",
    "ltd", "corp", "group", "technologies", "solutions", "services", "digital",
  ]);

  const state = {
    auth: {
      repo: "",
      branch: "main",
      pat: "",
      geminiKey: "",
    },
    profilesDoc: { schema_version: 1, updated_at: null, profiles: [] },
    jobsDoc: {
      schema_version: 1,
      last_synced_at: null,
      sync_stats: { last_run_new_jobs: 0, last_run_skipped_duplicates: 0, last_run_filtered_out: 0 },
      jobs_by_date: {},
    },
    activeProfileId: "all",
    profileDraft: null, // Editable copy of currently selected profile
    hasUnsavedDraft: false,
    reparseTargetProfileId: null,
    parsedResumeFilename: "",
    parsedResumeSummary: "",
    filters: {
      search: "",
      sources: [],      // Multi-select array (empty = All Sources)
      locations: [],    // Multi-select array (empty = All Locations; may include "__remote__")
      statuses: [],     // Multi-select array (empty = All Statuses)
      locationSearch: "",
      hideNotRelevant: false,
      hideApplied: false,
    },
    pagination: {
      pageSize: 20,     // 20, 30, 50, or "all"
      currentPage: 1,
    },
    openDropdown: null,
    savingJobIds: new Set(),
    expandedSnippets: new Set(),
    syncPollingTimer: null,
    syncStartedAt: null,
    isSyncingAction: false,
    writeQueue: Promise.resolve(),
  };

  // ---------------------------------------------------------------------------
  // Utility Helpers
  // ---------------------------------------------------------------------------

  const $ = (id) => document.getElementById(id);

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeHref(url) {
    const raw = String(url || "").trim();
    if (raw.startsWith("https://") || raw.startsWith("http://")) return raw;
    return "#";
  }

  function utf8ToBase64(str) {
    const bytes = new TextEncoder().encode(str);
    let binary = "";
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
    }
    return btoa(binary);
  }

  function base64ToUtf8(b64) {
    const cleaned = String(b64 || "").replace(/\s/g, "");
    const binary = atob(cleaned);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return new TextDecoder().decode(bytes);
  }

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function generateProfileId() {
    const rand = Math.random().toString(36).slice(2, 8);
    return `prof_${Date.now().toString(36)}_${rand}`;
  }

  function nowIso() {
    return new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  }

  // ---------------------------------------------------------------------------
  // Owner Cookie & Per-Profile Edit Lock Helpers
  // ---------------------------------------------------------------------------

  function readCookie(name) {
    const prefix = `${name}=`;
    const parts = String(document.cookie || "").split(";");
    for (const part of parts) {
      const trimmed = part.trim();
      if (trimmed.startsWith(prefix)) {
        try {
          return decodeURIComponent(trimmed.slice(prefix.length));
        } catch {
          return trimmed.slice(prefix.length);
        }
      }
    }
    return "";
  }

  function writeCookie(name, value, days = 365) {
    const maxAge = days * 86400;
    const secureFlag = window.location.protocol === "https:" ? "; Secure" : "";
    document.cookie = `${name}=${encodeURIComponent(value)}; max-age=${maxAge}; path=/; SameSite=Lax${secureFlag}`;
  }

  function getBrowserOwnerId() {
    return readCookie(OWNER_COOKIE_NAME).trim();
  }

  function getOrCreateBrowserOwnerId() {
    let id = getBrowserOwnerId();
    if (!id) {
      const rand =
        window.crypto && typeof window.crypto.randomUUID === "function"
          ? window.crypto.randomUUID().replace(/-/g, "").slice(0, 16)
          : Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
      id = `own_${rand}`;
      writeCookie(OWNER_COOKIE_NAME, id, 365);
    }
    return id;
  }

  function getUnlockedOwnerIds() {
    const set = new Set();
    const primary = getBrowserOwnerId();
    if (primary) set.add(primary);
    const extra = readCookie(UNLOCKED_COOKIE_NAME);
    if (extra) {
      extra.split(",").map((s) => s.trim()).filter(Boolean).forEach((s) => set.add(s));
    }
    return set;
  }

  function addUnlockedOwnerId(ownerId) {
    if (!ownerId) return;
    const set = getUnlockedOwnerIds();
    set.add(ownerId);
    writeCookie(UNLOCKED_COOKIE_NAME, Array.from(set).join(","), 365);
  }

  async function sha256Hex(text) {
    const data = new TextEncoder().encode(String(text || ""));
    if (window.crypto && window.crypto.subtle) {
      const hashBuf = await window.crypto.subtle.digest("SHA-256", data);
      return Array.from(new Uint8Array(hashBuf))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    }
    // Lightweight fallback hash for non-secure HTTP contexts without SubtleCrypto
    let h = 2166136261;
    for (let i = 0; i < data.length; i++) {
      h ^= data[i];
      h = Math.imul(h, 16777619);
    }
    return "fnv_" + (h >>> 0).toString(16);
  }

  function getProfileEditPermission(profile) {
    if (!profile) return { canEdit: false, reason: "none" };
    if (!hasGitHubWriteAuth()) {
      return { canEdit: false, reason: "no_pat" };
    }
    if (!profile.owner_id) {
      return { canEdit: false, reason: "unclaimed" };
    }
    if (getUnlockedOwnerIds().has(profile.owner_id)) {
      return { canEdit: true, reason: "owner" };
    }
    return { canEdit: false, reason: "locked" };
  }

  function uniqueList(items) {
    const seen = new Set();
    const out = [];
    for (const item of items) {
      const cleaned = String(item || "").trim();
      const key = cleaned.toLowerCase();
      if (cleaned && !seen.has(key)) {
        seen.add(key);
        out.push(cleaned);
      }
    }
    return out;
  }

  function splitCsv(text) {
    return uniqueList(String(text || "").split(/[,\n]+/));
  }

  function formatDateHeading(dateStr) {
    // Expects YYYY-MM-DD
    const parts = String(dateStr || "").split("-").map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) {
      return { primary: dateStr, secondary: "" };
    }
    const [y, m, d] = parts;
    const target = new Date(y, m - 1, d);
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const diffDays = Math.round((today - target) / 86400000);

    const formatted = target.toLocaleDateString("en-US", {
      month: "short",
      day: "numeric",
      year: "numeric",
    });

    if (diffDays === 0) return { primary: "Today", secondary: formatted };
    if (diffDays === 1) return { primary: "Yesterday", secondary: formatted };
    return { primary: formatted, secondary: dateStr };
  }

  function formatRelativeTime(isoStr) {
    if (!isoStr) return "Never synced";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return "Never synced";
    const diffSec = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 1000));
    if (diffSec < 60) return "Synced just now";
    if (diffSec < 3600) return `Synced ${Math.floor(diffSec / 60)}m ago`;
    if (diffSec < 86400) return `Synced ${Math.floor(diffSec / 3600)}h ago`;
    return `Synced ${dt.toLocaleDateString("en-US", { month: "short", day: "numeric" })}`;
  }

  function showToast(message, type = "info", durationMs = 4200) {
    const container = $("toast-container");
    const colors = {
      info: "bg-slate-900 text-white border-slate-700",
      success: "bg-emerald-700 text-white border-emerald-600",
      warning: "bg-amber-600 text-white border-amber-500",
      error: "bg-rose-700 text-white border-rose-600",
    };
    const toast = document.createElement("div");
    toast.className = `toast-enter pointer-events-auto rounded-xl border px-4 py-3 text-xs font-medium shadow-lg flex items-start justify-between gap-3 ${colors[type] || colors.info}`;
    toast.innerHTML = `
      <span class="leading-relaxed">${escapeHtml(message)}</span>
      <button type="button" class="text-white/75 hover:text-white shrink-0 font-bold" aria-label="Close">×</button>
    `;
    toast.querySelector("button").addEventListener("click", () => toast.remove());
    container.appendChild(toast);
    if (durationMs > 0) {
      setTimeout(() => toast.remove(), durationMs);
    }
  }

  // ---------------------------------------------------------------------------
  // Browser Auth Config (ONLY Credentials — Zero Jobs/Profiles in localStorage)
  // ---------------------------------------------------------------------------

  function detectDefaultRepoFromLocation() {
    const host = window.location.hostname || "";
    const pathParts = (window.location.pathname || "").split("/").filter(Boolean);
    if (host.endsWith(".github.io")) {
      const owner = host.replace(".github.io", "");
      if (pathParts.length > 0) {
        return `${owner}/${pathParts[0]}`;
      }
      return `${owner}/${owner}.github.io`;
    }
    return "";
  }

  function loadAuthConfig() {
    try {
      const raw = localStorage.getItem(AUTH_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        state.auth = {
          repo: String(parsed.repo || "").trim(),
          branch: String(parsed.branch || "main").trim() || "main",
          pat: String(parsed.pat || "").trim(),
          geminiKey: String(parsed.geminiKey || "").trim(),
        };
      }
    } catch {
      // Ignore malformed storage
    }
    if (!state.auth.repo) {
      state.auth.repo = detectDefaultRepoFromLocation();
    }
  }

  function saveAuthConfig() {
    localStorage.setItem(AUTH_STORAGE_KEY, JSON.stringify(state.auth));
  }

  function clearAuthConfig() {
    localStorage.removeItem(AUTH_STORAGE_KEY);
    state.auth = {
      repo: detectDefaultRepoFromLocation(),
      branch: "main",
      pat: "",
      geminiKey: "",
    };
  }

  function hasGitHubWriteAuth() {
    return Boolean(state.auth.repo && state.auth.repo.includes("/") && state.auth.pat);
  }

  function updateConnectionHeaderUI() {
    const dot = $("connection-dot");
    const label = $("connection-label");
    const subtitle = $("header-sync-subtitle");

    if (hasGitHubWriteAuth()) {
      dot.className = "w-2 h-2 rounded-full bg-emerald-500";
      label.textContent = state.auth.repo;
    } else if (state.auth.repo) {
      dot.className = "w-2 h-2 rounded-full bg-amber-400";
      label.textContent = `${state.auth.repo} (Read-only)`;
    } else {
      dot.className = "w-2 h-2 rounded-full bg-slate-400";
      label.textContent = "Connect GitHub";
    }

    const syncLabel = formatRelativeTime(state.jobsDoc.last_synced_at);
    const totalJobs = getAllJobsFlat().length;
    subtitle.textContent = `${syncLabel} • ${totalJobs} job${totalJobs === 1 ? "" : "s"} tracked`;
  }

  // ---------------------------------------------------------------------------
  // GitHub REST API Layer (Reads, Conflict-Safe Commit Queue, Actions Dispatch)
  // ---------------------------------------------------------------------------

  function githubHeaders(extra = {}) {
    const headers = {
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      ...extra,
    };
    if (state.auth.pat) {
      headers.Authorization = `Bearer ${state.auth.pat}`;
    }
    return headers;
  }

  async function githubReadFile(path) {
    const { repo, branch } = state.auth;
    if (!repo || !repo.includes("/")) {
      throw new Error("GitHub repository (owner/repo) is not configured.");
    }
    const url = `https://api.github.com/repos/${repo}/contents/${path}?ref=${encodeURIComponent(branch)}&_t=${Date.now()}`;
    const resp = await fetch(url, {
      headers: githubHeaders(),
      cache: "no-store",
    });

    if (resp.status === 404) {
      return { exists: false, sha: null, data: null };
    }
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.message || `GitHub read failed (${resp.status}) for ${path}`);
    }

    const meta = await resp.json();
    let textContent = "";

    if (meta.content && meta.encoding === "base64") {
      textContent = base64ToUtf8(meta.content);
    } else if (meta.sha) {
      // Fallback for files > 1 MB using Git Blobs API
      const blobResp = await fetch(`https://api.github.com/repos/${repo}/git/blobs/${meta.sha}`, {
        headers: githubHeaders(),
        cache: "no-store",
      });
      if (!blobResp.ok) {
        throw new Error(`Failed to fetch GitHub blob for ${path} (${blobResp.status})`);
      }
      const blobData = await blobResp.json();
      textContent = base64ToUtf8(blobData.content || "");
    }

    return {
      exists: true,
      sha: meta.sha,
      data: textContent ? JSON.parse(textContent) : null,
    };
  }

  async function fetchJsonWithFallback(path, defaultDoc) {
    // 1. Prefer GitHub Contents API whenever repo + PAT (or repo) is set so reads are immediately fresh
    if (state.auth.repo && state.auth.repo.includes("/")) {
      try {
        const res = await githubReadFile(path);
        if (res.exists && res.data) return res.data;
      } catch (err) {
        console.warn(`GitHub API read failed for ${path}, falling back to local relative path:`, err);
      }
    }
    // 2. Fallback to relative static JSON served by GitHub Pages
    try {
      const resp = await fetch(`./${path}?_t=${Date.now()}`, { cache: "no-store" });
      if (resp.ok) {
        return await resp.json();
      }
    } catch (err) {
      console.warn(`Relative fetch failed for ${path}:`, err);
    }
    return deepClone(defaultDoc);
  }

  /**
   * Queued, conflict-safe GitHub JSON mutation.
   * Re-reads latest SHA & content before every PUT and retries automatically on 409/422.
   */
  function enqueueGitHubJsonMutation(path, commitMessage, defaultDoc, mutateFn) {
    if (!hasGitHubWriteAuth()) {
      openModal("modal-settings");
      return Promise.reject(
        new Error("Please configure your GitHub Repo and Fine-Grained PAT in Settings first.")
      );
    }

    const run = async () => {
      const { repo, branch } = state.auth;
      const maxAttempts = 3;

      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        const existing = await githubReadFile(path);
        const currentDoc = existing.exists && existing.data ? existing.data : deepClone(defaultDoc);
        const updatedDoc = await mutateFn(currentDoc);
        const serialized = JSON.stringify(updatedDoc, null, 2) + "\n";

        const body = {
          message: commitMessage,
          content: utf8ToBase64(serialized),
          branch,
        };
        if (existing.sha) {
          body.sha = existing.sha;
        }

        const resp = await fetch(`https://api.github.com/repos/${repo}/contents/${path}`, {
          method: "PUT",
          headers: githubHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify(body),
        });

        if (resp.ok) {
          return updatedDoc;
        }

        if ((resp.status === 409 || resp.status === 422) && attempt < maxAttempts) {
          await new Promise((r) => setTimeout(r, 450 * attempt));
          continue;
        }

        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.message || `GitHub commit failed (${resp.status}) on ${path}`);
      }
      throw new Error(`Unable to commit ${path} after ${maxAttempts} attempts.`);
    };

    const nextTask = state.writeQueue.then(run, run);
    state.writeQueue = nextTask.catch(() => {});
    return nextTask;
  }

  async function loadAllDataFromGitHub(showFeedback = false) {
    const reloadIcon = $("reload-icon");
    if (reloadIcon) reloadIcon.classList.add("animate-spin");

    try {
      const [profilesDoc, jobsDoc] = await Promise.all([
        fetchJsonWithFallback(PROFILES_PATH, { schema_version: 1, updated_at: null, profiles: [] }),
        fetchJsonWithFallback(JOBS_PATH, {
          schema_version: 1,
          last_synced_at: null,
          sync_stats: { last_run_new_jobs: 0, last_run_skipped_duplicates: 0, last_run_filtered_out: 0 },
          jobs_by_date: {},
        }),
      ]);

      state.profilesDoc = {
        schema_version: 1,
        updated_at: profilesDoc.updated_at || null,
        profiles: Array.isArray(profilesDoc.profiles) ? profilesDoc.profiles : [],
      };
      state.jobsDoc = {
        schema_version: 1,
        last_synced_at: jobsDoc.last_synced_at || null,
        sync_stats: jobsDoc.sync_stats || {
          last_run_new_jobs: 0,
          last_run_skipped_duplicates: 0,
          last_run_filtered_out: 0,
        },
        jobs_by_date: jobsDoc.jobs_by_date && typeof jobsDoc.jobs_by_date === "object" ? jobsDoc.jobs_by_date : {},
      };

      // Validate active profile selection
      if (state.activeProfileId !== "all") {
        const exists = state.profilesDoc.profiles.some((p) => p.id === state.activeProfileId);
        if (!exists) {
          state.activeProfileId = "all";
          state.profileDraft = null;
          state.hasUnsavedDraft = false;
        } else if (!state.hasUnsavedDraft) {
          syncDraftFromActiveProfile();
        }
      }

      renderAll();
      if (showFeedback) {
        showToast("Reloaded latest profiles and jobs from GitHub.", "success", 2600);
      }
      if (!showFeedback) {
        maybeAutoSyncIfStale();
      }
    } catch (err) {
      showToast(`Failed to load data: ${err.message}`, "error");
    } finally {
      if (reloadIcon) reloadIcon.classList.remove("animate-spin");
    }
  }

  function maybeAutoSyncIfStale() {
    if (state.isSyncingAction || !hasGitHubWriteAuth()) return;
    if (!state.profilesDoc.profiles || state.profilesDoc.profiles.length === 0) return;

    const todayLocal = new Date().toISOString().slice(0, 10);
    try {
      if (sessionStorage.getItem("jobpulse_autosync_day") === todayLocal) return;
    } catch {
      // ignore sessionStorage issues
    }

    const lastIso = state.jobsDoc.last_synced_at;
    let isStale = false;
    if (!lastIso) {
      isStale = true;
    } else {
      const lastMs = new Date(lastIso).getTime();
      if (!Number.isNaN(lastMs)) {
        const ageHours = (Date.now() - lastMs) / 3600000;
        const lastDay = lastIso.slice(0, 10);
        if (ageHours >= 18 && lastDay !== todayLocal) {
          isStale = true;
        }
      }
    }

    if (isStale) {
      try {
        sessionStorage.setItem("jobpulse_autosync_day", todayLocal);
      } catch {
        // ignore
      }
      showToast("Today's scheduled sync hasn't run yet — triggering automatic Sync Now…", "info", 4500);
      triggerSyncNow();
    }
  }

  // ---------------------------------------------------------------------------
  // "Sync Now" — Instant GitHub Actions Trigger & Live Run Polling
  // ---------------------------------------------------------------------------

  async function triggerSyncNow() {
    if (state.isSyncingAction) return;
    if (!hasGitHubWriteAuth()) {
      showToast("Connect your GitHub Repo & PAT (Actions: Read/Write) in Settings first.", "warning");
      openModal("modal-settings");
      return;
    }

    if (state.profilesDoc.profiles.length === 0) {
      showToast("Create at least one profile first so the scraper knows what to search.", "warning");
      openCreateProfileModal();
      return;
    }

    const { repo, branch } = state.auth;
    state.isSyncingAction = true;
    state.syncStartedAt = Date.now();
    setSyncButtonBusy(true);
    showSyncBanner("Dispatching Daily Job Fetch workflow…", `POST /repos/${repo}/actions/workflows/${WORKFLOW_FILE}/dispatches`, null, true);

    try {
      const dispatchResp = await fetch(
        `https://api.github.com/repos/${repo}/actions/workflows/${WORKFLOW_FILE}/dispatches`,
        {
          method: "POST",
          headers: githubHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ ref: branch }),
        }
      );

      if (!dispatchResp.ok) {
        const errData = await dispatchResp.json().catch(() => ({}));
        throw new Error(
          errData.message ||
            `Workflow dispatch failed (${dispatchResp.status}). Verify PAT has Actions: Read & Write permission.`
        );
      }

      showSyncBanner(
        "Workflow triggered! Waiting for GitHub Actions runner…",
        "Polling run status automatically every 5 seconds.",
        null,
        true
      );
      startWorkflowPolling(state.syncStartedAt - 10000);
    } catch (err) {
      state.isSyncingAction = false;
      setSyncButtonBusy(false);
      showSyncBanner("Failed to trigger Sync Now", err.message, null, false);
      showToast(err.message, "error", 6000);
    }
  }

  function setSyncButtonBusy(busy) {
    const btn = $("btn-sync-now");
    const icon = $("sync-now-icon");
    const label = $("sync-now-label");
    btn.disabled = busy;
    if (busy) {
      icon.classList.add("animate-spin");
      label.textContent = "Syncing…";
    } else {
      icon.classList.remove("animate-spin");
      label.textContent = "Sync Now";
    }
  }

  function showSyncBanner(title, detail, runUrl, spinning) {
    const banner = $("sync-progress-banner");
    banner.classList.remove("hidden");
    $("sync-progress-title").textContent = title;
    $("sync-progress-detail").textContent = detail;
    $("sync-spinner").classList.toggle("hidden", !spinning);

    const link = $("sync-run-link");
    if (runUrl) {
      link.href = safeHref(runUrl);
      link.classList.remove("hidden");
    } else {
      link.classList.add("hidden");
    }
  }

  function startWorkflowPolling(minCreatedMs) {
    stopWorkflowPolling();

    const pollOnce = async () => {
      const { repo } = state.auth;
      const elapsedSec = Math.floor((Date.now() - state.syncStartedAt) / 1000);

      try {
        const url = `https://api.github.com/repos/${repo}/actions/runs?event=workflow_dispatch&per_page=8&_t=${Date.now()}`;
        const resp = await fetch(url, { headers: githubHeaders(), cache: "no-store" });
        if (!resp.ok) {
          throw new Error(`Status check returned ${resp.status}`);
        }
        const data = await resp.json();
        const runs = Array.isArray(data.workflow_runs) ? data.workflow_runs : [];

        // Match our workflow run created right around or after dispatch
        const targetRun = runs.find((run) => {
          const createdMs = new Date(run.created_at).getTime();
          const pathMatches = String(run.path || "").endsWith(WORKFLOW_FILE) || run.name === "Daily Job Fetch";
          return pathMatches && createdMs >= minCreatedMs;
        });

        if (!targetRun) {
          if (elapsedSec > 180) {
            throw new Error("Timed out waiting for GitHub Actions to queue the run.");
          }
          showSyncBanner(
            "Waiting for GitHub Actions run to appear…",
            `Elapsed: ${elapsedSec}s • Polling GitHub Actions API`,
            null,
            true
          );
          return;
        }

        const status = targetRun.status; // queued, in_progress, completed
        const conclusion = targetRun.conclusion; // success, failure, cancelled

        if (status === "completed") {
          stopWorkflowPolling();
          state.isSyncingAction = false;
          setSyncButtonBusy(false);

          if (conclusion === "success") {
            showSyncBanner(
              "Sync completed! Reloading newly fetched jobs…",
              `Finished in ${elapsedSec}s.`,
              targetRun.html_url,
              false
            );
            await loadAllDataFromGitHub(false);
            const newCount = state.jobsDoc.sync_stats?.last_run_new_jobs ?? 0;
            const dupCount = state.jobsDoc.sync_stats?.last_run_skipped_duplicates ?? 0;
            const modeMap = state.jobsDoc.sync_stats?.profile_sync_modes || {};
            const modesSummary = Object.entries(modeMap)
              .map(([name, mode]) => `${name}: ${mode.replace("_", " ")}`)
              .join(", ");
            showSyncBanner(
              `Sync completed — ${newCount} new job${newCount === 1 ? "" : "s"} fetched!`,
              `${modesSummary ? modesSummary + " • " : ""}${dupCount} duplicates skipped • Finished in ${elapsedSec}s`,
              targetRun.html_url,
              false
            );
            showToast(`Sync complete! Added ${newCount} new job${newCount === 1 ? "" : "s"}.`, "success", 5000);
          } else {
            showSyncBanner(
              `Workflow finished with status: ${conclusion || "failed"}`,
              "Open the GitHub Actions log to inspect scraper output.",
              targetRun.html_url,
              false
            );
            showToast(`Sync workflow ended with "${conclusion || "error"}". Check GitHub logs.`, "error", 6500);
          }
          return;
        }

        const humanStatus = status === "in_progress" ? "Running Python scraper…" : `Workflow ${status}…`;
        showSyncBanner(
          humanStatus,
          `Run #${targetRun.run_number} • Elapsed: ${elapsedSec}s • Auto-reloads when complete`,
          targetRun.html_url,
          true
        );
      } catch (err) {
        if (elapsedSec > 900) {
          stopWorkflowPolling();
          state.isSyncingAction = false;
          setSyncButtonBusy(false);
          showSyncBanner("Polling stopped", err.message, null, false);
        }
      }
    };

    // Initial quick check after 3s, then every 5s
    setTimeout(pollOnce, 3000);
    state.syncPollingTimer = setInterval(pollOnce, 5000);
  }

  function stopWorkflowPolling() {
    if (state.syncPollingTimer) {
      clearInterval(state.syncPollingTimer);
      state.syncPollingTimer = null;
    }
  }

  // ---------------------------------------------------------------------------
  // Resume Parsing (pdf.js + mammoth.js) & Gemini 2.5 Flash Extraction
  // ---------------------------------------------------------------------------

  async function extractResumeText(file) {
    const name = file.name.toLowerCase();
    const arrayBuffer = await file.arrayBuffer();

    if (name.endsWith(".pdf")) {
      if (!window.pdfjsLib) {
        throw new Error("pdf.js failed to load. Check your internet connection and refresh.");
      }
      window.pdfjsLib.GlobalWorkerOptions.workerSrc =
        "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";
      const pdf = await window.pdfjsLib.getDocument({ data: arrayBuffer }).promise;
      const pages = [];
      for (let i = 1; i <= pdf.numPages; i++) {
        const page = await pdf.getPage(i);
        const textContent = await page.getTextContent();
        pages.push(textContent.items.map((item) => item.str).join(" "));
      }
      return pages.join("\n").replace(/\s+/g, " ").trim();
    }

    if (name.endsWith(".docx")) {
      if (!window.mammoth) {
        throw new Error("mammoth.js failed to load. Check your internet connection and refresh.");
      }
      const result = await window.mammoth.extractRawText({ arrayBuffer });
      return String(result.value || "").replace(/\s+/g, " ").trim();
    }

    throw new Error("Unsupported file format. Please drop a .pdf or .docx resume.");
  }

  function normalizeExtractedExperienceLevels(rawLevels) {
    const arr = Array.isArray(rawLevels) ? rawLevels : [rawLevels];
    const matched = [];
    for (const entry of arr) {
      const low = String(entry || "").toLowerCase();
      if (!low) continue;
      if (low.includes("intern")) matched.push("Internship");
      else if (low.includes("entry") || low.includes("junior")) matched.push("Entry Level / Junior");
      else if (low.includes("director") || low.includes("executive") || low.includes("vp") || low.includes("head")) matched.push("Director / Executive");
      else if (low.includes("lead") || low.includes("staff") || low.includes("principal")) matched.push("Lead / Staff");
      else if (low.includes("mid")) matched.push("Mid-Senior Level");
      else if (low.includes("senior")) matched.push("Senior");
    }
    const deduped = uniqueList(matched);
    return deduped.length > 0 ? deduped : ["Mid-Senior Level", "Senior"];
  }

  const GEMINI_FALLBACK_MODELS = [
    // Ordered High -> Low capability
    "gemini-3.8-pro",
    "gemini-3.5-pro",
    "gemini-3-pro-preview",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
  ];

  function scoreGeminiModelTier(modelId) {
    const id = String(modelId || "").toLowerCase();
    // Parse version number (e.g. 3.8, 3.6, 3.5, 3, 2.5)
    const verMatch = id.match(/gemini-(\d+(?:\.\d+)?)/);
    const version = verMatch ? parseFloat(verMatch[1]) : 1.0;

    // Tier score: ultra/pro > flash > flash-lite
    let tier = 20;
    if (id.includes("ultra")) tier = 45;
    else if (id.includes("pro")) tier = 40;
    else if (id.includes("flash-lite") || id.includes("lite")) tier = 10;
    else if (id.includes("flash")) tier = 25;

    // Slight preference for stable over preview/exp within the same version & tier
    const stability = id.includes("exp") ? -2 : id.includes("preview") ? -1 : 1;
    // Higher capability tier first, then newer version, then stability
    return version * 100 + tier + stability;
  }

  async function resolveGeminiModelPriorityList(apiKey) {
    const discovered = [];
    try {
      const resp = await fetch(
        `https://generativelanguage.googleapis.com/v1beta/models?pageSize=100&key=${encodeURIComponent(apiKey)}`,
        { cache: "no-store" }
      );
      if (resp.ok) {
        const data = await resp.json();
        const models = Array.isArray(data.models) ? data.models : [];
        const excludedRe = /(embedding|imagen|veo|tts|audio|live|robotics|computer-use|aqa|vision|bisociat|learnlm|nano|image-generation|image-preview|-image\b)/i;

        for (const m of models) {
          const methods = Array.isArray(m.supportedGenerationMethods) ? m.supportedGenerationMethods : [];
          if (!methods.includes("generateContent")) continue;
          const shortId = String(m.name || "").replace(/^models\//, "").trim();
          if (!shortId.toLowerCase().startsWith("gemini-")) continue;
          if (excludedRe.test(shortId)) continue;
          discovered.push(shortId);
        }

        discovered.sort((a, b) => scoreGeminiModelTier(b) - scoreGeminiModelTier(a));
      }
    } catch (err) {
      console.warn("Gemini model discovery skipped; using curated fallback chain:", err);
    }

    // Prefer dynamically discovered high->low models, followed by curated fallback list
    return uniqueList([...discovered, ...GEMINI_FALLBACK_MODELS]);
  }

  function isFatalApiKeyError(status, message) {
    const msg = String(message || "").toLowerCase();
    return (
      status === 401 ||
      msg.includes("api key not valid") ||
      msg.includes("api_key_invalid") ||
      msg.includes("invalid api key")
    );
  }

  async function analyzeResumeWithGemini(resumeText, onStatusUpdate = null) {
    const apiKey = state.auth.geminiKey;
    if (!apiKey) {
      throw new Error("Gemini API Key is not set. Add your free Gemini API key in Settings first.");
    }

    const truncated = resumeText.slice(0, 26000);
    const prompt = `You are a career search strategist. Analyze the following resume text and extract structured job-search targeting criteria as strict JSON.

Return ONLY a valid JSON object matching this exact schema:
{
  "candidate_summary": "1-2 concise sentences summarizing candidate background and strengths",
  "target_roles": ["5 to 8 specific, realistic job titles to search on LinkedIn/Indeed/Google Jobs"],
  "core_keywords": ["12 to 18 high-signal technical skills, tools, certifications, and domain keywords"],
  "experience_level": ["1 to 2 values strictly chosen from: Internship, Entry Level / Junior, Mid-Senior Level, Senior, Lead / Staff, Director / Executive"],
  "suggested_locations": ["Cities/countries inferred from resume or ['Remote'] if unclear"],
  "linkedin_post_queries": ["4 to 6 concise LinkedIn hiring post search query strings like '\"hiring\" \"Role Name\" \"Location\"' (do NOT include site: prefix)"]
}

RESUME TEXT:
${truncated}`;

    if (onStatusUpdate) onStatusUpdate("Checking available Gemini models (high → low)…");
    const candidateModels = await resolveGeminiModelPriorityList(apiKey);
    const attemptedErrors = [];

    for (let i = 0; i < candidateModels.length; i++) {
      const modelId = candidateModels[i];
      if (onStatusUpdate) {
        const suffix = i > 0 ? ` (fallback ${i + 1}/${candidateModels.length})` : "";
        onStatusUpdate(`Analyzing resume with ${modelId}${suffix}…`);
      }

      const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(modelId)}:generateContent?key=${encodeURIComponent(apiKey)}`;
      let resp;
      try {
        resp = await fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            contents: [{ parts: [{ text: prompt }] }],
            generationConfig: {
              responseMimeType: "application/json",
              temperature: 0.2,
            },
          }),
        });
      } catch (netErr) {
        attemptedErrors.push(`${modelId}: ${netErr.message}`);
        continue;
      }

      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        const errMsg = errData.error?.message || `HTTP ${resp.status}`;
        if (isFatalApiKeyError(resp.status, errMsg)) {
          throw new Error(`Invalid Gemini API Key: ${errMsg}`);
        }
        console.warn(`Gemini model ${modelId} failed (${resp.status}): ${errMsg}. Trying next fallback...`);
        attemptedErrors.push(`${modelId} (${resp.status})`);
        continue;
      }

      try {
        const payload = await resp.json();
        const parts = payload.candidates?.[0]?.content?.parts || [];
        // Skip internal thought parts on Gemini 3+ thinking models
        const answerPart = parts.find((p) => p && typeof p.text === "string" && !p.thought);
        const rawText = answerPart?.text || parts.map((p) => p?.text || "").join("");
        const cleanedJson = rawText.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "").trim();
        const parsed = JSON.parse(cleanedJson);

        return {
          model_used: modelId,
          summary: String(parsed.candidate_summary || "").trim(),
          target_roles: uniqueList(parsed.target_roles || []),
          core_keywords: uniqueList(parsed.core_keywords || []),
          experience_levels: normalizeExtractedExperienceLevels(parsed.experience_level || parsed.experience_levels || []),
          locations: uniqueList(parsed.suggested_locations || ["Remote"]),
          linkedin_post_queries: uniqueList(parsed.linkedin_post_queries || []),
        };
      } catch (parseErr) {
        console.warn(`Gemini model ${modelId} returned unparseable output: ${parseErr.message}. Trying next fallback...`);
        attemptedErrors.push(`${modelId} (invalid JSON)`);
      }
    }

    throw new Error(
      `All Gemini models failed (${attemptedErrors.slice(0, 5).join(", ")}${attemptedErrors.length > 5 ? ", …" : ""}). Check your Gemini API quota or key in Google AI Studio.`
    );
  }

  async function handleResumeFileSelected(file) {
    if (!file) return;
    const statusBox = $("resume-parse-status");
    const setStatus = (msg, variant) => {
      const styles = {
        loading: "bg-brand-50 text-brand-800 border border-brand-200",
        success: "bg-emerald-50 text-emerald-800 border border-emerald-200",
        error: "bg-rose-50 text-rose-800 border border-rose-200",
      };
      statusBox.className = `rounded-xl p-3.5 text-xs font-medium flex items-center gap-2.5 ${styles[variant]}`;
      statusBox.innerHTML =
        variant === "loading"
          ? `<span class="w-3.5 h-3.5 border-2 border-brand-600/30 border-t-brand-600 rounded-full animate-spin shrink-0"></span><span>${escapeHtml(msg)}</span>`
          : `<span>${escapeHtml(msg)}</span>`;
      statusBox.classList.remove("hidden");
    };

    try {
      setStatus(`Parsing ${file.name} locally in browser…`, "loading");
      const text = await extractResumeText(file);
      if (!text || text.length < 40) {
        throw new Error("Could not extract readable text from this resume. Try a text-based PDF or DOCX.");
      }

      state.parsedResumeFilename = file.name;
      $("new-profile-filename").textContent = file.name;
      if (!$("new-profile-name").value.trim()) {
        const cleanName = file.name.replace(/\.(pdf|docx)$/i, "").replace(/[_-]+/g, " ").trim();
        $("new-profile-name").value = cleanName || "Candidate Profile";
      }

      const extracted = await analyzeResumeWithGemini(text, (msg) => setStatus(msg, "loading"));

      state.parsedResumeSummary = extracted.summary;
      $("new-profile-roles").value = extracted.target_roles.join(", ");
      $("new-profile-keywords").value = extracted.core_keywords.join(", ");

      // Keep user's current locations if re-parsing an existing profile; otherwise populate suggested + Remote
      if (!state.reparseTargetProfileId) {
        const mergedLocs = uniqueList([...extracted.locations, "Remote"]);
        $("new-profile-locations").value = mergedLocs.join(", ");
      }
      renderModalExperienceCheckboxes(extracted.experience_levels);
      $("new-profile-li-queries").value = extracted.linkedin_post_queries.join("\n");

      setStatus(
        `Extracted via ${extracted.model_used}: ${extracted.target_roles.length} roles, ${extracted.core_keywords.length} keywords, and ${extracted.linkedin_post_queries.length} LinkedIn queries! Review below and save.`,
        "success"
      );
    } catch (err) {
      setStatus(err.message, "error");
    }
  }

  // ---------------------------------------------------------------------------
  // Adaptive Relevance Feedback Learning Engine (👍 Relevant / 👎 Not Relevant)
  // ---------------------------------------------------------------------------

  function extractDistinguishingTokens(job, profile, direction) {
    // Protect the profile's own target roles & core keywords from ever being negatively blacklisted
    const protectedTokens = new Set();
    for (const term of [...(profile.target_roles || []), ...(profile.core_keywords || [])]) {
      String(term)
        .toLowerCase()
        .split(/[^a-z0-9+#.]+/)
        .filter((t) => t.length >= 2)
        .forEach((t) => protectedTokens.add(t));
    }

    const tokenize = (text) =>
      String(text || "")
        .toLowerCase()
        .split(/[^a-z0-9+#.]+/)
        .map((t) => t.replace(/^\.+|\.+$/g, ""))
        .filter((t) => t.length >= 3 && !STOPWORDS.has(t) && !/^\d+$/.test(t));

    const titleTokens = uniqueList(tokenize(job.title));
    const companyRaw = String(job.company || "").trim();
    const companyLow = companyRaw.toLowerCase();
    const companyTokens = uniqueList(tokenize(companyRaw));
    const snippetTokens = uniqueList(tokenize(job.snippet)).slice(0, 12);

    if (direction === "not_relevant") {
      // Distinguishing tokens from title that are NOT part of candidate's core skills/roles
      const negativeTitleTokens = titleTokens.filter((t) => !protectedTokens.has(t)).slice(0, 4);

      // Include company name if it is a concrete company (not generic LinkedIn Post / Unknown)
      let distinctCompany = "";
      if (
        companyRaw &&
        !companyLow.includes("unknown") &&
        !companyLow.includes("linkedin post") &&
        !companyLow.includes("recruiter") &&
        companyRaw.length >= 3 &&
        companyRaw.length <= 45
      ) {
        distinctCompany = companyLow;
      }

      // Secondary domain tokens from snippet not in protected set
      const extraDomainTokens = snippetTokens
        .filter((t) => !protectedTokens.has(t) && !negativeTitleTokens.includes(t))
        .slice(0, 2);

      return {
        downweight: uniqueList([...negativeTitleTokens, ...extraDomainTokens, ...companyTokens.filter((t) => !protectedTokens.has(t)).slice(0, 1)]),
        hardNegativeCandidates: uniqueList([...negativeTitleTokens.slice(0, 2), ...(distinctCompany ? [distinctCompany] : [])]),
      };
    }

    // direction === "relevant"
    const matched = uniqueList((job.matched_keywords || []).map((k) => String(k).toLowerCase()));
    const boostTokens = uniqueList([...titleTokens.slice(0, 4), ...matched.slice(0, 4)]).slice(0, 6);
    return { boost: boostTokens };
  }

  function applyFeedbackMutationToProfile(profile, job, newStatus) {
    profile.boosted_keywords = profile.boosted_keywords && typeof profile.boosted_keywords === "object" ? profile.boosted_keywords : {};
    profile.downweighted_terms = profile.downweighted_terms && typeof profile.downweighted_terms === "object" ? profile.downweighted_terms : {};
    profile.negative_keywords = Array.isArray(profile.negative_keywords) ? profile.negative_keywords : [];

    // 1. Reverse any previous feedback recorded on this job so toggles stay clean
    const prev = job.learned_feedback;
    if (prev && prev.status === "relevant" && Array.isArray(prev.boosted)) {
      for (const term of prev.boosted) {
        if (profile.boosted_keywords[term]) {
          profile.boosted_keywords[term] = Math.max(0, Number(profile.boosted_keywords[term]) - 1);
          if (profile.boosted_keywords[term] <= 0) delete profile.boosted_keywords[term];
        }
      }
    } else if (prev && prev.status === "not_relevant") {
      for (const term of prev.downweighted || []) {
        if (profile.downweighted_terms[term]) {
          profile.downweighted_terms[term] = Math.max(0, Number(profile.downweighted_terms[term]) - 1);
          if (profile.downweighted_terms[term] <= 0) delete profile.downweighted_terms[term];
        }
      }
      for (const term of prev.added_negatives || []) {
        profile.negative_keywords = profile.negative_keywords.filter((k) => k.toLowerCase() !== term.toLowerCase());
      }
    }

    const summary = { learnedTerms: [], feedbackRecord: null };

    // 2. Apply new status learning
    if (newStatus === "relevant") {
      const { boost } = extractDistinguishingTokens(job, profile, "relevant");
      for (const term of boost) {
        profile.boosted_keywords[term] = Math.min(10, Number(profile.boosted_keywords[term] || 0) + 1);
        // Remove from negative/downweighted if user now likes this term
        delete profile.downweighted_terms[term];
        profile.negative_keywords = profile.negative_keywords.filter((k) => k.toLowerCase() !== term.toLowerCase());
      }
      summary.learnedTerms = boost;
      summary.feedbackRecord = { status: "relevant", boosted: boost };
    } else if (newStatus === "not_relevant") {
      const { downweight, hardNegativeCandidates } = extractDistinguishingTokens(job, profile, "not_relevant");
      const addedNegatives = [];

      for (const term of downweight) {
        const nextWeight = Math.min(10, Number(profile.downweighted_terms[term] || 0) + 1);
        profile.downweighted_terms[term] = nextWeight;
        // Remove from boosted if now marked irrelevant
        delete profile.boosted_keywords[term];

        // Auto-promote repeated downweighted terms (weight >= 2) to hard negative_keywords
        if (nextWeight >= 2 && !profile.negative_keywords.some((k) => k.toLowerCase() === term.toLowerCase())) {
          profile.negative_keywords.push(term);
          addedNegatives.push(term);
        }
      }

      // Immediately record top distinguishing negative token(s) so future scrapes exclude them
      for (const cand of hardNegativeCandidates.slice(0, 2)) {
        if (!profile.negative_keywords.some((k) => k.toLowerCase() === cand.toLowerCase())) {
          profile.negative_keywords.push(cand);
          addedNegatives.push(cand);
        }
      }

      summary.learnedTerms = uniqueList([...addedNegatives, ...downweight]).slice(0, 5);
      summary.feedbackRecord = {
        status: "not_relevant",
        downweighted: downweight,
        added_negatives: addedNegatives,
      };
    }

    profile.updated_at = nowIso();
    return summary;
  }

  async function handleJobFeedbackClick(jobId, dateKey, clickedStatus) {
    if (!hasGitHubWriteAuth()) {
      showToast("Connect your GitHub Repo & PAT in Settings to save feedback to GitHub.", "warning");
      openModal("modal-settings");
      return;
    }

    const dayJobs = state.jobsDoc.jobs_by_date[dateKey] || [];
    const job = dayJobs.find((j) => j.id === jobId);
    if (!job) return;

    const profileObj = state.profilesDoc.profiles.find((p) => p.id === job.profile_id);
    if (profileObj) {
      const perm = getProfileEditPermission(profileObj);
      if (!perm.canEdit) {
        if (perm.reason === "unclaimed") {
          showToast(`Claim ownership of "${profileObj.name}" first (in its Search Criteria panel) to rate jobs.`, "warning", 4500);
        } else {
          showToast(`Only the owner of "${profileObj.name}" can rate jobs & update learning weights. Filters remain active in read-only mode.`, "warning", 4500);
        }
        return;
      }
    }

    // Clicking the active button again resets status to "unrated"
    const nextStatus = job.relevance_status === clickedStatus ? "unrated" : clickedStatus;
    const prevJobSnapshot = deepClone(job);
    const prevProfileSnapshot = profileObj ? deepClone(profileObj) : null;

    // Optimistic UI update
    job.relevance_status = nextStatus;
    job.feedback_updated_at = nowIso();
    let learnedInfo = { learnedTerms: [], feedbackRecord: null };
    if (profileObj) {
      learnedInfo = applyFeedbackMutationToProfile(profileObj, job, nextStatus);
      job.learned_feedback = learnedInfo.feedbackRecord;
      if (state.activeProfileId === profileObj.id && !state.hasUnsavedDraft) {
        syncDraftFromActiveProfile();
      }
    }

    state.savingJobIds.add(jobId);
    renderJobFeed();
    if (profileObj && state.activeProfileId === profileObj.id) {
      renderProfileCustomizer();
    }

    try {
      const commitLabel =
        nextStatus === "relevant"
          ? `feedback: mark job relevant (${job.title.slice(0, 40)})`
          : nextStatus === "not_relevant"
          ? `feedback: mark job not relevant (${job.title.slice(0, 40)})`
          : `feedback: reset job status (${job.title.slice(0, 40)})`;

      // 1. Commit updated jobs.json
      const updatedJobsDoc = await enqueueGitHubJsonMutation(
        JOBS_PATH,
        commitLabel,
        state.jobsDoc,
        (remoteJobsDoc) => {
          const list = remoteJobsDoc.jobs_by_date?.[dateKey] || [];
          const target = list.find((item) => item.id === jobId);
          if (target) {
            target.relevance_status = nextStatus;
            target.feedback_updated_at = job.feedback_updated_at;
            target.learned_feedback = learnedInfo.feedbackRecord;
          }
          return remoteJobsDoc;
        }
      );
      state.jobsDoc = updatedJobsDoc;

      // 2. Commit updated profiles.json with learned boosted / negative keywords
      if (profileObj) {
        const updatedProfilesDoc = await enqueueGitHubJsonMutation(
          PROFILES_PATH,
          `learning: update ${profileObj.name} relevance weights`,
          state.profilesDoc,
          (remoteProfilesDoc) => {
            const remoteProfile = (remoteProfilesDoc.profiles || []).find((p) => p.id === profileObj.id);
            if (remoteProfile) {
              applyFeedbackMutationToProfile(remoteProfile, prevJobSnapshot, nextStatus);
            }
            remoteProfilesDoc.updated_at = nowIso();
            return remoteProfilesDoc;
          }
        );
        state.profilesDoc = updatedProfilesDoc;
        if (state.activeProfileId === profileObj.id && !state.hasUnsavedDraft) {
          syncDraftFromActiveProfile();
        }
      }

      if (nextStatus === "relevant") {
        const termsStr = learnedInfo.learnedTerms.length ? ` • Boosted: ${learnedInfo.learnedTerms.join(", ")}` : "";
        showToast(`Saved 👍 Relevant to GitHub${termsStr}`, "success", 3600);
      } else if (nextStatus === "not_relevant") {
        const termsStr = learnedInfo.learnedTerms.length ? ` • Learned negative: ${learnedInfo.learnedTerms.join(", ")}` : "";
        showToast(`Saved 👎 Not Relevant to GitHub${termsStr}`, "info", 3800);
      } else {
        showToast("Reset job rating to Unrated in GitHub.", "info", 2500);
      }
    } catch (err) {
      // Rollback optimistic update on failure
      Object.assign(job, prevJobSnapshot);
      if (profileObj && prevProfileSnapshot) {
        Object.assign(profileObj, prevProfileSnapshot);
        if (state.activeProfileId === profileObj.id && !state.hasUnsavedDraft) {
          syncDraftFromActiveProfile();
        }
      }
      showToast(`Failed to save feedback: ${err.message}`, "error", 5500);
    } finally {
      state.savingJobIds.delete(jobId);
      renderAll();
    }
  }

  async function handleJobAppliedToggle(jobId, dateKey, isChecked) {
    if (!hasGitHubWriteAuth()) {
      showToast("Connect your GitHub Repo & PAT in Settings to save Applied status to GitHub.", "warning");
      renderJobFeed();
      openModal("modal-settings");
      return;
    }

    const dayJobs = state.jobsDoc.jobs_by_date[dateKey] || [];
    const job = dayJobs.find((j) => j.id === jobId);
    if (!job) return;

    const profileObj = state.profilesDoc.profiles.find((p) => p.id === job.profile_id);
    if (profileObj) {
      const perm = getProfileEditPermission(profileObj);
      if (!perm.canEdit) {
        showToast(
          perm.reason === "unclaimed"
            ? `Claim ownership of "${profileObj.name}" first to track Applied jobs.`
            : `Only the owner of "${profileObj.name}" can mark jobs as Applied.`,
          "warning",
          4200
        );
        renderJobFeed();
        return;
      }
    }

    const prevApplied = Boolean(job.applied);
    const prevAppliedAt = job.applied_at || null;
    const nextApplied = Boolean(isChecked);
    const nextAppliedAt = nextApplied ? nowIso() : null;

    // Optimistic UI update
    job.applied = nextApplied;
    job.applied_at = nextAppliedAt;
    state.savingJobIds.add(jobId);
    renderFilterDropdowns();
    renderJobFeed();

    try {
      const commitLabel = nextApplied
        ? `applied: mark applied (${job.title.slice(0, 40)})`
        : `applied: unmark applied (${job.title.slice(0, 40)})`;

      const updatedJobsDoc = await enqueueGitHubJsonMutation(
        JOBS_PATH,
        commitLabel,
        state.jobsDoc,
        (remoteJobsDoc) => {
          const list = remoteJobsDoc.jobs_by_date?.[dateKey] || [];
          const target = list.find((item) => item.id === jobId);
          if (target) {
            target.applied = nextApplied;
            target.applied_at = nextAppliedAt;
          }
          return remoteJobsDoc;
        }
      );
      state.jobsDoc = updatedJobsDoc;
      showToast(
        nextApplied ? `Marked "${job.title.slice(0, 42)}" as ✓ Applied in GitHub.` : "Removed Applied mark in GitHub.",
        nextApplied ? "success" : "info",
        2800
      );
    } catch (err) {
      job.applied = prevApplied;
      job.applied_at = prevAppliedAt;
      showToast(`Failed to save Applied status: ${err.message}`, "error", 5000);
    } finally {
      state.savingJobIds.delete(jobId);
      renderFilterDropdowns();
      renderJobFeed();
    }
  }

  // ---------------------------------------------------------------------------
  // Profile CRUD & Customizer Management
  // ---------------------------------------------------------------------------

  function syncDraftFromActiveProfile() {
    const profile = state.profilesDoc.profiles.find((p) => p.id === state.activeProfileId);
    state.profileDraft = profile ? deepClone(profile) : null;
    state.hasUnsavedDraft = false;
  }

  function markDraftDirty() {
    state.hasUnsavedDraft = true;
    const badge = $("customizer-unsaved-badge");
    if (badge) badge.classList.remove("hidden");
  }

  async function saveProfileDraftToGitHub() {
    if (!state.profileDraft) return;
    if (!hasGitHubWriteAuth()) {
      showToast("Connect GitHub Repo & PAT in Settings to save profile changes.", "warning");
      openModal("modal-settings");
      return;
    }
    const perm = getProfileEditPermission(state.profileDraft);
    if (!perm.canEdit) {
      showToast("Only the profile owner can save criteria changes.", "warning");
      return;
    }

    const btn = $("btn-save-profile-criteria");
    btn.disabled = true;
    btn.querySelector("span").textContent = "Saving…";

    const draftToSave = deepClone(state.profileDraft);
    draftToSave.updated_at = nowIso();

    try {
      const updatedDoc = await enqueueGitHubJsonMutation(
        PROFILES_PATH,
        `profile: update criteria for ${draftToSave.name}`,
        state.profilesDoc,
        (remoteDoc) => {
          remoteDoc.profiles = Array.isArray(remoteDoc.profiles) ? remoteDoc.profiles : [];
          const idx = remoteDoc.profiles.findIndex((p) => p.id === draftToSave.id);
          if (idx >= 0) {
            remoteDoc.profiles[idx] = draftToSave;
          } else {
            remoteDoc.profiles.push(draftToSave);
          }
          remoteDoc.updated_at = nowIso();
          return remoteDoc;
        }
      );

      state.profilesDoc = updatedDoc;
      syncDraftFromActiveProfile();
      renderAll();
      showToast(`Saved "${draftToSave.name}" criteria to GitHub! Click Sync Now to fetch matching jobs.`, "success");
    } catch (err) {
      showToast(`Could not save profile: ${err.message}`, "error", 5500);
    } finally {
      btn.disabled = false;
      btn.querySelector("span").textContent = "Save Profile Criteria";
    }
  }

  async function claimActiveProfileOwnership() {
    const profile = state.profilesDoc.profiles.find((p) => p.id === state.activeProfileId);
    if (!profile) return;
    if (!hasGitHubWriteAuth()) {
      showToast("Connect GitHub Repo & PAT in Settings first to claim profile ownership.", "warning");
      openModal("modal-settings");
      return;
    }
    if (profile.owner_id) {
      showToast("This profile already has an owner.", "info");
      return;
    }

    const pinInput = prompt(
      `Claim ownership of "${profile.name}" for this browser.\n\nOptional: enter an Owner PIN so you can unlock editing on another browser/phone later (leave blank to skip):`
    );
    if (pinInput === null) return; // cancelled

    const ownerId = getOrCreateBrowserOwnerId();
    const pinHash = pinInput.trim() ? await sha256Hex(pinInput.trim()) : "";

    try {
      const updatedDoc = await enqueueGitHubJsonMutation(
        PROFILES_PATH,
        `profile: set owner for ${profile.name}`,
        state.profilesDoc,
        (remoteDoc) => {
          const target = (remoteDoc.profiles || []).find((p) => p.id === profile.id);
          if (target && !target.owner_id) {
            target.owner_id = ownerId;
            if (pinHash) target.owner_pin_hash = pinHash;
            target.updated_at = nowIso();
          }
          remoteDoc.updated_at = nowIso();
          return remoteDoc;
        }
      );
      state.profilesDoc = updatedDoc;
      syncDraftFromActiveProfile();
      renderAll();
      showToast(`Ownership claimed! Only browsers with your owner cookie${pinHash ? " (or Owner PIN)" : ""} can edit "${profile.name}".`, "success", 5000);
    } catch (err) {
      showToast(`Could not claim ownership: ${err.message}`, "error", 5500);
    }
  }

  async function unlockActiveProfileWithPin() {
    const profile = state.profilesDoc.profiles.find((p) => p.id === state.activeProfileId);
    if (!profile || !profile.owner_id) return;
    if (!profile.owner_pin_hash) {
      showToast(`"${profile.name}" has no Owner PIN configured — it can only be edited from the browser that created it.`, "warning", 5000);
      return;
    }
    const pin = prompt(`Enter the Owner PIN for "${profile.name}" to unlock editing on this browser:`);
    if (pin === null || !pin.trim()) return;

    const hashed = await sha256Hex(pin.trim());
    if (hashed !== profile.owner_pin_hash) {
      showToast("Incorrect Owner PIN.", "error");
      return;
    }
    addUnlockedOwnerId(profile.owner_id);
    renderAll();
    showToast(`Unlocked "${profile.name}" for editing in this browser!`, "success");
  }

  async function deleteActiveProfile() {
    const profile = state.profilesDoc.profiles.find((p) => p.id === state.activeProfileId);
    if (!profile) return;
    const perm = getProfileEditPermission(profile);
    if (!perm.canEdit) {
      showToast("Only the profile owner can delete this profile.", "warning");
      return;
    }
    if (!confirm(`Delete profile "${profile.name}" from data/profiles.json? Existing fetched jobs remain in history.`)) {
      return;
    }

    try {
      const updatedDoc = await enqueueGitHubJsonMutation(
        PROFILES_PATH,
        `profile: delete ${profile.name}`,
        state.profilesDoc,
        (remoteDoc) => {
          remoteDoc.profiles = (remoteDoc.profiles || []).filter((p) => p.id !== profile.id);
          remoteDoc.updated_at = nowIso();
          return remoteDoc;
        }
      );
      state.profilesDoc = updatedDoc;
      state.activeProfileId = "all";
      state.profileDraft = null;
      state.hasUnsavedDraft = false;
      renderAll();
      showToast(`Deleted profile "${profile.name}" from GitHub.`, "info");
    } catch (err) {
      showToast(`Delete failed: ${err.message}`, "error");
    }
  }

  function openCreateProfileModal(reparseProfile = null) {
    state.reparseTargetProfileId = reparseProfile ? reparseProfile.id : null;
    state.parsedResumeFilename = reparseProfile?.resume_filename || "";
    state.parsedResumeSummary = reparseProfile?.summary || "";

    $("modal-profile-title").textContent = reparseProfile
      ? `Re-parse Resume for "${reparseProfile.name}"`
      : "Drop Resume to Create Profile";
    $("btn-submit-profile").textContent = reparseProfile ? "Update Profile in GitHub" : "Save Profile to GitHub";

    $("new-profile-name").value = reparseProfile?.name || "";
    const pinEl = $("new-profile-owner-pin");
    if (pinEl) pinEl.value = "";
    $("new-profile-roles").value = (reparseProfile?.target_roles || []).join(", ");
    $("new-profile-keywords").value = (reparseProfile?.core_keywords || []).join(", ");
    $("new-profile-locations").value = (reparseProfile?.locations || ["Dubai", "Abu Dhabi", "UAE", "Remote"]).join(", ");
    $("new-profile-li-queries").value = (reparseProfile?.linkedin_post_queries || []).join("\n");
    $("new-profile-filename").textContent = state.parsedResumeFilename;
    $("resume-file-input").value = "";
    $("resume-parse-status").classList.add("hidden");

    renderModalExperienceCheckboxes(reparseProfile?.experience_levels || ["Mid-Senior Level", "Senior"]);
    openModal("modal-profile");
  }

  function renderModalExperienceCheckboxes(selectedLevels) {
    const selected = new Set(selectedLevels || []);
    const container = $("new-profile-exp-levels");
    container.innerHTML = EXPERIENCE_LEVELS.map(
      (lvl) => `
      <label class="flex items-center gap-2 px-2.5 py-2 rounded-lg border border-slate-200 hover:bg-slate-50 cursor-pointer text-xs font-medium text-slate-700">
        <input type="checkbox" value="${escapeHtml(lvl)}" ${selected.has(lvl) ? "checked" : ""} class="rounded border-slate-300 text-brand-600 focus:ring-brand-500" />
        <span>${escapeHtml(lvl)}</span>
      </label>
    `
    ).join("");
  }

  async function submitProfileModal() {
    const name = $("new-profile-name").value.trim();
    const roles = splitCsv($("new-profile-roles").value);
    const keywords = splitCsv($("new-profile-keywords").value);
    const locations = splitCsv($("new-profile-locations").value);
    const expLevels = Array.from($("new-profile-exp-levels").querySelectorAll("input:checked")).map((i) => i.value);
    const liQueries = uniqueList($("new-profile-li-queries").value.split("\n"));

    if (!name) {
      showToast("Please enter a Profile Name.", "warning");
      $("new-profile-name").focus();
      return;
    }
    if (roles.length === 0) {
      showToast("Add at least one Target Role (or drop a resume to extract roles automatically).", "warning");
      $("new-profile-roles").focus();
      return;
    }

    const btn = $("btn-submit-profile");
    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = "Saving to GitHub…";

    try {
      const targetId = state.reparseTargetProfileId || generateProfileId();
      const timestamp = nowIso();
      const browserOwnerId = getOrCreateBrowserOwnerId();
      const rawPin = ($("new-profile-owner-pin")?.value || "").trim();
      const newPinHash = rawPin ? await sha256Hex(rawPin) : "";

      const updatedDoc = await enqueueGitHubJsonMutation(
        PROFILES_PATH,
        `profile: ${state.reparseTargetProfileId ? "update" : "create"} ${name}`,
        state.profilesDoc,
        (remoteDoc) => {
          remoteDoc.profiles = Array.isArray(remoteDoc.profiles) ? remoteDoc.profiles : [];
          const existingIdx = remoteDoc.profiles.findIndex((p) => p.id === targetId);
          const existing = existingIdx >= 0 ? remoteDoc.profiles[existingIdx] : null;

          const profilePayload = {
            id: targetId,
            name,
            owner_id: existing?.owner_id || browserOwnerId,
            owner_pin_hash: newPinHash || existing?.owner_pin_hash || "",
            created_at: existing?.created_at || timestamp,
            updated_at: timestamp,
            resume_filename: state.parsedResumeFilename || existing?.resume_filename || "",
            summary: state.parsedResumeSummary || existing?.summary || "",
            target_roles: roles,
            core_keywords: keywords,
            locations: locations.length ? locations : ["Remote"],
            experience_levels: expLevels.length ? expLevels : ["Mid-Senior Level", "Senior"],
            linkedin_post_queries: liQueries,
            boosted_keywords: existing?.boosted_keywords || {},
            negative_keywords: existing?.negative_keywords || [],
            downweighted_terms: existing?.downweighted_terms || {},
          };

          if (existingIdx >= 0) {
            remoteDoc.profiles[existingIdx] = profilePayload;
          } else {
            remoteDoc.profiles.push(profilePayload);
          }
          remoteDoc.updated_at = timestamp;
          return remoteDoc;
        }
      );

      state.profilesDoc = updatedDoc;
      state.activeProfileId = targetId;
      syncDraftFromActiveProfile();
      closeModal("modal-profile");
      renderAll();
      showToast(`Saved profile "${name}" to GitHub! Click Sync Now to fetch jobs.`, "success");
    } catch (err) {
      showToast(`Failed to save profile: ${err.message}`, "error", 5500);
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }

  // ---------------------------------------------------------------------------
  // Filtering & Data Helpers
  // ---------------------------------------------------------------------------

  function getAllJobsFlat() {
    const out = [];
    for (const [dateKey, list] of Object.entries(state.jobsDoc.jobs_by_date || {})) {
      if (!Array.isArray(list)) continue;
      for (const job of list) {
        out.push({ ...job, _dateKey: dateKey });
      }
    }
    return out;
  }

  function getProfileNameById(profileId) {
    const p = state.profilesDoc.profiles.find((item) => item.id === profileId);
    return p ? p.name : "Profile";
  }

  function jobMatchesFilters(job) {
    if (state.activeProfileId !== "all" && job.profile_id !== state.activeProfileId) {
      return false;
    }
    if (state.filters.sources.length > 0 && !state.filters.sources.includes(job.source)) {
      return false;
    }
    if (state.filters.locations.length > 0) {
      const locLow = String(job.location || "").toLowerCase();
      const matchedLoc = state.filters.locations.some((selected) => {
        if (selected === "__remote__") {
          return Boolean(job.is_remote) || locLow.includes("remote") || locLow.includes("worldwide") || locLow.includes("anywhere");
        }
        return locLow === selected.toLowerCase();
      });
      if (!matchedLoc) return false;
    }
    const status = job.relevance_status || "unrated";
    const isApplied = Boolean(job.applied);
    if (state.filters.statuses.length > 0) {
      const matchedStatus = state.filters.statuses.some((sel) => {
        if (sel === "applied") return isApplied;
        if (sel === "not_applied") return !isApplied;
        return status === sel;
      });
      if (!matchedStatus) return false;
    }
    if (state.filters.hideNotRelevant && status === "not_relevant") {
      return false;
    }
    if (state.filters.hideApplied && isApplied) {
      return false;
    }
    if (state.filters.search) {
      const q = state.filters.search.toLowerCase();
      const haystack = [
        job.title,
        job.company,
        job.location,
        job.source,
        job.source_detail,
        job.snippet,
        ...(job.matched_keywords || []),
      ]
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(q)) return false;
    }
    return true;
  }

  // ---------------------------------------------------------------------------
  // Rendering
  // ---------------------------------------------------------------------------

  function renderAll() {
    updateConnectionHeaderUI();
    renderProfileTabs();
    renderOnboardingVisibility();
    renderProfileCustomizer();
    renderFilterDropdowns();
    renderJobFeed();
  }

  function renderOnboardingVisibility() {
    const step1Badge = $("step1-status-badge");
    if (step1Badge) {
      if (hasGitHubWriteAuth()) {
        step1Badge.textContent = "✓ Connected";
        step1Badge.className = "text-[11px] font-semibold px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-800";
      } else {
        step1Badge.textContent = "Setup needed";
        step1Badge.className = "text-[11px] font-semibold px-2 py-0.5 rounded-full bg-amber-100 text-amber-800";
      }
    }

    // Render clickable profile cards right under tabs when on All Profiles view
    const cardsContainer = $("profile-overview-cards");
    if (!cardsContainer) return;
    const profiles = state.profilesDoc.profiles || [];
    if (state.activeProfileId !== "all" || profiles.length === 0) {
      cardsContainer.classList.add("hidden");
      cardsContainer.innerHTML = "";
      return;
    }

    const allJobs = getAllJobsFlat();
    cardsContainer.classList.remove("hidden");
    cardsContainer.innerHTML =
      profiles
        .map((p) => {
          const pJobs = allJobs.filter((j) => j.profile_id === p.id);
          const activeCnt = pJobs.filter((j) => j.relevance_status !== "not_relevant").length;
          const appliedCnt = pJobs.filter((j) => Boolean(j.applied)).length;
          const perm = getProfileEditPermission(p);
          const locs = (p.locations || []).slice(0, 3).join(", ");
          const rolePreview = (p.target_roles || []).slice(0, 2).join(" · ");
          const ownerTag =
            perm.reason === "owner"
              ? `<span class="text-[10px] px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-800 font-semibold">Owner ✓</span>`
              : perm.reason === "unclaimed"
              ? `<span class="text-[10px] px-2 py-0.5 rounded-full bg-amber-100 text-amber-800 font-semibold">Unclaimed</span>`
              : `<span class="text-[10px] px-2 py-0.5 rounded-full bg-slate-100 text-slate-600 font-semibold">Read-Only</span>`;

          return `
          <button
            type="button"
            data-select-profile="${escapeHtml(p.id)}"
            class="text-left p-3.5 rounded-xl border border-slate-200 hover:border-brand-400 hover:bg-brand-50/30 transition space-y-1.5 group"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-sm font-bold text-slate-900 group-hover:text-brand-700 truncate">${escapeHtml(p.name)}</span>
              ${ownerTag}
            </div>
            <p class="text-xs text-slate-600 truncate">${escapeHtml(rolePreview || "No roles configured")}</p>
            <p class="text-[11px] text-slate-400 truncate">${escapeHtml(locs || "Worldwide Remote")}</p>
            <div class="flex items-center justify-between pt-1 text-[11px] font-semibold">
              <span class="text-slate-700">${activeCnt} active · <span class="text-brand-700">${appliedCnt} applied</span></span>
              <span class="text-brand-600 group-hover:translate-x-0.5 transition-transform">Open →</span>
            </div>
          </button>`;
        })
        .join("") +
      `
      <button
        type="button"
        data-action="open-create-profile"
        class="text-left p-3.5 rounded-xl border-2 border-dashed border-slate-200 hover:border-brand-400 hover:bg-slate-50 transition flex flex-col items-center justify-center text-center gap-1 min-h-[108px]"
      >
        <span class="text-lg font-bold text-brand-600 leading-none">+</span>
        <span class="text-xs font-semibold text-slate-700">Add Another Profile</span>
        <span class="text-[11px] text-slate-400">Drop .pdf or .docx resume</span>
      </button>`;
  }

  function renderProfileTabs() {
    const container = $("profile-tabs-container");
    const allJobs = getAllJobsFlat();
    const activeCountAll = allJobs.filter((j) => j.relevance_status !== "not_relevant").length;

    const tabs = [
      {
        id: "all",
        name: "All Profiles",
        count: activeCountAll,
      },
      ...state.profilesDoc.profiles.map((p) => ({
        id: p.id,
        name: p.name,
        count: allJobs.filter((j) => j.profile_id === p.id && j.relevance_status !== "not_relevant").length,
      })),
    ];

    container.innerHTML = tabs
      .map((t) => {
        const isActive = state.activeProfileId === t.id;
        return `
        <button
          type="button"
          data-select-profile="${escapeHtml(t.id)}"
          class="inline-flex items-center gap-2 px-3.5 py-2 rounded-xl text-sm font-semibold whitespace-nowrap transition border ${
            isActive
              ? "bg-brand-600 text-white border-brand-600 shadow-xs"
              : "bg-white text-slate-700 border-slate-200 hover:bg-slate-100"
          }"
        >
          <span>${escapeHtml(t.name)}</span>
          <span class="text-xs px-1.5 py-0.5 rounded-full ${
            isActive ? "bg-white/20 text-white" : "bg-slate-100 text-slate-600"
          }">${t.count}</span>
        </button>`;
      })
      .join("");
  }

  function renderChipList(containerId, items, fieldKey, colorClass, editable = true) {
    const container = $(containerId);
    if (!container) return;
    if (!items || items.length === 0) {
      container.innerHTML = `<span class="text-xs text-slate-400 italic py-1">None configured</span>`;
      return;
    }
    container.innerHTML = items
      .map(
        (val) => `
      <span class="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-xs font-medium ${colorClass}">
        <span>${escapeHtml(val)}</span>
        ${
          editable
            ? `<button
                type="button"
                data-remove-chip="${escapeHtml(fieldKey)}"
                data-chip-value="${escapeHtml(val)}"
                class="hover:opacity-70 font-bold leading-none ml-0.5"
                aria-label="Remove ${escapeHtml(val)}"
              >×</button>`
            : ""
        }
      </span>`
      )
      .join("");
  }

  function renderWeightedChipMap(containerId, weightMap, fieldKey, colorClass, prefix, editable = true) {
    const container = $(containerId);
    if (!container) return;
    const entries = Object.entries(weightMap || {}).sort((a, b) => Number(b[1]) - Number(a[1]));
    if (entries.length === 0) {
      container.innerHTML = `<span class="text-xs text-slate-400 italic">None learned yet</span>`;
      return;
    }
    container.innerHTML = entries
      .map(
        ([term, weight]) => `
      <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium ${colorClass}">
        <span>${escapeHtml(term)}</span>
        <span class="opacity-75 font-semibold">${prefix}${escapeHtml(weight)}</span>
        ${
          editable
            ? `<button
                type="button"
                data-remove-weighted="${escapeHtml(fieldKey)}"
                data-chip-value="${escapeHtml(term)}"
                class="hover:opacity-70 font-bold leading-none ml-0.5"
                aria-label="Remove ${escapeHtml(term)}"
              >×</button>`
            : ""
        }
      </span>`
      )
      .join("");
  }

  function renderProfileCustomizer() {
    const section = $("profile-customizer-section");
    if (state.activeProfileId === "all" || !state.profileDraft) {
      section.classList.add("hidden");
      return;
    }

    section.classList.remove("hidden");
    const d = state.profileDraft;
    const perm = getProfileEditPermission(d);
    const editable = perm.canEdit;

    $("customizer-profile-title").textContent = `${d.name} — Search Criteria`;

    // Owner badge & action buttons
    const ownerBadge = $("customizer-owner-badge");
    const lockBanner = $("customizer-lock-banner");
    const lockMessage = $("customizer-lock-message");
    const btnClaim = $("btn-claim-ownership");
    const btnUnlock = $("btn-unlock-ownership");
    const btnReupload = $("btn-reupload-resume");
    const btnDelete = $("btn-delete-profile");
    const btnSave = $("btn-save-profile-criteria");

    btnClaim.classList.add("hidden");
    btnUnlock.classList.add("hidden");
    lockBanner.classList.add("hidden");

    if (perm.reason === "owner") {
      ownerBadge.textContent = "Owner ✓";
      ownerBadge.className = "text-xs px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-800 font-semibold";
      ownerBadge.classList.remove("hidden");
    } else if (perm.reason === "unclaimed") {
      ownerBadge.textContent = "Unclaimed";
      ownerBadge.className = "text-xs px-2 py-0.5 rounded-full bg-amber-100 text-amber-800 font-semibold";
      ownerBadge.classList.remove("hidden");
      btnClaim.classList.remove("hidden");
      lockBanner.classList.remove("hidden");
      lockMessage.textContent =
        "This profile has no owner cookie yet. Click \"Claim Ownership (This Browser)\" to lock editing to your browser (filters always work in read-only mode).";
    } else if (perm.reason === "locked") {
      ownerBadge.textContent = "Locked · Owner Only";
      ownerBadge.className = "text-xs px-2 py-0.5 rounded-full bg-slate-200 text-slate-700 font-semibold";
      ownerBadge.classList.remove("hidden");
      if (d.owner_pin_hash) btnUnlock.classList.remove("hidden");
      lockBanner.classList.remove("hidden");
      lockMessage.textContent = d.owner_pin_hash
        ? "Read-only mode: this profile is owned by another browser. Use all filters freely, or click \"Unlock with Owner PIN\" to edit."
        : "Read-only mode: only the browser that created this profile can update its criteria. Filters below work freely in read-only mode.";
    } else {
      ownerBadge.textContent = "Read-Only";
      ownerBadge.className = "text-xs px-2 py-0.5 rounded-full bg-slate-200 text-slate-700 font-semibold";
      ownerBadge.classList.remove("hidden");
      lockBanner.classList.remove("hidden");
      lockMessage.textContent =
        "Read-only mode: filters & search work freely. Connect your GitHub PAT in Settings (as profile owner) to edit criteria.";
    }

    btnReupload.classList.toggle("hidden", !editable);
    btnDelete.classList.toggle("hidden", !editable);
    btnSave.classList.toggle("hidden", !editable);

    const resumeBadge = $("customizer-resume-badge");
    if (d.resume_filename) {
      resumeBadge.textContent = d.resume_filename;
      resumeBadge.classList.remove("hidden");
    } else {
      resumeBadge.classList.add("hidden");
    }
    $("customizer-profile-summary").textContent = d.summary || "Customize locations, experience levels, roles, and keywords. Save to apply on the next sync.";
    $("customizer-unsaved-badge").classList.toggle("hidden", !state.hasUnsavedDraft || !editable);

    renderChipList("editor-locations-chips", d.locations || [], "locations", "bg-sky-50 text-sky-800 border border-sky-200", editable);
    renderChipList("editor-roles-chips", d.target_roles || [], "target_roles", "bg-brand-50 text-brand-800 border border-brand-200", editable);
    renderChipList("editor-keywords-chips", d.core_keywords || [], "core_keywords", "bg-slate-100 text-slate-800 border border-slate-200", editable);
    renderChipList("editor-linkedin-queries-chips", d.linkedin_post_queries || [], "linkedin_post_queries", "bg-violet-50 text-violet-800 border border-violet-200 font-mono text-[11px]", editable);
    renderChipList("editor-negative-chips", d.negative_keywords || [], "negative_keywords", "bg-rose-50 text-rose-800 border border-rose-200", editable);

    renderWeightedChipMap("editor-boosted-chips", d.boosted_keywords, "boosted_keywords", "bg-emerald-50 text-emerald-800 border border-emerald-200", "+", editable);
    renderWeightedChipMap("editor-downweighted-chips", d.downweighted_terms, "downweighted_terms", "bg-amber-50 text-amber-800 border border-amber-200", "-", editable);

    // Disable/hide criteria input rows when read-only
    ["input-add-location", "input-add-role", "input-add-keyword", "input-add-li-query", "input-add-negative"].forEach((id) => {
      const inp = $(id);
      if (inp) {
        inp.disabled = !editable;
        inp.parentElement?.classList.toggle("hidden", !editable);
      }
    });
    section.querySelectorAll("[data-quick-loc]").forEach((btn) => {
      btn.parentElement?.classList.toggle("hidden", !editable);
    });

    // Experience level checkboxes
    const expSet = new Set(d.experience_levels || []);
    $("editor-experience-levels").innerHTML = EXPERIENCE_LEVELS.map(
      (lvl) => `
      <label class="flex items-center gap-2 px-3 py-2 rounded-lg border transition text-xs font-medium ${
        editable ? "cursor-pointer" : "cursor-default opacity-80"
      } ${
        expSet.has(lvl)
          ? "border-brand-300 bg-brand-50/70 text-brand-900"
          : "border-slate-200 bg-white text-slate-600" + (editable ? " hover:bg-slate-50" : "")
      }">
        <input
          type="checkbox"
          data-draft-exp="${escapeHtml(lvl)}"
          ${expSet.has(lvl) ? "checked" : ""}
          ${editable ? "" : "disabled"}
          class="rounded border-slate-300 text-brand-600 focus:ring-brand-500 disabled:opacity-60"
        />
        <span>${escapeHtml(lvl)}</span>
      </label>`
    ).join("");
  }

  function formatMultiSelectLabel(selectedValues, allLabel, pluralNoun, labelLookup = null) {
    if (!selectedValues || selectedValues.length === 0) return allLabel;
    if (selectedValues.length === 1) {
      const val = selectedValues[0];
      return labelLookup ? labelLookup(val) : val;
    }
    return `${pluralNoun} (${selectedValues.length})`;
  }

  function renderMultiSelectMenu(kind, options, selectedList) {
    const container = $(`ms-options-${kind}`);
    if (!container) return;
    const selectedSet = new Set(selectedList);

    if (options.length === 0) {
      container.innerHTML = `<p class="px-2 py-2 text-xs text-slate-400 italic">No matching options</p>`;
      return;
    }

    container.innerHTML = options
      .map(
        (opt) => `
      <label class="flex items-center gap-2 px-2 py-1.5 rounded-lg hover:bg-slate-50 cursor-pointer text-xs text-slate-700">
        <input
          type="checkbox"
          data-ms-option="${escapeHtml(kind)}"
          value="${escapeHtml(opt.value)}"
          ${selectedSet.has(opt.value) ? "checked" : ""}
          class="rounded border-slate-300 text-brand-600 focus:ring-brand-500 shrink-0"
        />
        <span class="truncate flex-1">${escapeHtml(opt.label)}</span>
        ${
          opt.count !== undefined
            ? `<span class="text-[11px] text-slate-400 tabular-nums">${opt.count}</span>`
            : ""
        }
      </label>`
      )
      .join("");
  }

  function renderFilterDropdowns() {
    // Sync Profile dropdown
    const profileSel = $("filter-profile");
    profileSel.innerHTML =
      `<option value="all">All Profiles</option>` +
      state.profilesDoc.profiles
        .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`)
        .join("");
    profileSel.value = state.activeProfileId;

    const scopedJobs = getAllJobsFlat().filter(
      (j) => state.activeProfileId === "all" || j.profile_id === state.activeProfileId
    );

    // 1. Source Multi-Select
    const sourceCounts = {};
    for (const j of scopedJobs) {
      sourceCounts[j.source] = (sourceCounts[j.source] || 0) + 1;
    }
    renderMultiSelectMenu(
      "source",
      SOURCE_OPTIONS.map((s) => ({ value: s, label: s, count: sourceCounts[s] || 0 })),
      state.filters.sources
    );
    $("ms-label-source").textContent = formatMultiSelectLabel(state.filters.sources, "All Sources", "Sources");
    $("ms-btn-source").classList.toggle("border-brand-500", state.filters.sources.length > 0);
    $("ms-btn-source").classList.toggle("bg-brand-50/40", state.filters.sources.length > 0);

    // 2. Location Multi-Select (with dynamic search & counts)
    const locCounts = {};
    let remoteCount = 0;
    for (const j of scopedJobs) {
      const loc = String(j.location || "").trim();
      if (loc && loc !== "Unspecified") {
        locCounts[loc] = (locCounts[loc] || 0) + 1;
      }
      if (j.is_remote || loc.toLowerCase().includes("remote") || loc.toLowerCase().includes("worldwide") || loc.toLowerCase().includes("anywhere")) {
        remoteCount += 1;
      }
    }
    const allLocations = Object.keys(locCounts).sort((a, b) => (locCounts[b] - locCounts[a]) || a.localeCompare(b));
    // Prune stale selected locations no longer present
    state.filters.locations = state.filters.locations.filter(
      (val) => val === "__remote__" || allLocations.includes(val)
    );

    const locSearch = state.filters.locationSearch.toLowerCase();
    const locOptions = [
      { value: "__remote__", label: "🌐 Remote / Worldwide Only", count: remoteCount },
      ...allLocations.map((l) => ({ value: l, label: l, count: locCounts[l] })),
    ].filter((opt) => !locSearch || opt.label.toLowerCase().includes(locSearch));

    renderMultiSelectMenu("location", locOptions, state.filters.locations);
    $("ms-label-location").textContent = formatMultiSelectLabel(
      state.filters.locations,
      "All Locations",
      "Locations",
      (v) => (v === "__remote__" ? "Remote Only" : v)
    );
    $("ms-btn-location").classList.toggle("border-brand-500", state.filters.locations.length > 0);
    $("ms-btn-location").classList.toggle("bg-brand-50/40", state.filters.locations.length > 0);

    // 3. Relevance & Application Status Multi-Select
    const statusCounts = { unrated: 0, relevant: 0, not_relevant: 0, applied: 0, not_applied: 0 };
    for (const j of scopedJobs) {
      const s = j.relevance_status || "unrated";
      statusCounts[s] = (statusCounts[s] || 0) + 1;
      if (j.applied) statusCounts.applied += 1;
      else statusCounts.not_applied += 1;
    }
    renderMultiSelectMenu(
      "status",
      STATUS_OPTIONS.map((o) => ({ value: o.value, label: o.label, count: statusCounts[o.value] || 0 })),
      state.filters.statuses
    );
    $("ms-label-status").textContent = formatMultiSelectLabel(
      state.filters.statuses,
      "All Statuses",
      "Statuses",
      (v) => STATUS_OPTIONS.find((o) => o.value === v)?.label || v
    );
    $("ms-btn-status").classList.toggle("border-brand-500", state.filters.statuses.length > 0);
    $("ms-btn-status").classList.toggle("bg-brand-50/40", state.filters.statuses.length > 0);

    // Clear Filters button visibility
    const hasFilter =
      Boolean(state.filters.search) ||
      state.filters.sources.length > 0 ||
      state.filters.locations.length > 0 ||
      state.filters.statuses.length > 0 ||
      state.filters.hideNotRelevant ||
      state.filters.hideApplied;
    $("btn-clear-filters").classList.toggle("hidden", !hasFilter);
  }

  function toggleMultiSelectDropdown(kind) {
    const allKinds = ["source", "location", "status"];
    const nextOpen = state.openDropdown === kind ? null : kind;
    state.openDropdown = nextOpen;
    for (const k of allKinds) {
      const menu = $(`ms-menu-${k}`);
      if (menu) menu.classList.toggle("hidden", k !== nextOpen);
    }
    if (nextOpen === "location") {
      setTimeout(() => $("ms-search-location")?.focus(), 20);
    }
  }

  function closeAllMultiSelectDropdowns() {
    if (!state.openDropdown) return;
    state.openDropdown = null;
    ["source", "location", "status"].forEach((k) => $(`ms-menu-${k}`)?.classList.add("hidden"));
  }

  function getSourceBadgeClasses(source) {
    switch (source) {
      case "LinkedIn Jobs":
        return "bg-blue-50 text-blue-700 border-blue-200";
      case "LinkedIn Posts":
        return "bg-violet-50 text-violet-700 border-violet-200";
      case "Indeed":
        return "bg-indigo-50 text-indigo-700 border-indigo-200";
      case "Google Jobs":
        return "bg-emerald-50 text-emerald-700 border-emerald-200";
      case "Remote Boards":
        return "bg-amber-50 text-amber-800 border-amber-200";
      default:
        return "bg-slate-100 text-slate-700 border-slate-200";
    }
  }

  function renderJobCard(job, dateKey, rowIndex = null) {
    const status = job.relevance_status || "unrated";
    const isRelevant = status === "relevant";
    const isNotRelevant = status === "not_relevant";
    const isApplied = Boolean(job.applied);
    const isSaving = state.savingJobIds.has(job.id);
    const isExpanded = state.expandedSnippets.has(job.id);

    const cardClasses = isApplied
      ? "bg-brand-50/35 border-brand-300 ring-1 ring-brand-200/60"
      : isRelevant
      ? "bg-emerald-50/40 border-emerald-300 ring-1 ring-emerald-200/70"
      : isNotRelevant
      ? "bg-slate-50/80 border-slate-200 opacity-55 hover:opacity-85"
      : "bg-white border-slate-200 hover:border-slate-300 hover:shadow-sm";

    const sourceLabel =
      job.source === "Remote Boards" && job.source_detail
        ? `${job.source} · ${job.source_detail}`
        : job.source || "Job Board";

    const snippetText = String(job.snippet || "").trim();
    const needsToggle = snippetText.length > 220;
    const displayedSnippet = needsToggle && !isExpanded ? snippetText.slice(0, 220).trimEnd() + "…" : snippetText;

    const matchedKws = Array.isArray(job.matched_keywords) ? job.matched_keywords : [];
    const appliedDateStr = job.applied_at ? String(job.applied_at).slice(0, 10) : "";

    return `
    <article class="rounded-2xl border p-4 sm:p-5 transition ${cardClasses}" data-job-id="${escapeHtml(job.id)}">
      <div class="flex flex-col md:flex-row md:items-start justify-between gap-4">
        <!-- Main Content -->
        <div class="min-w-0 flex-1 space-y-2">
          <!-- Badges Row -->
          <div class="flex flex-wrap items-center gap-1.5">
            ${
              rowIndex !== null
                ? `<span class="inline-flex items-center px-2 py-0.5 rounded-md text-[11px] font-bold bg-slate-900/5 text-slate-500 tabular-nums">#${rowIndex}</span>`
                : ""
            }
            <span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-[11px] font-semibold border ${getSourceBadgeClasses(job.source)}">
              ${escapeHtml(sourceLabel)}
            </span>
            ${
              isApplied
                ? `<span class="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-brand-600 text-white" title="${appliedDateStr ? `Applied on ${escapeHtml(appliedDateStr)}` : "Applied"}">✓ Applied${appliedDateStr ? ` · ${escapeHtml(appliedDateStr)}` : ""}</span>`
                : ""
            }
            ${
              state.activeProfileId === "all"
                ? `<span class="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-medium bg-slate-100 text-slate-700 border border-slate-200">${escapeHtml(getProfileNameById(job.profile_id))}</span>`
                : ""
            }
            ${
              job.is_remote
                ? `<span class="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-teal-50 text-teal-700 border border-teal-200">Remote</span>`
                : ""
            }
            ${
              job.experience_level && job.experience_level !== "Unspecified"
                ? `<span class="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-medium bg-slate-100 text-slate-600">${escapeHtml(job.experience_level)}</span>`
                : ""
            }
            ${
              job.relevance_score !== undefined && job.relevance_score !== null
                ? `<span class="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold bg-brand-50 text-brand-700">Score ${escapeHtml(job.relevance_score)}</span>`
                : ""
            }
            ${
              isSaving
                ? `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-brand-100 text-brand-800 animate-pulse">Saving to GitHub…</span>`
                : ""
            }
          </div>

          <!-- Title -->
          <h3 class="text-base font-bold text-slate-900 leading-snug">
            <a
              href="${escapeHtml(safeHref(job.url))}"
              target="_blank"
              rel="noopener noreferrer"
              class="hover:text-brand-600 hover:underline transition"
            >${escapeHtml(job.title)}</a>
          </h3>

          <!-- Meta Row: Company, Location, Salary, Posted Date -->
          <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-600">
            <span class="font-semibold text-slate-800">${escapeHtml(job.company || "Unknown Company")}</span>
            <span class="text-slate-300">•</span>
            <span>${escapeHtml(job.location || "Unspecified")}</span>
            ${job.salary ? `<span class="text-slate-300">•</span><span class="font-medium text-emerald-700">${escapeHtml(job.salary)}</span>` : ""}
            ${job.job_type ? `<span class="text-slate-300">•</span><span>${escapeHtml(job.job_type)}</span>` : ""}
            ${job.date_posted ? `<span class="text-slate-300">•</span><span class="text-slate-400">Posted ${escapeHtml(job.date_posted)}</span>` : ""}
          </div>

          <!-- Snippet -->
          ${
            snippetText && !isNotRelevant
              ? `<p class="text-xs text-slate-600 leading-relaxed">
                  ${escapeHtml(displayedSnippet)}
                  ${
                    needsToggle
                      ? `<button type="button" data-toggle-snippet="${escapeHtml(job.id)}" class="ml-1 font-semibold text-brand-600 hover:underline">${isExpanded ? "Show less" : "Show more"}</button>`
                      : ""
                  }
                </p>`
              : ""
          }

          <!-- Matched Keywords -->
          ${
            matchedKws.length > 0 && !isNotRelevant
              ? `<div class="flex flex-wrap gap-1 pt-0.5">
                  ${matchedKws
                    .map(
                      (kw) =>
                        `<span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-600 text-[11px] font-medium">${escapeHtml(kw)}</span>`
                    )
                    .join("")}
                </div>`
              : ""
          }
        </div>

        <!-- Action Buttons Column -->
        <div class="flex flex-row md:flex-col items-stretch sm:items-center md:items-end gap-2 shrink-0 pt-2 md:pt-0 border-t md:border-t-0 border-slate-100">
          <div class="flex items-center gap-2">
            <button
              type="button"
              data-feedback-btn="relevant"
              data-job-id="${escapeHtml(job.id)}"
              data-date-key="${escapeHtml(dateKey)}"
              ${isSaving ? "disabled" : ""}
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border transition disabled:opacity-50 ${
                isRelevant
                  ? "bg-emerald-600 text-white border-emerald-600 shadow-xs"
                  : "bg-white text-slate-700 border-slate-200 hover:border-emerald-300 hover:bg-emerald-50 hover:text-emerald-800"
              }"
              title="Mark Relevant & boost similar roles in future runs"
            >
              <span>👍</span>
              <span>Relevant</span>
            </button>

            <button
              type="button"
              data-feedback-btn="not_relevant"
              data-job-id="${escapeHtml(job.id)}"
              data-date-key="${escapeHtml(dateKey)}"
              ${isSaving ? "disabled" : ""}
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border transition disabled:opacity-50 ${
                isNotRelevant
                  ? "bg-rose-600 text-white border-rose-600 shadow-xs"
                  : "bg-white text-slate-700 border-slate-200 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-800"
              }"
              title="Mark Not Relevant & learn negative keywords for future runs"
            >
              <span>👎</span>
              <span>Not Relevant</span>
            </button>
          </div>

          <div class="flex items-center gap-2">
            <label
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border cursor-pointer select-none transition ${
                isApplied
                  ? "bg-brand-600 text-white border-brand-600 shadow-xs"
                  : "bg-white text-slate-700 border-slate-200 hover:border-brand-300 hover:bg-brand-50 hover:text-brand-800"
              } ${isSaving ? "opacity-50 pointer-events-none" : ""}"
              title="Tick once you have applied to this job"
            >
              <input
                type="checkbox"
                data-applied-checkbox="${escapeHtml(job.id)}"
                data-date-key="${escapeHtml(dateKey)}"
                ${isApplied ? "checked" : ""}
                ${isSaving ? "disabled" : ""}
                class="rounded border-slate-300 text-brand-600 focus:ring-brand-500"
              />
              <span>Applied</span>
            </label>

            <a
              href="${escapeHtml(safeHref(job.url))}"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-flex items-center justify-center gap-1 px-3 py-1.5 rounded-lg text-xs font-semibold text-brand-700 bg-brand-50 hover:bg-brand-100 transition"
            >
              <span>Open Listing</span>
              <span>↗</span>
            </a>
          </div>
        </div>
      </div>
    </article>`;
  }

  function buildPageNumbers(current, total) {
    if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
    const pages = new Set([1, total, current, current - 1, current + 1]);
    const sorted = Array.from(pages).filter((p) => p >= 1 && p <= total).sort((a, b) => a - b);
    const result = [];
    for (let i = 0; i < sorted.length; i++) {
      if (i > 0 && sorted[i] - sorted[i - 1] > 1) result.push("…");
      result.push(sorted[i]);
    }
    return result;
  }

  function renderPaginationBars(totalFiltered, startIdx, endIdx, totalPages, currentPage) {
    const topEl = $("pagination-top");
    const bottomEl = $("pagination-bottom");
    if (!topEl || !bottomEl) return;

    if (totalFiltered === 0 || state.pagination.pageSize === "all" || totalPages <= 1) {
      topEl.classList.add("hidden");
      bottomEl.classList.add("hidden");
      topEl.innerHTML = "";
      bottomEl.innerHTML = "";
      return;
    }

    const pageItems = buildPageNumbers(currentPage, totalPages);
    const barHtml = `
      <nav aria-label="Job Feed Pagination" class="bg-white rounded-xl border border-slate-200 px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 text-xs">
        <span class="text-slate-600">
          Showing <strong class="text-slate-900">${startIdx + 1}–${endIdx}</strong> of <strong class="text-slate-900">${totalFiltered}</strong> matching jobs
          <span class="text-slate-400">• Page ${currentPage} of ${totalPages}</span>
        </span>
        <div class="flex items-center gap-1 flex-wrap">
          <button
            type="button"
            data-page-num="${currentPage - 1}"
            ${currentPage <= 1 ? "disabled" : ""}
            class="px-2.5 py-1 rounded-lg border border-slate-200 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition"
          >← Prev</button>
          ${pageItems
            .map((p) =>
              p === "…"
                ? `<span class="px-1.5 text-slate-400">…</span>`
                : `<button
                    type="button"
                    data-page-num="${p}"
                    class="min-w-[28px] px-2 py-1 rounded-lg border font-semibold transition ${
                      p === currentPage
                        ? "bg-brand-600 text-white border-brand-600 shadow-xs"
                        : "bg-white text-slate-700 border-slate-200 hover:bg-slate-50"
                    }"
                  >${p}</button>`
            )
            .join("")}
          <button
            type="button"
            data-page-num="${currentPage + 1}"
            ${currentPage >= totalPages ? "disabled" : ""}
            class="px-2.5 py-1 rounded-lg border border-slate-200 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition"
          >Next →</button>
        </div>
      </nav>`;

    topEl.innerHTML = barHtml;
    bottomEl.innerHTML = barHtml;
    topEl.classList.remove("hidden");
    bottomEl.classList.remove("hidden");
  }

  function renderJobFeed() {
    const container = $("job-feed-container");

    // Compute stats scoped to active profile
    const profileScopedJobs = getAllJobsFlat().filter(
      (j) => state.activeProfileId === "all" || j.profile_id === state.activeProfileId
    );
    const statUnrated = profileScopedJobs.filter((j) => (j.relevance_status || "unrated") === "unrated").length;
    const statRelevant = profileScopedJobs.filter((j) => j.relevance_status === "relevant").length;
    const statNotRelevant = profileScopedJobs.filter((j) => j.relevance_status === "not_relevant").length;
    const statApplied = profileScopedJobs.filter((j) => Boolean(j.applied)).length;

    const sortedDateKeys = Object.keys(state.jobsDoc.jobs_by_date || {}).sort((a, b) => b.localeCompare(a));

    // Build flat ordered list (strictly grouped by date descending, sorted within each date)
    const orderedEntries = [];
    for (const dateKey of sortedDateKeys) {
      const rawDayJobs = state.jobsDoc.jobs_by_date[dateKey] || [];
      const filteredDayJobs = rawDayJobs.filter(jobMatchesFilters);
      if (filteredDayJobs.length === 0) continue;

      filteredDayJobs.sort((a, b) => {
        const rank = (s) => (s === "relevant" ? 2 : s === "not_relevant" ? 0 : 1);
        const rDiff = rank(b.relevance_status || "unrated") - rank(a.relevance_status || "unrated");
        if (rDiff !== 0) return rDiff;
        return Number(b.relevance_score || 0) - Number(a.relevance_score || 0);
      });

      for (const job of filteredDayJobs) {
        orderedEntries.push({ dateKey, job });
      }
    }

    const totalFiltered = orderedEntries.length;
    const pageSize = state.pagination.pageSize === "all" ? totalFiltered || 1 : Number(state.pagination.pageSize) || 20;
    const totalPages = Math.max(1, Math.ceil(totalFiltered / pageSize));
    if (state.pagination.currentPage > totalPages) state.pagination.currentPage = totalPages;
    if (state.pagination.currentPage < 1) state.pagination.currentPage = 1;

    const startIdx = state.pagination.pageSize === "all" ? 0 : (state.pagination.currentPage - 1) * pageSize;
    const endIdx = state.pagination.pageSize === "all" ? totalFiltered : Math.min(totalFiltered, startIdx + pageSize);
    const pageSlice = orderedEntries.slice(startIdx, endIdx);

    // Re-group current page slice by dateKey while preserving global index (#1, #2, ...)
    const groupedPage = new Map();
    pageSlice.forEach((entry, localOffset) => {
      if (!groupedPage.has(entry.dateKey)) groupedPage.set(entry.dateKey, []);
      groupedPage.get(entry.dateKey).push({ job: entry.job, rowIndex: startIdx + localOffset + 1 });
    });

    const dateSectionsHtml = [];
    for (const [dateKey, items] of groupedPage.entries()) {
      const { primary, secondary } = formatDateHeading(dateKey);
      dateSectionsHtml.push(`
      <div class="space-y-3" data-date-group="${escapeHtml(dateKey)}">
        <div class="sticky top-16 z-10 bg-slate-50/95 backdrop-blur py-2 flex items-center justify-between border-b border-slate-200">
          <div class="flex items-baseline gap-2.5">
            <h2 class="text-base font-bold text-slate-900">${escapeHtml(primary)}</h2>
            ${secondary ? `<span class="text-xs font-medium text-slate-500">${escapeHtml(secondary)}</span>` : ""}
          </div>
          <span class="text-xs font-semibold px-2.5 py-0.5 rounded-full bg-slate-200/80 text-slate-700">
            ${items.length} on page
          </span>
        </div>
        <div class="space-y-3">
          ${items.map(({ job, rowIndex }) => renderJobCard(job, dateKey, rowIndex)).join("")}
        </div>
      </div>`);
    }

    $("stat-showing").textContent =
      totalFiltered === 0
        ? `0 of ${profileScopedJobs.length} jobs shown`
        : state.pagination.pageSize === "all" || totalPages <= 1
        ? `${totalFiltered} of ${profileScopedJobs.length} job${profileScopedJobs.length === 1 ? "" : "s"} shown`
        : `${startIdx + 1}–${endIdx} of ${totalFiltered} matching (${profileScopedJobs.length} total)`;
    $("stat-unrated").textContent = String(statUnrated);
    $("stat-relevant").textContent = String(statRelevant);
    $("stat-not-relevant").textContent = String(statNotRelevant);
    if ($("stat-applied")) $("stat-applied").textContent = String(statApplied);

    renderPaginationBars(totalFiltered, startIdx, endIdx, totalPages, state.pagination.currentPage);

    if (dateSectionsHtml.length === 0) {
      const noProfiles = state.profilesDoc.profiles.length === 0;
      const noJobsAtAll = profileScopedJobs.length === 0;
      container.innerHTML = `
        <div class="bg-white rounded-2xl border border-slate-200 p-10 text-center space-y-3">
          <p class="text-base font-semibold text-slate-800">
            ${
              noProfiles
                ? "No candidate profiles yet"
                : noJobsAtAll
                ? "No jobs fetched yet for this profile"
                : "No jobs match your active filters"
            }
          </p>
          <p class="text-xs text-slate-500 max-w-md mx-auto">
            ${
              noProfiles
                ? "Drop a resume or create a profile above to get started."
                : noJobsAtAll
                ? 'Click "Sync Now" in the top bar to trigger GitHub Actions and pull jobs from LinkedIn, Indeed, Google Jobs, and Remote Boards immediately.'
                : "Try clearing your search query or adjusting the Source, Location, or Relevance Status filters."
            }
          </p>
          ${
            !noProfiles && noJobsAtAll
              ? `<button type="button" data-action="trigger-sync" class="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-brand-600 hover:bg-brand-700 text-white text-xs font-semibold shadow-xs transition">⚡ Run Sync Now</button>`
              : ""
          }
        </div>`;
      return;
    }

    container.innerHTML = dateSectionsHtml.join("");
  }

  // ---------------------------------------------------------------------------
  // Modals & Settings Handling
  // ---------------------------------------------------------------------------

  function openModal(id) {
    const el = $(id);
    if (!el) return;
    if (id === "modal-settings") {
      $("settings-repo").value = state.auth.repo || "";
      $("settings-branch").value = state.auth.branch || "main";
      $("settings-pat").value = state.auth.pat || "";
      $("settings-gemini").value = state.auth.geminiKey || "";
      $("settings-feedback").classList.add("hidden");
    }
    el.classList.remove("hidden");
  }

  function closeModal(id) {
    const el = $(id);
    if (el) el.classList.add("hidden");
  }

  async function handleSaveSettings(event) {
    event.preventDefault();
    const repo = $("settings-repo").value.trim().replace(/^https?:\/\/github\.com\//i, "").replace(/\.git$/i, "").replace(/^\/|\/$/g, "");
    const branch = $("settings-branch").value.trim() || "main";
    const pat = $("settings-pat").value.trim();
    const geminiKey = $("settings-gemini").value.trim();

    const feedback = $("settings-feedback");
    const showFb = (msg, ok) => {
      feedback.textContent = msg;
      feedback.className = `rounded-lg px-3 py-2 text-xs font-medium ${
        ok ? "bg-emerald-50 text-emerald-800 border border-emerald-200" : "bg-rose-50 text-rose-800 border border-rose-200"
      }`;
      feedback.classList.remove("hidden");
    };

    if (!repo || !repo.includes("/")) {
      showFb("Repository must be in owner/repo format (e.g., alice/job-aggregator).", false);
      return;
    }

    const btn = $("btn-save-settings");
    btn.disabled = true;
    btn.textContent = "Testing…";

    // Temporarily apply to test GitHub repo connectivity
    const prevAuth = { ...state.auth };
    state.auth = { repo, branch, pat, geminiKey };

    try {
      const resp = await fetch(`https://api.github.com/repos/${repo}`, {
        headers: githubHeaders(),
        cache: "no-store",
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.message || `Could not reach repo "${repo}" (HTTP ${resp.status}).`);
      }

      saveAuthConfig();
      showFb("Connected to GitHub repository successfully!", true);
      await loadAllDataFromGitHub(false);
      setTimeout(() => closeModal("modal-settings"), 600);
      showToast(`Connected to ${repo}`, "success");
    } catch (err) {
      state.auth = prevAuth;
      showFb(err.message, false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Test & Save";
    }
  }

  // ---------------------------------------------------------------------------
  // Event Binding
  // ---------------------------------------------------------------------------

  function addChipToDraft(fieldKey, inputEl) {
    if (!state.profileDraft || !inputEl) return;
    if (!getProfileEditPermission(state.profileDraft).canEdit) return;
    const raw = inputEl.value.trim();
    if (!raw) return;

    const newVals = fieldKey === "linkedin_post_queries" ? [raw] : splitCsv(raw);
    state.profileDraft[fieldKey] = uniqueList([...(state.profileDraft[fieldKey] || []), ...newVals]);
    inputEl.value = "";
    markDraftDirty();
    renderProfileCustomizer();
  }

  function bindEvents() {
    // Header buttons
    $("btn-open-settings").addEventListener("click", () => openModal("modal-settings"));
    $("btn-connection-status").addEventListener("click", () => openModal("modal-settings"));
    $("btn-reload-data").addEventListener("click", () => loadAllDataFromGitHub(true));
    $("btn-sync-now").addEventListener("click", triggerSyncNow);
    $("btn-dismiss-sync-banner").addEventListener("click", () => $("sync-progress-banner").classList.add("hidden"));
    $("btn-open-create-profile").addEventListener("click", () => openCreateProfileModal(null));
    $("btn-toggle-guide")?.addEventListener("click", () => {
      const body = $("onboarding-steps-body");
      const btn = $("btn-toggle-guide");
      if (!body || !btn) return;
      const isHidden = body.classList.toggle("hidden");
      btn.textContent = isHidden ? "Show Steps" : "Hide Steps";
    });

    // Settings form
    $("form-settings").addEventListener("submit", handleSaveSettings);
    $("btn-clear-settings").addEventListener("click", () => {
      clearAuthConfig();
      closeModal("modal-settings");
      updateConnectionHeaderUI();
      showToast("Cleared saved browser credentials.", "info");
    });

    // Modal close buttons & backdrop clicks
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });
    ["modal-settings", "modal-profile"].forEach((modalId) => {
      $(modalId).addEventListener("click", (e) => {
        if (e.target === $(modalId)) closeModal(modalId);
      });
    });

    // Show/hide password fields
    document.querySelectorAll("[data-toggle-secret]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const input = $(btn.dataset.toggleSecret);
        if (!input) return;
        const hidden = input.type === "password";
        input.type = hidden ? "text" : "password";
        btn.textContent = hidden ? "Hide" : "Show";
      });
    });

    // Resume drag & drop
    const dropZone = $("resume-drop-zone");
    const fileInput = $("resume-file-input");
    dropZone.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", (e) => {
      if (e.target.files?.[0]) handleResumeFileSelected(e.target.files[0]);
    });
    dropZone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropZone.classList.add("drop-zone-active");
    });
    dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drop-zone-active"));
    dropZone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropZone.classList.remove("drop-zone-active");
      const file = e.dataTransfer?.files?.[0];
      if (file) handleResumeFileSelected(file);
    });
    $("btn-submit-profile").addEventListener("click", submitProfileModal);

    // Customizer panel controls
    $("btn-toggle-customizer").addEventListener("click", () => {
      const body = $("customizer-body");
      const chevron = $("customizer-chevron");
      const hidden = body.classList.toggle("hidden");
      chevron.classList.toggle("-rotate-90", hidden);
    });
    $("btn-save-profile-criteria").addEventListener("click", saveProfileDraftToGitHub);
    $("btn-delete-profile").addEventListener("click", deleteActiveProfile);
    $("btn-claim-ownership").addEventListener("click", claimActiveProfileOwnership);
    $("btn-unlock-ownership").addEventListener("click", unlockActiveProfileWithPin);
    $("btn-reupload-resume").addEventListener("click", () => {
      const current = state.profilesDoc.profiles.find((p) => p.id === state.activeProfileId);
      if (current && getProfileEditPermission(current).canEdit) openCreateProfileModal(current);
    });

    // Customizer chip inputs (Enter key & Add button)
    const chipInputMap = {
      locations: "input-add-location",
      target_roles: "input-add-role",
      core_keywords: "input-add-keyword",
      linkedin_post_queries: "input-add-li-query",
      negative_keywords: "input-add-negative",
    };
    Object.entries(chipInputMap).forEach(([fieldKey, inputId]) => {
      const inputEl = $(inputId);
      if (inputEl) {
        inputEl.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            addChipToDraft(fieldKey, inputEl);
          }
        });
      }
    });

    // Filter controls (100% read-only safe)
    $("filter-search").addEventListener("input", (e) => {
      state.filters.search = e.target.value.trim();
      state.pagination.currentPage = 1;
      renderFilterDropdowns();
      renderJobFeed();
    });
    $("filter-profile").addEventListener("change", (e) => {
      selectProfileTab(e.target.value);
    });
    $("ms-search-location").addEventListener("input", (e) => {
      state.filters.locationSearch = e.target.value.trim();
      renderFilterDropdowns();
    });
    $("toggle-hide-applied").addEventListener("change", (e) => {
      state.filters.hideApplied = e.target.checked;
      state.pagination.currentPage = 1;
      renderFilterDropdowns();
      renderJobFeed();
    });
    $("toggle-hide-not-relevant").addEventListener("change", (e) => {
      state.filters.hideNotRelevant = e.target.checked;
      state.pagination.currentPage = 1;
      renderFilterDropdowns();
      renderJobFeed();
    });
    $("select-page-size").addEventListener("change", (e) => {
      const val = e.target.value;
      state.pagination.pageSize = val === "all" ? "all" : Number(val) || 20;
      state.pagination.currentPage = 1;
      renderJobFeed();
    });
    $("btn-clear-filters").addEventListener("click", () => {
      state.filters = {
        search: "",
        sources: [],
        locations: [],
        statuses: [],
        locationSearch: "",
        hideNotRelevant: false,
        hideApplied: false,
      };
      state.pagination.currentPage = 1;
      $("filter-search").value = "";
      $("ms-search-location").value = "";
      $("toggle-hide-applied").checked = false;
      $("toggle-hide-not-relevant").checked = false;
      closeAllMultiSelectDropdowns();
      renderFilterDropdowns();
      renderJobFeed();
    });

    // Close multi-select dropdowns on outside click or Escape
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeAllMultiSelectDropdowns();
    });

    // Delegated clicks across dynamic UI
    document.addEventListener("click", (e) => {
      // Close open multi-select menu if clicking outside its container
      if (state.openDropdown && !e.target.closest(`[data-ms-root="${state.openDropdown}"]`)) {
        closeAllMultiSelectDropdowns();
      }

      const target = e.target.closest("button");
      if (!target) return;

      if (target.dataset.msToggle) {
        toggleMultiSelectDropdown(target.dataset.msToggle);
        return;
      }

      if (target.dataset.pageNum) {
        const nextPage = Number(target.dataset.pageNum);
        if (!Number.isNaN(nextPage) && nextPage >= 1) {
          state.pagination.currentPage = nextPage;
          renderJobFeed();
          $("pagination-top")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
        return;
      }

      if (target.dataset.msClear) {
        const k = target.dataset.msClear;
        if (k === "source") state.filters.sources = [];
        if (k === "location") {
          state.filters.locations = [];
          state.filters.locationSearch = "";
          if ($("ms-search-location")) $("ms-search-location").value = "";
        }
        if (k === "status") state.filters.statuses = [];
        state.pagination.currentPage = 1;
        renderFilterDropdowns();
        renderJobFeed();
        return;
      }

      if (target.dataset.action === "open-settings") {
        openModal("modal-settings");
        return;
      }
      if (target.dataset.action === "open-create-profile") {
        openCreateProfileModal(null);
        return;
      }
      if (target.dataset.action === "trigger-sync") {
        triggerSyncNow();
        return;
      }

      if (target.dataset.selectProfile) {
        selectProfileTab(target.dataset.selectProfile);
        return;
      }

      if (target.dataset.addChip) {
        const field = target.dataset.addChip;
        addChipToDraft(field, $(chipInputMap[field]));
        return;
      }

      if (target.dataset.quickLoc && state.profileDraft) {
        if (!getProfileEditPermission(state.profileDraft).canEdit) return;
        state.profileDraft.locations = uniqueList([...(state.profileDraft.locations || []), target.dataset.quickLoc]);
        markDraftDirty();
        renderProfileCustomizer();
        return;
      }

      if (target.dataset.removeChip && state.profileDraft) {
        if (!getProfileEditPermission(state.profileDraft).canEdit) return;
        const field = target.dataset.removeChip;
        const val = target.dataset.chipValue;
        state.profileDraft[field] = (state.profileDraft[field] || []).filter((item) => item !== val);
        markDraftDirty();
        renderProfileCustomizer();
        return;
      }

      if (target.dataset.removeWeighted && state.profileDraft) {
        if (!getProfileEditPermission(state.profileDraft).canEdit) return;
        const field = target.dataset.removeWeighted;
        const val = target.dataset.chipValue;
        if (state.profileDraft[field]) {
          delete state.profileDraft[field][val];
          markDraftDirty();
          renderProfileCustomizer();
        }
        return;
      }

      if (target.dataset.feedbackBtn) {
        handleJobFeedbackClick(target.dataset.jobId, target.dataset.dateKey, target.dataset.feedbackBtn);
        return;
      }

      if (target.dataset.toggleSnippet) {
        const jid = target.dataset.toggleSnippet;
        if (state.expandedSnippets.has(jid)) state.expandedSnippets.delete(jid);
        else state.expandedSnippets.add(jid);
        renderJobFeed();
      }
    });

    // Delegated checkbox changes for Applied ticks, multi-select filters & draft experience levels
    document.addEventListener("change", (e) => {
      const appliedJobId = e.target?.dataset?.appliedCheckbox;
      if (appliedJobId) {
        handleJobAppliedToggle(appliedJobId, e.target.dataset.dateKey, e.target.checked);
        return;
      }

      const msKind = e.target?.dataset?.msOption;
      if (msKind) {
        const val = e.target.value;
        const map = { source: "sources", location: "locations", status: "statuses" };
        const key = map[msKind];
        if (key) {
          const set = new Set(state.filters[key]);
          if (e.target.checked) set.add(val);
          else set.delete(val);
          state.filters[key] = Array.from(set);
          state.pagination.currentPage = 1;
          renderFilterDropdowns();
          renderJobFeed();
        }
        return;
      }

      const expVal = e.target?.dataset?.draftExp;
      if (expVal && state.profileDraft) {
        if (!getProfileEditPermission(state.profileDraft).canEdit) {
          renderProfileCustomizer();
          return;
        }
        const set = new Set(state.profileDraft.experience_levels || []);
        if (e.target.checked) set.add(expVal);
        else set.delete(expVal);
        state.profileDraft.experience_levels = EXPERIENCE_LEVELS.filter((lvl) => set.has(lvl));
        markDraftDirty();
        renderProfileCustomizer();
      }
    });
  }

  function selectProfileTab(profileId) {
    if (state.hasUnsavedDraft && state.activeProfileId !== profileId) {
      if (!confirm("You have unsaved changes to this profile's criteria. Discard them?")) {
        $("filter-profile").value = state.activeProfileId;
        return;
      }
    }
    state.activeProfileId = profileId;
    state.pagination.currentPage = 1;
    syncDraftFromActiveProfile();
    renderAll();
  }

  // ---------------------------------------------------------------------------
  // Bootstrap
  // ---------------------------------------------------------------------------

  function bootstrapApp() {
    loadAuthConfig();
    bindEvents();
    renderAll();
    loadAllDataFromGitHub(false);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrapApp);
  } else {
    bootstrapApp();
  }
})();
