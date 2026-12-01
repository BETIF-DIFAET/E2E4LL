"""Launch two independent Python processes; fail the container if either dies."""
import signal
import subprocess
import sys
import time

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
for script in ("raw_publisher.py", "fit_publisher.py"):
    children.append(subprocess.Popen([sys.executable, "-u", "/app/" + script]))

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
