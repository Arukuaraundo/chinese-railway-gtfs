#!/usr/bin/env -S uv run

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

"""Export compact native GCJ-02 railway track polylines from railgo.sqlite.

Reads:
  railgo.sqlite (or path passed as argv[1])
    Upstream RailGo-Parser SQLite export with table ``trains``
    (columns: code, number, timetable, rundays, route).
    ``route`` stores native GCJ-02 ``[[lon, lat], ...]`` JSON arrays.

Writes:
  export/rail_tracks_gcj02.sqlite
  export/rail_tracks_gcj02.sqlite.gz

Key design goals:
  * Preserve native GCJ-02 coordinates directly (no 6-hour WGS-84 conversion).
  * Deduplicate identical physical track shapes across trains.
  * Apply lossless-looking Douglas-Peucker simplification (18m tolerance) to keep
    curves, bridges, and station entries crisp while keeping DB size compact.
  * Index both exact train numbers (splitting slash-variants like G7007/G7006)
    and normalized station pairs for <2ms corridor fallback lookups.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_INPUT = Path("railgo.sqlite")
OUTPUT_DIR = Path("export")
OUTPUT_DB = OUTPUT_DIR / "rail_tracks_gcj02.sqlite"
OUTPUT_GZ = OUTPUT_DIR / "rail_tracks_gcj02.sqlite.gz"

# 18m perpendicular tolerance keeps every HSR curve, bridge, and switch crisp
DP_TOLERANCE_METERS = 18.0
M_PER_DEG = 111320.0
MIN_INDEXED_TRAINS = int(os.environ.get("MIN_INDEXED_TRAINS", "1000"))
MIN_UNIQUE_SHAPES = int(os.environ.get("MIN_UNIQUE_SHAPES", "1000"))


def log(msg: str) -> None:
    print(f"[export_gcj02_tracks] {msg}", file=sys.stderr, flush=True)


def normalize_station_name(name: str) -> str:
    s = str(name or "").strip()
    if len(s) > 1 and s.endswith("站"):
        s = s[:-1]
    return s


def split_train_numbers(raw_number: str) -> list[str]:
    text = str(raw_number or "").strip().upper()
    if not text:
        return []
    parts = [p.strip() for p in re.split(r"[/,;\s]+", text) if p.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def parse_gcj_route(raw_route: str) -> list[tuple[float, float]]:
    if not raw_route or raw_route in ("[]", "null"):
        return []
    try:
        arr = json.loads(raw_route)
    except ValueError:
        return []
    if not isinstance(arr, list) or len(arr) < 2:
        return []

    pts: list[tuple[float, float]] = []
    prev_lon = None
    prev_lat = None
    for item in arr:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            lon = float(item[0])
            lat = float(item[1])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lon) and math.isfinite(lat)):
            continue
        if abs(lon) > 180.0 or abs(lat) > 90.0 or (lon == 0.0 and lat == 0.0):
            continue
        if prev_lon is not None and abs(lon - prev_lon) <= 1e-7 and abs(lat - prev_lat) <= 1e-7:
            continue
        pts.append((lon, lat))
        prev_lon = lon
        prev_lat = lat
    return pts


def simplify_dp(pts: list[tuple[float, float]], tol_meters: float) -> list[tuple[float, float]]:
    n = len(pts)
    if n <= 2 or tol_meters <= 0:
        return pts

    avg_lat = sum(p[1] for p in pts) / n
    cos_lat = max(0.2, math.cos(math.radians(avg_lat)))
    scale_x = cos_lat * M_PER_DEG
    scale_y = M_PER_DEG

    xs = [p[0] * scale_x for p in pts]
    ys = [p[1] * scale_y for p in pts]
    tol_sq = tol_meters * tol_meters

    keep = bytearray(n)
    keep[0] = 1
    keep[n - 1] = 1
    stack: list[tuple[int, int]] = [(0, n - 1)]

    while stack:
        start, end = stack.pop()
        if end - start <= 1:
            continue
        ax, ay = xs[start], ys[start]
        bx, by = xs[end], ys[end]
        dx = bx - ax
        dy = by - ay
        len_sq = dx * dx + dy * dy

        max_dist_sq = -1.0
        max_idx = -1
        if len_sq <= 1e-9:
            for i in range(start + 1, end):
                px = xs[i] - ax
                py = ys[i] - ay
                d_sq = px * px + py * py
                if d_sq > max_dist_sq:
                    max_dist_sq = d_sq
                    max_idx = i
        else:
            inv_len_sq = 1.0 / len_sq
            for i in range(start + 1, end):
                px = xs[i] - ax
                py = ys[i] - ay
                t = (px * dx + py * dy) * inv_len_sq
                if t <= 0.0:
                    rx, ry = px, py
                elif t >= 1.0:
                    rx, ry = xs[i] - bx, ys[i] - by
                else:
                    rx, ry = px - t * dx, py - t * dy
                d_sq = rx * rx + ry * ry
                if d_sq > max_dist_sq:
                    max_dist_sq = d_sq
                    max_idx = i

        if max_dist_sq > tol_sq and start < max_idx < end:
            keep[max_idx] = 1
            stack.append((start, max_idx))
            stack.append((max_idx, end))

    return [pts[i] for i in range(n) if keep[i]]


def format_polyline(pts: list[tuple[float, float]]) -> str:
    return ";".join(f"{lon:.6f},{lat:.6f}" for lon, lat in pts)


def export_tracks(input_path: Path, output_db: Path, output_gz: Path) -> None:
    started = time.perf_counter()
    if not input_path.exists():
        raise FileNotFoundError(f"Input database not found: {input_path}")

    output_db.parent.mkdir(parents=True, exist_ok=True)
    if output_db.exists():
        output_db.unlink()

    src = sqlite3.connect(f"file:{input_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row

    dst = sqlite3.connect(output_db)
    dst.execute("PRAGMA journal_mode = OFF;")
    dst.execute("PRAGMA synchronous = OFF;")
    dst.execute("PRAGMA temp_store = MEMORY;")

    dst.executescript(
        """
        CREATE TABLE meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );
        CREATE TABLE shapes (
          shape_id INTEGER PRIMARY KEY,
          point_count INTEGER NOT NULL,
          polyline TEXT NOT NULL
        );
        CREATE TABLE trains (
          train_no TEXT PRIMARY KEY,
          train_code TEXT NOT NULL,
          raw_number TEXT NOT NULL,
          shape_id INTEGER NOT NULL,
          stops_json TEXT NOT NULL
        );
        CREATE TABLE station_trains (
          station_name TEXT NOT NULL,
          train_no TEXT NOT NULL,
          stop_seq INTEGER NOT NULL,
          PRIMARY KEY (station_name, train_no)
        );
        """
    )

    shape_hash_to_id: dict[str, int] = {}
    shape_rows: list[tuple[int, int, str]] = []
    train_rows: dict[str, tuple[str, str, str, int, str]] = {}
    station_rows: list[tuple[str, str, int]] = []

    raw_train_count = 0
    usable_train_count = 0
    skipped_no_route = 0
    total_raw_pts = 0
    total_simplified_pts = 0

    cursor = src.execute("SELECT code, number, timetable, route FROM trains")
    for row in cursor:
        raw_train_count += 1
        raw_route = row["route"] or ""
        if not raw_route or raw_route in ("[]", "null"):
            skipped_no_route += 1
            continue

        train_numbers = split_train_numbers(row["number"] or "")
        if not train_numbers:
            continue

        try:
            timetable = json.loads(row["timetable"] or "[]")
        except ValueError:
            timetable = []
        if not isinstance(timetable, list) or len(timetable) < 2:
            continue

        stops: list[str] = []
        for st in timetable:
            if isinstance(st, dict):
                st_name = normalize_station_name(st.get("station") or "")
                if st_name and (not stops or stops[-1] != st_name):
                    stops.append(st_name)
        if len(stops) < 2:
            continue

        route_hash = hashlib.sha1(raw_route.encode("utf-8")).hexdigest()
        shape_id = shape_hash_to_id.get(route_hash)
        if shape_id is None:
            pts = parse_gcj_route(raw_route)
            if len(pts) < 2:
                skipped_no_route += 1
                continue
            total_raw_pts += len(pts)
            simplified = simplify_dp(pts, DP_TOLERANCE_METERS)
            total_simplified_pts += len(simplified)
            shape_id = len(shape_rows) + 1
            shape_hash_to_id[route_hash] = shape_id
            shape_rows.append((shape_id, len(simplified), format_polyline(simplified)))

        stops_json = json.dumps(stops, ensure_ascii=False, separators=(",", ":"))
        train_code = str(row["code"] or "")
        raw_number = str(row["number"] or "").strip()

        usable_train_count += 1
        for tn in train_numbers:
            if tn not in train_rows:
                train_rows[tn] = (tn, train_code, raw_number, shape_id, stops_json)
                for seq, st_name in enumerate(stops, start=1):
                    station_rows.append((st_name, tn, seq))

    src.close()

    if len(train_rows) < MIN_INDEXED_TRAINS or len(shape_rows) < MIN_UNIQUE_SHAPES:
        dst.close()
        if output_db.exists():
            output_db.unlink()
        if output_gz.exists():
            output_gz.unlink()
        raise RuntimeError(
            f"Refusing to export incomplete rail tracks DB: "
            f"raw_trains={raw_train_count}, usable={usable_train_count}, "
            f"indexed={len(train_rows)} (min={MIN_INDEXED_TRAINS}), "
            f"unique_shapes={len(shape_rows)} (min={MIN_UNIQUE_SHAPES}), "
            f"skipped_no_route={skipped_no_route}"
        )

    dst.executemany(
        "INSERT INTO shapes (shape_id, point_count, polyline) VALUES (?, ?, ?)",
        shape_rows,
    )
    dst.executemany(
        "INSERT OR REPLACE INTO trains (train_no, train_code, raw_number, shape_id, stops_json) VALUES (?, ?, ?, ?, ?)",
        train_rows.values(),
    )
    dst.executemany(
        "INSERT OR IGNORE INTO station_trains (station_name, train_no, stop_seq) VALUES (?, ?, ?)",
        station_rows,
    )
    dst.execute(
        "CREATE INDEX idx_station_trains_station ON station_trains(station_name);"
    )

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta_rows = [
        ("schema_version", "1"),
        ("coord_system", "GCJ-02"),
        ("dp_tolerance_meters", str(DP_TOLERANCE_METERS)),
        ("generated_at", generated_at),
        ("source_upstream", "wensimehrp/chinese-railway-gtfs + RailGoApps/RailGo-Parser"),
        ("license", "CC BY 4.0"),
        ("raw_train_count", str(raw_train_count)),
        ("indexed_train_count", str(len(train_rows))),
        ("unique_shape_count", str(len(shape_rows))),
        ("total_raw_points", str(total_raw_pts)),
        ("total_simplified_points", str(total_simplified_pts)),
    ]
    dst.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)
    dst.commit()
    dst.execute("VACUUM;")
    dst.close()

    with output_db.open("rb") as f_in, gzip.open(output_gz, "wb", compresslevel=9) as f_out:
        shutil.copyfileobj(f_in, f_out)

    elapsed = time.perf_counter() - started
    db_mb = output_db.stat().st_size / 1_048_576
    gz_mb = output_gz.stat().st_size / 1_048_576
    log(
        f"done in {elapsed:.2f}s | raw_trains={raw_train_count} usable={usable_train_count} "
        f"indexed={len(train_rows)} skipped_no_route={skipped_no_route} "
        f"unique_shapes={len(shape_rows)} pts={total_raw_pts}->{total_simplified_pts} "
        f"db={db_mb:.2f}MiB gz={gz_mb:.2f}MiB"
    )
    print(
        json.dumps(
            {
                "status": "ok",
                "generatedAt": generated_at,
                "indexedTrains": len(train_rows),
                "uniqueShapes": len(shape_rows),
                "dbBytes": output_db.stat().st_size,
                "gzBytes": output_gz.stat().st_size,
                "elapsedSec": round(elapsed, 2),
            }
        )
    )


if __name__ == "__main__":
    in_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_INPUT
    export_tracks(in_path, OUTPUT_DB, OUTPUT_GZ)
