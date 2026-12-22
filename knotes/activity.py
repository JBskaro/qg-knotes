# SPDX-License-Identifier: GPL-3.0-only
"""A local journal of work. Only the GUI thread mutates it. Restoring never submits a request."""

import dataclasses
import json
import logging
import pathlib
import threading
import time

from PySide6.QtCore import QObject, Signal

from knotes import catalog, failures, transcript
from knotes.language import tr, tr_key
from knotes.meeting_rows import Progress

SPEECH, MINUTES, GUIDE, DOWNLOAD = "speech", "minutes", "guide", "download"
ERROR = "error"
LABELS = {
    ERROR: tr_key("Error"),
    SPEECH: catalog.SPEECH,
    MINUTES: catalog.MINUTES_KIND,
    GUIDE: catalog.GUIDES,
    DOWNLOAD: tr_key("Model download"),
}
STATES = {
    "running": tr_key("In progress"),
    "queued": tr_key("Queued"),
    "done": tr_key("Completed"),
    "failed": tr_key("Error"),
    "paused": tr_key("Interrupted"),
    "cancelled": tr_key("Cancelled"),
}
ACTIVE = ("running", "queued")
RETRY = ("failed", "paused", "cancelled")
LIMIT = 100
log = logging.getLogger(__name__)


@dataclasses.dataclass
class Item:
    kind: str
    names: list[str]
    title: str
    state: str = "queued"
    detail: str = ""
    created: float = dataclasses.field(default_factory=time.time)
    options: dict = dataclasses.field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return self.kind, self.names[0]

    def folders(self, root: pathlib.Path) -> list[pathlib.Path]:
        paths = [root / name for name in self.names]
        if self.kind in (DOWNLOAD, ERROR) or any(
            p.parent != root or not p.is_dir() or p.is_symlink() or p.is_junction() or p.name in (".", "..")
            for p in paths
        ):
            return []
        return paths

    @classmethod
    def read(cls, row: dict) -> "Item":
        item = cls(**row)
        if not (
            item.kind in LABELS
            and item.state in STATES
            and isinstance(item.names, list)
            and 0 < len(item.names) <= 50
            and all(isinstance(s, str) and s and "\0" not in s for s in item.names)
            and isinstance(item.title, str)
            and isinstance(item.detail, str)
            and isinstance(item.options, dict)
            and isinstance(item.created, int | float)
            and 0 <= item.created < 32503680000
        ):
            raise ValueError
        if item.state in ACTIVE:
            item.state = "paused"
            item.detail = tr(
                "Work stopped. Review before retrying. Your provider may have charged for the last request."
            )
        return item


class Activity(QObject):
    changed = Signal()
    started = Signal(object)
    advanced = Signal(object, object, object)

    def __init__(self, root: pathlib.Path):
        super().__init__()
        self.path = root / ".узелок" / "обработка.json"
        self.items: list[Item] = []
        self.stops: dict[tuple, threading.Event] = {}
        self.progress: dict[tuple, Progress] = {}
        self.problem = ""
        self.started.connect(self._started)
        self.advanced.connect(self._advance)
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            rows = json.loads(self.path.read_text("utf8"))
            if not isinstance(rows, list):
                raise ValueError
            for row in rows:
                try:
                    self.items.append(Item.read(row))
                except (TypeError, ValueError):
                    continue
        except (ValueError, OSError, RecursionError):
            self.problem = tr("Could not read processing history.")

    def save(self) -> None:
        pending = [i for i in self.items if i.state in (*ACTIVE, "paused")]
        completed = [i for i in self.items if i.state not in (*ACTIVE, "paused")]
        self.items = pending + completed[:LIMIT]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text(self.path, json.dumps([vars(i) for i in self.items], ensure_ascii=False))
            self.problem = ""
        except OSError as error:
            log.warning("Activity history: %s", error)
            self.problem = tr("Cannot save processing history. Check disk space and permissions.")
        self.changed.emit()

    def begin(self, item: Item, stop: threading.Event | None = None) -> None:
        self.items = [i for i in self.items if i.key != item.key or i.state == "done"]
        self.items.insert(0, item)
        if stop is not None:
            self.stops[item.key] = stop
        self.save()

    def active(self, key: tuple) -> Item | None:
        return next((i for i in self.items if i.key == key and i.state in ACTIVE), None)

    def _started(self, key: tuple) -> None:
        if item := self.active(key):
            item.state = "running"
            self.changed.emit()

    def _advance(self, key: tuple, done: int, total: int) -> None:
        if not self.active(key):
            return
        old = self.progress.get(key)
        self.progress[key] = Progress(done, total, old.start if old and done else time.monotonic())
        self.changed.emit()

    def finish(self, key: tuple, result: object, cancelled: bool = False) -> None:
        if not (item := self.active(key)):
            return
        self.stops.pop(key, None)
        self.progress.pop(key, None)
        item.state = "cancelled" if cancelled else "failed" if isinstance(result, Exception) else "done"
        item.detail = failures.text(result)[:1500] if item.state == "failed" else ""
        if item.state == "done":
            item.options.clear()
        self.items.remove(item)
        self.items.insert(0, item)
        self.save()

    def error(self, title: str, message: str) -> None:
        self.items.insert(0, Item(ERROR, [ERROR], title, "failed", message[:1500]))
        self.save()

    def checkpoint(self, item: Item, options: dict) -> None:
        if item.state in ACTIVE and item.options != options:
            item.options = options
            self.save()

    def clear(self) -> None:
        self.items = [i for i in self.items if i.state in ACTIVE]
        self.save()
