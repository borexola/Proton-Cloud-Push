#!/usr/bin/env python3
"""Restore from Proton Drive for proton-cloud-push.

Kept apart from the uploader (proton_cloud_push.py): it reads the uploader's config and state and
changes neither. The rules it keeps:

  * Uploads go first. No Proton CLI call starts while a backup is running or queued, and a call in
    flight is stopped as soon as a backup starts. The restore then waits and carries on by itself.
    A backup the owner paused in the app does not count as running, so pausing lets a restore go ahead.
  * Nothing that exists is overwritten or deleted. A restore goes into a new folder. Backup sources,
    local archive repositories and the app's state folder are refused as destinations, and on Linux
    they are mounted read-only for the restore.
  * Nothing is trusted before it is checked: archive files by their SHA-256 names, plain files by the
    size and SHA-1 Proton recorded, the archive by `restic check`, restored files by `restic --verify`.

Commands:
  run      carry out the request in <state>/restore-request.json (the desktop app starts this).
  status   print the last restore's status.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import proton_cloud_push as cb
import proton_cloud_push_control as control

UNIT = "proton-cloud-push-restore.service"
BACKUP_UNITS = "proton-cloud-push*.service"
REQUEST, STATUS, LOG = "restore-request.json", "restore-status.json", "restore.log"
MARKER = "PROTON-CLOUD-PUSH-DOWNLOAD.txt"
SANDBOX = "PROTON_CLOUD_PUSH_RESTORE_SANDBOX"
CATALOG = re.compile(r"\d{8}T\d{6}Z-([0-9a-f]{64})\.json")
HEX64 = re.compile(r"[0-9a-f]{64}")
SPARE_BYTES = 2_000_000_000  # always left free on the destination disk
UNFINISHED = ("waiting", "running")


class RestoreError(Exception):
    """The restore cannot go on. The message is written for the owner."""


class Incomplete(RestoreError):
    """Some files could not be fetched. Running the same request again retries only those."""


class Preempted(Exception):
    """A backup started during a CLI call; the call was stopped."""


class Cancelled(BaseException):
    pass


# --------------------------------------------------------------------------- what can be restored


def restore_jobs(cfg: cb.Config) -> list[dict]:
    jobs = [
        {"name": job["name"], "kind": "plain", "remote": f"{cfg.remote_root}/{job.get('remote', job['name'])}",
         "sources": [job["source"]], "ledger": job["name"]}
        for job in cfg.plain
    ]
    for job in cfg.archive:
        remote = f"{cfg.remote_root}/{job.get('remote', 'Archives/' + job['name'])}"
        jobs.append({"name": job["name"], "kind": "archive", "remote": remote, "sources": list(job["sources"]),
                     "ledger": f"archive-v2:{job['name']}:{remote}"})
    return jobs


def find_job(cfg: cb.Config, name: str) -> dict:
    for job in restore_jobs(cfg):
        if job["name"] == name:
            return job
    raise RestoreError(f"There is no backup named {name!r} in the configuration.")


def _read_only(state_dir: Path):
    path = state_dir / "state.sqlite"
    if not path.is_file():
        return None
    return contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2))


def known_points(state_dir: Path, job: dict) -> list[tuple]:
    """(date, record name) of this PC's verified restore points, newest first. The cloud is checked at run time."""
    opened = _read_only(state_dir)
    if opened is None or job["kind"] != "archive":
        return []
    try:
        with opened as db:
            return db.execute(
                "SELECT stamp, catalog FROM archive_points WHERE job=? AND status='complete' ORDER BY seq DESC LIMIT 3",
                (job["ledger"],),
            ).fetchall()
    except sqlite3.Error:
        return []


def estimate(state_dir: Path, job: dict, path: str = "") -> tuple | None:
    """(files, bytes) this PC recorded as uploaded for the job, or None when that is not known."""
    opened = _read_only(state_dir)
    if opened is None:
        return None
    try:
        with opened as db:
            if job["kind"] == "plain" and path:
                like = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
                row = db.execute(
                    "SELECT COUNT(*), SUM(size) FROM files WHERE job=? AND (path=? OR path LIKE ? ESCAPE '\\')",
                    (job["ledger"], path, like),
                ).fetchone()
            else:
                row = db.execute("SELECT COUNT(*), SUM(size) FROM files WHERE job=?", (job["ledger"],)).fetchone()
    except sqlite3.Error:
        return None
    return (row[0], row[1] or 0) if row and row[0] else None


# --------------------------------------------------------------------------- giving way to uploads


def lock_is_held(path: Path) -> bool:
    """Whether another process holds a lock on path. Reads /proc/locks, so it can never take the lock itself."""
    try:
        info = os.stat(path)
        key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
        with open("/proc/locks", encoding="ascii", errors="replace") as handle:
            return any(key in line.split() for line in handle)
    except OSError:
        return False


