"""Parti comuni di `live_strain.py` e `ar_whiten.py`: configurazione, uscita dei dati (Emitter), lettura dei frame da 1 s
scritti da `igwn-connect` e condizionamento come nell'online worker di wdflow.

La configurazione si da' con variabili d'ambiente (il docker usa quelle) o con le opzioni della riga di comando,
che hanno la precedenza (vedi `add_arguments`).
"""
import argparse
import json
import os
import re
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import numpy as np

import wdf  # noqa: F401  il pacchetto installato nell'ambiente (master di elenacuoco)
from wdf.config.Parameters import load_config
from wdf.processes.BandPassDownSampling import BandPassDownSampling
from wdf.processes.noise_model import NoiseModelSettings
from wdf.processes.wdfUnitOnline import FrameSource, wdfUnitOnline

SAMPLING = 4096                  # Hz dei frame GWOSC 4 kHz
GPS_TO_UNIX = 315964782          # 1980-01-06 + 18 s bisestili (vale dal 2017)
# Il live usa la catena della ricerca offline: band-pass a fase zero e whitening `zerophase` (TruncatedWhitening di
# `ZeroPhaseDuration` s) a latenza fissa, come `wdfUnitOnline` in WhiteningMode "zerophase". Niente override.
# Scelte per rivelatore sopra a config.toml. V1: ARorder e learn della campagna O4b (wdf_search.toml).
IFO_DEFAULTS = {"V1": {"ARorder": 16000, "learn": 600}}


def add_arguments(parser):
    """Opzioni comuni; il default di ciascuna e' la variabile d'ambiente indicata."""
    env = os.environ.get
    parser.add_argument("--ifo", default=env("IFO", "H1"), choices=["H1", "L1", "V1"], help="rivelatore [IFO]")
    parser.add_argument("--frames", default=env("FRAMES_DIR"),
                        help="cartella dei frame da 1 s di igwn-connect [FRAMES_DIR; default /home/shared/virgo/data/o4b_replay/<IFO>]")
    parser.add_argument("--config", default=env("WDF_CONFIG", "~/projects/wdf-offline/code/config.toml"),
                        help="config.toml della ricerca offline [WDF_CONFIG]")
    parser.add_argument("--overrides", default=env("WDF_OVERRIDES", "{}"),
                        help='chiavi di config sostituite, JSON, es. \'{"ARorder": 500, "learn": 120}\' [WDF_OVERRIDES]')
    parser.add_argument("--start-at", default=env("START_AT", "latest"), choices=["latest", "first"],
                        help="da dove cominciare: frame piu' recente (live) o piu' vecchio [START_AT]")
    parser.add_argument("--wait", type=float, default=float(env("WAIT_S", 120)),
                        help="fine dopo tanti s senza frame nuovi [WAIT_S]")
    parser.add_argument("--emit", default=env("EMIT", "jsonl"), help="uscita: jsonl, influx, stdout (separati da virgola) [EMIT]")
    parser.add_argument("--emit-dir", default=env("EMIT_DIR", "emit"), help="cartella dei file jsonl [EMIT_DIR]")
    parser.add_argument("--emit-sub", type=int, default=int(env("EMIT_SUB", 16)),
                        help="punti al secondo dell'inviluppo di `trace` [EMIT_SUB]")
    parser.add_argument("--plot-dir", default=env("PLOT_DIR"), help="se dato, salva qui figure PNG [PLOT_DIR]")
    return parser


