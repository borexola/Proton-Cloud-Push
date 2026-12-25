"""Read-only presentation helpers; independent of GTK and the running uploader."""
from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)$")
TAG = re.compile(r"^\[([^]]+)\] (.*)$")
QUEUE = re.compile(r"^(\d+) files chosen \([^)]+\); to upload: (\d+) \([^)]+\)$")
QUEUE_SIZE = re.compile(r"to upload: \d+ \(([\d,.]+) (GB|MB)\)$")
STAMP = "%Y-%m-%d %H:%M:%S"


def job_name(identity: str) -> str:
    if identity.startswith("archive-v2:"):
        return identity[len("archive-v2:"):].partition(":/")[0]
    return {"restic": "Archive engine", "archive": "Archive preparation"}.get(identity, identity)


def split_line(raw: str) -> tuple[str, str, str]:
    text = raw.rstrip("\r\n")
    match = LINE.match(text)
    stamp, message = match.groups() if match else ("", text)
    match = TAG.match(message)
    identity, message = match.groups() if match else ("", message)
    return stamp, identity, message


@dataclass(frozen=True)
class Activity:
    time: str
    job: str
    action: str
    detail: str
    raw: str


def activity_row(raw: str) -> Activity:
    stamp, identity, message = split_line(raw)
    action, detail = "Info", message
    if message.startswith("PROBLEM"):
        action = "Error"
    elif message.startswith("uploading "):
        action, detail = "Upload", message[len("uploading "):]
    elif message.startswith("verifying "):
        action, detail = "Verify", message[len("verifying "):]
    elif message.startswith("attempt ") or " trying again in " in message:
        action = "Retry"
    elif message.startswith("checking that "):
        action = "Check"
    elif QUEUE.match(message):
        action = "Queue"
    elif message.startswith("progress: "):
        action, detail = "Progress", message[len("progress: "):]
    elif message.startswith("start ("):
        action, detail = "Start", message[7:-1].capitalize() + " backup"
    elif message.startswith("compressing"):
        action, detail = "Prepare", "Compressing and encrypting locally"
    elif message.startswith("checking the archive"):
        action, detail = "Check", "Checking archive integrity before upload"
    elif message.startswith("finished:"):
        action = "Finished"
    elif identity == "restic":
        try:
            event = json.loads(message)
        except ValueError:
            event = {}
        if isinstance(event, dict) and event.get("message_type") == "summary":
            action = "Prepared"
            count = event.get("total_files_processed", "?")
            detail = f"{count:,} source files archived" if isinstance(count, int) else "Source files archived"
            if isinstance(event.get("data_added_packed"), (int, float)):
                detail += f" · {event['data_added_packed'] / 1e9:.2f} GB added"
        else:
            action = "Check"
    return Activity(stamp[11:] if stamp else "-", job_name(identity) or "Backup", action, detail, raw)


@dataclass(frozen=True)
class Progress:
    job: str = ""
    phase: str = "Preparing"
    done: int = 0
    total: int | None = None
    bytes_done: int = 0

    @property
    def percent(self) -> float | None:
        return 100 * min(self.done, self.total) / self.total if self.total else None

    @property
    def label(self) -> str:
        if self.percent is None:
            return f"{self.job} · {self.phase}" if self.job else self.phase
        return f"{self.job} · {self.phase}: {self.percent:.1f}%"

    @property
    def detail(self) -> str:
        if self.total is None:
            return self.label + " · percentage not available yet"
        return (f"{self.label} · {self.done:,} / {self.total:,} files confirmed"
                f" · {self.bytes_done / 1e9:.2f} GB\n"
                "Percentage is for this transfer step, not the whole backup. "
                "Archive files count after read-back verification.")


