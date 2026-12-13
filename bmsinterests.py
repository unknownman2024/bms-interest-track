#!/usr/bin/env python3
"""
Final corrected BMS fetcher script (IST version) — v2

Fixes applied on top of v1:
- Logs the Worker response body on non-2xx (esp. 500) so the real
  Worker error is visible instead of being swallowed as {"movies": []}.
- Disables auto-redirects so a Cloudflare challenge (which can surface
  as 500/302) is not silently followed.
- Impersonation ladder (safari → edge → chrome) — next profile tried
  only after all retries on the current one fail.
- Optional header injection via BMS_ADD_HEADERS=1 (off by default,
  since mixing headers with the Safari TLS profile caused 403 before).
- Persistent session (no per-retry reconnect).
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from collections import OrderedDict

from curl_cffi import requests as cffi_requests

# -----------------------
# Config (IST)
# -----------------------
IST = timezone(timedelta(hours=5, minutes=30))

BASE_FOLDER = "Bookmyshow Data"
API_URL = "https://upcomingbms.text2024mail.workers.dev/?pages=10"

MOVIES_DB_FILE = os.path.join(BASE_FOLDER, "moviesdb.json")
LAST_FETCH_FILE = os.path.join(BASE_FOLDER, "lastFetch.json")
METADATA_FILE = os.path.join(BASE_FOLDER, "metadata.json")
LOGS_FOLDER = os.path.join(BASE_FOLDER, "logs")
RELEASE_LOG_FILE = os.path.join(BASE_FOLDER, "logs_release_changes.json")
SPIKE_LOG_FILE = os.path.join(BASE_FOLDER, "logs_spikes.json")

now = datetime.now(IST)
timestamp = now.strftime("%Y-%m-%d %H:%M")
month_key = now.strftime("%m-%Y")
month_log_file = os.path.join(LOGS_FOLDER, f"{month_key}.json")

PERCENT_SPIKE = 50
ABS_SPIKE = 1000

API_RETRIES = 3
API_TIMEOUT = 15
API_BACKOFF = 2

# TLS / proxy config
BMS_IMPERSONATE = os.environ.get("BMS_IMPERSONATE", "").strip()
BMS_PROXIES = [p.strip() for p in os.environ.get("BMS_PROXIES", "").split(",") if p.strip()]
BMS_ADD_HEADERS = os.environ.get("BMS_ADD_HEADERS", "").strip().lower() in ("1", "true", "yes")
BMS_REFERER = os.environ.get("BMS_REFERER", "https://www.bookmyshow.com/")

os.makedirs(BASE_FOLDER, exist_ok=True)
os.makedirs(LOGS_FOLDER, exist_ok=True)

# FIX: ladder — try these in order until one works
IMPERSONATE_LADDER = [BMS_IMPERSONATE] if BMS_IMPERSONATE else ["safari", "edge", "chrome"]

# FIX: optional header set, only injected when BMS_ADD_HEADERS=1
_BROWSER_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": BMS_REFERER,
}


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path, data, sort_keys=False):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=sort_keys)


# ── TLS-impersonating session management ──
_session = None
_session_profile = None
_proxy_idx = 0


def _build_session(profile):
    s = cffi_requests.Session(impersonate=profile)
    if BMS_ADD_HEADERS:
        s.headers.update(_BROWSER_HEADERS)
    return s


def _get_session(profile):
    global _session, _session_profile
    if _session is None or _session_profile != profile:
        _session = _build_session(profile)
        _session_profile = profile
    return _session


def _next_proxy():
    global _proxy_idx
    if not BMS_PROXIES:
        return None
    p = BMS_PROXIES[_proxy_idx % len(BMS_PROXIES)]
    _proxy_idx += 1
    return {"http": p, "https": p}


def _attempt_fetch(profile, url, timeout):
    """One full fetch attempt using the given impersonation profile."""
    session = _get_session(profile)
    kwargs = {"timeout": timeout, "allow_redirects": False}  # FIX: no auto redirects
    proxies = _next_proxy()
    if proxies:
        kwargs["proxies"] = proxies

    resp = session.get(url, **kwargs)
    status = resp.status_code

    # FIX: log body on error so the real Worker error is visible
    if status >= 400:
        body = (resp.text or "")[:800].replace("\n", " ")
        print(f"[HTTP {status}] profile={profile} body={body!r}")

    if status in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "")
        print(f"[REDIRECT {status}] profile={profile} -> {loc}")
        raise RuntimeError(f"redirected to {loc!r} (likely a CF challenge)")

    resp.raise_for_status()
    return resp.json()


def safe_get(url, retries=API_RETRIES, timeout=API_TIMEOUT, backoff=API_BACKOFF):
    """
    Try each profile in the ladder. For each profile, do up to `retries`
    attempts. First profile that returns JSON wins.
    """
    last_err = None
    for profile in IMPERSONATE_LADDER:
        print(f"[TLS] trying impersonate={profile}")
        for attempt in range(1, retries + 1):
            try:
                data = _attempt_fetch(profile, url, timeout)
                print(f"[OK] profile={profile} attempt={attempt}")
                return data
            except Exception as e:
                last_err = e
                print(f"[WARN] profile={profile} attempt={attempt}/{retries} failed: {e!r}")
                if attempt < retries:
                    time.sleep(backoff * attempt + 0.3 * attempt)
    print(f"[WARN] All TLS profiles failed. Last error: {last_err!r}")
    return {"movies": []}


def normalize_release_date(rd):
    if not rd or not isinstance(rd, str):
        return None
    rd = rd.strip()
    if rd.startswith("20") and len(rd) >= 10:
        return rd
    return None


def movie_sort_key(movie):
    rd = movie.get("releaseDate")
    return rd if rd else "9999-12-31"


def run():
    if not os.path.isfile(month_log_file):
        with open(month_log_file, "w", encoding="utf-8") as f:
            json.dump({"_created": timestamp}, f, indent=2)
        print(f"[MONTH LOG] Created new file: {month_log_file}")

    moviesdb = load_json(MOVIES_DB_FILE, {})
    lastFetch = load_json(LAST_FETCH_FILE, {})
    release_changes = load_json(RELEASE_LOG_FILE, {})
    spike_logs = load_json(SPIKE_LOG_FILE, {})
    month_logs = load_json(month_log_file, {})
    if not isinstance(month_logs, dict):
        month_logs = {}

    data = safe_get(API_URL)
    movies = data.get("movies", []) or []

    logs_written = 0
    spikes_found = 0
    release_changes_count = 0
    fetched_movies = 0

    for mov in movies:
        fetched_movies += 1
        code = mov.get("movieCode")
        if not code:
            continue

        movie_name = mov.get("movieName")
        languages = mov.get("languages") or []
        genres = mov.get("genres") or []
        poster = mov.get("poster")
        poster_with_release = mov.get("posterWithReleaseDate")
        rd = normalize_release_date(mov.get("releaseDate"))

        try:
            likes = int(mov.get("likes") or 0)
        except Exception:
            likes = 0

        if code not in moviesdb:
            moviesdb[code] = {
                "movieName": movie_name,
                "languages": languages,
                "genres": genres,
                "movieCode": code,
                "poster": poster,
                "posterWithReleaseDate": poster_with_release,
                "releaseDate": rd,
                "likes": likes,
            }
        else:
            old_rd = moviesdb[code].get("releaseDate")
            moviesdb[code]["movieName"] = movie_name
            moviesdb[code]["languages"] = languages
            moviesdb[code]["genres"] = genres
            moviesdb[code]["poster"] = poster
            moviesdb[code]["posterWithReleaseDate"] = poster_with_release

            if old_rd != rd and old_rd is not None:
                if code not in release_changes:
                    release_changes[code] = {}
                release_changes[code][timestamp] = {"old": old_rd, "new": rd}
                release_changes_count += 1

            moviesdb[code]["releaseDate"] = rd

        old_likes = lastFetch.get(code, {}).get("likes", 0)
        new_likes = likes

        is_first_month = (
            code not in month_logs
            or not isinstance(month_logs.get(code), dict)
            or len(month_logs.get(code)) == 0
        )
        likes_changed = old_likes != new_likes

        if is_first_month or likes_changed:
            if code not in month_logs or not isinstance(month_logs.get(code), dict):
                month_logs[code] = {}
            month_logs[code][timestamp] = new_likes
            logs_written += 1

        old_safe = old_likes if isinstance(old_likes, int) and old_likes > 0 else 1
        abs_change = new_likes - old_safe
        percent_change = (abs_change / old_safe) * 100 if old_safe else 0
        is_spike = abs_change >= ABS_SPIKE and percent_change >= PERCENT_SPIKE

        if is_spike:
            if code not in spike_logs or not isinstance(spike_logs.get(code), dict):
                spike_logs[code] = {}
            spike_logs[code][timestamp] = {
                "old": old_safe,
                "new": new_likes,
                "abs_change": abs_change,
                "percent_change": round(percent_change, 2),
            }
            spikes_found += 1
            print(f"[SPIKE] {code} {movie_name} → +{abs_change} ({percent_change:.2f}%) IST")

        moviesdb[code]["likes"] = new_likes
        lastFetch[code] = {
            "movieName": movie_name,
            "languages": languages,
            "genres": genres,
            "movieCode": code,
            "poster": poster,
            "posterWithReleaseDate": poster_with_release,
            "releaseDate": rd,
            "likes": new_likes,
            "fetchedAt": timestamp,
        }

    sorted_items = sorted(moviesdb.items(), key=lambda x: movie_sort_key(x[1]))
    moviesdb_ordered = OrderedDict(sorted_items)

    month_log_total = sum(
        len(v) for v in month_logs.values() if isinstance(v, dict)
    ) if month_logs else 0

    total_spikes = sum(len(v) for v in spike_logs.values() if isinstance(v, dict))
    total_release_changes = sum(
        len(v) for v in release_changes.values() if isinstance(v, dict)
    )

    metadata = load_json(METADATA_FILE, {})
    metadata.update({
        "lastRunIST": timestamp,
        "fetchedMovies": fetched_movies,
        "totalMovies": len(moviesdb_ordered),
        "logEntriesThisRun": logs_written,
        "logEntriesThisMonth": month_log_total,
        "spikesDetectedThisRun": spikes_found,
        "totalSpikes": total_spikes,
        "releaseDateChangesThisRun": release_changes_count,
        "totalReleaseDateChanges": total_release_changes,
    })

    save_json(MOVIES_DB_FILE, moviesdb_ordered)
    save_json(month_log_file, month_logs)
    save_json(LAST_FETCH_FILE, lastFetch)
    save_json(RELEASE_LOG_FILE, release_changes)
    save_json(SPIKE_LOG_FILE, spike_logs)
    save_json(METADATA_FILE, metadata)

    print("\n===== RUN SUMMARY =====")
    print(f"IST Time: {timestamp}")
    print(f"Fetched movies: {fetched_movies}")
    print(f"Total movies in DB: {len(moviesdb_ordered)}")
    print(f"Log entries written this run: {logs_written}")
    print(f"Spikes detected this run: {spikes_found}")
    print(f"Release date changes this run: {release_changes_count}")
    print(f"Monthly log file: {month_log_file} (entries: {month_log_total})")
    print("=======================\n")


if __name__ == "__main__":
    run()
