"""Launch live_strain.py and ar_whiten.py of one detector as two independent processes; stop the container if either exits.

    python run_ifo.py --ifo H1 [wdf_live options, passed to both scripts]
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARGV = sys.argv[1:]
IFO = ARGV[ARGV.index("--ifo") + 1] if "--ifo" in ARGV else os.environ.get("IFO", "H1")

children = []
stopping = False


def shutdown(*_):
    global stopping
    stopping = True
    for process in children:
        if process.poll() is None:
            process.terminate()


signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)
for script in ("live_strain.py", "ar_whiten.py"):
    children.append(subprocess.Popen([sys.executable, "-u", str(HERE / script), *ARGV], env={**os.environ, "IFO": IFO}))

try:
    while not stopping:
        for child in children:
            if child.poll() is not None:
                print(f"Child exited (PID={child.pid}, return code={child.returncode}); stopping", flush=True)
                stopping = True
                break
        time.sleep(0.5)
finally:
    shutdown()
    for child in children:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
sys.exit(1 if any(p.returncode not in (0, -signal.SIGTERM) for p in children) else 0)
