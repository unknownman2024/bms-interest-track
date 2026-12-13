#!/usr/bin/env python3
"""
BMS fetcher – v3
- Rotates X-Forwarded-For headers
- Rotates IPs via a proxy pool (optional)
- Uses curl_cffi TLS impersonation ladder (safari → edge → chrome)
- Logs the exact Worker response body on 500/4xx for diagnosis
- Only hits the single Workers URL provided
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

# ── Rotation pools ──
# Load proxies from env: BMS_PROXIES="http://user:pass@host1:port,http://user:pass@host2:port"
BMS_PROXIES = [p.strip() for p in os.environ.get("BMS_PROXIES", "").split(",") if p.strip()]

# Load custom XFF IPs from env: BMS_XFF_IPS="1.2.3.4,5.6.7.8"
# If empty, the script generates random public-looking IPv4s.
_CUSTOM_XFF_IPS = [ip.strip() for ip in os.environ.get("BMS_XFF_IPS", "").split(",") if ip.strip()]

# TLS ladder
_IMPERSONATE_LADDER = ["safari", "edge", "chrome"]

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

# ── X-Forwarded-For rotation ──
def _random_ipv4():
    """Generate a random public-looking IPv4 address."""
    while True:
        parts = [random.randint(1, 254) for _ in range(4)]
        # Skip private / reserved ranges
        if parts[0] in (10, 127, 169, 172, 192):
            continue
        if parts[0] == 172 and 16 <= parts[1] <= 31:
            continue
        if parts[0] == 192 and parts[1] == 168:
            continue
        return ".".join(map(str, parts))

def _next_xff():
    """Return a rotating X-Forwarded-For IP."""
    if _CUSTOM_XFF_IPS:
        return random.choice(_CUSTOM_XFF_IPS)
    return _random_ipv4()

# ── Proxy rotation ──
_proxy_idx = 0

def _next_proxy():
    global _proxy_idx
    if not BMS_PROXIES:
        return None
    p = BMS_PROXIES[_proxy_idx % len(BMS_PROXIES)]
    _proxy_idx += 1
    # curl_cffi expects a dict with both http and https keys.
    return {"http": p, "https": p}

# ── Session management ──
_session = None
_session_profile = None

def _get_session(profile):
    global _session, _session_profile
    if _session is None or _session_profile != profile:
        _session = cffi_requests.Session(impersonate=profile)
        _session_profile = profile
    return _session

def _attempt_fetch(profile, url, timeout):
    """One full fetch attempt using the given profile + rotating XFF/proxy."""
    session = _get_session(profile)

    headers = {
        "X-Forwarded-For": _next_xff(),
    }
    kwargs = {
        "timeout": timeout,
        "allow_redirects": False,
        "headers": headers,
    }

    proxies = _next_proxy()
    if proxies:
        kwargs["proxies"] = proxies

    resp = session.get(url, **kwargs)
    status = resp.status_code

    # Log the body on any error so the real Worker error is visible.
    if status >= 400:
        body = (resp.text or "")[:1000].replace("\n", " ")
        print(f"[HTTP {status}] profile={profile} xff={headers['X-Forwarded-For']} body={body!r}")

    if status in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "")
        raise RuntimeError(f"redirected to {loc!r} (possible CF challenge)")

    resp.raise_for_status()
    return resp.json()

def safe_get(url, retries=API_RETRIES, timeout=API_TIMEOUT, backoff=API_BACKOFF):
    """
    Try each TLS profile in order. For each profile, perform up to `retries`
    attempts. Each attempt rotates both X-Forwarded-For and the proxy (if any).
    """
    last_err = None
    for profile in _IMPERSONATE_LADDER:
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
                    sleep = backoff * attempt + 0.3 * attempt
                    time.sleep(sleep)
    print(f"[FATAL] All TLS profiles failed. Last error: {last_err!r}")
    return {"movies": []}

# -----------------------
# Main logic (unchanged from v2 except calling safe_get)
# -----------------------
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
        print(f"[MONTH LOG] Created: {month_log_file}")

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
            print(f"[SPIKE] {code} {movie_name} → +{abs_change} ({percent_change:.2f}%)")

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
