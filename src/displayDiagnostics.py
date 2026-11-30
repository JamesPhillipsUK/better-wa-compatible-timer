"""Bounded diagnostics for the display HTTP service. Never log raw HTTP input."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import os
import threading
import time
import sys

LOG = logging.getLogger("neual.display")
LOG.propagate = False
LOG.addHandler(logging.NullHandler())
ROUTES = frozenset(["/api/message-state", "/api/display-settings", "/api/get-image-list"] +
                   ["/api/message-state/" + op for op in
                    ("consume", "clear-active", "clear-pending", "pending")])

def configure():
    if any(isinstance(h, RotatingFileHandler) for h in LOG.handlers):
        return
    try:
        directory = Path(__file__).resolve().parents[1] / "logs"
        directory.mkdir(exist_ok=True)
        handler = RotatingFileHandler(directory / "display-server.log",
                                      maxBytes=1024*1024, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s pid=%(process)d %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S %z"))
        LOG.addHandler(handler)
        LOG.setLevel(logging.INFO)
    except OSError as exc:
        print("Display file logging unavailable:", type(exc).__name__, file=sys.stderr)

class RequestTracker:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.completed = self.rejected = 0
        self.last = time.monotonic()

    def begin(self, handler):
        with self.lock:
            self.active[handler] = [time.monotonic(), False]

    def finish(self, handler):
        with self.lock:
            started, warned = self.active.pop(handler)
            self.completed += 1
        elapsed = time.monotonic() - started
        if warned or elapsed >= 2:
            handler.diagnostic("slow-finished", elapsed)

    def reject(self):
        with self.lock:
            self.rejected += 1

    def tick(self):
        now = time.monotonic()
        slow = []
        summary = None
        with self.lock:
            for handler, entry in self.active.items():
                if not entry[1] and now - entry[0] >= 2:
                    entry[1] = True
                    slow.append((handler, now - entry[0]))
            if now - self.last >= 60:
                summary = (self.completed, len(self.active), self.rejected)
                self.last = now
                self.completed = self.rejected = 0
        for handler, elapsed in slow:
            handler.diagnostic("still-waiting", elapsed)
        if summary is not None:
            LOG.info("heartbeat completed=%d active=%d refused_at_capacity=%d", *summary)
