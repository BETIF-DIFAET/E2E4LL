"""Perform a simple least-squares linear fit for each completed GWF frame."""
import logging
import os
import time

import gwframe
import numpy as np

from common import worker_channels, labels, frame_paths, mark_done, post_json_lines, unix_ms_from_gps

logging.basicConfig(level=logging.INFO, format="%(asctime)s fit %(levelname)s %(message)s")
LOG = logging.getLogger(__name__)
PREFIX = os.environ.get("FIT_METRIC_PREFIX", "igwn_linear_fit")


def process_file(path, channel):
    series = gwframe.read(str(path), channel)
    values = np.ma.asarray(series.array, dtype=float)
    valid = ~np.ma.getmaskarray(values) & np.isfinite(np.ma.filled(values, np.nan))
    if valid.sum() < 3:
        LOG.warning("Not enough valid samples in %s; skipping", path.name)
        return
    x = np.arange(len(values))[valid] / float(series.sample_rate)
    y = np.asarray(values[valid], dtype=float)
    # x begins at the frame start; slope has units of input-unit per second.
    slope, intercept = np.polyfit(x, y, 1)
    rms = float(np.sqrt(np.mean((y - (slope * x + intercept)) ** 2)))
    center_gps = float(series.start) + (len(values) - 1) / (2 * float(series.sample_rate))
    timestamp = unix_ms_from_gps(center_gps)
    rows = [{
        "metric": {"__name__": f"{PREFIX}_{name}", **labels(channel), "method": "linear"},
        "values": [float(value)],
        "timestamps": [timestamp],
    } for name, value in (("slope", slope), ("intercept", intercept), ("rms", rms))]
    post_json_lines(rows)
    LOG.info("Published linear-fit parameters for %s", path.name)


def main():
    for path, channel, marker in frame_paths("fit", worker_channels("FIT_CHANNELS")):
        try:
            process_file(path, channel)
            mark_done(marker)
        except Exception:
            LOG.exception("Fit publisher failed for %s channel %s (will retry)", path, channel)
            time.sleep(1)


if __name__ == "__main__":
    main()
