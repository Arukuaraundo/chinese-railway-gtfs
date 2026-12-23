#!/usr/bin/env python3
"""Backfill missing GCJ-02 railway track routes in railgo.sqlite via 12306 API.

This acts as an automatic safety net for upstream RailGo-Parser changes:
- If upstream RailGo-Parser already populated ``trains.route`` (e.g. via a new
  routing service), those routes are kept untouched with zero extra requests.
- For any train whose ``route`` is empty / missing (e.g. while upstream
  ``getTrainMap`` is disabled/WIP), this script fetches the native GCJ-02
  polyline from 12306 ``getTrainMapLine`` and writes it back into ``railgo.sqlite``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

MAP_LINE_URL = "https://mobile.12306.cn/wxxcx/wechat/main/getTrainMapLine"
DEFAULT_DB_PATH = Path("export/railgo.sqlite")
DEFAULT_WORKERS = int(os.environ.get("BACKFILL_WORKERS", "4"))
DEFAULT_DELAY_SEC = float(os.environ.get("BACKFILL_DELAY_SEC", "0.08"))
DEFAULT_TIMEOUT_SEC = float(os.environ.get("BACKFILL_TIMEOUT_SEC", "15"))
DEFAULT_RETRIES = int(os.environ.get("BACKFILL_RETRIES", "4"))
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def log(msg: str) -> None:
    print(f"[backfill_routes] {msg}", file=sys.stderr, flush=True)


def has_valid_route(raw_route: str | None) -> bool:
    if not raw_route or raw_route in ("[]", "null", ""):
        return False
    try:
        arr = json.loads(raw_route)
    except ValueError:
        return False
    return isinstance(arr, list) and len(arr) >= 2


def fetch_train_map_line(
    train_code: str,
    *,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    retries: int = DEFAULT_RETRIES,
    delay_sec: float = DEFAULT_DELAY_SEC,
) -> tuple[list[list[float]] | None, str | None]:
    """Fetch GCJ-02 polyline points from 12306 getTrainMapLine.

    Returns ``(points, error_message)``. ``points`` is ``[]`` when 12306
    explicitly reports no map line for this train, or ``None`` on request error.
    """
    payload = urllib.parse.urlencode(
        {"version": "v2", "trainNo": train_code}
    ).encode("utf-8")

    last_err: str | None = None
    for attempt in range(1, max(1, retries) + 1):
        if delay_sec > 0:
            time.sleep(delay_sec)
        req = urllib.request.Request(
            MAP_LINE_URL,
            data=payload,
            method="POST",
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json, text/plain, */*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(body)
            data = parsed.get("data")
            if not data or not isinstance(data, dict):
                return ([], None)
            pts: list[list[float]] = []
            for segment in data.values():
                if isinstance(segment, dict):
                    line = segment.get("line")
                    if isinstance(line, list):
                        pts.extend(line)
            return (pts, None)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_err = str(exc)
            if attempt < retries:
                time.sleep(min(8.0, 0.8 * (2 ** (attempt - 1))))

    return (None, last_err or "unknown error")


def count_routed_trains(db_path: Path) -> tuple[int, int]:
    """Return ``(total_trains, trains_with_valid_route)``."""
    if not db_path.exists():
        return (0, 0)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        total = 0
        routed = 0
        for (raw_route,) in conn.execute("SELECT route FROM trains"):
            total += 1
            if has_valid_route(raw_route):
                routed += 1
        return (total, routed)
    finally:
        conn.close()


def backfill_railgo_sqlite(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    workers: int = DEFAULT_WORKERS,
    delay_sec: float = DEFAULT_DELAY_SEC,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    retries: int = DEFAULT_RETRIES,
) -> dict[str, int | float | str]:
    started = time.perf_counter()
    if not db_path.exists():
        raise FileNotFoundError(f"railgo sqlite not found: {db_path}")

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT code, number, route FROM trains").fetchall()
        total = len(rows)
        missing: list[tuple[str, str]] = []
        already_routed = 0

        for code, number, raw_route in rows:
            if has_valid_route(raw_route):
                already_routed += 1
            elif code:
                missing.append((str(code), str(number or "")))

        if not missing:
            elapsed = round(time.perf_counter() - started, 2)
            summary = {
                "status": "skipped",
                "totalTrains": total,
                "upstreamRouted": already_routed,
                "missingBefore": 0,
                "backfilled": 0,
                "stillEmpty": 0,
                "errors": 0,
                "routedAfter": already_routed,
                "elapsedSec": elapsed,
            }
            log(
                f"all {total} trains already have upstream routes; "
                f"skipping 12306 backfill ({elapsed}s)"
            )
            return summary

        log(
            f"total={total} upstream_routed={already_routed} "
            f"missing={len(missing)} -> backfilling via 12306 "
            f"(workers={workers}, delay={delay_sec}s)"
        )

        backfilled = 0
        still_empty = 0
        errors = 0
        pending_updates: list[tuple[str, str]] = []
        done_count = 0

        def flush_updates() -> None:
            if not pending_updates:
                return
            conn.executemany(
                "UPDATE trains SET route = ? WHERE code = ?", pending_updates
            )
            conn.commit()
            pending_updates.clear()

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            future_map = {
                pool.submit(
                    fetch_train_map_line,
                    code,
                    timeout_sec=timeout_sec,
                    retries=retries,
                    delay_sec=delay_sec,
                ): (code, number)
                for code, number in missing
            }

            for fut in as_completed(future_map):
                code, _number = future_map[fut]
                pts, err = fut.result()
                done_count += 1
                if err is not None:
                    errors += 1
                    still_empty += 1
                elif pts and len(pts) >= 2:
                    serialized = json.dumps(
                        pts, separators=(",", ":"), ensure_ascii=False
                    )
                    pending_updates.append((serialized, code))
                    backfilled += 1
                else:
                    still_empty += 1

                if len(pending_updates) >= 200:
                    flush_updates()

                if done_count % 500 == 0 or done_count == len(missing):
                    elapsed_now = time.perf_counter() - started
                    log(
                        f"progress {done_count}/{len(missing)} | "
                        f"backfilled={backfilled} empty={still_empty} "
                        f"errors={errors} ({elapsed_now:.1f}s)"
                    )

        flush_updates()
    finally:
        conn.close()

    elapsed = round(time.perf_counter() - started, 2)
    routed_after = already_routed + backfilled
    summary = {
        "status": "ok",
        "totalTrains": total,
        "upstreamRouted": already_routed,
        "missingBefore": len(missing),
        "backfilled": backfilled,
        "stillEmpty": still_empty,
        "errors": errors,
        "routedAfter": routed_after,
        "elapsedSec": elapsed,
    }
    log(f"done: {json.dumps(summary, ensure_ascii=False)}")
    return summary


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DB_PATH
    result = backfill_railgo_sqlite(target)
    print(json.dumps(result, ensure_ascii=False))
