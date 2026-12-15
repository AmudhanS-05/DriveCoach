# backend/llm/feedback_cache.py
"""
Disk-backed cache of LLM coaching feedback.

- get_or_generate(): return cached feedback instantly, or run the LLM once
  and store the result (concurrent requests for the same key wait for the
  single in-flight generation instead of starting a second one).
- start_warmup(): background thread that pre-generates feedback for the
  first CACHE_SEGMENTS segments ("trips" in the UI) of every driver/day,
  for both the driver and the coach view, so those load instantly.

Entries are keyed by the summary + severity text, so if the underlying
sensor data changes, the old entry simply stops matching and is regenerated.
Keys also carry the role's llm_engine.PROMPT_VERSIONS entry; bumping it
discards that role's old entries (the other role's are kept).
"""

import hashlib
import json
import os
import threading
from pathlib import Path

from backend.llm.llm_engine import get_coaching_feedback, PROMPT_VERSIONS
from backend.processing.severity import build_llm_summary, assign_severity

CACHE_SEGMENTS = int(os.getenv("FEEDBACK_CACHE_SEGMENTS", "10"))
CACHE_PATH = Path(os.getenv("FEEDBACK_CACHE_PATH", "data/cache/feedback_cache.json"))

_cache: dict = {}
_cache_lock = threading.Lock()
_key_locks: dict = {}
_loaded = False
_warmup_started = False


def _make_key(role, driver_id, trip_id, idx, summary, severity):
    digest = hashlib.sha1(f"{severity}\n{summary}".encode("utf-8")).hexdigest()[:12]
    return f"v{PROMPT_VERSIONS[role]}|{role}|{driver_id}|{trip_id}|{int(idx)}|{digest}"


def _load():
    global _loaded
    with _cache_lock:
        if _loaded:
            return
        if CACHE_PATH.exists():
            try:
                stored = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                current = tuple(f"v{ver}|{role}|" for role, ver in PROMPT_VERSIONS.items())
                for k, v in stored.items():
                    if k.startswith(("driver|", "coach|")):
                        k = "v1|" + k  # entries saved before keys were versioned
                    if k.startswith(current):
                        _cache[k] = v
                dropped = len(stored) - len(_cache)
                print(f">>> Feedback cache: loaded {len(_cache)} entries from {CACHE_PATH}"
                      + (f" (discarded {dropped} from an older prompt version)" if dropped else ""))
            except Exception as e:
                print(f">>> Feedback cache: could not read {CACHE_PATH} ({e}); starting empty")
        _loaded = True


def _save_locked():
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(CACHE_PATH)
    except Exception as e:
        print(f">>> Feedback cache: save failed (non-fatal): {e}")


def get_cached(driver_id, trip_id, idx, summary, severity, is_coach):
    _load()
    key = _make_key("coach" if is_coach else "driver", driver_id, trip_id, idx, summary, severity)
    with _cache_lock:
        return _cache.get(key)


def get_or_generate(driver_id, trip_id, idx, summary, severity, is_coach):
    _load()
    key = _make_key("coach" if is_coach else "driver", driver_id, trip_id, idx, summary, severity)

    with _cache_lock:
        if key in _cache:
            return _cache[key]
        key_lock = _key_locks.setdefault(key, threading.Lock())

    # Only one generation per key; others wait and then read the result.
    with key_lock:
        with _cache_lock:
            if key in _cache:
                return _cache[key]

        text = get_coaching_feedback(summary, severity, is_coach)

        with _cache_lock:
            _cache[key] = text
            _key_locks.pop(key, None)
            _save_locked()
        return text


# ---------------------------------------------------------------- warm-up

def _warmup(registry):
    try:
        jobs = []
        for driver_id in registry.list_drivers():
            for trip_id in registry.list_trips(driver_id):
                try:
                    df = registry._load_trip_df(driver_id, trip_id)
                except Exception as e:
                    print(f">>> Feedback warm-up: skipping {driver_id}/{trip_id}: {e}")
                    continue
                for idx in list(df.index)[:CACHE_SEGMENTS]:
                    row = df.loc[idx].to_dict()
                    jobs.append((idx, driver_id, trip_id, build_llm_summary(row), assign_severity(row)))

        # Segment 0 of every trip first, then segment 1, ... so the
        # earliest segments (what users open first) are ready soonest.
        jobs.sort(key=lambda j: j[0])

        todo = [
            (j, is_coach) for j in jobs for is_coach in (False, True)
            if get_cached(j[1], j[2], j[0], j[3], j[4], is_coach) is None
        ]
        print(f">>> Feedback warm-up: {len(todo)} responses to generate "
              f"({len(jobs) * 2 - len(todo)} already cached)")

        for n, ((idx, driver_id, trip_id, summary, severity), is_coach) in enumerate(todo, 1):
            try:
                get_or_generate(driver_id, trip_id, idx, summary, severity, is_coach)
                print(f">>> Feedback warm-up {n}/{len(todo)}: "
                      f"{'coach' if is_coach else 'driver'} {driver_id}/{trip_id} #{idx}")
            except Exception as e:
                print(f">>> Feedback warm-up failed for {driver_id}/{trip_id} #{idx}: {e}")
        print(">>> Feedback warm-up complete")
    except Exception as e:
        print(f">>> Feedback warm-up aborted: {e}")


def start_warmup(registry):
    """Start the background pre-generation once. Set FEEDBACK_CACHE_WARMUP=0 to disable."""
    global _warmup_started
    if _warmup_started or os.getenv("FEEDBACK_CACHE_WARMUP", "1") == "0":
        return
    _warmup_started = True
    threading.Thread(target=_warmup, args=(registry,), daemon=True, name="feedback-warmup").start()
