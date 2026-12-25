#!/usr/bin/env python3
"""proton-cloud-push: back up chosen folders to Proton Drive with Proton's official CLI.

Two kinds of job, both listed in config.toml:
  [[plain]]    files are uploaded as they are, so they can be browsed in Proton Drive.
  [[archive]]  folders go into a compressed, encrypted restic repository on this PC, and the
               repository's files are then uploaded.

Commands:
  plan     show what would be uploaded and what is left out, without uploading.
  run      do the backup. Safe to stop and start again: it carries on where it left off.
  status   show the last runs.

Plain files are never removed from Proton Drive. Archives retain three verified restore points.
Expired archive snapshot records go to Trash; shared data and local originals are not deleted.
Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

GLOB_CHARS = "[]{}*?"  # the CLI treats local paths as patterns; these must not reach it as they are
DEFAULT_VIDEO_EXT = "mp4 mov mkv avi m4v mts m2ts wmv 3gp webm mpg mpeg ts flv vob insv lrv".split()
DESKTOP_ID = "local.proton_cloud_push.Desktop"
RETRY_WAITS = (600, 1800, 7200)  # seconds: a service run with problems tries the failed jobs again after these waits
WORK_FOLDERS = ("verify-", "restic-exclude-", "restore-point-")  # short-lived folders a killed run can leave behind
PAUSE_MARKER = "paused"  # file in the state folder while the owner has paused the backup in the desktop app
NO_READ_BACK = "no-read-back"  # file in the state folder while the owner has switched off the read-back of archives
CLOUD_CHECK_DAYS = {"archive": 6, "plain": 27}  # how often the cloud copy is compared with the record of uploads
# Blocks sleep except while the backup is paused. $1 is the pause marker, the rest is the systemd-inhibit command.
AWAKE_SCRIPT = (
    'marker=$1; shift; while :; do if [ -e "$marker" ]; then sleep 20; continue; fi; '
    '"$@" sh -c \'while [ ! -e "$1" ]; do sleep 20; done\' sh "$marker" || exit $?; done'
)


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def gb(n: float) -> str:
    return f"{n / 1e9:,.1f} GB" if n >= 1e8 else f"{n / 1e6:,.1f} MB"


# --------------------------------------------------------------------------- configuration


@dataclass
class Rules:
    max_video_bytes: int = 1_000_000_000
    video_ext: frozenset = frozenset(DEFAULT_VIDEO_EXT)
    exclude_names: tuple = ("*.partial",)

    def excluded_name(self, name: str) -> bool:
        low = name.lower()
        return any(fnmatch.fnmatchcase(low, pat.lower()) for pat in self.exclude_names)

    def big_video(self, name: str, size: int) -> bool:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        return ext in self.video_ext and size > self.max_video_bytes


@dataclass
class Config:
    cli: str
    remote_root: str
    batch_files: int
    rules: Rules
    state_dir: Path
    desktop_notify: bool
    ntfy_url: str
    plain: list
    archive: list
    restic: str
    restic_password_file: Path


def load_config(path: Path) -> Config:
    with open(path, "rb") as fh:
        c = tomllib.load(fh)
    p, r, n, rs = c.get("proton", {}), c.get("rules", {}), c.get("notify", {}), c.get("restic", {})
    rules = Rules(
        max_video_bytes=int(float(r.get("max_video_gb", 1.0)) * 1_000_000_000),
        video_ext=frozenset(e.lower().lstrip(".") for e in r.get("video_extensions", DEFAULT_VIDEO_EXT)),
        exclude_names=tuple(r.get("exclude_names", ["*.partial"])),
    )

    def local_path(value: str) -> Path:
        return Path(value).expanduser().resolve()

    root = p.get("remote_root", "/my-files/NAS-Backup").rstrip("/")
    if not root.startswith("/my-files/"):
        raise SystemExit("config: proton.remote_root must start with /my-files/")
    plain = [
        {**job, "source": str(local_path(job["source"]))}
        for job in c.get("plain", []) if job.get("enabled", True)
    ]
    archive = [
        {**job, "sources": [str(local_path(source)) for source in job["sources"]], "repo": str(local_path(job["repo"]))}
        for job in c.get("archive", []) if job.get("enabled", True)
    ]
    cfg = Config(
        cli=os.path.expanduser(p.get("cli", "proton-drive")),
        remote_root=root,
        batch_files=int(p.get("batch_files", 50)),
        rules=rules,
        state_dir=local_path(c.get("state", {}).get("dir", "~/.local/state/proton-cloud-push")),
        desktop_notify=bool(n.get("desktop", True)),
        ntfy_url=n.get("ntfy_url", ""),
        plain=plain,
        archive=archive,
        restic=os.path.expanduser(rs.get("binary", "restic")),
        restic_password_file=local_path(rs.get("password_file", "~/.config/proton-cloud-push/restic-password")),
    )
    validate_output_locations(cfg)
    return cfg


def source_paths(cfg: Config) -> list[Path]:
    return [Path(job["source"]) for job in cfg.plain] + [
        Path(source) for job in cfg.archive for source in job["sources"]
    ]


def paths_overlap(first: Path, second: Path) -> bool:
    # samefile also catches existing directory aliases, such as bind mounts.
    for path, root in ((first, second), (second, first)):
        if path.is_relative_to(root):
            return True
        if root.exists() and any(part.exists() and part.samefile(root) for part in (path, *path.parents)):
            return True
    return False


def validate_output_locations(cfg: Config) -> None:
    outputs = [("state.dir", cfg.state_dir)]
    if cfg.archive:
        outputs.append(("restic.password_file", cfg.restic_password_file))
        outputs.extend((f"archive {job['name']} repo", Path(job["repo"])) for job in cfg.archive)
    for source in source_paths(cfg):
        for label, path in outputs:
            if paths_overlap(path, source):
                raise SystemExit(f"config: {label} ({path}) overlaps backup source {source}")


def require_regular_output(path: Path, info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SystemExit(f"refusing to write {path}: expected a regular file without links")


def check_existing_output(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    require_regular_output(path, info)


@contextlib.contextmanager
def open_state_file(path: Path, *, append: bool = False):
    check_existing_output(path)
    flags = os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= (os.O_WRONLY | os.O_APPEND) if append else os.O_RDWR
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a" if append else "r+", encoding="utf-8") as handle:
        require_regular_output(path, os.fstat(handle.fileno()))
        yield handle


# --------------------------------------------------------------------------- choosing files


@dataclass
class Scan:
    files: list = field(default_factory=list)  # (relative posix path, size, mtime in nanoseconds)
    left_out: dict = field(default_factory=dict)  # reason -> [count, bytes]
    big_videos: list = field(default_factory=list)  # absolute paths, for restic's exclude file

    def skip(self, reason: str, size: int = 0) -> None:
        entry = self.left_out.setdefault(reason, [0, 0])
        entry[0] += 1
        entry[1] += size

    @property
    def total(self) -> int:
        return sum(f[1] for f in self.files)


def scan(source: str, rules: Rules, skip_dirs: tuple = ()) -> Scan:
    """Walk source without following links and apply the rules."""
    out = Scan()
    stack = [("", source)]
    while stack:
        rel, path = stack.pop()
        try:
            entries = list(os.scandir(path))
        except OSError:
            out.skip("unreadable folder")
            continue
        for e in entries:
            child = f"{rel}/{e.name}" if rel else e.name
            try:
                if e.is_symlink():
                    out.skip("link (shortcut to another place)")
                elif rules.excluded_name(e.name):
                    out.skip("excluded name", 0 if e.is_dir(follow_symlinks=False) else e.stat(follow_symlinks=False).st_size)
                elif e.is_dir(follow_symlinks=False):
                    if child not in skip_dirs:
                        stack.append((child, e.path))
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    if rules.big_video(e.name, st.st_size):
                        out.skip("video over the size limit", st.st_size)
                        out.big_videos.append(e.path)
                    else:
                        out.files.append((child, st.st_size, st.st_mtime_ns))
                else:
                    out.skip("not a regular file")
            except OSError:
                out.skip("unreadable file")
    out.files.sort()
    return out


# --------------------------------------------------------------------------- what was already uploaded


class State:
    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        database = directory / "state.sqlite"
        for suffix in ("", "-journal", "-wal", "-shm"):
            check_existing_output(database.with_name(database.name + suffix))
        self.db = sqlite3.connect(database, timeout=60)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS files(job TEXT, path TEXT, size INTEGER, mtime INTEGER, uploaded TEXT,
                                             PRIMARY KEY(job, path));
            CREATE TABLE IF NOT EXISTS dirs(remote TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, started TEXT, finished TEXT, result TEXT, summary TEXT);
            CREATE TABLE IF NOT EXISTS archive_points(
                seq INTEGER PRIMARY KEY, job TEXT, snapshot TEXT, stamp TEXT, catalog TEXT, status TEXT,
                UNIQUE(job, snapshot));
            CREATE TABLE IF NOT EXISTS cloud_checks(job TEXT PRIMARY KEY, checked REAL);
            CREATE TABLE IF NOT EXISTS not_read_back(job TEXT, path TEXT, PRIMARY KEY(job, path));
            """
        )

    def uploaded(self, job: str) -> dict:
        return {p: (s, m) for p, s, m in self.db.execute("SELECT path, size, mtime FROM files WHERE job=?", (job,))}

    def mark(self, job: str, rows: list) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", [(job, p, s, m, now()) for p, s, m in rows]
        )
        self.db.commit()

    def has_dir(self, remote: str) -> bool:
        return self.db.execute("SELECT 1 FROM dirs WHERE remote=?", (remote,)).fetchone() is not None

    def add_dir(self, remote: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO dirs VALUES(?)", (remote,))
        self.db.commit()

    def forget_dir(self, remote: str) -> None:
        """Stop assuming this remote folder (and those in it) exists, so that it is created again if it is gone."""
        self.db.execute("DELETE FROM dirs WHERE remote=? OR substr(remote, 1, length(?) + 1)=? || '/'", (remote, remote, remote))
        self.db.commit()

    def forget_files(self, job: str, paths: list) -> None:
        """Forget that these were uploaded, so that the next upload sends them again."""
        self.db.executemany("DELETE FROM files WHERE job=? AND path=?", [(job, path) for path in paths])
        self.db.executemany("DELETE FROM not_read_back WHERE job=? AND path=?", [(job, path) for path in paths])
        self.db.commit()

    def mark_not_read_back(self, job: str, paths: list) -> None:
        """Uploaded while the owner had the read-back switched off; it is caught up when it is on again."""
        self.db.executemany("INSERT OR IGNORE INTO not_read_back VALUES(?,?)", [(job, path) for path in paths])
        self.db.commit()

    def read_back_done(self, job: str, paths: list) -> None:
        self.db.executemany("DELETE FROM not_read_back WHERE job=? AND path=?", [(job, path) for path in paths])
        self.db.commit()

    def not_read_back(self, job: str) -> list:
        return [path for (path,) in self.db.execute("SELECT path FROM not_read_back WHERE job=? ORDER BY path", (job,))]

    def cloud_checked(self, job: str) -> float:
        row = self.db.execute("SELECT checked FROM cloud_checks WHERE job=?", (job,)).fetchone()
        return row[0] if row else 0.0

    def set_cloud_checked(self, job: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO cloud_checks VALUES(?,?)", (job, time.time()))
        self.db.commit()

    def start_run(self) -> int:
        cur = self.db.execute("INSERT INTO runs(started) VALUES(?)", (now(),))
        self.db.commit()
        return cur.lastrowid

    def end_run(self, run_id: int, result: str, summary: str) -> None:
        self.db.execute("UPDATE runs SET finished=?, result=?, summary=? WHERE id=?", (now(), result, summary, run_id))
        self.db.commit()

    def archive_points(self, job: str, status: str) -> list:
        return self.db.execute(
            "SELECT snapshot, stamp, catalog FROM archive_points WHERE job=? AND status=? ORDER BY seq DESC",
            (job, status),
        ).fetchall()

    def add_archive_point(self, job: str, snapshot: str, stamp: str, catalog: str) -> None:
        self.db.execute(
            "INSERT INTO archive_points(job,snapshot,stamp,catalog,status) VALUES(?,?,?,?, 'pending')",
            (job, snapshot, stamp, catalog),
        )
        self.db.commit()

    def set_archive_point(self, job: str, snapshot: str, status: str) -> None:
        self.db.execute("UPDATE archive_points SET status=? WHERE job=? AND snapshot=?", (status, job, snapshot))
        self.db.commit()


def pending(scanned: Scan, done: dict) -> list:
    """Files that are new or whose size or time changed since they were uploaded."""
    return [f for f in scanned.files if done.get(f[0]) != (f[1], f[2])]


# --------------------------------------------------------------------------- Proton Drive


class ProtonError(Exception):
    pass


class Mismatch(ProtonError):
    """What is stored in Proton Drive is not what was uploaded."""


def remote_join(parent: str, name: str) -> str:
    return parent + "/" + name.replace("/", "\\/")


def cli_safe(path: str, siblings: set) -> str | None:
    """A form of the local path the CLI will take literally, or None if there is no safe one.

    The CLI expands [ ] { } * ? in local paths, and has no escape for them. A ? in their place matches
    the same file; it is only used when it cannot match another file in the same folder.
    """
    if not any(ch in path for ch in GLOB_CHARS):
        return path
    folder, name = os.path.split(path)
    if any(ch in folder for ch in GLOB_CHARS):
        return None
    pattern = "".join("?" if ch in GLOB_CHARS else ch for ch in name)
    if sum(1 for s in siblings if len(s) == len(name) and fnmatch.fnmatchcase(s, pattern)) != 1:
        return None
    return os.path.join(folder, pattern)


class Proton:
    def __init__(self, cli: str, state: State, log):
        self.cli, self.state, self.log = cli, state, log

    def _call(self, args: list, timeout: float | None):
        for wait in (0, 15, 60, 180):  # the CLI's own cache can be busy if another copy of it is running
            time.sleep(wait)
            try:
                p = subprocess.run([self.cli, *args, "-j"], capture_output=True, text=True, errors="replace",
                                   timeout=timeout)
            except subprocess.TimeoutExpired:
                return 124, None, "timed out"
            except OSError as e:
                return 127, None, f"cannot start {self.cli}: {e}"
            if "SQLITE_BUSY" not in p.stderr + p.stdout and "database is locked" not in p.stderr + p.stdout:
                break
        data = None
        text = p.stdout.strip()
        if text[:1] in "{[":
            with contextlib.suppress(ValueError):
                data, _ = json.JSONDecoder().raw_decode(text)
        return p.returncode, data, self._message(p.stderr.strip() or text)

    @staticmethod
    def _message(text: str) -> str:
        """The useful line of the CLI's output: it prints source code around an internal error."""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not set(ln.strip()) <= set("=-^| ")]
        errors = [ln for ln in lines if "Error" in ln or "error" in ln or "not found" in ln or "exists" in ln]
        return (errors[0] if errors else (lines[-1] if lines else ""))[:300]

    def check_signed_in(self) -> None:
        rc, _, msg = self._call(["filesystem", "list", "/"], 120)
        if rc != 0:
            raise ProtonError(f"Proton Drive CLI is not usable (signed out, or the keyring is locked?): {msg}")

    def ensure_dir(self, remote: str) -> None:
        """Create remote and any missing folders above it. remote is under /my-files."""
        parts = remote.strip("/").split("/")
        path = "/" + parts[0]
        for name in parts[1:]:
            parent, path = path, path + "/" + name
            if self.state.has_dir(path):
                continue
            rc, _, msg = self._call(["filesystem", "create-folder", parent, name.replace("\\/", "/")], 120)
            if rc != 0 and "already exists" not in msg:
                raise ProtonError(f"cannot create {path}: {msg}")
            self.state.add_dir(path)

    def upload(self, local_paths: list, remote_dir: str, total_bytes: int):
        """Upload files into one remote folder. Returns (set of failed file names, message)."""
        timeout = 900 + total_bytes / 100_000  # assume at least 0.1 MB/s
        args = ["filesystem", "upload", "-f", "create-new-revision", "-d", "merge", "-t", *local_paths, remote_dir]
        rc, data, msg = self._call(args, timeout)
        if not isinstance(data, dict) or "failures" not in data:
            return None, msg  # nothing can be trusted about this batch
        failed = {f.get("name") for f in data["failures"]}
        if rc != 0 and not failed:
            return None, msg
        return failed, "; ".join(f"{f.get('name')}: {f.get('error')}" for f in data["failures"][:3])

    def verify(self, local: Path, remote: str, work_dir: Path) -> None:
        """Read the uploaded bytes back before trusting an archive checkpoint."""
        # A limit, so that a download stuck on a dead connection (after sleep, for example) cannot hang the
        # backup for ever. One more try after a timeout: the clock also runs while the backup is paused.
        timeout = 1800 + local.stat().st_size / 100_000
        for attempt in range(2):
            with tempfile.TemporaryDirectory(prefix="verify-", dir=work_dir) as work:
                rc, _, msg = self._call(
                    ["filesystem", "download", "-f", "rename", "-d", "merge", remote, work], timeout,
                )
                if rc == 124 and attempt == 0:
                    self.log(f"read-back of {remote} timed out; trying once more")
                    continue
                downloaded = Path(work) / local.name
                if rc != 0 or not downloaded.is_file():
                    raise ProtonError(f"archive verification download failed for {remote}: {msg}")
                with local.open("rb") as source, downloaded.open("rb") as copy:
                    if hashlib.file_digest(source, "sha256").digest() != hashlib.file_digest(copy, "sha256").digest():
                        raise Mismatch(f"archive verification mismatch: {remote}")
                return

    def names(self, folder: str) -> list:
        """The names in a remote folder that exists."""
        rc, data, msg = self._call(["filesystem", "list", folder], 120)
        if rc != 0 or not isinstance(data, list):
            raise ProtonError(f"cannot list {folder}: {msg}")
        names = []
        for item in data:
            value = item.get("name") if isinstance(item, dict) else None
            if isinstance(value, dict):
                if not value.get("ok"):
                    raise ProtonError(f"cannot read a name in {folder}")
                value = value.get("value")
            names.append(value)
        return names

    def present(self, remote: str, size: int, work_dir: Path) -> bool | None:
        """Whether a remote file can be fetched: True, False, or None if that cannot be told right now."""
        with tempfile.TemporaryDirectory(prefix="verify-", dir=work_dir) as work:
            rc, _, _ = self._call(["filesystem", "download", "-f", "rename", "-d", "merge", remote, work],
                                  1800 + size / 100_000)
            if rc == 0 and any(Path(work).iterdir()):
                return True
        if rc in (124, 127):
            return None
        try:
            self.check_signed_in()  # a failed download only means "not there" while Proton Drive itself answers
        except ProtonError:
            return None
        return False

    def archive_in_cloud(self, remote: str) -> bool:
        """Whether an archive (a restic repository) is already stored at remote."""
        parent, _, name = remote.rpartition("/")
        self.ensure_dir(parent)
        return name in self.names(parent) and "config" in self.names(remote)

    def retire_snapshot(self, remote: str, snapshot: str, catalog: str) -> None:
        # Only generated identifiers from our own successful-run ledger are eligible.
        if not re.fullmatch(r"[0-9a-f]{64}", snapshot):
            raise ProtonError("invalid archive snapshot identifier; refusing retention")
        if not re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{64}\.json", catalog):
            raise ProtonError("invalid dated archive record; refusing retention")
        for folder, name in (("snapshots", snapshot), ("restore-points", catalog)):
            parent = remote + "/" + folder
            rc, data, msg = self._call(["filesystem", "list", parent], 120)
            if rc != 0 or not isinstance(data, list):
                raise ProtonError(f"cannot check expired archive record: {msg}")
            names = []
            for item in data:
                value = item.get("name")
                if isinstance(value, dict):
                    if not value.get("ok"):
                        raise ProtonError("cannot read archive record names; refusing retention")
                    value = value.get("value")
                names.append(value)
            if name not in names:
                continue  # A previous retention attempt may already have trashed this record.
            rc, _, msg = self._call(["filesystem", "trash", parent + "/" + name], 120)
            if rc != 0:
                raise ProtonError(f"cannot retire archive record {name}: {msg}")
            rc, remaining, msg = self._call(["filesystem", "list", parent], 120)
            if rc != 0 or not isinstance(remaining, list):
                raise ProtonError(f"cannot verify archive retention: {msg}")
            for item in remaining:
                value = item.get("name")
                if isinstance(value, dict):
                    if not value.get("ok"):
                        raise ProtonError("cannot verify archive record names")
                    value = value.get("value")
                if value == name:
                    raise ProtonError(f"expired archive record is still present: {name}")


# --------------------------------------------------------------------------- jobs


class Deadline(Exception):
    pass


class Awake:
    """Keeps the PC from going to sleep while a backup works. Best effort: a backup never fails because of this.

    It is a small shell loop that holds a `systemd-inhibit` sleep block, and lets go of it while the pause
    marker of the desktop app exists: a paused backup lets the PC sleep. Pause does not hold this loop.
    """

    def __init__(self, log, marker: Path):
        self.log, self.marker, self.process, self.started, self.usable = log, marker, None, 0.0, True

    def keep(self) -> None:
        if not self.usable or (self.process is not None and self.process.poll() is None):
            return
        if self.process is not None and self.process.returncode > 0 and time.monotonic() - self.started < 30:
            self.usable = False  # refused (no permission, no login service): do not try at every batch
            self.log("could not ask the PC to stay awake; the backup continues, but pauses while the PC sleeps")
            return
        tool = shutil.which("systemd-inhibit")
        if tool is None or shutil.which("sh") is None:
            self.usable = False
            return
        try:
            self.process = subprocess.Popen(
                ["sh", "-c", AWAKE_SCRIPT, "sh", str(self.marker), tool, "--what=sleep", "--who=Proton Cloud Push",
                 "--why=A backup to Proton Drive is running", "--mode=block"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self.started = time.monotonic()
        except OSError:
            self.usable = False

    def release(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            os.killpg(self.process.pid, 15)  # its own session: the loop, the inhibitor and their sleep
            self.process.wait(timeout=10)


class Runner:
    def __init__(self, cfg: Config, state: State, log, deadline: float | None = None, awake: Awake | None = None):
        self.cfg, self.state, self.log, self.deadline, self.awake = cfg, state, log, deadline, awake
        self.proton = Proton(cfg.cli, state, log)
        self.problems: list = []
        self.published: set = set()  # archives that got their restore point in this run
        self.checked: set = set()  # restore points whose local archive passed its full check in this run

    def keep_awake(self) -> None:
        if self.awake is not None:
            self.awake.keep()

    def read_back_on(self) -> bool:
        """The owner's switch in the desktop app. On unless switched off; looked at again for every batch."""
        return not (self.cfg.state_dir / NO_READ_BACK).exists()

    def upload_tree(self, job: str, source: str, remote: str, scanned: Scan, *, verify: bool = False,
                    last: tuple = (), owner_may_skip: bool = False) -> tuple:
        """Upload what is new in scanned. Top folders named in `last` go after all others, and only when
        everything before them arrived: an archive's index must never name data that is not in the cloud.
        With owner_may_skip, the read-back is left out while the owner has it switched off; those files are
        remembered and read back by a later run (catch_up_read_back)."""
        todo = pending(scanned, self.state.uploaded(job))
        total = sum(f[1] for f in todo)
        self.log(f"[{job}] {len(scanned.files)} files chosen ({gb(scanned.total)}); to upload: {len(todo)} ({gb(total)})")
        by_dir: dict = {}
        for f in todo:
            by_dir.setdefault(f[0].rpartition("/")[0], []).append(f)
        done_files = done_bytes = failed_files = 0
        last_log = time.time()
        for rel_dir in sorted(by_dir, key=lambda folder: (folder.split("/")[0] in last, folder)):
            if failed_files and rel_dir.split("/")[0] in last:
                failed_files += len(by_dir[rel_dir])
                self.log(f"[{job}] {rel_dir} is held back because earlier files failed; the next run continues")
                continue
            local_dir = os.path.join(source, *rel_dir.split("/")) if rel_dir else source
            remote_dir = remote + ("/" + rel_dir if rel_dir else "")
            try:
                self.proton.ensure_dir(remote_dir)
                siblings = set(os.listdir(local_dir))
            except (ProtonError, OSError) as e:
                self.problems.append(f"[{job}] {rel_dir or '.'}: {e}")
                failed_files += len(by_dir[rel_dir])
                continue
            batch: list = []
            for f in by_dir[rel_dir] + [None]:
                if f is not None:
                    name = f[0].rpartition("/")[2]
                    safe = cli_safe(os.path.join(local_dir, name), siblings)
                    if safe is None:
                        self.problems.append(f"[{job}] cannot be uploaded (special characters in the name): {f[0]}")
                        failed_files += 1
                        continue
                    batch.append((f, name, safe))
                full = len(batch) >= self.cfg.batch_files or sum(len(b[2]) for b in batch) > 60_000
                if batch and (f is None or full):
                    if self.deadline and time.time() > self.deadline:
                        raise Deadline()
                    failed, msg = None, ""
                    batch_bytes = sum(b[0][1] for b in batch)
                    self.log(f"[{job}] uploading {len(batch)} files ({gb(batch_bytes)}) in {rel_dir or '.'}")
                    for attempt, wait in enumerate((0, 60, 300)):
                        time.sleep(wait)
                        self.keep_awake()
                        # The CLI gives up on the whole batch if one of its files is gone, so those are left out.
                        gone = [b for b in batch if not os.path.lexists(os.path.join(local_dir, b[1]))]
                        if gone:
                            batch = [b for b in batch if b not in gone]
                            self.log(f"[{job}] {len(gone)} file(s) no longer exist and are left out, "
                                     f"for example {gone[0][0][0]}")
                            if not batch:
                                failed = set()
                                break
                        failed, msg = self.proton.upload([b[2] for b in batch], remote_dir, sum(b[0][1] for b in batch))
                        if failed is not None and not failed:
                            break
                        self.log(f"[{job}] attempt {attempt + 1} in {rel_dir or '.'}: {msg[:200]}")
                    if failed is None:
                        self.state.forget_dir(remote_dir)  # if the remote folder is gone, the next try makes it again
                    ok = [b[0] for b in batch if failed is not None and b[1] not in failed]
                    confirmed = []
                    read_back = verify and not (owner_may_skip and not self.read_back_on())
                    for row in ok:
                        local = Path(source) / row[0]
                        try:
                            if read_back:
                                self.keep_awake()
                                self.log(f"[{job}] verifying {row[0]}")
                                self.proton.verify(local, remote + "/" + row[0], self.cfg.state_dir)
                            info = local.stat()
                            if (info.st_size, info.st_mtime_ns) != (row[1], row[2]):
                                raise ProtonError(f"source changed during upload: {row[0]}")
                            confirmed.append(row)
                        except (OSError, ProtonError) as error:
                            self.problems.append(f"[{job}] {error}")
                    ok = confirmed
                    self.state.mark(job, ok)
                    if verify and not read_back:
                        self.state.mark_not_read_back(job, [row[0] for row in ok])
                    elif verify:
                        self.state.read_back_done(job, [row[0] for row in ok])
                    done_files += len(ok)
                    done_bytes += sum(f2[1] for f2 in ok)
                    if len(ok) < len(batch):
                        failed_files += len(batch) - len(ok)
                        self.problems.append(f"[{job}] {len(batch) - len(ok)} file(s) failed in {rel_dir or '.'}: {msg[:200]}")
                    batch = []
                    if time.time() - last_log > 300:
                        last_log = time.time()
                        self.log(f"[{job}] progress: {done_files}/{len(todo)} files, {gb(done_bytes)} of {gb(total)}")
        return done_files, done_bytes, failed_files

    def run_plain(self, job: dict) -> str:
        name, source = job["name"], job["source"]
        if not os.path.isdir(source) or not os.listdir(source):
            self.problems.append(f"[{name}] source is missing or empty (is the NAS mounted?): {source}")
            return f"{name}: source not available"
        scanned = scan(source, self.cfg.rules)
        self.report_scan_errors(name, scanned)
        remote = f"{self.cfg.remote_root}/{job.get('remote', name)}"
        if self.cloud_check_due(name, "plain") and self.cloud_check(name, name, remote) is not None:
            self.state.set_cloud_checked(name)
        files, size, failed = self.upload_tree(name, source, remote, scanned)
        return f"{name}: uploaded {files} files ({gb(size)}), failed {failed}"

    def report_scan_errors(self, job: str, scanned: Scan) -> bool:
        errors = [(reason, count) for reason, (count, _) in scanned.left_out.items() if reason.startswith("unreadable")]
        for reason, count in errors:
            self.problems.append(f"[{job}] {count} {reason}(s); backup is incomplete")
        return bool(errors)

    def restic(self, repo: str, *args: str, timeout: float | None = None, progress: bool = False):
        env = dict(os.environ, RESTIC_REPOSITORY=repo, RESTIC_PASSWORD_FILE=str(self.cfg.restic_password_file))
        self.keep_awake()
        if not progress:
            return subprocess.run([self.cfg.restic, *args], env=env, capture_output=True, text=True, errors="replace",
                                  timeout=timeout)
        env["RESTIC_PROGRESS_FPS"] = "0.2"
        command = [self.cfg.restic, *args]
        tail, errors = [], []
        last_update = 0
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
            try:
                for line in process.stdout:
                    tail.append(line)
                    tail = tail[-100:]
                    try:
                        event = json.loads(line)
                    except ValueError:
                        event = {}
                    if event.get("message_type") == "status":
                        if time.monotonic() - last_update >= 10:
                            last_update = time.monotonic()
                            self.log(f"[archive] {event.get('files_done', 0)} files processed; "
                                     f"{gb(event.get('bytes_done', 0))} / {gb(event.get('total_bytes', 0))}")
                    elif line.strip():
                        self.log("[restic] " + line.strip()[:1000])
                        if event.get("message_type") == "error" and len(errors) < 20:
                            errors.append(line)
                rc = process.wait()
            except BaseException:
                process.kill()
                process.wait()
                raise
        output = "".join([line for line in errors if line not in tail] + tail)
        return subprocess.CompletedProcess(command, rc, output, output if rc else "")

    @staticmethod
    def unreadable(output: str) -> list:
        """The files restic could not read, from its JSON output."""
        items = []
        for line in output.splitlines():
            with contextlib.suppress(ValueError, AttributeError):
                event = json.loads(line)
                if event.get("message_type") == "error":
                    reason = event.get("error")
                    reason = reason.get("message", "") if isinstance(reason, dict) else str(reason or "")
                    items.append(f"{event.get('item') or 'a file'} ({reason[:120]})")
        return items

    # ----- comparing the cloud copy with the record of uploads

    def cloud_check_due(self, key: str, kind: str) -> bool:
        return time.time() - self.state.cloud_checked(key) > CLOUD_CHECK_DAYS[kind] * 86400

    def cloud_check(self, job: str, ledger: str, remote: str, keep=lambda path: True) -> int | None:
        """Find files that were uploaded but are no longer in Proton Drive (deleted there, for example) and
        forget them, so that the upload that follows sends them again. Returns how many, or None if the
        check could not be completed. It never makes a backup fail, and it never deletes anything.

        A file counts as gone only if it is missing from its folder's listing AND cannot be downloaded: if
        such a file can be downloaded after all, listings cannot be trusted and nothing at all is changed.
        """
        nfc = lambda text: unicodedata.normalize("NFC", text)  # noqa: E731
        by_dir: dict = {}
        for path, (size, _) in self.state.uploaded(ledger).items():
            if keep(path):
                by_dir.setdefault(path.rpartition("/")[0], []).append((path, size))
        if not by_dir:
            return 0
        self.log(f"[{job}] checking that {sum(map(len, by_dir.values()))} uploaded files in {len(by_dir)} folders "
                 "are still in Proton Drive")
        listings: dict = {}

        def listed(folder: str):
            """The names in a remote folder, or None if the folder is not there."""
            if folder not in listings:
                parent, _, name = folder.rpartition("/")
                above = listed(parent) if parent.count("/") else set()
                if parent.count("/") and (above is None or nfc(name) not in above):
                    listings[folder] = None
                else:
                    listings[folder] = {nfc(n) for n in self.proton.names(folder) if isinstance(n, str)}
            return listings[folder]

        gone_folders: dict = {}  # topmost missing folder -> confirmed by a download or not
        forgotten = unknown = 0
        try:
            for rel_dir in sorted(by_dir):
                self.keep_awake()
                remote_dir = remote + ("/" + rel_dir if rel_dir else "")
                have = listed(remote_dir)
                missing = [row for row in by_dir[rel_dir] if have is None or nfc(row[0].rpartition("/")[2]) not in have]
                if not missing:
                    continue
                top = remote_dir
                while have is None and listed(top.rpartition("/")[0]) is None:
                    top = top.rpartition("/")[0]
                confirmed = gone_folders.get(top) if have is None else None
                if confirmed is None:
                    path, size = min(missing, key=lambda row: row[1])
                    there = self.proton.present(remote + "/" + path, size, self.cfg.state_dir)
                    if there:
                        self.log(f"[{job}] Proton Drive's folder listing is not complete ({path} is not listed but "
                                 "can be downloaded); the check is skipped and nothing was changed")
                        return None
                    confirmed = there is False
                    if have is None:
                        gone_folders[top] = confirmed
                if not confirmed:
                    unknown += len(missing)
                    continue
                if have is None:
                    self.state.forget_dir(top)
                self.state.forget_files(ledger, [row[0] for row in missing])
                forgotten += len(missing)
        except (ProtonError, OSError) as error:
            self.log(f"[{job}] the check of the cloud copy could not be completed ({str(error)[:200]}); the backup goes on")
            return None
        if forgotten:
            self.log(f"[{job}] {forgotten} uploaded file(s) are no longer in Proton Drive; they are uploaded again")
        if unknown:
            self.log(f"[{job}] {unknown} file(s) could not be checked this time")
            return None
        return forgotten

    def retain_archive_points(self, job: str, remote: str) -> None:
        for snapshot, _stamp, catalog in self.state.archive_points(job, "complete")[3:]:
            self.proton.retire_snapshot(remote, snapshot, catalog)
            self.state.set_archive_point(job, snapshot, "retired")
            self.log(f"[{job}] retired old restore point {catalog} to Proton Trash")

    def retire_old_points(self, name: str, identity: str, remote: str) -> None:
        """Retention must never stand in the way of a backup: a failure is reported and tried again next time."""
        try:
            self.retain_archive_points(identity, remote)
        except ProtonError as error:
            self.problems.append(f"[{name}] an old restore point could not be retired yet: {error}")

    def run_archive(self, job: dict) -> str:
        name, repo = job["name"], job["repo"]
        remote = f"{self.cfg.remote_root}/{job.get('remote', 'Archives/' + name)}"
        # Versioned checkpoints require read-back verification, including files marked by older releases.
        identity = f"archive-v2:{name}:{remote}"
        self.retire_old_points(name, identity, remote)
        if identity in self.published:  # tried again in the same run only because retention had a problem
            return f"{name}: restore point already published in this run"
        waiting = self.state.archive_points(identity, "pending")
        if waiting:
            return self.publish_archive(name, repo, remote, identity, waiting[0])
        sources = [s for s in job["sources"] if os.path.isdir(s) and os.listdir(s)]
        missing = [s for s in job["sources"] if s not in sources]
        if missing:
            self.problems.append(f"[{name}] source missing or empty, archive not updated: {', '.join(missing)}")
            return f"{name}: source not available"
        pw = self.cfg.restic_password_file
        if not (pw.exists() and os.path.isdir(repo) and self.restic(repo, "cat", "config").returncode == 0):
            # No usable local archive. A new one is created only for a location that has never been uploaded:
            # a new archive under an old one's cloud folder would replace its key and make every restore point
            # unreadable. A missing disk (the folder is then simply empty) must end here, not in a new archive.
            if os.path.isdir(repo) and os.listdir(repo):
                reason = (f"the archive password file {pw} is missing" if not pw.exists()
                          else "the archive password does not open it, or it is damaged")
                self.problems.append(f"[{name}] the local archive in {repo} cannot be opened: {reason}. Nothing was changed.")
                return f"{name}: local archive cannot be opened"
            known = (self.state.uploaded(identity) or self.state.archive_points(identity, "complete")
                     or self.state.archive_points(identity, "retired"))
            if known or self.proton.archive_in_cloud(remote):
                self.problems.append(
                    f"[{name}] the local archive folder {repo} is missing or empty, but this archive is already in "
                    "Proton Drive. A new one was NOT created, because it would make the cloud copy unreadable. "
                    "Is the disk with that folder mounted?")
                return f"{name}: local archive is missing; nothing was uploaded"
            if not pw.exists():
                pw.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(pw, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as fh:
                    fh.write(secrets.token_urlsafe(32) + "\n")
                self.log(f"[{name}] NEW archive password written to {pw}. Keep a copy somewhere else (Proton Pass): "
                         "without it the archive cannot be opened.")
            os.makedirs(repo, exist_ok=True)
            r = self.restic(repo, "init")
            if r.returncode != 0:
                self.problems.append(f"[{name}] restic init failed: {r.stderr[-300:]}")
                return f"{name}: archive could not be created"
        scans = [scan(source, self.cfg.rules) for source in sources]
        scan_errors = [self.report_scan_errors(name, scanned) for scanned in scans]
        if any(scan_errors):
            return f"{name}: source scan incomplete; archive not published"
        big = [path for scanned in scans for path in scanned.big_videos]
        escape = lambda p: "".join("\\" + ch if ch in "\\*?[" else ch for ch in p)  # noqa: E731
        self.log(f"[{name}] compressing and encrypting the archive locally")
        with tempfile.TemporaryDirectory(prefix="restic-exclude-", dir=self.cfg.state_dir) as work:
            exclude_file = Path(work) / "exclude.txt"
            exclude_file.write_text("".join(escape(p) + "\n" for p in big), encoding="utf-8")
            args = ["backup", "--json", "--tag", "proton-cloud-push", "--host", "proton-cloud-push",
                    "--exclude-file", str(exclude_file)]
            for pat in self.cfg.rules.exclude_names:
                args += ["--iexclude", pat]
            r = self.restic(repo, *args, *sources, progress=True)
        if r.returncode != 0:  # Code 3 is an incomplete snapshot, not a publishable restore point.
            unreadable = self.unreadable(r.stderr)
            if r.returncode == 3 and unreadable:
                self.problems.append(
                    f"[{name}] {len(unreadable)} file(s) could not be read (changed or removed while they were "
                    f"being archived?), so no restore point was made: {'; '.join(unreadable[:3])}")
            else:
                self.problems.append(f"[{name}] restic backup failed: {r.stderr[-300:]}")
            return f"{name}: archive not updated"
        snapshot_id = None
        for line in r.stdout.splitlines():
            with contextlib.suppress(ValueError):
                event = json.loads(line)
                if event.get("message_type") == "summary":
                    snapshot_id = event.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{8,64}", snapshot_id):
            raise ProtonError(f"[{name}] restic did not identify its completed snapshot")
        result = self.restic(repo, "snapshots", "--json", snapshot_id)
        if result.returncode:
            raise ProtonError(f"[{name}] cannot inspect completed snapshot")
        snapshots = json.loads(result.stdout)
        if len(snapshots) != 1 or not re.fullmatch(r"[0-9a-f]{64}", snapshots[0].get("id", "")):
            raise ProtonError(f"[{name}] ambiguous completed snapshot")
        snapshot_id = snapshots[0]["id"]
        stamp = snapshots[0]["time"]
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        catalog = f"{date}-{snapshot_id}.json"
        self.state.add_archive_point(identity, snapshot_id, stamp, catalog)
        return self.publish_archive(name, repo, remote, identity, (snapshot_id, stamp, catalog))

    def publish_archive(self, name: str, repo: str, remote: str, identity: str, point: tuple) -> str:
        snapshot, stamp, catalog = point
        if not os.path.isdir(repo) or not os.listdir(repo):
            self.problems.append(f"[{name}] the local archive folder {repo} is missing or empty, and a restore point "
                                 "in it is waiting to be uploaded. Is the disk with that folder mounted?")
            return f"{name}: local archive is missing; nothing was uploaded"
        if (identity, snapshot) not in self.checked:  # once per run: nothing writes to the archive in between
            self.log(f"[{name}] checking the archive before upload")
            c = self.restic(repo, "check", "--read-data", progress=True)
            if c.returncode != 0:
                self.problems.append(f"[{name}] restic check failed, archive NOT uploaded: {c.stderr[-300:]}")
                return f"{name}: archive failed its check"
            self.checked.add((identity, snapshot))
        scanned = scan(repo, Rules(max_video_bytes=1 << 62, exclude_names=()), skip_dirs=("locks", "snapshots"))
        if self.report_scan_errors(name, scanned):
            return f"{name}: archive scan failed; restore point not published"
        if self.cloud_check_due(identity, "archive"):
            self.check_archive_in_cloud(name, repo, remote, identity, snapshot)
        self.catch_up_read_back(name, identity, repo, remote)
        files, size, failed = self.upload_tree(identity, repo, remote, scanned, verify=True, last=("index",),
                                               owner_may_skip=True)
        if failed:
            return f"{name}: {failed} archive files failed; restore point not published (will resume)"
        failure = self.upload_point(name, repo, remote, identity, point)  # two small files: always read back
        if failure:
            return failure
        self.state.set_archive_point(identity, snapshot, "complete")
        self.published.add(identity)
        self.retire_old_points(name, identity, remote)
        skipped = len(self.state.not_read_back(identity))
        if skipped:
            return (f"{name}: restore point {catalog} published; {skipped} archive files are NOT read back "
                    f"(the check is switched off); uploaded {files} data files ({gb(size)}); keeping latest 3")
        return f"{name}: verified restore point {catalog}; uploaded {files} data files ({gb(size)}); keeping latest 3"

    def catch_up_read_back(self, name: str, identity: str, repo: str, remote: str) -> None:
        """Read back the archive files that were uploaded while the owner had the check switched off.
        A file that turns out to be stored wrongly is forgotten, so the upload that follows sends it again."""
        waiting = self.state.not_read_back(identity)
        if not waiting or not self.read_back_on():
            return
        self.log(f"[{name}] reading back {len(waiting)} archive files that were uploaded without that check")
        uploaded = self.state.uploaded(identity)
        bad = unknown = 0
        for path in waiting:
            local = Path(repo) / path
            if path not in uploaded or not local.is_file():
                self.state.read_back_done(identity, [path])
                continue
            if not self.read_back_on():
                self.log(f"[{name}] the read-back was switched off; the rest stays for later")
                return
            self.keep_awake()
            self.log(f"[{identity}] verifying {path}")
            try:
                self.proton.verify(local, remote + "/" + path, self.cfg.state_dir)
                self.state.read_back_done(identity, [path])
            except Mismatch:
                bad += 1
                self.state.forget_files(identity, [path])
            except (ProtonError, OSError) as error:
                unknown += 1
                self.log(f"[{name}] {path} could not be read back this time: {str(error)[:200]}")
        if bad:
            self.log(f"[{name}] {bad} file(s) were not stored correctly in Proton Drive; they are uploaded again")
        if unknown:
            self.problems.append(f"[{name}] {unknown} archive file(s) could not be read back yet; the next run tries again")

    def check_archive_in_cloud(self, name: str, repo: str, remote: str, identity: str, publishing: str) -> None:
        """The archive's shared files, then the two small files of each restore point that is kept."""
        complete = self.cloud_check(name, identity, remote, keep=lambda path: not path.startswith("snapshots/")) is not None
        kept = {f"snapshots/{point[0]}": point for point in self.state.archive_points(identity, "complete")[:3]
                if point[0] != publishing}
        lost = self.cloud_check(name, identity, remote, keep=lambda path: path in kept)
        records = {point[2]: point for point in kept.values()}
        lost_records = self.cloud_check(name, identity + ":catalog", remote + "/restore-points", keep=lambda path: path in records)
        if lost or lost_records:
            again = {point for path, point in kept.items() if path not in self.state.uploaded(identity)}
            again |= {point for path, point in records.items() if path not in self.state.uploaded(identity + ":catalog")}
            for point in sorted(again, key=lambda point: point[1]):
                try:
                    failure = self.upload_point(name, repo, remote, identity, point)
                except OSError as error:
                    failure = str(error)
                if failure:
                    complete = False
                    self.problems.append(f"[{name}] restore point {point[2]} is missing from Proton Drive and could "
                                         f"not be put back: {failure}")
                else:
                    self.log(f"[{name}] restore point {point[2]} was missing from Proton Drive and is uploaded again")
        if complete and lost is not None and lost_records is not None:
            self.state.set_cloud_checked(identity)

    def upload_point(self, name: str, repo: str, remote: str, identity: str, point: tuple) -> str:
        """Upload and read back the two small files that make a restore point visible. Returns what failed, or ''."""
        snapshot, stamp, catalog = point
        snapshot_path = Path(repo) / "snapshots" / snapshot
        info = snapshot_path.stat()
        selected = Scan(files=[(f"snapshots/{snapshot}", info.st_size, info.st_mtime_ns)])
        _, _, failed = self.upload_tree(identity, repo, remote, selected, verify=True)
        if failed:
            return f"{name}: snapshot not verified; will resume"
        with tempfile.TemporaryDirectory(prefix="restore-point-", dir=self.cfg.state_dir) as work:
            directory = Path(work)
            record = directory / catalog
            record.write_text(json.dumps({
                "date": stamp, "snapshot": snapshot, "repository": remote,
                "restore": f"Download the shared repository, then: restic -r <downloaded-repository> restore {snapshot} --target <restore-directory>",
            }, indent=2), encoding="utf-8")
            scanned = scan(work, Rules(exclude_names=()))
            _, _, failed = self.upload_tree(identity + ":catalog", work, remote + "/restore-points", scanned, verify=True)
        return f"{name}: dated restore record not verified; will resume" if failed else ""


# --------------------------------------------------------------------------- commands


@contextlib.contextmanager
def single_instance(state_dir: Path, wait: bool = False):
    """One backup at a time. With wait (a scheduled run), a second one waits for its turn instead of failing."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open_state_file(state_dir / "lock") as fh:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    if not wait:
                        raise
                    print(f"{now()} another backup is running; this one starts when it has finished", flush=True)
                    fcntl.flock(fh, fcntl.LOCK_EX)
        except OSError:
            raise SystemExit("proton-cloud-push is already running") from None
        yield


def notify_desktop(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        with contextlib.suppress(Exception):
            subprocess.run(
                ["notify-send", "--app-name=Proton Cloud Push", "--urgency=critical", "--icon=dialog-error",
                 f"--hint=string:desktop-entry:{DESKTOP_ID}", title, body],
                timeout=10,
            )


def notify(cfg: Config, title: str, body: str) -> None:
    if cfg.desktop_notify and os.environ.get("PROTON_CLOUD_PUSH_SERVICE") != "1":
        notify_desktop(title, body)
    if cfg.ntfy_url:
        with contextlib.suppress(Exception):
            req = urllib.request.Request(cfg.ntfy_url, data=body.encode(), headers={"Title": title})
            urllib.request.urlopen(req, timeout=15)


def notify_service_exit(config_path: Path) -> int:
    result = os.environ.get("SERVICE_RESULT", "success")
    if result == "success":
        return 0
    try:
        with config_path.open("rb") as handle:
            desktop_enabled = tomllib.load(handle).get("notify", {}).get("desktop", True)
    except (OSError, ValueError, AttributeError):
        desktop_enabled = True
    if desktop_enabled:
        notify_desktop("Proton Cloud Push backup failed", "Open Proton Cloud Push and select Activity for details.")
    return 0


def cmd_plan(cfg: Config, only: str | None) -> int:
    state = State(cfg.state_dir)
    print(f"Destination: {cfg.remote_root} in Proton Drive. No files will be uploaded.\n")
    for job in cfg.plain:
        if only and job["name"] != only:
            continue
        s = scan(job["source"], cfg.rules)
        todo = pending(s, state.uploaded(job["name"]))
        print(f"[plain] {job['name']}: {job['source']}")
        print(f"   chosen:    {len(s.files):>7} files  {gb(s.total)}")
        for reason, (count, size) in sorted(s.left_out.items()):
            print(f"   left out:  {count:>7} {reason}  {gb(size)}")
        print(f"   to upload: {len(todo):>7} files  {gb(sum(f[1] for f in todo))}\n")
    for job in cfg.archive:
        if only and job["name"] != only:
            continue
        print(f"[archive] {job['name']}: repository {job['repo']}")
        for src in job["sources"]:
            s = scan(src, cfg.rules)
            left = ", ".join(f"{c} {r}" for r, (c, _) in sorted(s.left_out.items())) or "nothing"
            print(f"   {src}: {len(s.files)} files {gb(s.total)}; left out: {left}")
        print()
    state.db.close()
    return 0


def clear_work_folders(state_dir: Path) -> None:
    """Remove short-lived folders that a killed run left in the state folder. Called while holding the lock."""
    for entry in state_dir.iterdir():
        if entry.name.startswith(WORK_FOLDERS) and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def cmd_run(cfg: Config, only: str | None, max_hours: float | None, retry_waits: tuple = ()) -> int:
    service = os.environ.get("PROTON_CLOUD_PUSH_SERVICE") == "1"
    with single_instance(cfg.state_dir, wait=service), contextlib.ExitStack() as cleanup:
        state = State(cfg.state_dir)
        cleanup.callback(state.db.close)
        log_file = cleanup.enter_context(open_state_file(cfg.state_dir / "proton-cloud-push.log", append=True))

        def log(msg: str) -> None:
            line = f"{now()} {msg}"
            print(line, flush=True)
            log_file.write(line + "\n")
            log_file.flush()

        with contextlib.suppress(OSError):
            clear_work_folders(cfg.state_dir)
        awake = Awake(log, cfg.state_dir / PAUSE_MARKER) if service and sys.platform == "linux" else None
        if awake is not None:
            cleanup.callback(awake.release)
            awake.keep()
        run_id = state.start_run()
        deadline = time.time() + max_hours * 3600 if max_hours else None
        runner = Runner(cfg, state, log, deadline, awake)
        todo = [(kind, job, fn)
                for kind, jobs, fn in (("archive", cfg.archive, runner.run_archive), ("plain", cfg.plain, runner.run_plain))
                for job in jobs if not only or job["name"] == only]
        order = [job["name"] for _, job, _ in todo]
        summaries: dict = {}
        result, timed_out = "ok", False
        try:
            # One job's trouble never stops the others, and jobs that had problems are tried again after a wait.
            for attempt, wait in enumerate((0, *retry_waits)):
                if wait:
                    if deadline and time.time() + wait > deadline:
                        break
                    log(f"{len(todo)} job(s) had problems; trying again in {wait // 60} minutes "
                        f"(try {attempt + 1} of {len(retry_waits) + 1})")
                    time.sleep(wait)
                runner.problems = []
                again = []
                try:
                    runner.proton.check_signed_in()
                except (ProtonError, OSError, subprocess.SubprocessError) as error:
                    runner.problems.append(str(error))
                    again = todo
                else:
                    for kind, job, fn in todo:
                        before = len(runner.problems)
                        log(f"[{job['name']}] start ({kind})")
                        try:
                            summaries[job["name"]] = fn(job)
                        except Deadline:
                            raise
                        except Exception as error:  # noqa: BLE001 - report it and go on with the next job
                            if not isinstance(error, (ProtonError, OSError, subprocess.SubprocessError)):
                                where = " | ".join(line.strip() for line in traceback.format_exc().splitlines()[-7:])
                                log(f"[{job['name']}] unexpected error: {where[:1500]}")  # one line: the app reads this log
                            runner.problems.append(f"[{job['name']}] {error}" if str(error) else f"[{job['name']}] {error!r}")
                            summaries[job["name"]] = f"{job['name']}: stopped by an error; the next run continues"
                        log(summaries[job["name"]])
                        if len(runner.problems) > before:
                            again.append((kind, job, fn))
                for problem in runner.problems[:50]:
                    log("PROBLEM " + problem)
                todo = again
                if not todo:
                    break
        except Deadline:
            timed_out = True
        lines = [summaries[name] for name in order if name in summaries]
        if timed_out:
            result = "unfinished"
            lines.append("time limit reached; the next run carries on")
        if runner.problems:
            result = "problems"
        summary = "; ".join(lines) or "nothing ran"
        log(f"finished: {result}. {summary}")
        state.end_run(run_id, result, summary + ("" if not runner.problems else f" | {len(runner.problems)} problem(s): " + runner.problems[0][:200]))
        if result == "problems":
            notify(cfg, "proton-cloud-push had problems", f"{len(runner.problems)} problem(s). {runner.problems[0][:200]}")
        return {"ok": 0, "unfinished": 0, "problems": 1}[result]


def cmd_status(cfg: Config) -> int:
    state = State(cfg.state_dir)
    rows = state.db.execute("SELECT started, finished, result, summary FROM runs ORDER BY id DESC LIMIT 8").fetchall()
    if not rows:
        print("No runs yet.")
    for started, finished, result, summary in rows:
        print(f"{started} -> {finished or 'did not finish'}  {result or '-'}\n    {summary or ''}")
    for job, count, size in state.db.execute("SELECT job, COUNT(*), SUM(size) FROM files GROUP BY job"):
        print(f"uploaded so far [{job}]: {count} files, {gb(size or 0)}")
    state.db.close()
    return 0


def cmd_needs_resume(cfg: Config) -> int:
    db_path = cfg.state_dir / "state.sqlite"
    if not db_path.is_file():
        return 1
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        latest = db.execute("SELECT result FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_points'").fetchone()
        pending_archive = table and db.execute("SELECT 1 FROM archive_points WHERE status='pending' LIMIT 1").fetchone()
    # An interrupted run has no result; an unfinished run or one with problems may also have files left.
    return 0 if pending_archive or (latest is not None and latest[0] != "ok") else 1


def run_with_read_only_sources(cfg: Config, only: str | None, max_hours: float | None, argv: list[str]) -> int:
    if sys.platform != "linux":
        return cmd_run(cfg, only, max_hours, RETRY_WAITS)

    sources = source_paths(cfg)
    marker = "PROTON_CLOUD_PUSH_READ_ONLY"
    if os.environ.get(marker) == "1":
        for path in sources:
            if path.is_dir() and not (os.statvfs(path).f_flag & os.ST_RDONLY):
                raise SystemExit(f"refusing to back up writable source: {path}")
        return cmd_run(cfg, only, max_hours, RETRY_WAITS)
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise SystemExit("bubblewrap (bwrap) is required to mount the Linux backup sources read-only")
    # A plain root bind marks device nodes unusable; Bun/Proton needs /dev/null and /dev/urandom.
    command = [bwrap, "--die-with-parent", "--bind", "/", "/", "--dev", "/dev", "--setenv", marker, "1"]
    for source in dict.fromkeys(sources):
        command.extend(("--ro-bind-try", str(source), str(source)))
    command.extend(("--", sys.executable, "-B", str(Path(__file__).resolve()), *argv))
    result = subprocess.run(command)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(description="Back up folders to Proton Drive.")
    ap.add_argument("--config", type=Path, default=Path(__file__).with_name("config.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--job", help="only this job")
        if name == "run":
            sp.add_argument("--max-hours", type=float, help="stop cleanly after this long; the next run carries on")
    status = sub.add_parser("status")
    status.add_argument("--needs-resume", action="store_true", help="exit 0 if the latest run did not finish successfully")
    sub.add_parser("notify-service-exit")
    a = ap.parse_args(argv)
    if a.cmd == "notify-service-exit":
        return notify_service_exit(a.config)
    cfg = load_config(a.config)
    if a.cmd == "plan":
        return cmd_plan(cfg, a.job)
    if a.cmd == "run":
        return run_with_read_only_sources(cfg, a.job, a.max_hours, argv)
    if a.needs_resume:
        return cmd_needs_resume(cfg)
    return cmd_status(cfg)


if __name__ == "__main__":
    sys.exit(main())