class TransferMonitor:
    """Tail logs for exact transfer counts; query committed checkpoints without writes.

    No source scans, Proton CLI calls, schema changes, or backup-service control.
    The existing log reports exact file counts but rounded bytes, so percentages
    deliberately use confirmed files rather than inventing a byte-based total.
    """

    def __init__(self):
        self.reset("")

    def reset(self, started):
        self.started = started
        self.offset = 0
        self.file_id = None
        self.partial = b""
        self.job = ""
        self.identity = ""
        self.since = ""
        self.phase = "Preparing"
        self.scope = ""
        self.total = None
        self.total_bytes = None
        self.queues = {}
        self.caught_up = False

    def feed(self, raw):
        stamp, identity, message = split_line(raw)
        if not stamp or stamp < self.started:
            return
        if message.startswith("start ("):
            self.job = job_name(identity)
            self.identity, self.since, self.total = "", "", None
            self.phase = "Preparing archive" if "archive" in message else "Scanning files"
        if message.startswith("compressing"):
            self.phase = "Compressing"
        elif message.startswith("checking the archive"):
            self.phase = "Checking archive"
        match = QUEUE.match(message)
        if not match:
            return
        self.job, self.identity, self.since = job_name(identity), identity, stamp
        self.total = int(match[2])
        size = QUEUE_SIZE.search(message)  # rounded by the uploader to 0.1 GB (or 0.1 MB)
        self.total_bytes = int(float(size[1].replace(",", "")) * (1e9 if size[2] == "GB" else 1e6)) if size else None
        self.queues[identity] = self.queues.get(identity, 0) + 1
        if identity.startswith("archive-v2:"):
            if identity.endswith(":catalog"):
                self.phase, self.scope = "Publish restore record", "catalog"
            elif self.queues[identity] > 1:
                self.phase, self.scope = "Publish snapshot", "snapshots"
            else:
                self.phase, self.scope = "Upload & verify", "dependencies"
        else:
            self.phase, self.scope = "Upload", "plain"

    def update(self, directory: Path, started: str) -> Progress:
        if self.started != started:
            self.reset(started)
        log = directory / "proton-cloud-push.log"
        try:
            with log.open("rb") as handle:
                info = log.stat()
                file_id = (info.st_dev, info.st_ino)
                if self.file_id != file_id or info.st_size < self.offset:
                    self.reset(started)
                    self.file_id = file_id
                handle.seek(self.offset)
                data = handle.read(1024 * 1024)
                self.offset = handle.tell()
                self.caught_up = self.offset >= info.st_size
            lines = (self.partial + data).split(b"\n")
            self.partial = lines.pop()
            for line in lines:
                self.feed(line.decode("utf-8", errors="replace"))
        except FileNotFoundError:
            return Progress(phase="Waiting for activity")
        if not self.caught_up:
            return Progress(phase="Reading activity")
        if not self.identity or not self.total:
            return Progress(self.job, self.phase, total=self.total)
        database = directory / "state.sqlite"
        if not database.is_file():
            return Progress(self.job, self.phase)
        # The uploader commits at batch boundaries. Files merely mentioned in "verifying"
        # messages are not yet counted. Older runs/checkpoints cannot inflate this step.
        where = self._where()
        with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            count, size = db.execute(
                f"SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE {where}",
                (self.identity, self.since),
            ).fetchone()
        # If timestamps/phase boundaries are ambiguous, show no percentage rather than
        # claiming completion using checkpoints outside the queued transfer.
        if count > self.total:
            return Progress(self.job, self.phase)
        return Progress(self.job, self.phase, count, self.total, size)

    def _where(self) -> str:
        where = "job=? AND uploaded>=?"
        if self.scope == "dependencies":
            where += " AND path NOT LIKE 'snapshots/%'"
        elif self.scope == "snapshots":
            where += " AND path LIKE 'snapshots/%'"
        return where

    def pace(self, directory: Path, progress: Progress, now: str, window: int = 900) -> tuple:
        """(average bytes per second confirmed lately, seconds left in this step); either can be None.

        The average is over the last `window` seconds of the current step, from the committed
        checkpoints, so for archives it includes the read-back check of every file. `now` is local
        time in the log's format. The time left uses the step's size from the log (rounded there).
        """
        if not self.identity or not self.since or progress.total is None:
            return None, None
        try:
            end = time.mktime(time.strptime(now, STAMP))
            begin = max(time.mktime(time.strptime(self.since, STAMP)), end - window)
        except (ValueError, OverflowError):
            return None, None
        if end - begin < 120:
            return None, None  # too short to mean anything: checkpoints arrive a batch at a time
        database = directory / "state.sqlite"
        if not database.is_file():
            return None, None
        with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            recent = db.execute(
                f"SELECT COALESCE(SUM(size),0) FROM files WHERE {self._where()}",
                (self.identity, time.strftime(STAMP, time.localtime(begin))),
            ).fetchone()[0]
        rate = recent / (end - begin)
        left = None
        if rate > 0 and self.total_bytes and progress.done < progress.total:
            remaining = self.total_bytes - progress.bytes_done
            if remaining > 0:  # the log's size is rounded: at the very end say nothing rather than "0 min"
                left = remaining / rate
        return rate, left


