"""Pause and resume of a running backup, and adding backup locations, for the desktop app.

Pause does not stop or restart anything. It holds the uploader's Python processes (SIGSTOP), so the
Proton call that is in flight finishes normally and no new one starts; Resume lets them continue
(SIGCONT) at exactly the same place. This works on a backup that was started before this file existed.

The uploader gives its short Proton calls (list, create folder, trash) two minutes, and its clock keeps
running while it is held, so a hold is never placed during one of those: it waits the few seconds
until that call is over. An upload batch and a read-back download have long limits; if a pause outlasts
one, the uploader sends that batch (or reads that file back) again after Resume, its normal retry.

While the pause marker exists the uploader also stops keeping the PC awake (see Awake in the uploader).
The local compressing step (restic) is deliberately not held: it uses no network and finishes on its own.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import signal
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import proton_cloud_push as cb

BACKUP_UNITS = "proton-cloud-push*.service"
NOT_BACKUPS = ("proton-cloud-push-restore.service", "proton-cloud-push-resume.service")
PAUSED = cb.PAUSE_MARKER  # marker in the state folder: the owner asked for the backup to stay paused


# --------------------------------------------------------------------------- pause and resume


@dataclass(frozen=True)
class Process:
    pid: int
    name: str
    state: str  # the kernel's letter: R running, S sleeping, T stopped, Z finished and not yet collected
    unit: str
    parent: int = 0
    args: tuple = ()


def unit_processes(pattern: str, exclude: tuple = ()) -> list[Process]:
    """This user's processes that systemd runs in units whose name matches pattern."""
    found = []
    try:
        entries = [entry for entry in os.scandir("/proc") if entry.name.isdigit()]
    except OSError:
        return found
    for entry in entries:
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            unit = Path(entry.path, "cgroup").read_text().strip().rsplit("\n", 1)[-1].rsplit("/", 1)[-1]
            if not fnmatch.fnmatchcase(unit, pattern) or unit in exclude:
                continue
            stat = Path(entry.path, "stat").read_text()
            after = stat[stat.rindex(")") + 2:].split()
            args = tuple(Path(entry.path, "cmdline").read_bytes().decode("utf-8", "replace").split("\0"))
            found.append(Process(int(entry.name), stat[stat.index("(") + 1:stat.rindex(")")], after[0], unit,
                                 int(after[1]), args))
        except (OSError, ValueError, IndexError):
            continue  # the process ended while it was being read
    return found


def is_python(process: Process) -> bool:
    """A Python process of the backup itself; not the short one that reports how the service ended."""
    return process.name.startswith("python") and "notify-service-exit" not in process.args


def workers(processes: list) -> list:
    """The uploader's own Python processes. A Python process whose parent is one of them is a program
    that is just being started (it has not become proton-drive or restic yet) and is never held."""
    pythons = {p.pid for p in processes if is_python(p)}
    return [p for p in processes if is_python(p) and p.parent not in pythons]


def starting(processes: list) -> bool:
    pythons = {p.pid for p in processes if is_python(p)}
    return any(is_python(p) and p.parent in pythons and p.state not in "ZX" for p in processes)


