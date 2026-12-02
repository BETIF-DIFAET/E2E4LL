"""Fit AR e whitening in tempo reale (un rivelatore), come l'online worker di wdflow in WhiteningMode "zerophase".

Parte dallo stesso flusso condizionato di `live_strain.py` (band-pass Butterworth a fase zero + decimazione, da config.toml
della ricerca offline) e segue la ricerca offline:

1. buffer di ARFitContext + learn secondi condizionati, contigui e con maschere DQ/iniezioni buone;
2. QUIET RULE (`noise.transient_ratio`): se nei `learn` s da fittare c'e' un secondo transiente (potenza in una banda
   d'ottava > transient_ratio x mediana), il blocco si scarta e si aspetta il primo tratto pulito successivo;
3. fit AR (Burg, p4TSA) sui `learn` s, dopo aver tolto i ARFitContext s di assestamento del filtro;
4. whitening a fase zero dei dati nuovi: `TruncatedWhitening` di ZeroPhaseDuration s costruito su quel modello
   (`LookaheadWhitening` di wdfUnitOnline), che legge K = ZeroPhaseDuration/2 s nel futuro: ogni campione whitenato esce
   con latenza fissa `Latency_s` (band-pass + whitening) dopo il dato.

Emette (vedi `Emitter` in wdf_live.py; i tempi sono quelli del DATO, non dell'emissione):
  ar_model       sigma (modello AR), whiten_sigma (scala del filtro), order, fit_seconds, std_ratio (std del blocco
                 whitenato, 1 = bianco), fit_start, latency_s
  whitened       inviluppo min/max/rms dello strain whitenato in unita' di sigma (rms ~ 1)
  whiten_check   ogni --test-block-s: var_ratio = varianza del whitenato (1 = il modello descrive ancora il rumore), std_raw
  asd            ogni blocco, per --asd-bands bande log-spaziate (tag f): data, model (ASD dei dati e del modello AR),
                 white (PSD whitenata / attesa)
Dopo un riavvio del filtro (buco, NaN, DQ cattivo) il modello resta lo stesso: si scartano ARFitContext s di assestamento.

RIFIT PERIODICO (--refit-s, default 2 h, in tempo dei dati): il fit gira in un processo figlio, cosi' l'analisi non si ferma.
Si prova la finestra piu' recente; se la quiet rule la scarta o il fit non e' buono (std del whitenato fuori da 1 +- --refit-tol),
si prova poco PRIMA (finestre piu' vecchie di --refit-before s) e poi poco DOPO (si riprova ogni --refit-retry-s, fino a
--refit-span-s). Se non riesce, SI TIENE IL FIT VECCHIO e il flag diventa <flag>-refit-fallito fino al prossimo successo.
Se il fit iniziale era a quiet rule fallita, il primo rifit e' dopo --refit-bad-s. Emette `refit` (ok, shift, ...).

    python ar_whiten.py --ifo H1 --frames /home/shared/virgo/data/o4b_replay/H1 --emit jsonl --emit-dir emit/H1
"""
import argparse
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np
from scipy import signal
from scipy.signal import fftconvolve

import wdf_live
from wdf.processes.noise_model import transient_seconds
from wdf.processes.wdfUnitOnline import LookaheadWhitening, fit_autoregressive
from wdf.processes.zero_phase_whitening import prediction_error_polynomial


def quiet_loud(y_all, t0, rate, noise, t_fit, learn):
    """Secondi transienti (quiet rule) dentro il blocco da fittare [t_fit, t_fit + learn), guardando anche contesto e margine."""
    loud, _, _ = transient_seconds(y_all, t0, rate, noise)
    return loud[(loud >= t_fit) & (loud < t_fit + learn)]