PLAIN_DONE = re.compile(r"^(.+): uploaded (\d+) files \([^)]+\), failed (\d+)$")
CHOSEN = re.compile(r"^(\d+) files chosen \(([\d,.]+ (?:GB|MB))\); to upload: (\d+) ")


@dataclass(frozen=True)
class PlainScan:
    """What the backup log says about a plain-files location: its last count of the folder, and how the
    upload that followed ended (failed is None while it has not ended: still running, waiting or cut short)."""
    total: int
    size: str
    counted: str
    failed: int | None = None
    ended: str = ""


class PlainScans:
    """Reads the backup log once and then only what is added to it. Never writes anything."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.file_id, self.offset, self.partial, self.jobs = None, 0, b"", {}

    def feed(self, raw: str) -> None:
        stamp, identity, message = split_line(raw)
        if identity and ":" not in identity:
            match = CHOSEN.match(message)
            if match:
                self.jobs[identity] = PlainScan(int(match[1]), match[2], stamp)
            return
        match = PLAIN_DONE.match(message) if not identity else None
        if match and match[1] in self.jobs:
            scan = self.jobs[match[1]]
            self.jobs[match[1]] = PlainScan(scan.total, scan.size, scan.counted, int(match[3]), stamp)

    def update(self, directory: Path) -> dict:
        log = directory / "proton-cloud-push.log"
        try:
            with log.open("rb") as handle:
                info = log.stat()
                file_id = (info.st_dev, info.st_ino)
                if self.file_id != file_id or info.st_size < self.offset:
                    self.reset()
                    self.file_id = file_id
                handle.seek(self.offset)
                data = handle.read()
                self.offset = handle.tell()
        except OSError:
            return self.jobs
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()
        for line in lines:
            self.feed(line.decode("utf-8", errors="replace"))
        return self.jobs


def plain_card(scan: PlainScan | None, count: int, size_text: str, last: str | None, queued: bool) -> tuple:
    """(chip text, chip style, status line) for a plain-files location that is not being uploaded right now.

    count, size_text and last come from this PC's record of confirmed uploads. A location only counts as
    backed up when the upload that followed its last count of the folder ended without a failed file.
    """
    if scan is None:
        if not count:
            return "Waiting for its first backup", "", "Nothing uploaded yet"
        return "Not confirmed", "warn", f"{count:,} files uploaded ({size_text}); the size of the folder is not known yet"
    if scan.failed == 0:
        return "Backed up", "ok", f"{scan.total:,} files · {scan.size} · last backup {scan.ended}"
    done = min(count, scan.total)
    share = f"{100 * done / scan.total:.0f}%" if scan.total else "0%"
    progress = f"{done:,} of {scan.total:,} files ({share}) · {size_text} of {scan.size}"
    if scan.failed:
        return "Not finished", "warn", f"{progress} · {scan.failed:,} failed in the last backup"
    return "Not finished", "warn", progress + (" · waiting for its turn in the running backup" if queued
                                              else " · continues at the next backup")


def duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    return f"{hours // 24} days {hours % 24} h"


def speed_text(bytes_per_second: float) -> str:
    if bytes_per_second >= 1e6:
        return f"{bytes_per_second / 1e6:.1f} MB/s"
    return f"{bytes_per_second / 1e3:.0f} kB/s"


SOCKETS_COMMAND = ("ss", "-tineHO")  # every TCP connection on one line, with its systemd unit and byte counters
_SOCKET_FIELDS = {name: re.compile(rf"\b{name}:(\S+)") for name in ("sk", "cgroup", "bytes_acked", "bytes_received")}


def parse_sockets(text: str, pattern: str, exclude: tuple = ()) -> dict:
    """{connection: (bytes sent and acknowledged, bytes received)} for connections of units matching pattern."""
    found = {}
    for line in text.splitlines():
        field = {name: match[1] for name, regex in _SOCKET_FIELDS.items() if (match := regex.search(line))}
        unit = field.get("cgroup", "").rsplit("/", 1)[-1]
        if "sk" not in field or not fnmatch.fnmatchcase(unit, pattern) or unit in exclude:
            continue
        try:
            found[field["sk"]] = (int(field.get("bytes_acked", 0)), int(field.get("bytes_received", 0)))
        except ValueError:
            continue
    return found


class SpeedMeter:
    """Network speed of the backup's connections, from the kernel's own counters, over the last few seconds."""

    def __init__(self, window: float = 10.0, gap: float = 8.0):
        self.window, self.gap = window, gap
        self.reset()

    def reset(self):
        self.last = None
        self.sent = self.received = 0
        self.samples = deque()

    def add(self, sockets: dict, now: float) -> None:
        if self.samples and now - self.samples[-1][0] > self.gap:
            self.reset()  # not measured for a while (window hidden): start again rather than average over the gap
        if self.last is not None:
            for key, (sent, received) in sockets.items():
                old_sent, old_received = self.last.get(key, (0, 0))  # a new connection counts from zero
                if sent < old_sent or received < old_received:
                    old_sent = old_received = 0  # the kernel reused the identifier for another connection
                self.sent += sent - old_sent
                self.received += received - old_received
        self.last = dict(sockets)
        self.samples.append((now, self.sent, self.received))
        while len(self.samples) > 2 and now - self.samples[1][0] >= self.window:
            self.samples.popleft()

    def speeds(self) -> tuple | None:
        """(upload, download) in bytes per second, or None until there is enough to measure."""
        if len(self.samples) < 2:
            return None
        (start, sent0, received0), (end, sent1, received1) = self.samples[0], self.samples[-1]
        if end - start < 1:
            return None
        return (sent1 - sent0) / (end - start), (received1 - received0) / (end - start)


def overdue_days(history: list, now: str, limit: int = 9) -> int | None:
    """Days since the last backup that finished without problems, if that is more than limit; else None.

    history is the runs table, newest first: (started, finished, result, summary). With a weekly schedule,
    nine days means a week was missed and two days of catching up did not help.
    """
    if not history:
        return None
    good = next((finished for _, finished, result, _ in history if result == "ok" and finished), None)
    since = good or history[-1][0]  # never a good one: count from the oldest run that is known
    try:
        days = (datetime.strptime(now, STAMP) - datetime.strptime(since, STAMP)).days
    except (TypeError, ValueError):
        return None
    return days if days >= limit else None


def history_progress(result: str | None, live: Progress | None) -> tuple[int, str, str]:
    if result == "ok":
        return 100, "100%", ""
    if live is not None:
        pct = live.percent
        return (int(pct) if pct is not None else 0,
                f"{pct:.1f}%" if pct is not None else "-", live.detail)
    return 0, "-", "Partial progress was not recorded for this historical run."