def backup_units_busy() -> bool:
    """Whether a backup service is running or waiting in systemd's queue."""
    try:
        shown = subprocess.run(
            ["systemctl", "--user", "show", BACKUP_UNITS, "-p", "Id", "-p", "ActiveState", "-p", "Job"],
            capture_output=True, text=True, timeout=20,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    for block in shown.strip().split("\n\n"):
        unit = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if unit.get("Id", UNIT) == UNIT:
            continue
        if unit.get("ActiveState") in ("activating", "active", "deactivating", "reloading"):
            return True
        if unit.get("Job", "") not in ("", "0"):
            return True
    return False


def uploads_busy(state_dir: Path, cli_name: str = "proton-drive", pattern: str = control.BACKUP_UNITS,
                 exclude: tuple = control.NOT_BACKUPS) -> bool:
    state = control.backup_state(pattern, cli_name, exclude)
    if state == "paused":
        return False  # the owner paused the backup and none of its Proton calls is in flight
    return state != "idle" or lock_is_held(state_dir / "lock") or backup_units_busy()


# --------------------------------------------------------------------------- requests and status


def inside(path: Path, root: Path) -> bool:
    """Whether path is root or lies in it, also through a link or a second mount of the same folder."""
    if path == root or path.is_relative_to(root):
        return True
    if not root.exists():
        return False
    return any(part.exists() and part.samefile(root) for part in (path, *path.parents))


def protected_paths(cfg: cb.Config) -> list[Path]:
    paths = cb.source_paths(cfg) + [Path(job["repo"]) for job in cfg.archive]
    return paths + [cfg.state_dir, cfg.restic_password_file]


def check_destination(cfg: cb.Config, destination: Path) -> Path:
    destination = Path(destination).expanduser()
    if not destination.is_absolute():
        raise RestoreError("Choose a full folder path for the restore, for example /home/you/Restores.")
    destination = destination.resolve()
    if any(ch in str(destination) for ch in cb.GLOB_CHARS):
        raise RestoreError(f"Choose a folder without [ ] {{ }} * ? in its path; Proton's tool misreads them: {destination}")
    for path in protected_paths(cfg):
        if inside(destination, path):
            raise RestoreError(
                f"Choose another folder. {destination} is inside {path}, which the backup uses and a restore must not change."
            )
    if destination.exists() and not destination.is_dir():
        raise RestoreError(f"{destination} is a file, not a folder.")
    return destination


def merge_into(source: Path, destination: Path) -> None:
    """Move what is in source into destination, which is this restore's own new folder (it may already hold
    part of the same restore point from an earlier try)."""
    for item in list(source.iterdir()):
        there = destination / item.name
        if item.is_dir() and not item.is_symlink() and there.is_dir() and not there.is_symlink():
            merge_into(item, there)
        else:
            os.replace(item, there)


def make_request(cfg: cb.Config, job_name: str, point: str, path: str, destination: str | Path) -> dict:
    """Check a restore the owner asked for and describe it. Nothing is created here."""
    job = find_job(cfg, job_name)
    where = check_destination(cfg, Path(destination))
    path = path.strip()
    if job["kind"] == "archive":
        point = point or "latest"
        if point != "latest" and not CATALOG.fullmatch(point):
            raise RestoreError("That restore point is not one this app made.")
        path = path.rstrip("/")
        if path and not path.startswith("/"):
            raise RestoreError(
                "For an archive, give the original full path of the folder or file, for example "
                + job["sources"][0] + "/Some Folder"
            )
    else:
        point = ""
        path = path.strip("/")
    if path and any(part in ("", ".", "..") for part in path.strip("/").split("/")):
        raise RestoreError("The folder or file to restore cannot contain '..' or empty parts.")
    stamp = time.strftime("%Y-%m-%d %H%M%S")
    label = re.sub(r"[^\w .()+,=@-]", "_", job["name"]).strip(" .") or "backup"
    result = where / f"Proton restore - {label} - {stamp}"
    number = 1
    while result.exists() or result.is_symlink():  # always a new folder, never one that is already there
        number += 1
        result = where / f"Proton restore - {label} - {stamp} ({number})"
    return {
        "id": f"{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}", "created": cb.now(),
        "job": job["name"], "kind": job["kind"], "point": point, "path": path,
        "destination": str(where), "result_dir": str(result),
        "download_dir": str(where / f"Proton archive download - {label}") if job["kind"] == "archive" else "",
    }


def check_request(cfg: cb.Config, request: dict) -> None:
    """A request file is only believed when it still says what make_request would have allowed."""
    try:
        where = check_destination(cfg, Path(request["destination"]))
        result, download = Path(request["result_dir"]), request["download_dir"]
        job = find_job(cfg, request["job"])
        good = (result.parent == where and result.name.startswith("Proton restore - ")
                and job["kind"] == request["kind"] and isinstance(request["id"], str)
                and isinstance(request["point"], str) and isinstance(request["path"], str))
        if job["kind"] == "archive":
            good = good and Path(download).parent == where and Path(download).name.startswith("Proton archive download - ")
    except (KeyError, TypeError):
        good = False
    if not good:
        raise RestoreError("The saved restore request is not valid. Start the restore again from the app.")


def write_json(path: Path, data: dict) -> None:
    cb.check_existing_output(path)
    temporary = path.with_name(path.name + ".tmp")
    cb.check_existing_output(temporary)
    temporary.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_request(cfg: cb.Config, request: dict) -> None:
    cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(cfg.state_dir / REQUEST, request)
    Status(cfg.state_dir / STATUS, request)(state="waiting", phase="Starting", force=True)


def launch_argv(config_path: Path) -> list[str]:
    """Run the restore as its own systemd unit, so it outlives the app window and can be stopped cleanly."""
    return [
        "systemd-run", "--user", "--collect", "--quiet", f"--unit={UNIT}",
        "--description=proton-cloud-push: restore from Proton Drive",
        "--property=Nice=10", "--property=IOSchedulingClass=idle",
        sys.executable or "/usr/bin/python3", "-B", str(Path(__file__).resolve()),
        "--config", str(config_path), "run",
    ]


class Status:
    """The restore's state, as the desktop app reads it."""

    def __init__(self, path: Path, request: dict):
        self.path, self.last = path, 0.0
        self.data = {
            "id": request["id"], "job": request["job"], "kind": request["kind"], "path": request["path"],
            "result_dir": request["result_dir"], "download_dir": request["download_dir"],
            "state": "running", "phase": "Starting", "message": "", "done": 0, "total": 0, "bytes_done": 0,
            "started": cb.now(), "updated": cb.now(), "problems": [],
        }

    def __call__(self, force: bool = False, **fields) -> None:
        changed = fields.get("state", self.data["state"]) != self.data["state"]
        self.data.update(fields)
        if force or changed or time.monotonic() - self.last >= 1:
            self.data["updated"] = cb.now()
            self.last = time.monotonic()
            write_json(self.path, self.data)


# --------------------------------------------------------------------------- Proton Drive, one call at a time


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str  # "file", "folder" or "other"
    size: int | None = None
    sha1: str | None = None
    modified: object = None


def parse_entries(data: list, remote: str) -> list[Entry]:
    entries = []
    for item in data:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, dict):
            if not name.get("ok"):
                raise RestoreError(f"Proton Drive could not read a name in {remote}; nothing was restored from it.")
            name = name.get("value")
        if not isinstance(name, str) or not name:
            raise RestoreError(f"Proton Drive returned an entry without a name in {remote}.")
        revision = item.get("activeRevision")
        revision = revision if isinstance(revision, dict) else {}
        kind = item.get("type")
        if kind not in ("file", "folder"):
            kind = "other" if isinstance(kind, str) else ("file" if revision else "folder")
        size = revision.get("claimedSize")
        digests = revision.get("claimedDigests")
        sha1 = digests.get("sha1") if isinstance(digests, dict) else None
        entries.append(Entry(name, kind, size if isinstance(size, int) and size >= 0 else None,
                             sha1 if isinstance(sha1, str) and sha1 else None, revision.get("claimedModificationTime")))
    return entries


