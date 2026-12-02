"""Confronto spettrale veloce dei frame di replay: ASD e potenza per banda (strain a 4096 Hz, da disco),
nella banda 16-900 Hz che il condizionamento di wdflow lascia passare.

    docker run --rm -v /home/shared/virgo/data/o4b_replay:/frames:ro -v $PWD/check_bands.py:/app/check_bands.py:ro \
        --entrypoint python wdf-online:latest /app/check_bands.py            # H1 L1 V1 da /frames/<IFO>
    python check_bands.py H1=/dir/frames L1=/altra/dir                         # oppure directory esplicite
"""
import sys
from pathlib import Path

import numpy as np
from scipy import signal

from wdf.processes.wdfUnitOnline import FrameSource

SECONDS = 64
BANDS = [(16, 64), (64, 256), (256, 900)]            # la banda che il condizionamento lascia passare
POINTS = [20, 30, 50, 100, 200, 500, 1000, 1500]


def load(ifo, directory):
    gps = sorted(int(p.name.split("-")[-2]) for p in Path(directory).glob("*.gwf"))
    g0 = gps[-1] - SECONDS - 3                              # ultimi secondi, scartando i piu' recenti (file in scrittura)
    chan = f"{ifo}:GWOSC-4KHZ_R1_STRAIN"
    return g0, np.concatenate([FrameSource(str(Path(directory) / f"{ifo[0]}-O4b_1s-{g}-1.gwf"), chan).read(float(g), 1.0)
                               for g in range(g0, g0 + SECONDS)])


args = sys.argv[1:] or [f"{i}=/frames/{i}" for i in ("H1", "L1", "V1")]
for item in args:
    ifo, directory = item.split("=")
    g0, x = load(ifo, directory)
    f, P = signal.welch(x - x.mean(), fs=4096, nperseg=4096 * 4)
    df = f[1] - f[0]
    tot = P[(f >= 16) & (f < 900)].sum() * df
    print(f"\n{ifo}  GPS {g0}..{g0 + SECONDS}  rms(16-900 Hz) = {np.sqrt(tot):.2e}")
    print("  potenza per banda: " + "   ".join(f"{lo}-{hi} Hz: {100 * P[(f >= lo) & (f < hi)].sum() * df / tot:5.1f}%" for lo, hi in BANDS))
    sel = (f >= 16) & (f < 900)                             # righe dominanti: picchi sopra 20x la mediana locale (~1 Hz)
    med = signal.medfilt(P, 2 * int(round(20 / (f[1] - f[0]))) + 1)
    pk, _ = signal.find_peaks(np.where(sel, P / med, 0), height=20)
    top = pk[np.argsort(P[pk])[::-1][:6]]
    print("  righe dominanti:   " + ("   ".join(f"{f[k]:.2f} Hz ({100 * P[max(k - 8, 0):k + 9].sum() * df / tot:.0f}% della potenza)" for k in top) or "nessuna"))
    print("  ASD [1/sqrt(Hz)]:  " + "   ".join(f"{p} Hz: {np.sqrt(P[np.argmin(abs(f - p))]):.1e}" for p in POINTS))
