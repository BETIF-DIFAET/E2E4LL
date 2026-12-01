"""Shared frame polling and VictoriaMetrics JSONL ingestion helpers."""
import hashlib
import json
import logging
import os
import time
from pathlib import Path

import requests
from astropy.time import Time

LOGGER = logging.getLogger(__name__)
FRAMES_DIR = Path(os.environ.get("FRAMES_DIR", "/data/frames"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "/data/state"))
CHANNEL = os.environ.get("IGWN_CHANNEL", "L1:GDS-CALIB_STRAIN")
VM_URL = os.environ.get("VM_IMPORT_URL", "http://localhost:8428/api/v1/import")
POLL = float(os.environ.get("POLL_INTERVAL", "1"))


def unix_ms_from_gps(gps_seconds):
    """Convert GPS seconds to Unix epoch milliseconds using leap-second tables."""
    return round(float(Time(float(gps_seconds), format="gps").unix) * 1000)


def frame_paths(job):
    """Yield completed-looking GWF files, independently for each worker.

    Starter implementation: require stable file size for two polling cycles,
    then retry on any read/write error. For production use a producer-side
    atomic file rename/completion marker instead.
    """
    state_dir = STATE_DIR / job
    state_dir.mkdir(mode=0o775, parents=True, exist_ok=True)
    state_dir.chmod(0o2775)
    FRAMES_DIR.mkdir(mode=0o775, parents=True, exist_ok=True)
    FRAMES_DIR.chmod(0o2775)
    observed = {}
    while True:
        for path in sorted(FRAMES_DIR.rglob("*.gwf")):
            # State key identifies a path; frame names should be immutable.
            key = hashlib.sha256(str(path.relative_to(FRAMES_DIR)).encode()).hexdigest()
            if (state_dir / key).exists():
                continue
            try:
                current = (path.stat().st_size, path.stat().st_mtime_ns)
            except FileNotFoundError:
                continue
            if observed.get(path) == current and current[0] > 0:
                yield path, state_dir / key
            else:
                observed[path] = current
        time.sleep(POLL)


def mark_done(marker):
    marker.write_text("done\n", encoding="utf-8")


def post_json_lines(rows):
    """Rows use VM JSON lines format: metric, values, timestamps (ms)."""
    if not rows:
        return
    payload = "".join(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n" for row in rows)
    response = requests.post(VM_URL, data=payload, headers={"Content-Type": "application/json"}, timeout=30)
    response.raise_for_status()