class Cloud:
    def __init__(self, cli: str, busy, log, *, sleep=time.sleep, poll: float = 2.0, on_wait=lambda waiting: None):
        self.cli, self.busy, self.log, self.sleep, self.poll, self.on_wait = cli, busy, log, sleep, poll, on_wait

    def wait_idle(self) -> None:
        waited = False
        while self.busy():
            if not waited:
                waited = True
                self.log("Waiting: a backup is running or queued. Uploads go first; the restore continues afterwards.")
                self.on_wait(True)
            self.sleep(15)
            if not self.busy():
                self.sleep(10)  # a queued backup may be about to start
        if waited:
            self.log("No backup is running; the restore continues.")
            self.on_wait(False)

    def _once(self, args: list, timeout: float | None) -> tuple:
        try:
            process = subprocess.Popen([self.cli, *args, "-j"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except OSError as error:
            return 127, "", f"cannot start {self.cli}: {error}"
        deadline = time.monotonic() + timeout if timeout else None
        try:
            while True:
                try:
                    out, err = process.communicate(timeout=self.poll)
                    return process.returncode, out, err
                except subprocess.TimeoutExpired:
                    if self.busy():
                        raise Preempted() from None
                    if deadline and time.monotonic() > deadline:
                        return 124, "", "timed out"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()

    def call(self, args: list, timeout: float | None = None) -> tuple:
        """One CLI call that never runs alongside a backup. Raises Preempted if a backup started during it."""
        rc, out, err = 1, "", ""
        for wait in (0, 15, 60, 180):  # the CLI's own cache can be busy just after another copy of it ran
            if wait:
                self.sleep(wait)
            self.wait_idle()
            rc, out, err = self._once(args, timeout)
            if "SQLITE_BUSY" not in err + out and "database is locked" not in err + out:
                break
        data, text = None, out.strip()
        if text[:1] in ("{", "["):
            with contextlib.suppress(ValueError):
                data, _ = json.JSONDecoder().raw_decode(text)
        return rc, data, cb.Proton._message(err.strip() or text)

    def list(self, remote: str) -> list[Entry]:
        while True:
            try:
                rc, data, message = self.call(["filesystem", "list", remote], 600)
            except Preempted:
                continue
            if rc != 0 or not isinstance(data, list):
                raise RestoreError(f"Proton Drive could not list {remote}: {message or 'no answer'}")
            return parse_entries(data, remote)

    def download(self, remote: str, parent: Path, size: int | None = None) -> tuple:
        """Fetch a file or folder into a new empty folder under parent. The caller removes that folder."""
        timeout = 1800 + size / 100_000 if size is not None else 6 * 3600
        while True:
            work = Path(tempfile.mkdtemp(prefix=".incoming-", dir=parent))
            try:
                rc, _, message = self.call(["filesystem", "download", "-f", "rename", "-d", "merge", remote, str(work)], timeout)
                return work, rc, message
            except Preempted:
                shutil.rmtree(work, ignore_errors=True)
            except BaseException:
                shutil.rmtree(work, ignore_errors=True)
                raise


# --------------------------------------------------------------------------- checking what arrived


def regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def digest(path: Path, algorithm: str) -> bytes:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, algorithm).digest()


def hash_named(name: str, path: Path) -> bool:
    """restic names every repository file after the SHA-256 of its contents."""
    return regular(path) and digest(path, "sha256").hex() == name


def matches_cloud(path: Path, entry: Entry) -> bool:
    """Whether a downloaded plain file is what Proton recorded for it."""
    if not regular(path):
        return False
    if entry.size is not None and path.stat().st_size != entry.size:
        return False
    if entry.sha1 is not None:
        found = digest(path, "sha1")
        return entry.sha1.lower() == found.hex() or entry.sha1 == base64.b64encode(found).decode()
    return True


def safe_name(name: str) -> str | None:
    name = name.replace("/", "_").replace("\0", "_")
    return None if name in ("", ".", "..") else name


def folder_files(work: Path, name: str) -> dict:
    """Files a folder download produced, by name. The CLI puts them in <work>/<folder name>."""
    root = work / name
    if not root.is_dir():
        inner = [p for p in work.iterdir()]
        root = inner[0] if len(inner) == 1 and inner[0].is_dir() and not inner[0].is_symlink() else work
    return {p.name: p for p in root.iterdir() if regular(p)}


def modified_time(value) -> float | None:
    with contextlib.suppress(ValueError, TypeError, OverflowError):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value) / (1000 if value > 1e11 else 1)
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return None


