"""Publish the selected, rate-limited time-series samples to VictoriaMetrics."""
import logging
import math
import os
import time

import gwframe
import numpy as np

from common import worker_channels, labels, frame_paths, mark_done, post_json_lines, unix_ms_from_gps

logging.basicConfig(level=logging.INFO, format="%(asctime)s raw %(levelname)s %(message)s")
LOG = logging.getLogger(__name__)
MAX_HZ = float(os.environ.get("RAW_MAX_RATE_HZ", "64"))
METRIC = os.environ.get("RAW_METRIC_NAME", "igwn_timeseries_value")


def process_file(path, channel):
    series = gwframe.read(str(path), channel)
    sample_rate = float(series.sample_rate)
    # This is sampling, NOT anti-aliased scientific downsampling.
    stride = max(1, math.ceil(sample_rate / MAX_HZ))
    indices = np.arange(0, len(series.array), stride)
    values = np.ma.asarray(series.array, dtype=float)[indices]
    valid = ~np.ma.getmaskarray(values) & np.isfinite(np.ma.filled(values, np.nan))
    values = np.asarray(values[valid], dtype=float)
    indices = indices[valid]
    start_ms = unix_ms_from_gps(float(series.start))
    # VictoriaMetrics supports millisecond timestamps, so use <=1000 Hz.
    rows = []
    for i in range(0, len(indices), 4096):
        loc = indices[i:i + 4096]
        vals = values[i:i + 4096]
        rows.append({
            "metric": {"__name__": METRIC, **labels(channel)},
            "values": vals.tolist(),
            "timestamps": [start_ms + round(float(j) * 1000 / sample_rate) for j in loc],
        })
    post_json_lines(rows)
    LOG.info("Published %s samples from %s (source rate %.1f Hz, stride %d)",
             len(indices), path.name, sample_rate, stride)


def main():
    if not (0 < MAX_HZ <= 1000):
        raise ValueError("RAW_MAX_RATE_HZ must be in (0,1000] for millisecond timestamps")
    for path, channel, marker in frame_paths("raw", worker_channels("RAW_CHANNELS")):
        try:
            process_file(path, channel)
            mark_done(marker)
        except Exception:
            LOG.exception("Raw publisher failed for %s channel %s (will retry)", path, channel)
            time.sleep(1)


if __name__ == "__main__":
    main()
