#!/usr/bin/env python3
"""
BMS fetcher – v4 (chrome-first)
- PRIMARY profile: chrome (empirically the only one that gets past the Worker)
- Fallback ladder: chrome → edge → safari (only if chrome fails after retries)
- Chrome gets its own higher retry count because the Worker can flake even on chrome
- Rotates X-Forwarded-For and proxies (if provided) on every attempt
- Logs the exact Worker body on any 500 for diagnosis
- Hits ONLY the Workers URL
"""

import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from collections import OrderedDict

from curl_cffi import requests as cffi_requests

# -----------------------
# Config
# -----------------------
IST = timezone(timedelta(hours=5, minutes=30))
BASE_FOLDER = "Bookmyshow Data"
API_URL = "https://upcomingbms.text2024mail.workers.dev/?pages=10"

MOVIES_DB_FILE   = os.path.join(BASE_FOLDER, "moviesdb.json")
LAST_FETCH_FILE  = os.path.join(BASE_FOLDER, "lastFetch.json")
METADATA_FILE    = os.path.join(BASE_FOLDER, "metadata.json")
LOGS_FOLDER      = os.path.join(BASE_FOLDER, "logs")
RELEASE_LOG_FILE = os.path.join(BASE_FOLDER, "logs_release_changes.json")
SPIKE_LOG_FILE   = os.path.join(BASE_FOLDER, "logs_spikes.json")

now        = datetime.now(IST)
timestamp  = now.strftime("%Y-%m-%d %H:%M")
month_key  = now.strftime("%m-%Y")
month_log_file = os.path.join(LOGS_FOLDER, f"{month_key}.json")

PERCENT_SPIKE = 50
ABS_SPIKE     = 1000

# ── TLS profiles ──
# chrome works; edge/safari consistently 500 via the Worker.
# Try chrome many times, then fall back to the others briefly.
_PRIMARY_PROFILE   = "chrome"
_PRIMARY_RETRIES   = 5      # chrome gets the most tries
_FALLBACK_PROFILES = ["edge", "safari"]
_FALLBACK_RETRIES  = 2      # each fallback gets fewer tries

API_TIMEOUT  = int(os.environ.get("BMS_TIMEOUT", "30"))
API_BACKOFF  = float(os.environ.get("BMS_BACKOFF", "2.0"))

# ── Rotation pools ──
BMS_PROXIES    = [p.strip() for p in os.environ.get("BMS_PROXIES", "").split(",") if p.strip()]
_CUSTOM_XFF_IPS = [ip.strip() for ip in os.environ.get("BMS_XFF_IPS", "").split(",") if ip.strip()]

os.makedirs(BASE_FOLDER, exist_ok=True)
os.makedirs(LOGS_FOLDER, exist_ok=True)

# -----------------------
# Helpers
# -----------------------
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

def _random_ipv4():
    while True:
        parts = [random.randint(1, 254) for _ in range(4)]
        if parts[0] in (10, 127, 169, 172, 192):
            continue
        if parts[0] == 172 and 16 <= parts[1] <= 31:
            continue
        if parts[0] == 192 and parts[1] == 168:
            continue
        return ".".join(map(str, parts))

def _next_xff():
    return random.choice(_CUSTOM_XFF_IPS) if _CUSTOM_XFF_IPS else _random_ipv4()

_proxy_idx = 0
def _next_proxy():
    global _proxy_idx
    if not BMS_PROXIES:
        return None
    p = BMS_PROXIES[_proxy_idx % len(BMS_PROXIES)]
    _proxy_idx += 1
    return {"http": p, "https": p}

# ── Session management (cached per profile) ──
_sessions = {}

def _get_session(profile):
    if profile not in _sessions:
        _sessions[profile] = cffi_requests.Session(impersonate=profile)
    return _sessions[profile]

def _attempt_fetch(profile, url, timeout):
    session = _get_session(profile)
    xff = _next_xff()

    kwargs = {
        "timeout": timeout,
        "allow_redirects": False,
        "headers": {"X-Forwarded-For": xff},
    }
    proxies = _next_proxy()
    if proxies:
        kwargs["proxies"] = proxies

    t0 = time.monotonic()
    resp = session.get(url, **kwargs)
    elapsed = time.monotonic() - t0
    status = resp.status_code

    if status >= 400:
        body = (resp.text or "")[:600].replace("\n", " ")
        print(f"[HTTP {status}] profile={profile} xff={xff} elapsed={elapsed:.2f}s body={body!r}")

    if status in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "")
        raise RuntimeError(f"redirect {status} -> {loc!r}")

    resp.raise_for_status()
    data = resp.json()
    print(f"[OK] profile={profile} elapsed={elapsed:.2f}s movies={len(data.get('movies', []))}")
    return data