# --------------------------------------------------------------------------- the restore


class Restore:
    FOLDER_FILES, FOLDER_BYTES = 500, 4_000_000_000  # larger folders are fetched file by file

    def __init__(self, cfg: cb.Config, request: dict, *, log=print, status=None, busy=None,
                 sleep=time.sleep, poll: float = 2.0):
        self.cfg, self.req, self.log = cfg, request, log
        self.job = find_job(cfg, request["job"])
        self.status = status or (lambda force=False, **fields: None)
        self.cloud = Cloud(cfg.cli, busy or (lambda: uploads_busy(cfg.state_dir, Path(cfg.cli).name)), log,
                           sleep=sleep, poll=poll, on_wait=self.waiting)
        self.result = Path(request["result_dir"])
        self.problems: list[str] = []
        self.done = self.total = self.bytes_done = 0
        self.phase_text = "Starting"

    # ----- progress

    def waiting(self, waiting: bool) -> None:
        if waiting:
            self.status(state="waiting", phase="Waiting for the backup to finish; uploads go first")
        else:
            self.status(state="running", phase=self.phase_text)

    def phase(self, text: str) -> None:
        self.phase_text = text
        self.log(text)
        self.status(force=True, state="running", phase=text, done=self.done, total=self.total, bytes_done=self.bytes_done)

    def count(self, size: int | None) -> None:
        self.done += 1
        self.bytes_done += size or 0
        self.status(done=self.done, total=max(self.total, self.done), bytes_done=self.bytes_done)

    def problem(self, text: str) -> None:
        self.problems.append(text)
        self.log("PROBLEM: " + text)
        self.status(force=True, problems=self.problems[-20:])

    def need_space(self, where: Path, need: int, what: str) -> None:
        free = shutil.disk_usage(where).free
        if need + SPARE_BYTES > free:
            raise RestoreError(
                f"Not enough free space in {where} for {what}: about {cb.gb(need)} is needed and {cb.gb(free)} is free. "
                "Free some space or choose another folder, then run the restore again."
            )

    # ----- fetching

    def fetch_one(self, remote: str, destination: Path, good, size: int | None, parent: Path) -> bool:
        reason = ""
        for attempt in range(2):
            if attempt:
                self.cloud.sleep(30)
            work, rc, message = self.cloud.download(remote, parent, size)
            try:
                found = list(work.iterdir())
                if rc == 0 and len(found) == 1 and good(found[0]):
                    os.replace(found[0], destination)
                    return True
                reason = message if rc != 0 else "the downloaded copy failed its check"
            finally:
                shutil.rmtree(work, ignore_errors=True)
        self.problem(f"{remote}: {reason or 'download failed'}")
        return False

    def sync(self, remote: str, local: Path, wanted: dict, *, counted: bool = False) -> None:
        """Bring the hash-named files in wanted (name -> size) from one remote folder into local."""
        local.mkdir(parents=True, exist_ok=True)
        missing = [name for name in sorted(wanted) if not (local / name).is_file()]
        parent = Path(self.req["download_dir"])
        if len(missing) == len(wanted) and len(missing) > 1:
            size = sum(wanted[name] or 0 for name in missing)
            work, _, _ = self.cloud.download(remote, parent, size)
            try:
                got = folder_files(work, remote.rsplit("/", 1)[-1])
                for name in list(missing):
                    if name in got and hash_named(name, got[name]):
                        os.replace(got[name], local / name)
                        missing.remove(name)
                        if counted:
                            self.count(wanted[name])
            finally:
                shutil.rmtree(work, ignore_errors=True)
        for name in missing:
            fetched = self.fetch_one(f"{remote}/{name}", local / name, lambda path, name=name: hash_named(name, path),
                                     wanted[name], parent)
            if fetched and counted:
                self.count(wanted[name])

    # ----- archives

    def restic(self, repo: Path, *args: str, on_line=None):
        env = dict(os.environ, RESTIC_REPOSITORY=str(repo), RESTIC_PASSWORD_FILE=str(self.cfg.restic_password_file),
                   RESTIC_PROGRESS_FPS="0.5")
        command = [self.cfg.restic, *args, "--no-lock", "--no-cache"]  # a private copy: no lock, no shared cache
        if on_line is None:
            return subprocess.run(command, env=env, capture_output=True, text=True)
        tail: list[str] = []
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
            try:
                for line in process.stdout:
                    tail = (tail + [line])[-40:]
                    on_line(line)
                rc = process.wait()
            except BaseException:
                process.kill()
                process.wait()
                raise
        return subprocess.CompletedProcess(command, rc, "".join(tail), "".join(tail))

    def restic_failed(self, what: str, result) -> RestoreError:
        text = (result.stderr or result.stdout or "").strip()
        if "wrong password" in text or "no key found" in text:
            return RestoreError(
                f"The archive password in {self.cfg.restic_password_file} does not open this archive. "
                "Put the password you saved when the archive was created in that file, then run the restore again."
            )
        return RestoreError(f"{what}: {text[-400:] or 'restic failed'}")

    def prepare_download(self, repo: Path) -> None:
        if repo.exists():
            if not (repo / MARKER).is_file():
                raise RestoreError(f"{repo} exists and was not made by this app. Move it or choose another folder.")
        else:
            repo.mkdir(parents=True)
            (repo / MARKER).write_text(
                f"Copy of the '{self.job['name']}' archive downloaded from Proton Drive by Proton Cloud Push.\n"
                "It is kept so that the next restore does not download it again.\n"
                "You can delete this folder at any time; nothing else depends on it.\n", encoding="utf-8")
        for stale in repo.glob(".incoming-*"):
            shutil.rmtree(stale, ignore_errors=True)
        kept = [p for folder in ("keys", "index", "snapshots", "data") for p in (repo / folder).rglob("*") if regular(p)]
        if kept:
            self.phase(f"Checking {len(kept)} files downloaded earlier")
            for path in kept:
                if not hash_named(path.name, path):
                    self.log(f"Removing a damaged earlier download so it is fetched again: {path}")
                    path.unlink()

    def choose_point(self, remote: str) -> str:
        records = sorted(e.name for e in self.cloud.list(remote + "/restore-points") if CATALOG.fullmatch(e.name))
        if not records:
            raise RestoreError(f"There is no finished restore point for {self.job['name']} in Proton Drive yet.")
        wanted = self.req["point"]
        if wanted == "latest":
            wanted = records[-1]
        elif wanted not in records:
            raise RestoreError("That restore point is no longer in Proton Drive (only the latest three are kept).")
        self.log(f"Restore point: {wanted}")
        return CATALOG.fullmatch(wanted)[1]

    def packs(self, repo: Path) -> dict:
        """Every data file the archive's index names, with its approximate size."""
        listed = self.restic(repo, "list", "index", "--quiet")
        if listed.returncode:
            raise self.restic_failed("The downloaded archive could not be opened", listed)
        packs: dict = {}
        for index in (line.strip() for line in listed.stdout.splitlines()):
            if not HEX64.fullmatch(index):
                continue
            shown = self.restic(repo, "cat", "index", index, "--quiet")
            if shown.returncode:
                raise self.restic_failed("The archive's index could not be read", shown)
            try:
                content = json.loads(shown.stdout[shown.stdout.index("{"):])
                for pack in content.get("packs", []):
                    if not HEX64.fullmatch(pack["id"]):
                        raise ValueError(pack["id"])
                    packs[pack["id"]] = sum(blob.get("length", 0) for blob in pack.get("blobs", []))
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                raise RestoreError(f"The archive's index is not in the expected form: {error}") from None
        if not packs:
            raise RestoreError("The archive's index lists no data.")
        return packs

    def run_archive(self) -> str:
        remote, repo = self.job["remote"], Path(self.req["download_dir"])
        password = self.cfg.restic_password_file
        if not password.is_file():
            raise RestoreError(
                f"The archive password file is missing: {password}. Put your saved archive password in that file "
                "(one line), then run the restore again."
            )
        self.prepare_download(repo)
        self.phase("Finding the restore point in Proton Drive")
        snapshot = self.choose_point(remote)
        top = {entry.name: entry for entry in self.cloud.list(remote)}
        if "config" not in top:
            raise RestoreError(f"No archive was found at {remote} in Proton Drive.")
        self.phase("Downloading the archive's index")
        config = repo / "config"
        if config.exists() and not matches_cloud(config, top["config"]):
            config.unlink()
        if not config.exists():
            self.fetch_one(remote + "/config", config, lambda path: matches_cloud(path, top["config"]),
                           top["config"].size, repo)
        for folder in ("keys", "index", "snapshots"):
            names = {e.name: e.size for e in self.cloud.list(f"{remote}/{folder}") if HEX64.fullmatch(e.name)}
            if folder == "snapshots":
                if snapshot not in names:
                    raise RestoreError("The restore point's record is in Proton Drive but its snapshot is missing.")
                names = {snapshot: names[snapshot]}
            if not names:
                raise RestoreError(f"The archive in Proton Drive has no {folder}.")
            self.sync(f"{remote}/{folder}", repo / folder, names)
        if self.problems:
            raise Incomplete("The archive's index could not be downloaded completely. Run the restore again to retry.")
        (repo / "data").mkdir(exist_ok=True)

        packs = self.packs(repo)
        by_folder: dict = {}
        for name, size in packs.items():
            by_folder.setdefault(name[:2], {})[name] = size
        have = {name for name in packs if (repo / "data" / name[:2] / name).is_file()}
        self.total, self.done = len(packs), len(have)
        self.bytes_done = sum(packs[name] for name in have)
        self.need_space(repo, sum(size for name, size in packs.items() if name not in have), "the archive download")
        self.phase(f"Downloading the archive: {len(packs) - len(have)} of {len(packs)} files to fetch")
        for folder in sorted(by_folder):
            self.sync(f"{remote}/data/{folder}", repo / "data" / folder, by_folder[folder], counted=True)
        # The index names the data of every restore point, also of ones that are not finished or no longer kept.
        # Files that could not be fetched therefore need not belong to the point that is wanted: the restore is
        # tried, into a folder of its own, and counts only if restic restores and verifies every file of it.
        missing = len(self.problems)
        if missing:
            self.log(f"{missing} archive file(s) could not be downloaded. Trying the restore anyway: "
                     "this restore point may not need them.")
        self.phase("Checking the downloaded archive")
        checked = self.restic(repo, "check", "--quiet")
        if checked.returncode and not missing:
            raise self.restic_failed("The downloaded archive failed its check; nothing was restored", checked)
        include = self.req["path"]
        if not include:
            stats = self.restic(repo, "stats", snapshot, "--mode", "restore-size", "--json", "--quiet")
            with contextlib.suppress(ValueError, KeyError, TypeError):
                self.need_space(self.result, int(json.loads(stats.stdout)["total_size"]), "the restored files")

        self.phase("Restoring files from the archive")
        self.done = self.total = self.bytes_done = 0
        summary: dict = {}

        def progress(line: str) -> None:
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if not isinstance(event, dict):
                if line.strip():
                    self.log("[restic] " + line.strip()[:500])
            elif event.get("message_type") == "status":
                self.done, self.total = event.get("files_restored", 0), event.get("total_files", 0)
                self.bytes_done = event.get("bytes_restored", 0)
                self.status(done=self.done, total=self.total, bytes_done=self.bytes_done)
            elif event.get("message_type") == "summary":
                summary.update(event)
            elif event.get("message_type") == "error":
                self.log("[restic] " + json.dumps(event)[:500])

        target = Path(tempfile.mkdtemp(prefix=".incoming-restore-", dir=self.result)) if missing else self.result
        try:
            args = ["restore", snapshot, "--target", str(target), "--verify", "--json"]
            if include:
                args += ["--include", "".join("\\" + ch if ch in "\\*?[" else ch for ch in include)]
            restored = self.restic(repo, *args, on_line=progress)
            if restored.returncode and missing:
                raise Incomplete(
                    f"{missing} archive file(s) could not be downloaded and checked, and this restore point needs them. "
                    "What arrived is kept; run the restore again to fetch the rest. If it keeps failing, let a backup "
                    "finish first or choose an older restore point."
                )
            if restored.returncode:
                raise self.restic_failed("The restore did not finish", restored)
            files = summary.get("files_restored", 0)
            if include and not files:
                raise RestoreError(f"Nothing in this restore point is at {include}. Check the path and try again.")
            if missing:
                merge_into(target, self.result)
        finally:
            if missing:
                shutil.rmtree(target, ignore_errors=True)
        self.done = self.total = files
        self.bytes_done = summary.get("bytes_restored", 0)
        note = (f" {missing} file(s) that belong to other restore points are not in Proton Drive; this restore point "
                "did not need them. The next backup run uploads them again." if missing else "")
        return (f"Restored and verified {files:,} files ({cb.gb(self.bytes_done)}) into {self.result}.{note} "
                f"The downloaded archive is kept in {repo} for later restores; you can delete that folder.")

    # ----- plain files

    def place(self, source: Path, destination: Path, entry: Entry) -> None:
        os.replace(source, destination)
        stamp = modified_time(entry.modified)
        if stamp is not None:
            with contextlib.suppress(OSError):
                os.utime(destination, (stamp, stamp))
        self.count(entry.size)

    def fetch_folder(self, remote: str, local: Path, entries: list[Entry], leaf: bool) -> None:
        local.mkdir(parents=True, exist_ok=True)
        missing = []
        for entry, target in entries:
            if regular(target) and matches_cloud(target, entry):
                self.count(entry.size)  # restored by an earlier, interrupted run
            elif target.exists() or target.is_symlink():
                self.problem(f"{target} already exists and differs from the cloud copy; it was left untouched.")
            else:
                missing.append((entry, target))
        size = sum(entry.size or 0 for entry, _ in missing)
        self.need_space(local, size, "the files")
        if (leaf and len(missing) == len(entries) and 1 < len(missing) <= self.FOLDER_FILES
                and size <= self.FOLDER_BYTES and all(entry.sha1 for entry, _ in missing)):
            work, _, _ = self.cloud.download(remote, self.result, size)
            try:
                got = folder_files(work, remote.rsplit("/", 1)[-1])
                for entry, target in list(missing):
                    source = got.get(entry.name) or got.get(target.name)
                    if source is not None and matches_cloud(source, entry):
                        self.place(source, target, entry)
                        missing.remove((entry, target))
            finally:
                shutil.rmtree(work, ignore_errors=True)
        for entry, target in missing:
            holder = Path(tempfile.mkdtemp(prefix=".incoming-", dir=self.result))
            try:
                arrived = holder / "file"
                if self.fetch_one(cb.remote_join(remote, entry.name), arrived,
                                  lambda path, entry=entry: matches_cloud(path, entry), entry.size, self.result):
                    self.place(arrived, target, entry)
            finally:
                shutil.rmtree(holder, ignore_errors=True)

    def run_plain(self) -> str:
        remote, path = self.job["remote"], self.req["path"]
        known = estimate(self.cfg.state_dir, self.job, path)
        if known:
            self.total = known[0]
            self.need_space(self.result, known[1], "the files")
        self.phase("Downloading files from Proton Drive")
        stack = [(remote, self.result)]
        if path:
            parts = path.split("/")
            parent = remote + "".join("/" + part for part in parts[:-1])
            entry = next((e for e in self.cloud.list(parent) if e.name == parts[-1]), None)
            if entry is None or entry.kind == "other":
                raise RestoreError(f"{path} was not found in the cloud copy of {self.job['name']}.")
            local_parent = self.result.joinpath(*parts[:-1])
            if entry.kind == "file":
                self.total = 1
                self.fetch_folder(parent, local_parent, [(entry, local_parent / parts[-1])], leaf=False)
                stack = []
            else:
                stack = [(parent + "/" + parts[-1], local_parent / parts[-1])]
        first = True
        while stack:
            folder, local = stack.pop()
            try:
                listed = self.cloud.list(folder)
            except RestoreError as error:
                if first:
                    raise
                self.problem(str(error))
                continue
            first = False
            files, used, leaf = [], set(), True
            for entry in sorted(listed, key=lambda e: e.name):
                name = safe_name(entry.name)
                if name is None or name in used or entry.kind == "other":
                    self.problem(f"{folder}/{entry.name}: this item cannot be restored here and was skipped.")
                    continue
                used.add(name)
                if entry.kind == "folder":
                    leaf = False
                    stack.append((cb.remote_join(folder, entry.name), local / name))
                else:
                    files.append((entry, local / name))
            self.fetch_folder(folder, local, files, leaf)
        if self.problems:
            raise Incomplete(
                f"{self.done:,} files were restored into {self.result}, but {len(self.problems)} item(s) could not be. "
                "Run the restore again to retry only those."
            )
        if not self.done:
            raise RestoreError(f"There are no files to restore at {path or remote} in Proton Drive.")
        return f"Restored and checked {self.done:,} files ({cb.gb(self.bytes_done)}) into {self.result}."

    def run(self) -> str:
        self.cloud.wait_idle()  # nothing is created, and Proton is not contacted, while a backup is running
        self.result.mkdir(parents=True, exist_ok=True)
        for stale in self.result.glob(".incoming-*"):
            shutil.rmtree(stale, ignore_errors=True)
        return self.run_archive() if self.job["kind"] == "archive" else self.run_plain()


