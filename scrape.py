#!/usr/bin/env -S uv run

# railgo dependency is always resolved dynamically
# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "railgo-parser @ git+https://github.com/RailGoApps/RailGo-Parser.git",
#     "regex>=2026.9.29",
# ]
# ///

import subprocess
from pathlib import Path

import railgo.config as railgo_config
import railgo.parser.pipe as railgo_pipe
from backfill_routes import backfill_railgo_sqlite
from railgo.parser.entry import launchMainPipe, resetWorks

# Prune non-essential external processors (e.g. tripapi.ccrgt.com which resets
# connections from GitHub Actions runners and causes 6h timeouts) while keeping
# stations and any upstream route processor intact.
SKIP_TRAIN_PROCESSORS = {
    "getTrainDistanceCRGT",
    "getStopDistanceAndDiagram",
    "getSpeed",
}
filtered_processors = [
    p for p in railgo_config.PIPE_TRAIN_PROCESSORS if p not in SKIP_TRAIN_PROCESSORS
]
railgo_config.PIPE_TRAIN_PROCESSORS[:] = filtered_processors
if railgo_pipe.PIPE_TRAIN_PROCESSORS is not railgo_config.PIPE_TRAIN_PROCESSORS:
    railgo_pipe.PIPE_TRAIN_PROCESSORS[:] = filtered_processors
print(f"[scrape] Active PIPE_TRAIN_PROCESSORS: {railgo_pipe.PIPE_TRAIN_PROCESSORS}", flush=True)

mongod = subprocess.Popen("railgo-mongod")
Path("export").mkdir(parents=True, exist_ok=True)

try:
    resetWorks()
    launchMainPipe()
finally:
    mongod.terminate()
    mongod.wait()

# Dual-mode safety net: keep any routes produced by upstream RailGo-Parser,
# and automatically backfill missing routes via 12306 getTrainMapLine.
backfill_railgo_sqlite(Path("export/railgo.sqlite"))
