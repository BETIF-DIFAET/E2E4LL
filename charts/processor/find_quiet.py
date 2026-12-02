"""Cerca nei frame O4b (file da 4096 s) i tratti in cui il fit AR viene bene, per scegliere START/END del replay.

Per ogni finestra candidata di --window-s secondi (dentro un segmento contiguo del rivelatore) condiziona i dati come il live
(band-pass a fase zero di wdflow), applica la regola dei transienti (`transient_seconds`, la stessa di ar_whiten.py) piu'
DQMASK/INJMASK, e misura:
  * secondi transienti totali nella finestra
  * il blocco del PRIMO fit [START + ARFitContext, + learn)  (V1: 600 s) e quello di ogni rifit (+ --refit-s): puliti?
Con --fit fa anche il fit AR sul primo blocco del candidato migliore e riporta std(whitenato) (deve essere ~1).

    python find_quiet.py --ifo V1 --data /home/shared/virgo/data/public-O4b/V1 --window-s 10800 --n 40
    python find_quiet.py --ifo V1 --data ... --fit              # + fit AR (V1 ~12 min) sul migliore

Stampa i migliori candidati con la riga pronta: START=<gps> END=<gps> docker/wdf.sh up
Usa le stesse opzioni di wdf_live (--config / WDF_CONFIG, --overrides) per parametri e regola dei transienti.
"""
import argparse
import re
import time
from pathlib import Path

import numpy as np
from scipy.signal import fftconvolve

import wdf_live
from wdf.processes.BandPassDownSampling import BandPassDownSampling
from wdf.processes.noise_model import transient_seconds
from wdf.processes.wdfUnitOnline import FrameSource, LookaheadWhitening, fit_autoregressive, wdfUnitOnline

RE = re.compile(r"-(\d{9,10})-(\d+)\.gwf$")


def segments(data):
    """Segmenti contigui dai nomi dei file: ([(inizio, fine)], {inizio_file: percorso})."""
    files = {}
    for p in Path(data).rglob("*.gwf"):
        m = RE.search(p.name)
        if m and p.stat().st_size > 0:
            files[int(m[1])] = (p, int(m[2]))
    segs = []
    for t0 in sorted(files):
        t1 = t0 + files[t0][1]
        if segs and t0 <= segs[-1][1]:
            segs[-1][1] = max(segs[-1][1], t1)
        else:
            segs.append([t0, t1])
    return segs, files