# --------------------------------------------------------------------------- commands


@contextlib.contextmanager
def one_restore(state_dir: Path):
    with cb.open_state_file(state_dir / "restore.lock") as handle:
        import fcntl

        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("a restore is already running") from None
        yield


def notify(title: str, body: str, failed: bool) -> None:
    if shutil.which("notify-send"):
        with contextlib.suppress(Exception):
            subprocess.run(
                ["notify-send", "--app-name=Proton Cloud Push", f"--icon={'dialog-error' if failed else 'folder-download'}",
                 f"--hint=string:desktop-entry:{cb.DESKTOP_ID}", title, body[:300]],
                timeout=10,
            )


def cmd_run(cfg: cb.Config, **options) -> int:
    request = read_json(cfg.state_dir / REQUEST)
    if request is None:
        print("There is no restore request. Start a restore from the desktop app.")
        return 2
    try:
        check_request(cfg, request)
    except RestoreError as error:
        print(error)
        return 2
    earlier = read_json(cfg.state_dir / STATUS) or {}
    if earlier.get("id") == request["id"] and earlier.get("state") == "done":
        print("This restore already finished.")
        return 0
    with one_restore(cfg.state_dir), cb.open_state_file(cfg.state_dir / LOG, append=True) as log_file:

        def log(message: str) -> None:
            line = f"{cb.now()} {message}"
            print(line, flush=True)
            log_file.write(line + "\n")
            log_file.flush()

        def stop(_signal, _frame):
            raise Cancelled()

        status = Status(cfg.state_dir / STATUS, request)
        if earlier.get("id") == request["id"] and earlier.get("started"):
            status.data["started"] = earlier["started"]
        previous = {number: signal.signal(number, stop) for number in (signal.SIGTERM, signal.SIGINT)}
        code, state, message = 1, "failed", ""
        try:
            what = f"{request['job']}" + (f" ({request['path']})" if request["path"] else "")
            log(f"Restore {request['id']} of {what} into {request['result_dir']}")
            status(force=True)
            message = Restore(cfg, request, log=log, status=status, **options).run()
            code, state = 0, "done"
        except Incomplete as error:
            state, message = "incomplete", str(error)
        except RestoreError as error:
            message = str(error)
        except Cancelled:
            code, state, message = 130, "cancelled", "The restore was stopped. What was fetched is kept; Resume continues it."
        except Exception as error:  # noqa: BLE001 - report it rather than vanish
            log(traceback.format_exc())
            message = f"Unexpected error: {error}"
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        log(f"{state.upper()}: {message}")
        status(force=True, state=state, message=message)
        if state != "cancelled":
            notify("Restore finished" if state == "done" else "Restore needs attention", message, state != "done")
        return code