def setup(args):
    """Parametri risolti di wdflow, impostazioni del noise model, Emitter."""
    ifo = args.ifo
    config = Path(args.config).expanduser()
    if not config.is_file():
        raise SystemExit(f"config non leggibile: {config} (--config / WDF_CONFIG)")
    with open(config, "rb") as fh:
        cfg = tomllib.load(fh)
    channel = f"{ifo}:GWOSC-4KHZ_R1_STRAIN"
    given = {k: v for k, v in cfg["wdf"].items() if k != "detectors"}
    given.update(cfg["wdf"].get("detectors", {}).get(ifo, {}))
    given.update(itf=ifo, channel=channel, sampling=SAMPLING,
                 **{**IFO_DEFAULTS.get(ifo, {}), **json.loads(args.overrides)})
    path = Path(tempfile.mkdtemp()) / "wdf_live.json"
    path.write_text(json.dumps(given))
    par = wdfUnitOnline(load_config(path)).par           # parametri risolti (resampling, ARFitContext, Latency_s, ...)
    ds = BandPassDownSampling(par)
    held = {}                                            # HoldOutsideBand come nel worker online "zerophase"
    if par.HoldOutsideBand:
        from wdf.processes.wdfUnitDSWorker import DEFAULT_PASSBAND_LEVEL_DB
        from wdf.processes.zero_phase_whitening import DEFAULT_BAND_BLEND_HZ
        held = dict(band=ds.passband(float(getattr(par, "PassbandLevel", DEFAULT_PASSBAND_LEVEL_DB))),
                    blend=float(getattr(par, "BandEdgeBlend", DEFAULT_BAND_BLEND_HZ)))
    frames = Path(args.frames or f"/home/shared/virgo/data/o4b_replay/{ifo}")
    run = SimpleNamespace(
        ifo=ifo, par=par, held=held, rate=float(par.resampling), frames=frames, channel=channel,
        dq_channel=f"{ifo}:GWOSC-4KHZ_R1_DQMASK",
        inj_channel=f"{ifo}:GWOSC-4KHZ_R1_INJMASK",      # facoltativo: se il frame non lo ha, si ignora
        noise=NoiseModelSettings.from_parameters(par),   # bit delle maschere DQ/iniezioni, regola dei transienti
        start_at=args.start_at, timeout_s=args.wait, poll_s=0.2, gap_s=3.0,
        plot_dir=Path(args.plot_dir) if args.plot_dir else None,
        emitter=Emitter([k for k in args.emit.split(",") if k], args.emit_dir, {"ifo": ifo}, sub=args.emit_sub))
    if run.plot_dir:
        run.plot_dir.mkdir(parents=True, exist_ok=True)
    print(f"{ifo}: {SAMPLING} -> {run.rate:g} Hz, passa-alto {par.LowFrequencyCut:g} Hz ({par.BandPassFilter}, "
          f"{par.BandPassPhase} phase), whitening {par.WhiteningMode} {par.ZeroPhaseDuration:g} s, ARorder {par.ARorder}, "
          f"learn {par.learn} s, ARFitContext {par.ARFitContext} s; latenza {par.Latency_s:g} s (band-pass "
          f"{par.BandPassLookahead_s:g} + whitening {par.WhiteningLookahead_s:g}); frame in {frames}", flush=True)
    return run


