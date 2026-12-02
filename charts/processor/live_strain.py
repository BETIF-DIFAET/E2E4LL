"""Strain condizionato in tempo reale (un rivelatore).

Legge i frame da 1 s che `igwn-connect` (sorgente `replay`, sink `frames`) scrive in --frames, li condiziona come
l'online worker di wdflow (Butterworth causale da `LowFrequencyCut`, decimazione `ResamplingFactor`, da config.toml
della ricerca offline) e scarta i secondi con NaN o con maschere DQ/iniezioni non buone, facendo ripartire il filtro.

Ogni secondo emette (vedi `Emitter` in wdf_live.py):
  strain   s(t): ogni campione del flusso condizionato (2048 Hz, campo `s`)
  quality  good (0/1), nan, dq, inj, restarted

    python live_strain.py --ifo H1 --frames /home/shared/virgo/data/o4b_replay/H1 --emit jsonl --emit-dir emit/H1
"""
import argparse

import wdf_live


def main():
    parser = wdf_live.add_arguments(argparse.ArgumentParser(description=__doc__,
                                                            formatter_class=argparse.RawDescriptionHelpFormatter))
    parser.add_argument("--max-frames", type=int, default=None, help="si ferma dopo tanti secondi (default: fino al timeout)")
    args = parser.parse_args()
    run = wdf_live.setup(args)
    emitter = run.emitter

    def skipped(gps, reason, dq, inj):                      # secondo scartato: Grafana lo vede come good = 0
        emitter.emit("quality", gps, good=0, nan=int(reason == "NaN"), dq=dq, inj=inj, restarted=1)

    src = wdf_live.FrameDirSource(run)
    n = 0
    try:
        for gps, raw, y, y_start, restarted, dq, inj in wdf_live.conditioned_blocks(src, run, skipped):
            emitter.series("strain", y_start, y)                                        # s(t), ogni campione
            emitter.emit("quality", gps, good=1, nan=0, dq=dq, inj=inj, restarted=int(restarted))
            n += 1
            if args.max_frames and n >= args.max_frames:
                break
    finally:
        emitter.close()
    print(f"{run.ifo}: fine dopo {n} secondi", flush=True)


if __name__ == "__main__":
    main()
