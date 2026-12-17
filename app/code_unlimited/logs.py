"""Tiny rotating file + stderr logger."""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional, TextIO


class Logger:
    def __init__(self, log_path: Optional[Path] = None, stream: Optional[TextIO] = None,
                 max_bytes: int = 512 * 1024, prefix: str = ""):
        self.log_path = Path(log_path) if log_path else None
        self.stream = stream
        self.max_bytes = max_bytes
        self.prefix = prefix
        self._lock = threading.Lock()

    def log(self, msg: str) -> None:
        line = time.strftime("%m-%d %H:%M:%S ") + (self.prefix + msg if self.prefix else msg)
        with self._lock:
            if self.log_path is not None:
                try:
                    self.log_path.parent.mkdir(parents=True, exist_ok=True)
                    if self.log_path.exists() and self.log_path.stat().st_size > self.max_bytes:
                        os.replace(self.log_path, self.log_path.with_name(self.log_path.name + ".1"))
                    with open(self.log_path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError:
                    pass
            if self.stream is not None:
                try:
                    print(line, file=self.stream, flush=True)
                except (OSError, ValueError):
                    pass


def stderr_logger(log_path: Optional[Path] = None) -> Logger:
    return Logger(log_path, stream=sys.stderr)