def _refit_job(cands, rate, order, zp, held, tol):
    """Processo figlio: prova i candidati nell'ordine e restituisce il primo fit buono (std del whitenato = 1 +- tol)."""
    log = []
    for c in cands:
        t_s = time.time()
        try:
            ar = fit_autoregressive(c["y"], c["t_fit"], rate, order)
            filt = LookaheadWhitening(ar, zp, rate, c["t_fit"] + c["y"].size / rate, held)
            std = float((fftconvolve(c["y"], filt.taps, mode="valid") / filt.sigma).std())
            if not np.isfinite(std) or abs(std - 1.0) > tol:
                log.append(f"finestra spostata di {c['shift']:g} s: std(whitenato) = {std:.3f}, fuori da 1 +- {tol:g}")
                continue
            return dict(ok=True, ar=np.asarray(ar), t_fit=c["t_fit"], n=c["y"].size, shift=c["shift"], std=std,
                        fit_s=time.time() - t_s, log=log)
        except Exception as e:                                  # fit fallito: si prova la finestra successiva
            log.append(f"finestra spostata di {c['shift']:g} s: {type(e).__name__}: {e}")
    return dict(ok=False, log=log)


class Refitter:
    """Rifit periodico del modello AR (vedi docstring del modulo). `poll(hist)` va chiamata a ogni secondo di dati nuovi;
    ritorna il dizionario del nuovo fit (ar, t_fit, n, shift, std, fit_s) quando ne arriva uno buono, altrimenti None.
    `hist` = lista di (inizio, campioni) di secondi condizionati contigui, i piu' recenti in coda."""

    def __init__(self, args, run, n_need, ctx, learn, first_end, quiet_ok, emitter):
        par = run.par
        self.refit_s, self.retry_s, self.span_s, self.bad_s, self.tol = (args.refit_s, args.refit_retry_s, args.refit_span_s,
                                                                         args.refit_bad_s, args.refit_tol)
        self.before = sorted(int(float(s)) for s in str(args.refit_before).split(",") if s.strip())
        self.run, self.rate, self.order, self.zp, self.held = run, run.rate, int(par.ARorder), par.ZeroPhaseDuration, run.held
        self.n_need, self.ctx, self.learn, self.emitter = n_need, ctx, learn, emitter
        self.hist_len = n_need + (max(self.before) if self.before else 0) + 2
        self.quiet_ok, self.failed = quiet_ok, False
        self.next_t = first_end + (self.refit_s if quiet_ok else min(self.refit_s, self.bad_s))
        self.pending, self.future = None, None
        self.pool = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("fork")) if self.refit_s > 0 else None
        self.n_ok = self.n_fail = 0

    def candidates(self, hist, shifts):
        out, rate = [], self.rate
        i0, i1 = int(round(self.ctx * rate)), int(round((self.ctx + self.learn) * rate))
        for s in shifts:
            if len(hist) < self.n_need + s:
                continue
            win = hist[len(hist) - self.n_need - s: len(hist) - s]
            y_all, t0 = np.concatenate([y for _, y in win]), win[0][0]
            t_fit = t0 + self.ctx
            loud = quiet_loud(y_all, t0, rate, self.run.noise, t_fit, self.learn)
            if loud.size:
                print(f"rifit: finestra spostata di {s} s scartata (quiet rule: {loud.size} secondi transienti, "
                      f"GPS {loud[0]:.0f}..{loud[-1]:.0f})", flush=True)
                continue
            out.append(dict(shift=s, t_fit=t_fit, y=y_all[i0:i1].copy()))
        return out

    def _finish(self, t_now, ok, **kw):
        """Chiude il tentativo corrente: ok -> si programma il prossimo rifit; non ok -> si tiene il fit vecchio."""
        start = self.pending["start"]
        self.n_ok += ok
        self.n_fail += not ok
        self.failed = not ok
        self.pending = None
        self.next_t = start + (self.refit_s if (ok or self.quiet_ok) else min(self.refit_s, self.bad_s))
        self.next_t = max(self.next_t, t_now + 1.0)
        self.emitter.emit("refit", t_now, ok=float(ok), tries=float(kw.get("tries", 0)), shift=float(kw.get("shift", 0)),
                          std_ratio=float(kw.get("std", 0.0)), fit_seconds=float(kw.get("fit_s", 0.0)))

    def poll(self, hist):
        if self.pool is None or not hist:
            return None
        t_now = hist[-1][0] + hist[-1][1].size / self.rate
        if self.future is not None:
            if not self.future.done():
                return None
            try:
                res = self.future.result()
            except Exception as e:
                res = dict(ok=False, log=[f"processo di fit: {type(e).__name__}: {e}"])
            self.future = None
            for line in res["log"]:
                print("rifit:", line, flush=True)
            if res["ok"]:
                print(f"rifit RIUSCITO (finestra spostata di {res['shift']:g} s, fit {res['fit_s']:.1f} s, "
                      f"std(whitenato) {res['std']:.3f}): nuovo modello da GPS {res['t_fit']:.0f}", flush=True)
                tries = self.pending["tries"] + 1
                self._finish(t_now, True, tries=tries, shift=res["shift"], std=res["std"], fit_s=res["fit_s"])
                self.quiet_ok = True
                return res
            self.pending["tries"] += 1
            self.pending["last"] = t_now
            return None
        if self.pending is None and t_now >= self.next_t:
            self.pending = dict(start=self.next_t, last=-1e18, tries=0)
            print(f"rifit programmato (tempo dati {t_now:.0f}): provo la finestra piu' recente, poi poco prima", flush=True)
        if self.pending is None or t_now - self.pending["last"] < self.retry_s:
            return None
        if t_now - self.pending["start"] > self.span_s:
            print(f"rifit FALLITO dopo {self.pending['tries']} tentativi in {self.span_s:g} s: TENGO IL FIT VECCHIO", flush=True)
            self._finish(t_now, False, tries=self.pending["tries"])
            return None
        self.pending["last"] = t_now
        shifts = [0] + (self.before if self.pending["tries"] == 0 else [])    # prima: finestra recente e finestre piu' vecchie; poi: solo la piu' recente, piu' tardi
        cands = self.candidates(hist, shifts)
        if not cands:
            self.pending["tries"] += 1
            print(f"rifit: nessuna finestra pulita al tentativo {self.pending['tries']}: riprovo tra {self.retry_s:g} s", flush=True)
            return None
        self.future = self.pool.submit(_refit_job, cands, self.rate, self.order, self.zp, self.held, self.tol)
        return None

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)