class Reader:
    def __init__(self, files, channel, dq, inj):
        self.starts, self.files, self.channel, self.dq, self.inj = sorted(files), files, channel, dq, inj

    def _chunks(self, g0, n):
        """(file, inizio, secondi) per leggere [g0, g0+n) senza attraversare file."""
        g = g0
        while g < g0 + n:
            f0 = max(s for s in self.starts if s <= g)
            path, dur = self.files[f0]
            m = min(g0 + n, f0 + dur) - g
            yield path, g, m
            g += m

    def read(self, channel, g0, n):
        return np.concatenate([FrameSource(str(p), channel).read(float(g), float(m)) for p, g, m in self._chunks(g0, n)])

    def good_seconds(self, g0, n, bits_dq, bits_inj):
        """Maschera booleana per secondo: tutti i bit richiesti di DQMASK/INJMASK sono 1 (maschera assente: buono)."""
        ok = np.ones(n, bool)
        for channel, bits in ((self.dq, bits_dq), (self.inj, bits_inj)):
            try:
                v = np.rint(self.read(channel, g0, n)).astype(np.int64)
            except Exception:
                continue
            v = v[: (v.size // n) * n].reshape(n, -1)
            ok &= (np.bitwise_and.reduce(v, axis=1) & bits) == bits
        return ok


def condition(reader, run, g0, n):
    """Flusso condizionato come ar_whiten (secondo per secondo, fase zero: il filtro ha latenza). Ritorna (y, y_start, finito)."""
    ds, out, t_start, step = BandPassDownSampling(run.par), [], None, 32     # blocchi da 32 s: leggere secondo per secondo e' lentissimo
    for g in range(g0, g0 + n, step):
        m = min(step, g0 + n - g)
        y, ys = wdfUnitOnline._band_pass(ds, reader.read(reader.channel, g, m), float(g))
        if y is not None:
            t_start = ys if t_start is None else t_start
            out.append(np.asarray(y, float))
    return np.concatenate(out), t_start


def evaluate(reader, run, g0, window_s, refit_s):
    par, rate = run.par, run.rate
    ctx, learn = int(par.ARFitContext), int(par.learn)
    tail = int(np.ceil(2 * par.len))
    y, y0 = condition(reader, run, g0, window_s)
    loud, _, _ = transient_seconds(y, y0, rate, run.noise)
    bits_dq, bits_inj = int(run.noise.dq_bits), int(run.noise.injection_bits)
    bad = np.flatnonzero(~reader.good_seconds(g0, window_s, bits_dq, bits_inj)) + g0
    loud = np.union1d(np.round(loud), bad)
    # blocchi di fit: il primo a START + ctx, poi uno ogni refit_s (il fit usa [t + ctx, t + ctx + learn), con tail dopo)
    blocks, t = [], g0 + ctx
    while t + learn + tail <= g0 + window_s:
        blocks.append((t, int(((loud >= t) & (loud < t + learn)).sum())))
        t += refit_s
    return dict(g0=g0, loud=loud, blocks=blocks, y=y, y0=y0)


def main():
    p = wdf_live.add_arguments(argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter))
    p.add_argument("--data", required=True, help="cartella dei file da 4096 s (public-O4b/<IFO>)")
    p.add_argument("--window-s", type=float, default=10800, help="durata del replay da cercare [s] (default 3 h: fit + un rifit + margine)")
    p.add_argument("--refit-s", type=float, default=7200)
    p.add_argument("--n", type=int, default=30, help="numero massimo di finestre candidate da valutare")
    p.add_argument("--step-s", type=float, default=3600, help="passo tra finestre candidate nello stesso segmento")
    p.add_argument("--fit", action="store_true", help="fit AR sul primo blocco del migliore e std del whitenato")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args()
    run = wdf_live.setup(args)
    window = int(args.window_s)
    segs, files = segments(args.data)
    long = [s for s in segs if s[1] - s[0] >= window]
    print(f"{len(segs)} segmenti contigui, {len(long)} lunghi almeno {window} s "
          f"(il piu' lungo: {max(s[1] - s[0] for s in segs) if segs else 0} s)", flush=True)
    cand = [(a, g) for a, b in long for g in range(int(a), int(b) - window + 1, int(args.step_s))]
    if not cand:
        raise SystemExit("nessun segmento abbastanza lungo: riduci --window-s")
    rng = np.random.default_rng(args.seed)
    if len(cand) > args.n:
        cand = [cand[i] for i in sorted(rng.choice(len(cand), args.n, replace=False))]
    reader = Reader(files, run.channel, run.dq_channel, run.inj_channel)
    reader.channel = run.channel
    ctx, learn = int(run.par.ARFitContext), int(run.par.learn)
    print(f"{len(cand)} finestre candidate da {window} s; ARFitContext {ctx} s, learn {learn} s, rifit ogni {args.refit_s:g} s\n", flush=True)

    results = []
    for k, (_, g0) in enumerate(cand, 1):
        t0 = time.time()
        r = evaluate(reader, run, g0, window, args.refit_s)
        nblk = [b[1] for b in r["blocks"]]
        r["score"] = (max(nblk) if nblk else 99999, len(r["loud"]))      # prima i blocchi di fit, poi i transienti totali
        results.append(r)
        print(f"[{k}/{len(cand)}] GPS {g0}: transienti {len(r['loud'])} s, secondi sporchi nei blocchi di fit {nblk} "
              f"({time.time() - t0:.0f} s)", flush=True)

    results.sort(key=lambda r: r["score"])
    print("\n=== migliori candidati (blocchi di fit tutti puliti, pochi transienti) ===")
    for r in results[:5]:
        g0 = r["g0"]
        ok = all(b[1] == 0 for b in r["blocks"])
        print(f"GPS {g0}..{g0 + window}  {'TUTTI I BLOCCHI DI FIT PULITI' if ok else 'blocchi sporchi'}  "
              f"transienti totali {len(r['loud'])}  blocchi {[(int(t), n) for t, n in r['blocks']]}")
        print(f"   START={g0} END={g0 + window} docker/wdf.sh up")
    if args.fit and results:
        r = results[0]
        t_fit, rate = r["blocks"][0][0], run.rate
        i0 = int(round((t_fit - r["y0"]) * rate))
        yf = r["y"][i0: i0 + int(round(learn * rate))]
        print(f"\nfit AR({int(run.par.ARorder)}) su GPS {t_fit}..{t_fit + learn} ...", flush=True)
        t = time.time()
        ar = fit_autoregressive(yf, float(t_fit), rate, int(run.par.ARorder))
        filt = LookaheadWhitening(ar, run.par.ZeroPhaseDuration, rate, t_fit + learn, run.held)
        std = float((fftconvolve(yf, filt.taps, mode="valid") / filt.sigma).std())
        print(f"fit in {time.time() - t:.0f} s: std(whitenato) = {std:.3f} (1 = bianco; accettabile 1 +- 0.15)")


if __name__ == "__main__":
    main()