# --- uscita dei dati: UN solo punto da cambiare per Grafana -------------------------------------------------------
class Emitter:
    """Gli script chiamano `emit(...)` / `trace(...)`; l'Emitter li manda a
      "jsonl"  : un file <misura>.jsonl per misura in `out_dir`;
      "stdout" : una riga JSON per punto;
      "influx" : InfluxDB 2.x, line protocol su INFLUX_URL (+ INFLUX_ORG, INFLUX_BUCKET, INFLUX_TOKEN), da cui legge Grafana.
    Il tempo e' GPS + 315964782 s (epoch Unix): nel replay il GPS e' l'orologio di replay (= ora), quindi l'asse
    temporale di Grafana e' quello reale."""

    def __init__(self, kinds, out_dir, tags, sub=16, batch=500):
        self.kinds, self.tags, self.out_dir, self.sub, self.batch = list(kinds), dict(tags), Path(out_dir), sub, batch
        self._files, self._lines, self._warned = {}, [], set()
        if "jsonl" in self.kinds:
            self.out_dir.mkdir(parents=True, exist_ok=True)
        if "influx" in self.kinds:
            url = os.environ["INFLUX_URL"].rstrip("/")
            self.write_url = (f"{url}/api/v2/write?org={os.environ.get('INFLUX_ORG', '')}"
                              f"&bucket={os.environ.get('INFLUX_BUCKET', 'wdf')}&precision=ns")
            self.token = os.environ.get("INFLUX_TOKEN", "")

    def emit(self, measurement, gps, tags=None, **fields):
        """Un punto: `fields` numeri (o bool) al tempo GPS `gps`; i tag (ifo) sono quelli dell'Emitter,
        piu' gli eventuali `tags` del punto (ad es. la frequenza di una banda dello spettro)."""
        t = float(gps) + GPS_TO_UNIX
        all_tags = {**self.tags, **(tags or {})}
        fields = {k: float(v) for k, v in fields.items() if v is not None and np.isfinite(float(v))}
        if not fields:
            return
        if "jsonl" in self.kinds:
            f = self._files.get(measurement) or self._files.setdefault(
                measurement, open(self.out_dir / f"{measurement}.jsonl", "a"))
            f.write(json.dumps({"t": t, "gps": float(gps), **all_tags, **fields}) + "\n")
            f.flush()
        if "stdout" in self.kinds:
            print(json.dumps({"m": measurement, "t": t, **all_tags, **fields}), flush=True)
        if "influx" in self.kinds:
            tags = "".join(f",{k}={v}" for k, v in all_tags.items())
            values = ",".join(f"{k}={v!r}" for k, v in fields.items())
            self._lines.append(f"{measurement}{tags} {values} {int(round(t * 1e6)) * 1000}")
            if len(self._lines) >= self.batch:
                self.flush()

    def trace(self, measurement, gps0, x, sub=None):
        """Un secondo di serie temporale come inviluppo: `sub` punti con min, max, rms di ogni sotto-intervallo
        (a 2048 Hz si manda l'inviluppo, non ogni campione)."""
        sub = sub or self.sub
        for k, seg in enumerate(np.array_split(np.asarray(x, float), sub)):
            if seg.size:
                self.emit(measurement, gps0 + k / sub, min=seg.min(), max=seg.max(), rms=float(np.sqrt(np.mean(seg ** 2))))

    def series(self, measurement, gps0, x, field="s"):
        """Un secondo di serie temporale: ogni campione di `x`, a gps0 + k / len(x)."""
        x = np.asarray(x, float)
        for k, v in enumerate(x):
            self.emit(measurement, gps0 + k / x.size, **{field: v})

    def flush(self):
        if not self._lines:
            return
        body, self._lines = "\n".join(self._lines).encode(), []
        request = urllib.request.Request(self.write_url, body, {"Authorization": f"Token {self.token}"})
        try:
            urllib.request.urlopen(request, timeout=2).read()
        except Exception as error:                          # Grafana/Influx giu': il live non si ferma
            if str(error) not in self._warned:
                self._warned.add(str(error))
                print(f"emit influx: {error}", flush=True)

    def close(self):
        self.flush()
        for f in self._files.values():
            f.close()


