#!/usr/bin/env python3
"""
BMS fetcher – ZenRows → Workers URL v2
- Sends the request to the WORKERS URL via ZenRows (browser-impersonated)
- Worker appears to serve real browsers differently (cache / header checks)
- All downstream logic (spikes, logs, DB) unchanged
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from collections import OrderedDict

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ── Config ────────────────────────────────────────────────
IST = timezone(timedelta(hours=5, minutes=30))
BASE_FOLDER = "Bookmyshow Data"

# ★ ONLY this URL is fetched (via ZenRows)
WORKERS_URL = "https://upcomingbms.text2024mail.workers.dev/?pages=10"

ZENROWS_API_KEY  = "46a6b1e3b145e73bd77fc35ab699b38b3f2b1bc6"
ZENROWS_API_BASE = "https://api.zenrows.com/v1/"

MOVIES_DB_FILE    = os.path.join(BASE_FOLDER, "moviesdb.json")
LAST_FETCH_FILE   = os.path.join(BASE_FOLDER, "lastFetch.json")
METADATA_FILE     = os.path.join(BASE_FOLDER, "metadata.json")
LOGS_FOLDER       = os.path.join(BASE_FOLDER, "logs")
RELEASE_LOG_FILE  = os.path.join(BASE_FOLDER, "logs_release_changes.json")
SPIKE_LOG_FILE    = os.path.join(BASE_FOLDER, "logs_spikes.json")

now        = datetime.now(IST)
timestamp  = now.strftime("%Y-%m-%d %H:%M")
month_key  = now.strftime("%m-%Y")
month_log_file = os.path.join(LOGS_FOLDER, f"{month_key}.json")

PERCENT_SPIKE = 50
ABS_SPIKE     = 1000

ZENROWS_RETRIES = 3
ZENROWS_TIMEOUT = 180
ZENROWS_BACKOFF = 5

os.makedirs(BASE_FOLDER, exist_ok=True)
os.makedirs(LOGS_FOLDER, exist_ok=True)

# ── HTTP session ──────────────────────────────────────────
def _build_session():
    s = requests.Session()
    retry = Retry(
        total=ZENROWS_RETRIES,
        backoff_factor=ZENROWS_BACKOFF,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s

_session = _build_session()

# ── ZenRows fetch (→ Workers URL) ─────────────────────────
def fetch_via_zenrows(url):
    """
    Ask ZenRows to load `url` in a real browser and return the response body.
    """
    params = {
        "apikey": ZENROWS_API_KEY,
        "url": url,
        # Rendering in a real browser is what makes the Worker behave like it
        # does for a human visitor (cache hit / header gate / etc.)
        "js_render": "true",
        "premium_proxy": "true",
        # Wait for network to settle so the Worker's fetch completes
        "wait": "5000",
    }

    for attempt in range(1, ZENROWS_RETRIES + 1):
        try:
            print(f"[ZENROWS] attempt {attempt}/{ZENROWS_RETRIES} → {url}")
            resp = _session.get(
                ZENROWS_API_BASE,
                params=params,
                timeout=ZENROWS_TIMEOUT,
            )
            print(f"[ZENROWS] HTTP {resp.status_code}")

            if resp.status_code == 200:
                text = resp.text or ""
                try:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("movies"):
                        print(f"[ZENROWS OK] {len(data['movies'])} movie(s)")
                        return data
                    print(f"[ZENROWS WARN] unexpected JSON shape keys={list(data)[:6]}")
                except Exception:
                    print(f"[ZENROWS WARN] non-JSON body (first 300): {text[:300]!r}")
            else:
                print(f"[ZENROWS ERR] body: {resp.text[:300]!r}")

        except requests.RequestException as e:
            print(f"[ZENROWS EXC] {e!r}")

        if attempt < ZENROWS_RETRIES:
            sleep_s = ZENROWS_BACKOFF * attempt
            print(f"[WAIT] {sleep_s}s before retry")
            time.sleep(sleep_s)

    print("[ZENROWS FATAL] all attempts failed")
    return {"movies": []}

# ── Helpers ───────────────────────────────────────────────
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

def normalize_release_date(rd):
    if not rd or not isinstance(rd, str):
        return None
    rd = rd.strip()
    return rd if rd.startswith("20") and len(rd) >= 10 else None

def movie_sort_key(m):
    return m.get("releaseDate") or "9999-12-31"

# ── Main ──────────────────────────────────────────────────
def run():
    if not os.path.isfile(month_log_file):
        with open(month_log_file, "w", encoding="utf-8") as f:
            json.dump({"_created": timestamp}, f, indent=2)

    moviesdb        = load_json(MOVIES_DB_FILE, {})
    lastFetch       = load_json(LAST_FETCH_FILE, {})
    release_changes = load_json(RELEASE_LOG_FILE, {})
    spike_logs      = load_json(SPIKE_LOG_FILE, {})
    month_logs      = load_json(month_log_file, {})
    if not isinstance(month_logs, dict): month_logs = {}

    # ★ Fetch ONLY the Workers URL, through ZenRows
    data   = fetch_via_zenrows(WORKERS_URL)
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
                release_changes.setdefault(code, {})[timestamp] = {
                    "old": old_rd, "new": rd
                }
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

    month_log_total = sum(
        len(v) for v in month_logs.values() if isinstance(v, dict)
    ) if month_logs else 0
    total_spikes  = sum(len(v) for v in spike_logs.values() if isinstance(v, dict))
    total_release = sum(len(v) for v in release_changes.values() if isinstance(v, dict))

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