def short_call(process: Process, cli_name: str) -> bool:
    """A Proton call that the uploader limits to two minutes: anything except an upload or a download."""
    if process.name != cli_name[:15] or process.state in "ZX":
        return False
    try:
        args = Path(f"/proc/{process.pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
    except OSError:
        return False  # it ended
    if "filesystem" not in args:
        return any(args)
    return args[args.index("filesystem") + 1:][:1] not in (["upload"], ["download"])


def backup_state(pattern: str, cli_name: str = "proton-drive", exclude: tuple = NOT_BACKUPS) -> str:
    """idle: no backup process. running. pausing: held, but a Proton call is still finishing. paused."""
    processes = unit_processes(pattern, exclude)
    own = workers(processes)
    if not own:
        return "idle"
    if any(p.state not in "Tt" for p in own):
        return "running"
    calling = starting(processes) or any(p.name == cli_name[:15] and p.state not in "ZX" for p in processes)
    return "pausing" if calling else "paused"


def _signal(processes: list, number: int) -> int:
    count = 0
    for process in processes:
        try:
            os.kill(process.pid, number)
            count += 1
        except OSError:
            pass  # it ended
    return count


def hold(pattern: str, cli_name: str = "proton-drive", exclude: tuple = NOT_BACKUPS) -> int:
    """Hold the backup's own processes; the Proton call in flight is left to finish.

    Returns how many were held: 0 if there is no backup, or if a short Proton call is in flight. In
    that case nothing stays held and the caller tries again a moment later.
    """
    held = _signal(workers(unit_processes(pattern, exclude)), signal.SIGSTOP)
    if not held:
        return 0
    # The backup cannot start anything new now, so what is in flight can be read reliably.
    for _ in range(20):
        processes = unit_processes(pattern, exclude)
        if not starting(processes):
            break
        time.sleep(0.01)
    if starting(processes) or any(short_call(p, cli_name) for p in processes):
        _signal(processes, signal.SIGCONT)
        return 0
    return held


def release(pattern: str, exclude: tuple = NOT_BACKUPS) -> int:
    return _signal(unit_processes(pattern, exclude), signal.SIGCONT)


def pause_requested(state_dir: Path) -> bool:
    return (state_dir / PAUSED).is_file()


def pause(state_dir: Path, pattern: str, cli_name: str = "proton-drive") -> int:
    """Record that the owner wants the backup paused and hold it. 0 held: call keep_held() again shortly."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = state_dir / PAUSED
    cb.check_existing_output(marker)
    marker.write_text(f"Paused from the desktop app at {cb.now()}. Resume in the app removes this file.\n")
    return hold(pattern, cli_name)


def keep_held(state_dir: Path, pattern: str, cli_name: str = "proton-drive", exclude: tuple = NOT_BACKUPS) -> str:
    """The backup's state, after holding a backup that runs although the owner's pause is on."""
    state = backup_state(pattern, cli_name, exclude)
    if state == "running" and pause_requested(state_dir):
        hold(pattern, cli_name, exclude)
        state = backup_state(pattern, cli_name, exclude)
    return state


def read_back_enabled(state_dir: Path) -> bool:
    """Whether archives are read back from Proton Drive after upload. On unless the owner switched it off."""
    return not (state_dir / cb.NO_READ_BACK).exists()


def set_read_back(state_dir: Path, enabled: bool) -> None:
    """The uploader looks at this before every batch, so it also applies to a backup that is running."""
    marker = state_dir / cb.NO_READ_BACK
    if enabled:
        marker.unlink(missing_ok=True)
        return
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cb.check_existing_output(marker)
    marker.write_text(f"Read-back of archives switched off in the desktop app at {cb.now()}. "
                      "Switching it on in the app removes this file.\n")


def resume(state_dir: Path, pattern: str) -> int:
    (state_dir / PAUSED).unlink(missing_ok=True)
    return release(pattern)


# --------------------------------------------------------------------------- adding a location


NAME = re.compile(r"[\w][\w .()+-]{0,59}")


def _inside(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def add_location(config_path: Path, kind: str, name: str, source: str | Path) -> dict:
    """Add a folder to back up to config.toml. Returns the new job. Raises ValueError with a message for the owner.

    The file is only replaced after the new version loads cleanly, and the old one is copied to
    <state>/config-backups first. A running backup keeps the configuration it started with.
    """
    if kind not in ("plain", "archive"):
        raise ValueError("Choose how to store the folder: plain files or an encrypted archive.")
    name = name.strip()
    if not NAME.fullmatch(name):
        raise ValueError("Give the location a short name using letters, numbers, spaces and . ( ) + - only.")
    folder = Path(source).expanduser()
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError("Choose an existing folder to back up.")
    folder = folder.resolve()
    if any(ch in str(folder) for ch in cb.GLOB_CHARS):
        raise ValueError(f"Proton's tool cannot upload from a folder with [ ] {{ }} * ? in its path: {folder}")
    try:
        if not any(folder.iterdir()):
            raise ValueError(f"{folder} is empty; there is nothing to back up yet.")
    except OSError as error:
        raise ValueError(f"{folder} cannot be read: {error.strerror or error}") from None

    text = config_path.read_text(encoding="utf-8")
    try:
        raw = tomllib.loads(text)
        cfg = cb.load_config(config_path)
    except (SystemExit, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"The current configuration has a problem; fix it first: {error}") from None
    every = [(job, "plain") for job in raw.get("plain", [])] + [(job, "archive") for job in raw.get("archive", [])]
    remote = name if kind == "plain" else "Archives/" + name
    if kind == "plain" and name.lower() == "archives":
        raise ValueError("Archives is the folder in Proton Drive that holds the encrypted archives. Choose another name.")
    for job, job_kind in every:
        if str(job.get("name", "")).lower() == name.lower():
            raise ValueError(f"There is already a backup named {job.get('name')}. Choose another name.")
        default = job.get("name", "") if job_kind == "plain" else "Archives/" + job.get("name", "")
        if str(job.get("remote", default)).strip("/").lower() == remote.lower():
            raise ValueError(f"{remote} in Proton Drive is already used by {job.get('name')}. Choose another name.")
        used = str(job.get("remote", default)).strip("/").lower() + "/"
        if used.startswith(remote.lower() + "/") or (remote.lower() + "/").startswith(used):
            raise ValueError(f"{remote} in Proton Drive would be inside, or contain, the folder of {job.get('name')}. "
                             "Choose another name.")
        sources = [job["source"]] if job_kind == "plain" and "source" in job else job.get("sources", [])
        for existing in sources:
            existing = Path(existing).expanduser().resolve()
            if _inside(folder, existing):
                raise ValueError(f"{folder} is already backed up as part of {job.get('name')} ({existing}).")
            if _inside(existing, folder):
                raise ValueError(f"{folder} contains {existing}, which {job.get('name')} already backs up. "
                                 "Choose a folder that does not include it.")

    lines = [f"# Added from the desktop app on {time.strftime('%Y-%m-%d')}.", f"[[{kind}]]",
             f"name = {json.dumps(name, ensure_ascii=False)}", "enabled = true"]
    if kind == "plain":
        lines += [f"source = {json.dumps(str(folder), ensure_ascii=False)}", f"remote = {json.dumps(remote, ensure_ascii=False)}"]
    else:
        repos = [Path(job["repo"]).expanduser() for job, job_kind in every if job_kind == "archive" and "repo" in job]
        base = repos[0].parent if repos else Path.home() / ".local/share/proton-cloud-push/archives"
        repo = base / name
        if repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
            raise ValueError(f"{repo} already exists and is not empty. Choose another name.")
        lines += [f"sources = [{json.dumps(str(folder), ensure_ascii=False)}]",
                  f"repo = {json.dumps(str(repo), ensure_ascii=False)}", f"remote = {json.dumps(remote, ensure_ascii=False)}"]
    updated = text.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"

    handle, temporary = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=config_path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(updated)
        shutil.copymode(config_path, temporary)
        try:
            checked = cb.load_config(temporary)
        except (SystemExit, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"This folder cannot be added: {error}") from None
        jobs = checked.plain if kind == "plain" else checked.archive
        added = next((job for job in jobs if job["name"] == name), None)
        if added is None or len(checked.plain) + len(checked.archive) != len(cfg.plain) + len(cfg.archive) + 1:
            raise ValueError("The new location did not load as expected; nothing was changed.")
        backups = cfg.state_dir / "config-backups"
        backups.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(config_path, backups / f"config-{time.strftime('%Y%m%dT%H%M%S')}.toml")
        os.replace(temporary, config_path)
    finally:
        temporary.unlink(missing_ok=True)
    return {**added, "kind": kind}