def main():
    parser = wdf_live.add_arguments(argparse.ArgumentParser(description=__doc__,
                                                            formatter_class=argparse.RawDescriptionHelpFormatter))
    parser.add_argument("--test-block-s", type=int, default=int(os.environ.get("TEST_BLOCK_S", 32)),
                        help="dati nuovi: secondi per blocco verificato [TEST_BLOCK_S]")
    parser.add_argument("--asd-bands", type=int, default=int(os.environ.get("ASD_BANDS", 256)),
                        help="bande log-spaziate dello spettro emesso ogni blocco (0 = non emettere) [ASD_BANDS]")
    parser.add_argument("--quiet-retries", type=int, default=int(os.environ.get("QUIET_RETRIES", 0)),
                        help="tentativi di trovare un tratto pulito prima di fittare comunque (0 = fitta subito, con flag) [QUIET_RETRIES]")
    parser.add_argument("--refit-s", type=float, default=float(os.environ.get("REFIT_S", 7200)),
                        help="rifit del modello AR ogni tanti secondi di dati (0 = mai) [REFIT_S]")
    parser.add_argument("--refit-retry-s", type=float, default=float(os.environ.get("REFIT_RETRY_S", 60)),
                        help="se il rifit non riesce, riprova (poco dopo) ogni tanti secondi [REFIT_RETRY_S]")
    parser.add_argument("--refit-span-s", type=float, default=float(os.environ.get("REFIT_SPAN_S", 900)),
                        help="si rinuncia (si tiene il fit vecchio) dopo tanti secondi di tentativi [REFIT_SPAN_S]")
    parser.add_argument("--refit-before", default=os.environ.get("REFIT_BEFORE", "60,180,600"),
                        help="secondi indietro delle finestre da provare 'poco prima', separati da virgola [REFIT_BEFORE]")
    parser.add_argument("--refit-bad-s", type=float, default=float(os.environ.get("REFIT_BAD_S", 900)),
                        help="dopo un fit iniziale a quiet rule fallita, primo rifit dopo tanti secondi [REFIT_BAD_S]")
    parser.add_argument("--refit-tol", type=float, default=float(os.environ.get("REFIT_TOL", 0.15)),
                        help="un rifit e' buono se std(whitenato sul blocco fittato) sta in 1 +- tol [REFIT_TOL]")
    parser.add_argument("--max-blocks", type=int, default=None, help="si ferma dopo tanti blocchi (default: fino al timeout)")
    args = parser.parse_args()
    run = wdf_live.setup(args)
    par, rate, emitter = run.par, run.rate, run.emitter
    order, ctx, learn = int(par.ARorder), int(round(par.ARFitContext)), int(round(par.learn))
    tail = int(np.ceil(2 * par.len))                      # margine dopo il blocco: come `inspect` offline (x0 - 2 blk, end + ctx + 2 blk)
    n_need, pad = ctx + learn + tail, int(np.ceil(run.noise.exclude_pad_s))

    # --- 1. buffer + quiet rule ---------------------------------------------------------------------------------
    src = wdf_live.FrameDirSource(run)
    blocks = wdf_live.conditioned_blocks(src, run)          # lo stesso generatore serve ai dati nuovi, piu' sotto
    buf, failures, quiet_ok = [], 0, True
    for gps, raw, y, y_start, restarted, dq, inj in blocks:
        if restarted:
            buf.clear()
        buf.append((y_start, y))
        if len(buf) % 30 == 0:
            print(f"buffer {len(buf)}/{n_need} s", flush=True)
        if len(buf) < n_need:
            continue
        y_all = np.concatenate([y for _, y in buf])
        t0 = buf[0][0]
        t_fit = t0 + ctx
        i0, i1 = int(round(ctx * rate)), int(round((ctx + learn) * rate))
        y_fit, y_tail = y_all[i0:i1], y_all[i1:]
        # la quiet rule guarda il tratto con contesto e margine, e conta solo i secondi dentro il blocco da fittare
        loud = quiet_loud(y_all, t0, rate, run.noise, t_fit, learn)
        if not loud.size:
            break
        print(f"quiet rule: {loud.size} secondi transienti nel blocco GPS {t_fit:.0f}..{t_fit + learn:.0f}: "
              + ",".join(f"{t:.0f}" for t in loud), flush=True)
        if failures >= args.quiet_retries:
            quiet_ok = False
            print(f"quiet rule FALLITA ({failures} nuovi tentativi): fitto comunque sul blocco corrente", flush=True)
            break
        failures += 1
        buf = buf[int(round(loud[-1] - t_fit)) + 1 + pad:]  # il prossimo blocco comincia dopo l'ultimo transiente
    else:
        emitter.close()
        raise SystemExit("flusso terminato prima di avere un blocco da fittare")
    base_flag = "quiet-OK" if quiet_ok else "QUIET-RULE-FALLITA"
    print(f"buffer: GPS {t_fit:.0f}..{t_fit + y_fit.size / rate:.0f}, {y_fit.size} campioni a {rate:g} Hz; "
          f"{'nessun secondo transiente' if quiet_ok else f'{loud.size} secondi transienti (quiet rule fallita)'}", flush=True)

    # --- 2. fit AR (Burg, p4TSA), ordine e durata da config.toml --------------------------------------------------
    t_start, t_end = time.time(), t_fit + y_fit.size / rate
    ar = fit_autoregressive(y_fit, t_fit, rate, order)      # ar[0] = sigma, ar[1:] = coefficienti
    sigma_ar, fit_s = float(ar[0]), time.time() - t_start
    print(f"AR({order}) su {y_fit.size} campioni: {fit_s:.1f} s, sigma {sigma_ar:.3e}, "
          f"std del flusso condizionato {y_fit.std():.3e}", flush=True)

    # --- 3. whitening a fase zero: TruncatedWhitening del modello, K campioni di futuro ---------------------------
    filt = LookaheadWhitening(ar, par.ZeroPhaseDuration, rate, t_end, run.held)
    K, white = filt.support, 2.0 / rate                     # whitenato in unita' di scala: PSD attesa 2 / rate
    w_fit = fftconvolve(y_fit, filt.taps, mode="valid") / filt.sigma
    print(f"TruncatedWhitening {par.ZeroPhaseDuration:g} s (K = {K} campioni, scala {filt.sigma:.3e}): "
          f"std(whitenato) = {w_fit.std():.4f}  (1 = bianco)", flush=True)
    emitter.emit("ar_model", t_end, sigma=sigma_ar, whiten_sigma=filt.sigma, order=order, fit_seconds=fit_s,
                 std_ratio=w_fit.std(), fit_start=t_fit, latency_s=par.Latency_s,
                 quiet_ok=float(quiet_ok), transient_seconds=0.0 if quiet_ok else float(loud.size))
    emitter.emit("fit_flag", t_end, tags={"state": base_flag}, v=1.0)

    nperseg = int(4 * rate)
    f_psd = np.fft.rfftfreq(nperseg, 1 / rate)                             # stessa griglia di signal.welch(nperseg)

    def model_psd(ar_):                                                    # PSD unilatera del modello AR sulla griglia di Welch
        _, H0_ = signal.freqz(prediction_error_polynomial(ar_), 1.0, worN=f_psd, fs=rate)
        return 2 * float(ar_[0]) ** 2 / rate / np.abs(H0_) ** 2

    P_mod = model_psd(ar)
    bands = []                                                             # (frequenza centrale, indici dei bin)
    if args.asd_bands > 0:
        edges = np.geomspace(max(par.LowFrequencyCut / 2, 2 * f_psd[1]), rate / 2, args.asd_bands + 1)
        for lo, hi in zip(edges[:-1], edges[1:]):
            idx = np.flatnonzero((f_psd >= lo) & (f_psd < hi))
            if idx.size:
                bands.append((float(np.sqrt(lo * hi)), idx))
    asd_model = [float(np.sqrt(P_mod[idx].mean())) for _, idx in bands]
    fig = None
    if run.plot_dir:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        f_x, P_x = signal.welch(y_fit, fs=rate, nperseg=nperseg)           # strain^2 / Hz
        f_w, P_w = signal.welch(w_fit, fs=rate, nperseg=nperseg)
        fig, axs = plt.subplots(2, 1, figsize=(11, 7), sharex=True, constrained_layout=True)
        axs[0].loglog(f_x[1:], np.sqrt(P_x[1:]), color="0.7", lw=1, label="blocco fittato")
        axs[0].loglog(f_x[1:], np.sqrt(P_mod[1:]), color="C1", lw=1.5, label=f"modello AR({order})")
        (asd_new,) = axs[0].loglog([], [], color="C0", lw=1, label="dati nuovi")
        axs[0].set(ylabel=r"ASD [strain/$\sqrt{\mathrm{Hz}}$]")
        axs[0].legend()
        axs[1].semilogx(f_w[1:], P_w[1:] / white, color="0.7", lw=1, label="blocco fittato")
        (res_new,) = axs[1].semilogx([], [], color="C0", lw=1, label="dati nuovi")
        axs[1].axhline(1.0, color="k", lw=0.8, ls="--")
        axs[1].set(xlabel="frequenza [Hz]", ylabel="PSD whitenata / attesa", xlim=(par.LowFrequencyCut / 2, rate / 2))
        axs[1].legend()
        axs[0].set_title(f"{run.channel}  fit GPS {t_fit:.0f}..{t_end:.0f}")
        fig.savefig(run.plot_dir / f"{run.ifo}_ar_fit.png", dpi=110)

    hist = list(buf)[-(n_need + 700):]                       # storia dei secondi condizionati, per i rifit
    refitter = Refitter(args, run, n_need, ctx, learn, t_end, quiet_ok, emitter) if args.refit_s > 0 else None
    if refitter is not None:
        hist = hist[-refitter.hist_len:]
        print(f"rifit del modello AR ogni {args.refit_s:g} s di dati (tentativi: finestra recente, poi {refitter.before} s prima, "
              f"poi ogni {args.refit_retry_s:g} s fino a {args.refit_span_s:g} s; se non riesce tengo il fit vecchio); "
              f"primo rifit a GPS {refitter.next_t:.0f}", flush=True)
    flag = base_flag

    # --- 4. dati nuovi: lo stesso modello, whitening a fase zero con K campioni di passato e di futuro -----------
    # `stream` e' il flusso condizionato, che comincia a `t0`; i campioni [a, b) sono quelli whitenati finora.
    stream, t0, a = np.concatenate([y_fit[-K:], y_tail]), t_end - K / rate, K
    yb, wb, g_blk, n_done = [], [], None, 0
    try:
        for gps, raw, y, y_start, restarted, dq, inj in blocks:
            if restarted:                                   # buco, NaN o DQ: ripartono band-pass e whitening
                print(f"{gps}: filtro riavviato, scarto {ctx} s", flush=True)
                stream, t0, a, yb, wb = np.asarray(y, float).copy(), y_start, max(int(round(ctx * rate)), K), [], []
                hist = []
            else:
                stream = np.concatenate([stream, y])
            hist.append((y_start, np.asarray(y, float)))
            if refitter is not None:
                del hist[:-refitter.hist_len]
                new = refitter.poll(hist)
                if new is not None:                         # rifit riuscito: da qui in poi il whitening usa il nuovo modello
                    ar, sigma_ar, t_end_new = new["ar"], float(new["ar"][0]), new["t_fit"] + new["n"] / rate
                    filt = LookaheadWhitening(ar, par.ZeroPhaseDuration, rate, t_end_new, run.held)
                    P_mod = model_psd(ar)
                    asd_model = [float(np.sqrt(P_mod[idx].mean())) for _, idx in bands]
                    base_flag = "quiet-OK"
                    emitter.emit("ar_model", y_start + 1.0, sigma=sigma_ar, whiten_sigma=filt.sigma, order=order,
                                 fit_seconds=new["fit_s"], std_ratio=new["std"], fit_start=new["t_fit"], latency_s=par.Latency_s,
                                 quiet_ok=1.0, transient_seconds=0.0)
                flag = base_flag + ("-refit-fallito" if refitter.failed else "")
            b = stream.size - K                             # serve K campioni di futuro
            if b - a < 1:
                continue
            w = fftconvolve(stream[a - K:b + K], filt.taps, mode="valid") / filt.sigma
            w_gps = t0 + a / rate
            emitter.trace("whitened", w_gps, w)             # strain whitenato in unita' di scala (rms ~ 1)
            g_blk = w_gps if not yb else g_blk
            yb.append(stream[a:b])
            wb.append(w)
            drop = b - K                                    # fuori cio' che non serve piu'
            stream, t0, a = stream[drop:], t0 + drop / rate, K
            if sum(x.size for x in yb) < args.test_block_s * rate:
                continue
            yy, ww = np.concatenate(yb), np.concatenate(wb)
            yb, wb = [], []
            ratio, g_end = ww.var(), g_blk + yy.size / rate
            emitter.emit("whiten_check", g_end, var_ratio=ratio, std_raw=yy.std())
            emitter.emit("fit_flag", g_end, tags={"state": flag}, v=1.0)
            if bands:                                       # spettro: ASD dati, ASD modello AR, PSD whitenata / attesa
                _, P_d = signal.welch(yy, fs=rate, nperseg=nperseg)
                _, P_w = signal.welch(ww, fs=rate, nperseg=nperseg)
                for (fc, idx), a_mod in zip(bands, asd_model):
                    emitter.emit("asd", g_end, tags={"f": f"{fc:.4g}"},
                                 data=np.sqrt(P_d[idx].mean()), model=a_mod, white=P_w[idx].mean() / white)
            if fig is not None:
                f_b, P_b = signal.welch(yy, fs=rate, nperseg=nperseg)
                f_r, P_r = signal.welch(ww, fs=rate, nperseg=nperseg)
                asd_new.set_data(f_b[1:], np.sqrt(P_b[1:]))
                res_new.set_data(f_r[1:], P_r[1:] / white)
                for ax in axs:
                    ax.relim()
                    ax.autoscale_view()
                axs[1].set_xlim(par.LowFrequencyCut / 2, rate / 2)
                axs[0].set_title(f"{run.channel}  dati nuovi GPS {g_blk:.0f}..{g_end:.0f}   var(whitenato) = {ratio:.2f}")
                fig.savefig(run.plot_dir / f"{run.ifo}_ar_live.png", dpi=110)
            print(f"GPS {g_blk:.0f}..{g_end:.0f}: var(whitenato) = {ratio:.3f}", flush=True)
            n_done += 1
            if args.max_blocks and n_done >= args.max_blocks:
                break
    finally:
        if refitter is not None:
            refitter.close()
        emitter.close()
    print(f"{run.ifo}: {n_done} blocchi da {args.test_block_s} s verificati", flush=True)


if __name__ == "__main__":
    main()
