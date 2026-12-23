#!/usr/bin/env -S uv run

# Fallback scraper pinned to the last known-good RailGo-Parser commit (bae3e79)
# before upstream disabled getTrainMap in 0468d34.
# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "railgo-parser @ git+https://github.com/RailGoApps/RailGo-Parser.git@bae3e79",
#     "regex>=2026.9.29",
# ]
# ///

import subprocess
from pathlib import Path

from backfill_routes import backfill_railgo_sqlite
from railgo.parser.entry import launchMainPipe, resetWorks

mongod = subprocess.Popen("railgo-mongod")
Path("export").mkdir(parents=True, exist_ok=True)

try:
    resetWorks()
    launchMainPipe()
finally:
    mongod.terminate()
    mongod.wait()

backfill_railgo_sqlite(Path("export/railgo.sqlite"))