def _run_profile(profile, url, retries):
    """Return parsed JSON from the first successful attempt, or None."""
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            return _attempt_fetch(profile, url, API_TIMEOUT)
        except Exception as e:
            last_err = e
            print(f"[WARN] profile={profile} attempt={attempt}/{retries} failed: {e!r}")
            if attempt < retries:
                sleep_s = API_BACKOFF * attempt + random.uniform(0, 1)
                print(f"[WAIT] {sleep_s:.1f}s before retry")
                time.sleep(sleep_s)
    print(f"[GIVEUP] profile={profile} exhausted after {retries} attempts (last: {last_err!r})")
    return None

def safe_get(url):
    """
    Try chrome first with _PRIMARY_RETRIES, then fall back to edge/safari.
    Returns parsed JSON or {"movies": []} if all fail.
    """
    print(f"[TLS] primary impersonate={_PRIMARY_PROFILE} (retries={_PRIMARY_RETRIES})")
    data = _run_profile(_PRIMARY_PROFILE, url, _PRIMARY_RETRIES)
    if data is not None:
        return data

    for profile in _FALLBACK_PROFILES:
        print(f"[TLS] fallback impersonate={profile} (retries={_FALLBACK_RETRIES})")
        data = _run_profile(profile, url, _FALLBACK_RETRIES)
        if data is not None:
            return data

    print("[FATAL] all profiles failed")
    return {"movies": []}

# -----------------------
# Main logic
# -----------------------
def normalize_release_date(rd):
    if not rd or not isinstance(rd, str):
        return None
    rd = rd.strip()
    return rd if rd.startswith("20") and len(rd) >= 10 else None

def movie_sort_key(movie):
    return movie.get("releaseDate") or "9999-12-31"

def run():
    if not os.path.isfile(month_log_file):
        with open(month_log_file, "w", encoding="utf-8") as f:
            json.dump({"_created": timestamp}, f, indent=2)
        print(f"[MONTH LOG] Created: {month_log_file}")

    moviesdb        = load_json(MOVIES_DB_FILE, {})
    lastFetch       = load_json(LAST_FETCH_FILE, {})
    release_changes = load_json(RELEASE_LOG_FILE, {})
    spike_logs      = load_json(SPIKE_LOG_FILE, {})
    month_logs      = load_json(month_log_file, {})
    if not isinstance(month_logs, dict):
        month_logs = {}

    data   = safe_get(API_URL)
    movies = data.get("movies", []) or []
    print(f"[FETCH] returned {len(movies)} movie(s)")

    logs_written = spikes_found = release_changes_count = fetched_movies = 0

    for mov in movies:
        fetched_movies += 1
        code = mov.get("movieCode")
        if not code:
            continue

        movie_name          = mov.get("movieName")
        languages           = mov.get("languages") or []
        genres              = mov.get("genres") or []
        poster              = mov.get("poster")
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
            moviesdb[code].update({
                "movieName": movie_name,
                "languages": languages,
                "genres": genres,
                "poster": poster,
                "posterWithReleaseDate": poster_with_release,
            })
            if old_rd != rd and old_rd is not None:
                release_changes.setdefault(code, {})[timestamp] = {"old": old_rd, "new": rd}
                release_changes_count += 1
            moviesdb[code]["releaseDate"] = rd

        old_likes = lastFetch.get(code, {}).get("likes", 0)
        new_likes = likes

        is_first_month = (
            code not in month_logs
            or not isinstance(month_logs.get(code), dict)
            or len(month_logs.get(code)) == 0
        )
        if is_first_month or old_likes != new_likes:
            if not isinstance(month_logs.get(code), dict):
                month_logs[code] = {}
            month_logs[code][timestamp] = new_likes
            logs_written += 1

        old_safe = old_likes if isinstance(old_likes, int) and old_likes > 0 else 1
        abs_change = new_likes - old_safe
        pct        = (abs_change / old_safe) * 100 if old_safe else 0
        if abs_change >= ABS_SPIKE and pct >= PERCENT_SPIKE:
            if not isinstance(spike_logs.get(code), dict):
                spike_logs[code] = {}
            spike_logs[code][timestamp] = {
                "old": old_safe,
                "new": new_likes,
                "abs_change": abs_change,
                "percent_change": round(pct, 2),
            }
            spikes_found += 1
            print(f"[SPIKE] {code} {movie_name} +{abs_change} ({pct:.2f}%)")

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

    moviesdb_ordered = OrderedDict(
        sorted(moviesdb.items(), key=lambda x: movie_sort_key(x[1]))
    )

    month_log_total = sum(len(v) for v in month_logs.values() if isinstance(v, dict)) if month_logs else 0
    total_spikes    = sum(len(v) for v in spike_logs.values() if isinstance(v, dict))
    total_release   = sum(len(v) for v in release_changes.values() if isinstance(v, dict))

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
        "totalReleaseDateChanges": total_release,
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
