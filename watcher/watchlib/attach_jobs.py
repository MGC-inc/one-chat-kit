"""Per-watcher subprocess ownership; no global executor or cross-session queue."""
import os
import signal
import subprocess
import threading
import time


class CancelledReview(Exception):
    pass


class ChildProcesses:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()
        self.closed = False

    @staticmethod
    def stop(proc):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=1)
        except ProcessLookupError:
            pass

    def close(self):
        with self.lock:
            self.closed = True
            active = list(self.active)
        for proc in active:
            self.stop(proc)

    def run(self, cmd, *, timeout, env, cancel=None):
        with self.lock:
            if self.closed:
                raise CancelledReview()
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, text=True, env=env, start_new_session=True)
            self.active.add(proc)
        deadline, check_at = time.monotonic() + timeout, 0
        try:
            while True:
                now = time.monotonic()
                if self.closed or (cancel and now >= check_at and cancel()):
                    raise CancelledReview()
                check_at = max(check_at, now + 1) if now >= check_at else check_at
                if now >= deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    out, err = proc.communicate(timeout=min(.25, deadline-now))
                    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            self.stop(proc)
            proc.communicate()  # reap and close pipes on cancellation/timeout too
            with self.lock:
                self.active.discard(proc)
