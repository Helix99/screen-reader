"""The screen history on disk (docs/API.md "History"): one JSON line per version or mark, in
~/.local/state/screend/history-YYYY-MM-DD.jsonl (local date), kept for `keep_days` days.

Each line has "boot_id", since seq restarts with screend. Versions are written with their colours (attrs). Writing
happens on the reader thread (versions) and HTTP workers (marks), so it is locked; a failure to write is logged once
and doesn't stop screen reading.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

NAME_RE = re.compile(r"^history-(\d{4}-\d{2}-\d{2})\.jsonl$")


class HistoryLog:
    def __init__(self, directory: Path, boot_id: str, keep_days: int = 30):
        self.dir = Path(directory)
        self.boot_id = boot_id
        self.keep_days = keep_days
        self._lock = threading.Lock()
        self._day: str | None = None
        self._file = None
        self._failed = False

    def path_for(self, day: str) -> Path:
        return self.dir / f"history-{day}.jsonl"

    def write(self, record: dict, wall: float | None = None) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() if wall is None else wall))
        line = json.dumps({"boot_id": self.boot_id, **record}, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                if day != self._day or self._file is None:
                    self._open(day)
                self._file.write(line)
                self._file.flush()
                self._failed = False
            except OSError as e:
                if not self._failed:
                    log.error("could not write the history log: %s", e)
                self._failed = True
                self._file = None

    def _open(self, day: str) -> None:
        if self._file is not None:
            self._file.close()
        self.dir.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path_for(day), "a", encoding="utf-8")  # noqa: SIM115 (kept open)
        self._day = day
        self.prune()

    def prune(self, now: float | None = None) -> list[Path]:
        """Delete day files older than keep_days. Returns what was deleted."""
        cutoff = time.strftime("%Y-%m-%d", time.localtime((time.time() if now is None else now)
                                                          - self.keep_days * 86400))
        gone = []
        for p in self.dir.glob("history-*.jsonl"):
            m = NAME_RE.match(p.name)
            if m and m.group(1) < cutoff:
                try:
                    p.unlink()
                    gone.append(p)
                except OSError as e:
                    log.warning("could not delete old history %s: %s", p, e)
        return gone

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None
