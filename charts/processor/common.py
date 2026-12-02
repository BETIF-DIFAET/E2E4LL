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
INTERFEROMETER = os.environ.get("IGWN_INTERFEROMETER", "")
CHANNELS = json.loads(os.environ.get("IGWN_CHANNELS", json.dumps([os.environ.get("IGWN_CHANNEL", "L1:GDS-CALIB_STRAIN")])))

def worker_channels(name):
    channels = json.loads(os.environ.get(name, json.dumps(CHANNELS)))
    if not isinstance(channels, list) or any(c not in CHANNELS for c in channels):
        raise ValueError(f"Invalid {name}")
    return channels

def labels(channel):
    return {"channel": channel, "interferometer": INTERFEROMETER or channel.split(":", 1)[0]}

os.umask(0o002)
VM_URL = os.environ.get("VM_IMPORT_URL", "http://victoriametrics:8429/api/v1/import")
POLL = float(os.environ.get("POLL_INTERVAL", "1"))


def unix_ms_from_gps(gps_seconds):
    """Convert GPS seconds to Unix epoch milliseconds using leap-second tables."""
    return round(float(Time(float(gps_seconds), format="gps").unix) * 1000)


def frame_paths(job, channels):
    """Yield completed-looking GWF files, independently for each worker.

    Starter implementation: require stable file size for two polling cycles,
    then retry on any read/write error. For production use a producer-side
    atomic file rename/completion marker instead.
    """
    state_dir = STATE_DIR / job
    state_dir.mkdir(parents=True, exist_ok=True)
    FRAMES_DIR.mkdir(mode=0o775, parents=True, exist_ok=True)
    if FRAMES_DIR.stat().st_uid == os.geteuid():
        FRAMES_DIR.chmod(0o2775)
    if not channels:
        while True:
            time.sleep(POLL)
    observed = {}
    while True:
        paths = sorted(FRAMES_DIR.rglob("*.gwf"))
        observed = {p: observed[p] for p in paths if p in observed}
        for path in paths:
            # State key identifies a path; frame names should be immutable.
            key = hashlib.sha256(str(path.relative_to(FRAMES_DIR)).encode()).hexdigest()
            markers = [(channel, state_dir / (key + "-" + hashlib.sha256(channel.encode()).hexdigest())) for channel in channels]
            if all(marker.exists() for _, marker in markers):
                continue
            try:
                current = (path.stat().st_size, path.stat().st_mtime_ns)
            except FileNotFoundError:
                continue
            if observed.get(path) == current and current[0] > 0:
                for channel, marker in markers:
                    if not marker.exists():
                        yield path, channel, marker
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