def protected_command(cfg: cb.Config, bwrap: str, inner: list[str]) -> list[str]:
    # As in the uploader: a plain root bind marks device nodes unusable, and the CLI needs /dev/null and /dev/urandom.
    command = [bwrap, "--die-with-parent", "--bind", "/", "/", "--dev", "/dev", "--setenv", SANDBOX, "1"]
    for path in dict.fromkeys(cb.source_paths(cfg) + [Path(job["repo"]) for job in cfg.archive]):
        command.extend(("--ro-bind-try", str(path), str(path)))
    return [*command, "--", *inner]


def run_protected(cfg: cb.Config, argv: list[str]) -> int:
    """On Linux, run the restore with the backup's sources and repositories mounted read-only."""
    bwrap = shutil.which("bwrap") if sys.platform == "linux" else None
    if bwrap is None or os.environ.get(SANDBOX) == "1":
        return cmd_run(cfg)
    command = protected_command(cfg, bwrap, [sys.executable, "-B", str(Path(__file__).resolve()), *argv])
    signal.signal(signal.SIGTERM, lambda *_: None)  # the inner process records the stop; wait for it
    return subprocess.run(command).returncode


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description="Restore from Proton Drive (started by the desktop app).")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.toml"))
    parser.add_argument("command", choices=("run", "status"))
    args = parser.parse_args(argv)
    cfg = cb.load_config(args.config)
    if args.command == "status":
        print(json.dumps(read_json(cfg.state_dir / STATUS) or {"state": "none"}, indent=1))
        return 0
    return run_protected(cfg, argv)


if __name__ == "__main__":
    sys.exit(main())
