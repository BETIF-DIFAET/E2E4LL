# Un'immagine sola: wdflow (master) + p4TSA; esegue live_strain.py e ar_whiten.py di un rivelatore (run_ifo.py).
# Build dalla radice del repo:   docker/wdf.sh build        (o: docker build -t wdf-online -f docker/Dockerfile .)
# `igwn-connect` NON e' qui dentro: gira nel suo container (docker/wdf.sh replay H1) e scrive i frame da 1 s su disco.
FROM python:3.13-slim

# Il commit/branch di wdflow da installare: --build-arg WDFLOW_REF=<commit> per fissarlo (e --no-cache per rifarlo).
ARG WDFLOW_REF=master
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "wdflow[pipeline] @ git+https://github.com/elenacuoco/wdflow@${WDFLOW_REF}"

WORKDIR /app
COPY wdf_live.py live_strain.py ar_whiten.py run_ifo.py /app/

# Gira con l'uid dell'utente (docker run --user): HOME e cache di matplotlib in /tmp.
# I dati escono con EMIT=jsonl|influx|stdout (vedi `Emitter` in wdf_live.py); i percorsi sono quelli montati da docker/wdf.sh.
ENV HOME=/tmp MPLCONFIGDIR=/tmp PYTHONUNBUFFERED=1 \
    EMIT=jsonl EMIT_DIR=/emit FRAMES_DIR=/frames WDF_CONFIG=/config/config.toml
RUN chmod -R a+rX /app
ENTRYPOINT ["python", "-u", "/app/run_ifo.py"]