# --- frame da 1 s di igwn-connect ---------------------------------------------------------------------------------
class FrameDirSource:
    """Cartella di frame da 1 s scritti da `igwn-connect` (anche in riempimento), letti con
    `wdf.processes.wdfUnitOnline.FrameSource` (p4TSA): `H-O4b_1s-<GPS>-1.gwf` con STRAIN, DQMASK (e INJMASK).

    Ha il contratto delle sorgenti del worker online, `read(start, seconds) -> samples` e EOFError se i dati
    non ci sono, ma aspetta i frame che non sono ancora arrivati: `poll_s` tra due controlli, un buco dopo
    `gap_s` se ne esistono di successivi, la fine dopo `timeout_s` senza frame nuovi."""

    _RE = re.compile(r"-(\d+)-1\.gwf$")                  # i .tmp di igwn-connect (scrittura atomica) non combaciano

    def __init__(self, run):
        self.out, self.channel, self.start_at = run.frames, run.channel, run.start_at
        self.poll_s, self.timeout_s, self.gap_s = run.poll_s, run.timeout_s, run.gap_s
        self._progress, self._missing = time.time(), set()

    def gps_list(self):
        return sorted(int(m.group(1)) for p in self.out.glob("*.gwf") if (m := self._RE.search(p.name)))

    def next_after(self, gps):
        later = [g for g in self.gps_list() if g > gps]
        return later[0] if later else None

    def first_gps(self):
        """Dove cominciare: il frame piu' recente ("latest", come un live) o il piu' vecchio ("first");
        aspetta che ne arrivi uno (fino a `timeout_s`)."""
        t0 = time.time()
        while True:
            have = self.gps_list()
            if have:
                return have[-1] if self.start_at == "latest" else have[0]
            if time.time() - t0 > self.timeout_s:
                raise EOFError(f"nessun frame in {self.out} dopo {self.timeout_s:g} s")
            time.sleep(self.poll_s)

    def _wait(self, gps):
        missing_since = None
        while True:
            p = next(self.out.glob(f"*-{gps}-1.gwf"), None)
            if p is not None:
                self._progress = time.time()
                return p
            if self.next_after(gps) is not None:             # buco: aspetta gap_s, poi arrenditi
                missing_since = missing_since or time.time()
                if time.time() - missing_since > self.gap_s:
                    raise EOFError(f"manca il frame {gps}")
            elif time.time() - self._progress > self.timeout_s:
                raise EOFError(f"nessun frame nuovo da {self.timeout_s:g} s (atteso {gps})")
            time.sleep(self.poll_s)

    def read(self, start, seconds):
        g0, n = int(round(start)), int(round(seconds))
        return np.concatenate([FrameSource(str(self._wait(g)), self.channel).read(float(g), 1.0)
                               for g in range(g0, g0 + n)])

    def mask(self, gps, channel):
        """Valore (AND di tutti i campioni) della maschera `channel` nel secondo `gps`; -1 se il frame non la contiene."""
        try:
            v = np.asarray(FrameSource(str(self._wait(gps)), channel).read(float(gps), 1.0))
            return int(np.bitwise_and.reduce(np.rint(v).astype(np.int64))) if v.size and np.isfinite(v).all() else 0
        except EOFError:
            if channel not in self._missing:
                self._missing.add(channel)
                print(f"canale {channel} assente nei frame: maschera ignorata", flush=True)
            return -1


def second_quality(src, run, gps):
    """(buono, dq, inj) del secondo: tutti i bit `NoiseDQBits` di DQMASK e `NoiseInjectionBits` di INJMASK
    (come `noise_model.good_seconds`); una maschera assente non esclude il secondo."""
    dq, inj = src.mask(gps, run.dq_channel), src.mask(gps, run.inj_channel)
    ok_dq = dq < 0 or (dq & int(run.noise.dq_bits)) == int(run.noise.dq_bits)
    ok_inj = inj < 0 or (inj & int(run.noise.injection_bits)) == int(run.noise.injection_bits)
    return ok_dq and ok_inj, dq, inj


def conditioned_blocks(src, run, on_skip=None):
    """Genera (gps, raw, y, y_start, restarted, dq, inj) per ogni secondo buono: `raw` e' lo strain, `y` il flusso
    condizionato come nell'online worker (`BandPassDownSampling` con la fase di config: a fase zero un blocco esce con
    `Latency_s` di ritardo, quindi `y_start` e' piu' vecchio di `gps`).
    Un secondo con NaN, maschere DQ/iniezioni non buone o un buco di frame fa ripartire il filtro da zero e
    `restarted` e' True sul primo blocco dopo; `on_skip(gps, motivo, dq, inj)` e' chiamata per i secondi scartati."""
    ds, restarted = BandPassDownSampling(run.par), True
    t = src.first_gps()
    while True:
        try:
            raw = src.read(t, 1.0)
        except EOFError as error:
            nxt = src.next_after(t)
            if nxt is None:
                print(f"fine: {error}", flush=True)
                return
            print(f"buco: mancano {t}..{nxt - 1}", flush=True)
            t, ds, restarted = nxt, BandPassDownSampling(run.par), True
            continue
        good, dq, inj = second_quality(src, run, t)
        finite = bool(np.isfinite(raw).all())
        if not (finite and good):
            reason = "NaN" if not finite else "DQ/iniezioni"
            print(f"secondo {t} scartato ({reason}, DQMASK {dq}, INJMASK {inj})", flush=True)
            if on_skip:
                on_skip(t, reason, dq, inj)
            t, ds, restarted = t + 1, BandPassDownSampling(run.par), True
            continue
        y, y_start = wdfUnitOnline._band_pass(ds, raw, float(t))     # fase zero: None finche' arriva il futuro
        if y is not None:
            yield t, raw, np.asarray(y), float(y_start), restarted, dq, inj
            restarted = False
        t += 1
