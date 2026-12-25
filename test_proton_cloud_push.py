"""Tests for proton_cloud_push.py. Run on Linux and on Windows:  python -m unittest -v test_proton_cloud_push
A stand-in for the Proton CLI is used, so nothing is uploaded."""
import json
import os
import stat
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proton_cloud_push as cb  # noqa: E402

FAKE_CLI = textwrap.dedent(
    '''
    import json, os, sys, shutil
    root = os.environ["FAKE_REMOTE"]; args = sys.argv[1:]
    assert args[-1] == "-j"; args = args[:-1]
    with open(os.path.join(root, ".calls"), "a") as fh: fh.write(json.dumps(args) + "\\n")
    local = lambda remote: os.path.join(root, *remote.strip("/").split("/"))
    if args[:2] == ["filesystem", "list"]:
        print(json.dumps([{"name": {"ok": True, "value": name}} for name in os.listdir(local(args[2]))])); sys.exit(0)
    if args[:2] == ["filesystem", "download"]:
        src = local(args[-2]); dest = args[-1]
        shutil.copyfile(src, os.path.join(dest, os.path.basename(src)))
        print("{}"); sys.exit(0)
    if args[:2] == ["filesystem", "trash"]:
        src = local(args[2]); dest = os.path.join(root, "trash", args[2].strip("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(src, dest)
        print("{}"); sys.exit(0)
    if args[:2] == ["filesystem", "create-folder"]:
        path = os.path.join(local(args[2]), args[3])
        if not os.path.isdir(local(args[2])): print("Node not found: x", file=sys.stderr); sys.exit(1)
        if os.path.exists(path): print("A file or folder with that name already exists", file=sys.stderr); sys.exit(1)
        os.mkdir(path); print("{}"); sys.exit(0)
    if args[:2] == ["filesystem", "upload"]:
        rest = [a for a in args[2:] if a != "-t"]; rest = rest[4:]  # drop -f X -d Y
        dest = local(rest[-1]); failures = []; n = b = 0
        if not os.path.isdir(dest): print("Node not found: x", file=sys.stderr); sys.exit(1)
        for src in rest[:-1]:
            name = os.path.basename(src)
            if "FAIL" in name: failures.append({"name": name, "error": "boom"}); continue
            shutil.copyfile(src, os.path.join(dest, name)); n += 1; b += os.path.getsize(src)
        print(json.dumps({"transferredItems": n, "transferredBytes": b, "skippedItems": 0,
                          "failedItems": len(failures), "failures": failures}))
        sys.exit(1 if failures else 0)
    sys.exit(2)
    '''
)


def write(path: Path, size: int = 10) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)  # sparse: a "2 GB" test file takes no disk space


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.src, self.remote = self.tmp / "src", self.tmp / "remote"
        self.src.mkdir(); (self.remote / "my-files").mkdir(parents=True)
        fake = self.tmp / "fake_cli.py"; fake.write_text(FAKE_CLI)
        if os.name == "nt":
            self.cli = self.tmp / "proton-drive.cmd"
            self.cli.write_text(f'@"{sys.executable}" "{fake}" %*\n')
        else:
            self.cli = self.tmp / "proton-drive"
            self.cli.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
            self.cli.chmod(self.cli.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_REMOTE"] = str(self.remote)
        self.cfg_path = self.tmp / "config.toml"
        self.cfg_path.write_text(
            f'[proton]\ncli = {json.dumps(str(self.cli))}\nremote_root = "/my-files/Backup"\nbatch_files = 2\n'
            f'[state]\ndir = {json.dumps(str(self.tmp / "state"))}\n[notify]\ndesktop = false\n'
            f'[[plain]]\nname = "pics"\nsource = {json.dumps(str(self.src))}\nremote = "Pictures"\n'
        )

    def run_backup(self) -> int:
        return cb.cmd_run(cb.load_config(self.cfg_path), None, None)

    def uploaded(self) -> set:
        base = self.remote / "my-files" / "Backup" / "Pictures"
        return {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}

    def calls(self, verb: str) -> int:
        return sum(1 for ln in (self.remote / ".calls").read_text().splitlines() if json.loads(ln)[1] == verb)


class Rules(Base):
    def test_rules_choose_the_right_files(self):
        write(self.src / "a.jpg"); write(self.src / "sub" / "small.mp4", 500)
        write(self.src / "sub" / "big.MP4", 1_000_000_001); write(self.src / "sub" / "exact.mp4", 1_000_000_000)
        write(self.src / "sub" / "clip.mp4.7fbbcdda.partial", 3_000_000_000); write(self.src / "big.zip", 2_000_000_000)
        s = cb.scan(str(self.src), cb.Rules())
        self.assertEqual([f[0] for f in s.files], ["a.jpg", "big.zip", "sub/exact.mp4", "sub/small.mp4"])
        self.assertEqual(s.left_out["video over the size limit"], [1, 1_000_000_001])
        self.assertEqual(s.left_out["excluded name"], [1, 3_000_000_000])
        self.assertEqual([os.path.basename(p) for p in s.big_videos], ["big.MP4"])

    def test_links_are_never_followed_or_uploaded(self):
        write(self.src / "real.jpg"); outside = self.tmp / "outside"; write(outside / "secret.jpg")
        try:
            os.symlink(outside, self.src / "linkdir"); os.symlink(self.src / "real.jpg", self.src / "link.jpg")
        except OSError:
            self.skipTest("cannot create links here (Windows without the privilege)")
        s = cb.scan(str(self.src), cb.Rules())
        self.assertEqual([f[0] for f in s.files], ["real.jpg"])
        self.assertEqual(s.left_out["link (shortcut to another place)"][0], 2)

    def test_names_the_cli_would_expand(self):
        d = str(self.src)
        self.assertEqual(cb.cli_safe(os.path.join(d, "plain (# x #).jpg"), {"plain (# x #).jpg"}), os.path.join(d, "plain (# x #).jpg"))
        self.assertEqual(cb.cli_safe(os.path.join(d, "a[1].jpg"), {"a[1].jpg", "b.jpg"}), os.path.join(d, "a?1?.jpg"))
        self.assertIsNone(cb.cli_safe(os.path.join(d, "a[1].jpg"), {"a[1].jpg", "a{1}.jpg"}))  # ? would match both
        self.assertIsNone(cb.cli_safe(os.path.join(d, "odd[dir]", "a.jpg"), {"a.jpg"}))


class Runs(Base):
    def test_unreadable_folder_fails_instead_of_reporting_success(self):
        write(self.src / "ok.jpg")
        write(self.src / "blocked" / "missing.jpg")
        original = cb.os.scandir

        def inaccessible(path):
            if str(path) == str(self.src / "blocked"):
                raise PermissionError("test fixture")
            return original(path)

        with patch.object(cb.os, "scandir", inaccessible):
            self.assertEqual(self.run_backup(), 1)
        state = cb.State(self.tmp / "state")
        try:
            result, summary = state.db.execute("SELECT result, summary FROM runs").fetchone()
            self.assertEqual(result, "problems")
            self.assertIn("unreadable folder", summary)
        finally:
            state.db.close()

    def test_same_size_changes_within_one_second_are_uploaded(self):
        path = self.src / "image.jpg"
        path.write_bytes(b"original")
        os.utime(path, ns=(2_000_000_000_100_000_000,) * 2)
        self.assertEqual(self.run_backup(), 0)
        path.write_bytes(b"modified")
        os.utime(path, ns=(2_000_000_000_900_000_000,) * 2)
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual((self.remote / "my-files/Backup/Pictures/image.jpg").read_bytes(), b"modified")

    def test_upload_then_only_changes(self):
        write(self.src / "a.jpg"); write(self.src / "x" / "y" / "b.jpg"); write(self.src / "x" / "c.jpg")
        write(self.src / "x" / "movie.mp4", 1_500_000_000); write(self.src / "x" / "t.partial")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.uploaded(), {"a.jpg", "x/y/b.jpg", "x/c.jpg"})
        first = self.calls("upload")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.calls("upload"), first, "an unchanged second run must upload nothing")
        write(self.src / "x" / "c.jpg", 99); os.utime(self.src / "x" / "c.jpg", (1, 2_000_000_000)); write(self.src / "new.jpg")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.calls("upload"), first + 2)
        self.assertEqual((self.remote / "my-files/Backup/Pictures/x/c.jpg").stat().st_size, 99)
        (self.src / "a.jpg").unlink()
        self.assertEqual(self.run_backup(), 0)
        self.assertIn("a.jpg", self.uploaded(), "a file deleted at the source must stay in the backup")

    def test_failed_file_is_reported_and_retried_next_run(self):
        write(self.src / "ok.jpg"); write(self.src / "FAIL.jpg")
        real_sleep, cb.time.sleep = cb.time.sleep, lambda s: None
        try:
            self.assertEqual(self.run_backup(), 1)
            self.assertEqual(self.uploaded(), {"ok.jpg"})
            (self.src / "FAIL.jpg").rename(self.src / "fixed.jpg")
            self.assertEqual(self.run_backup(), 0)
        finally:
            cb.time.sleep = real_sleep
        self.assertEqual(self.uploaded(), {"ok.jpg", "fixed.jpg"})

    def test_missing_source_is_a_problem_not_an_empty_backup(self):
        self.assertEqual(self.run_backup(), 1)  # source folder exists but is empty, like an unmounted NAS
        self.assertFalse((self.remote / "my-files" / "Backup").exists())

    def test_remote_folder_that_already_exists_is_fine(self):
        (self.remote / "my-files" / "Backup" / "Pictures").mkdir(parents=True); write(self.src / "a.jpg")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.uploaded(), {"a.jpg"})

    def test_plan_changes_nothing(self):
        write(self.src / "a.jpg")
        self.assertEqual(cb.main(["--config", str(self.cfg_path), "plan"]), 0)
        self.assertFalse((self.remote / ".calls").exists())

    def test_interrupted_backup_resumes_from_recorded_uploads(self):
        resume_check = ["--config", str(self.cfg_path), "status", "--needs-resume"]
        self.assertEqual(cb.main(resume_check), 1, "first login must not start a backup")
        self.assertFalse((self.tmp / "state").exists(), "the resume check must not create state")

        write(self.src / "a.jpg")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(cb.main(resume_check), 1, "a successful run needs no retry")

        write(self.src / "b.jpg")
        state = cb.State(self.tmp / "state")
        state.start_run()  # The process stopped before it could finish the run record.
        state.db.close()
        self.assertEqual(cb.main(resume_check), 0)

        first = self.calls("upload")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.calls("upload"), first + 1)
        last_call = json.loads((self.remote / ".calls").read_text().splitlines()[-1])
        self.assertEqual(last_call[last_call.index("-t") + 1 : -1], [str(self.src / "b.jpg")])
        self.assertEqual(self.uploaded(), {"a.jpg", "b.jpg"})
        self.assertEqual(cb.main(resume_check), 1)


class SourceProtection(Base):
    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "Linux bubblewrap integration")
    def test_real_entry_point_blocks_source_writes_in_upload_process(self):
        original = self.src / "original.txt"
        original.write_text("unchanged")
        fake = self.tmp / "fake_cli.py"
        probe = '''
import errno
from pathlib import Path
source = Path(os.environ["FIXTURE_SOURCE"])
assert os.statvfs(source).f_flag & os.ST_RDONLY
with open("/dev/null", "wb") as sink:
    sink.write(b"device access")
with open("/dev/urandom", "rb") as random:
    assert len(random.read(8)) == 8
try:
    source.write_text("unexpected mutation")
except OSError as error:
    assert error.errno == errno.EROFS
else:
    raise RuntimeError("source write unexpectedly allowed")
'''
        fake.write_text("import os\n" + probe + FAKE_CLI)
        result = subprocess.run(
            [sys.executable, "-B", str(Path(cb.__file__).resolve()), "--config", str(self.cfg_path), "run"],
            env=dict(os.environ, FIXTURE_SOURCE=str(original)), capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(original.read_text(), "unchanged")
        self.assertEqual(self.uploaded(), {"original.txt"})

    def test_output_inside_source_is_rejected_before_writing(self):
        config = self.cfg_path.read_text()
        state = self.tmp / "state"
        misplaced = self.src / "app-state"
        self.cfg_path.write_text(config.replace(json.dumps(str(state)), json.dumps(str(misplaced))))
        with self.assertRaisesRegex(SystemExit, r"state.dir .* overlaps backup source"):
            cb.main(["--config", str(self.cfg_path), "plan"])
        self.assertFalse(misplaced.exists())

        misplaced = self.src / "archive"
        self.cfg_path.write_text(
            config + f'\n[[archive]]\nname = "sample"\nsources = {json.dumps([str(self.src)])}\n'
            f'repo = {json.dumps(str(misplaced))}\n'
        )
        with self.assertRaisesRegex(SystemExit, r"archive sample repo .* overlaps backup source"):
            cb.main(["--config", str(self.cfg_path), "run"])
        self.assertFalse(misplaced.exists())
        self.assertFalse(state.exists())

    def test_state_lock_and_database_do_not_follow_links_to_source(self):
        source_file = self.src / "original.txt"
        source_file.write_text("keep this content")
        state = self.tmp / "state"
        state.mkdir()
        lock, database = state / "lock", state / "state.sqlite"
        try:
            lock.symlink_to(source_file)
        except OSError:
            self.skipTest("cannot create links here")
        try:
            with self.assertRaisesRegex(SystemExit, "expected a regular file without links"):
                self.run_backup()
        finally:
            lock.unlink()
        self.assertEqual(source_file.read_text(), "keep this content")

        os.link(source_file, database)
        with self.assertRaisesRegex(SystemExit, "expected a regular file without links"):
            cb.main(["--config", str(self.cfg_path), "plan"])
        self.assertEqual(source_file.read_text(), "keep this content")

    @unittest.skipUnless(sys.platform == "linux", "Linux uses bubblewrap")
    def test_linux_run_refuses_to_back_up_without_read_only_mounts(self):
        with patch.object(cb.shutil, "which", return_value=None):
            with self.assertRaisesRegex(SystemExit, "bubblewrap"):
                cb.main(["--config", str(self.cfg_path), "run"])
        self.assertFalse((self.tmp / "state").exists())
        self.assertFalse((self.remote / ".calls").exists())


class DesktopNotifications(Base):
    def test_service_exit_notifies_for_a_failure_even_if_config_cannot_load(self):
        self.cfg_path.write_text("[broken")
        args = ["--config", str(self.cfg_path), "notify-service-exit"]
        with patch.object(cb, "notify_desktop") as notify:
            with patch.dict(os.environ, {"SERVICE_RESULT": "success"}):
                self.assertEqual(cb.main(args), 0)
            notify.assert_not_called()
            with patch.dict(os.environ, {"SERVICE_RESULT": "exit-code"}):
                self.assertEqual(cb.main(args), 0)
            notify.assert_called_once()

    def test_service_exit_honors_the_desktop_notification_setting(self):
        with patch.dict(os.environ, {"SERVICE_RESULT": "exit-code"}), patch.object(cb, "notify_desktop") as notify:
            self.assertEqual(cb.main(["--config", str(self.cfg_path), "notify-service-exit"]), 0)
        notify.assert_not_called()


class ArchiveBase(Base):
    def setUp(self):
        super().setUp()
        self.original = self.src / "original.txt"
        self.original.write_text("version 0")
        self.repo = self.tmp / "repository"
        self.password = self.tmp / "password"
        self.cloud = self.remote / "my-files/Backup/Archives/archive"
        with self.cfg_path.open("a") as handle:
            handle.write(
                f'\n[restic]\npassword_file={json.dumps(str(self.password))}\n'
                f'[[archive]]\nname="archive"\nsources={json.dumps([str(self.src)])}\n'
                f'repo={json.dumps(str(self.repo))}\n'
            )
        env = patch.dict(os.environ, {"RESTIC_CACHE_DIR": str(self.tmp / "cache")})
        env.start()
        self.addCleanup(env.stop)
        sleeps = patch.object(cb.time, "sleep")
        sleeps.start()
        self.addCleanup(sleeps.stop)

    def run_backup(self):
        return cb.cmd_run(cb.load_config(self.cfg_path), "archive", None)

    def snapshot_files(self):
        return sorted((self.cloud / "snapshots").glob("*"))

    def restorable(self) -> bool:
        env = dict(os.environ, RESTIC_PASSWORD_FILE=str(self.password))
        ok = subprocess.run(["restic", "-r", str(self.cloud), "check", "--read-data"], env=env, capture_output=True).returncode == 0
        for snapshot in self.snapshot_files():
            target = Path(tempfile.mkdtemp(dir=self.tmp))
            ok = ok and subprocess.run(["restic", "-r", str(self.cloud), "restore", snapshot.name, "--target", str(target)],
                                       env=env, capture_output=True).returncode == 0
        return ok

    def cloud_tree(self) -> dict:
        return {path.relative_to(self.cloud).as_posix(): path.read_bytes() for path in self.cloud.rglob("*") if path.is_file()}

    def log(self) -> str:
        return (self.tmp / "state" / "proton-cloud-push.log").read_text()


@unittest.skipUnless(shutil.which("restic"), "real restic needed for archive/restore integration")
class ArchiveSafety(ArchiveBase):
    def test_failed_pack_does_not_publish_snapshot_and_retry_resumes_same_point(self):
        upload = cb.Proton.upload

        def fail_pack(proton, paths, remote, size):
            if "/data/" in remote:
                return {Path(path).name for path in paths}, "fixture transfer failure"
            return upload(proton, paths, remote, size)

        with patch.object(cb.Proton, "upload", fail_pack):
            self.assertEqual(self.run_backup(), 1)
        self.assertEqual(self.snapshot_files(), [])
        local_snapshots = sorted(path.name for path in (self.repo / "snapshots").iterdir())
        self.assertEqual(len(local_snapshots), 1)
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual([path.name for path in self.snapshot_files()], local_snapshots)
        self.assertEqual(len(list((self.repo / "snapshots").iterdir())), 1)
        self.assertEqual(self.original.read_text(), "version 0")

    def test_wrong_cloud_bytes_prevent_publication(self):
        call = cb.Proton._call

        def corrupt(proton, args, timeout):
            result = call(proton, args, timeout)
            if args[:2] == ["filesystem", "download"] and "/data/" in args[-2]:
                (Path(args[-1]) / Path(args[-2]).name).write_bytes(b"corrupt downloaded fixture")
            return result

        with patch.object(cb.Proton, "_call", corrupt):
            self.assertEqual(self.run_backup(), 1)
        self.assertEqual(self.snapshot_files(), [])
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(len(self.snapshot_files()), 1)

    def test_three_dated_points_restore_and_do_not_delete_local_copies(self):
        for version in range(4):
            self.original.write_text(f"version {version}")
            self.assertEqual(self.run_backup(), 0)
        self.assertEqual(len(self.snapshot_files()), 3)
        self.assertEqual(len(list((self.cloud / "restore-points").glob("*.json"))), 3)
        self.assertEqual(len(list((self.repo / "snapshots").iterdir())), 4)
        self.assertEqual(self.original.read_text(), "version 3")
        env = dict(os.environ, RESTIC_PASSWORD_FILE=str(self.password))
        checked = subprocess.run(["restic", "-r", str(self.cloud), "check", "--read-data"],
                                 env=env, capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr + checked.stdout)
        contents = set()
        for index, snapshot in enumerate(self.snapshot_files()):
            target = self.tmp / f"restore-{index}"
            restored = subprocess.run(
                ["restic", "-r", str(self.cloud), "restore", snapshot.name, "--target", str(target)],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(restored.returncode, 0, restored.stderr)
            contents.add(next(target.rglob("original.txt")).read_text())
        self.assertEqual(contents, {"version 1", "version 2", "version 3"})
        self.assertEqual(len(list((self.remote / "trash").rglob("*.json"))), 1)

    def test_incomplete_restic_backup_is_not_published(self):
        restic = cb.Runner.restic

        def incomplete(runner, repo, *args, **kwargs):
            result = restic(runner, repo, *args, **kwargs)
            if args[0] == "backup":
                result.returncode = 3
                result.stderr = "fixture unreadable source"
            return result

        with patch.object(cb.Runner, "restic", incomplete):
            self.assertEqual(self.run_backup(), 1)
        self.assertEqual(self.snapshot_files(), [])
        self.assertFalse(self.cloud.exists())

    def test_interrupted_retention_recovers_without_touching_shared_data(self):
        for version in range(3):
            self.original.write_text(f"version {version}")
            self.assertEqual(self.run_backup(), 0)
        call = cb.Proton._call
        interrupted = False

        def interrupt_after_trash(proton, args, timeout):
            nonlocal interrupted
            result = call(proton, args, timeout)
            if args[:2] == ["filesystem", "trash"] and not interrupted:
                interrupted = True
                raise OSError("interrupted after trashing a record")
            return result

        self.original.write_text("version 3")
        with patch.object(cb.Proton, "_call", interrupt_after_trash):
            self.assertEqual(self.run_backup(), 1)
        self.assertTrue(interrupted)
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(len(self.snapshot_files()), 3)
        self.assertEqual(len(list((self.cloud / "restore-points").glob("*.json"))), 3)
        self.assertEqual(self.original.read_text(), "version 3")
        self.assertEqual(len(list((self.repo / "snapshots").iterdir())), 5)



@unittest.skipUnless(shutil.which("restic"), "real restic needed for archive/restore integration")
class Robustness(ArchiveBase):
    """What must never happen: a ruined cloud archive, a job skipped because another failed, a run that gives up early."""

    def test_missing_local_archive_never_becomes_a_new_archive_over_the_cloud_copy(self):
        self.assertEqual(self.run_backup(), 0)
        before = self.cloud_tree()
        shutil.rmtree(self.repo)  # what an unmounted archive disk looks like: the folder is not there
        self.original.write_text("version 1")
        self.assertEqual(self.run_backup(), 1)
        self.assertIn("A new one was NOT created", self.log())
        self.assertFalse(self.repo.exists(), "nothing may be created where the disk should be mounted")
        self.assertEqual(self.cloud_tree(), before)
        self.repo.mkdir()  # the mount point exists but is empty
        self.assertEqual(self.run_backup(), 1)
        self.assertEqual((list(self.repo.iterdir()), self.cloud_tree()), ([], before))
        # Even if this PC's record of uploads is lost as well, the archive already in the cloud is found.
        shutil.rmtree(self.tmp / "state")
        self.assertEqual(self.run_backup(), 1)
        self.assertEqual((list(self.repo.iterdir()), self.cloud_tree()), ([], before))
        self.assertTrue(self.restorable())

    def test_missing_password_file_is_reported_and_no_new_password_is_made(self):
        self.assertEqual(self.run_backup(), 0)
        before = self.cloud_tree()
        saved = self.password.read_text()
        self.password.unlink()
        self.assertEqual(self.run_backup(), 1)
        self.assertFalse(self.password.exists())
        self.assertIn("password file", self.log())
        self.password.write_text(saved)
        self.assertEqual(self.run_backup(), 0)
        self.assertGreater(len(self.cloud_tree()), len(before))
        self.assertTrue(self.restorable())

    def test_index_is_not_uploaded_when_data_failed_so_older_points_stay_restorable(self):
        self.assertEqual(self.run_backup(), 0)
        index_before = {path.name for path in (self.cloud / "index").iterdir()}
        (self.src / "more.bin").write_bytes(os.urandom(200_000))
        upload = cb.Proton.upload

        def fail_pack(proton, paths, remote, size):
            if "/data/" in remote:
                return {Path(path).name for path in paths}, "fixture transfer failure"
            return upload(proton, paths, remote, size)

        with patch.object(cb.Proton, "upload", fail_pack):
            self.assertEqual(self.run_backup(), 1)
        self.assertEqual({path.name for path in (self.cloud / "index").iterdir()}, index_before)
        self.assertEqual(len(self.snapshot_files()), 1)
        self.assertTrue(self.restorable(), "the cloud copy must be a complete archive at every moment")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(len(self.snapshot_files()), 2)
        self.assertTrue(self.restorable())

    def test_one_job_in_trouble_does_not_stop_the_others(self):
        def all_jobs():
            return cb.cmd_run(cb.load_config(self.cfg_path), None, None)

        with patch.object(cb.Runner, "retain_archive_points", side_effect=cb.ProtonError("cannot check expired archive record")):
            self.assertEqual(all_jobs(), 1)
        self.assertEqual(self.uploaded(), {"original.txt"}, "the plain job must run although the archive job had a problem")
        self.assertEqual(len(self.snapshot_files()), 1, "retention trouble must not stop the new restore point")
        with patch.object(cb.Runner, "run_archive", side_effect=ValueError("unexpected")):
            (self.src / "second.jpg").write_text("x")
            self.assertEqual(all_jobs(), 1)
        self.assertEqual(self.uploaded(), {"original.txt", "second.jpg"})
        self.assertIn("ValueError", self.log())
        self.assertEqual(all_jobs(), 0)

    def test_a_run_with_problems_tries_only_the_failed_jobs_again(self):
        write(self.src / "FAIL.jpg")
        cfg = cb.load_config(self.cfg_path)
        self.assertEqual(cb.cmd_run(cfg, None, None, retry_waits=(600, 1800)), 1)  # the file fails every time
        self.assertEqual(self.log().count("[pics] start"), 3)
        self.assertEqual(self.log().count("[archive] start"), 1, "a job that succeeded is not run again")
        self.assertEqual(len(list((self.repo / "snapshots").iterdir())), 1)
        self.assertIn("trying again in 10 minutes (try 2 of 3)", self.log())
        self.assertEqual([call.args[0] for call in cb.time.sleep.call_args_list if call.args[0] in (600, 1800)], [600, 1800])
        (self.src / "FAIL.jpg").unlink()

        # Trouble that goes away (network down at the start, a batch that fails once) ends in a good run.
        write(self.src / "later.jpg")
        check, calls = cb.Proton.check_signed_in, []

        def offline_once(proton):
            calls.append(1)
            if len(calls) == 1:
                raise cb.ProtonError("Proton Drive CLI is not usable")
            return check(proton)

        with patch.object(cb.Proton, "check_signed_in", offline_once):
            self.assertEqual(cb.cmd_run(cfg, None, None, retry_waits=(600,)), 0)
        self.assertIn("later.jpg", self.uploaded())
        history = cb.State(cfg.state_dir)
        self.addCleanup(history.db.close)
        self.assertEqual(history.db.execute("SELECT result FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0], "ok")

    def test_retention_trouble_tried_again_makes_no_extra_restore_points(self):
        for version in range(3):
            self.original.write_text(f"version {version}")
            self.assertEqual(self.run_backup(), 0)
        self.original.write_text("version 3")
        retire, calls = cb.Proton.retire_snapshot, []

        def fail_twice(proton, remote, snapshot, catalog):
            calls.append(1)
            if len(calls) <= 2:
                raise cb.ProtonError("cannot retire archive record")
            return retire(proton, remote, snapshot, catalog)

        with patch.object(cb.Proton, "retire_snapshot", fail_twice):
            self.assertEqual(cb.cmd_run(cb.load_config(self.cfg_path), "archive", None, retry_waits=(600, 600)), 0)
        self.assertEqual(len(list((self.repo / "snapshots").iterdir())), 4, "the retries must not make new snapshots")
        self.assertEqual(len(self.snapshot_files()), 3)
        self.assertTrue(self.restorable())

    def test_a_file_deleted_after_the_scan_does_not_fail_its_batch(self):
        write(self.src / "stays.jpg")
        write(self.src / "goes.jpg")
        scan = cb.scan

        def scan_then_delete(source, rules, skip_dirs=()):
            found = scan(source, rules, skip_dirs)
            (self.src / "goes.jpg").unlink(missing_ok=True)
            return found

        with patch.object(cb, "scan", scan_then_delete):
            self.assertEqual(cb.cmd_run(cb.load_config(self.cfg_path), "pics", None), 0)
        self.assertEqual(self.uploaded(), {"original.txt", "stays.jpg"})
        self.assertIn("no longer exist", self.log())

    def test_a_remote_folder_deleted_in_proton_drive_is_made_again(self):
        cfg = cb.load_config(self.cfg_path)
        write(self.src / "album" / "a.jpg")
        self.assertEqual(cb.cmd_run(cfg, "pics", None), 0)
        shutil.rmtree(self.remote / "my-files/Backup/Pictures/album")
        write(self.src / "album" / "b.jpg")
        self.assertEqual(cb.cmd_run(cfg, "pics", None, retry_waits=(600,)), 0)
        self.assertIn("album/b.jpg", self.uploaded())

    def test_a_read_back_that_times_out_is_tried_once_more_and_has_a_limit(self):
        call, seen = cb.Proton._call, []

        def slow_once(proton, args, timeout):
            if args[:2] == ["filesystem", "download"]:
                seen.append(timeout)
                if len(seen) == 1:
                    return 124, None, "timed out"
            return call(proton, args, timeout)

        with patch.object(cb.Proton, "_call", slow_once):
            self.assertEqual(self.run_backup(), 0)
        self.assertTrue(all(timeout and timeout >= 1800 for timeout in seen), seen)
        self.assertEqual(len(self.snapshot_files()), 1)

    def test_leftover_work_folders_of_a_killed_run_are_cleared(self):
        state = self.tmp / "state"
        for name in ("verify-abc", "restic-exclude-abc", "restore-point-abc", "config-backups"):
            (state / name).mkdir(parents=True)
            (state / name / "x").write_text("x")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(sorted(path.name for path in state.iterdir() if path.is_dir()), ["config-backups"])


@unittest.skipUnless(shutil.which("restic"), "real restic needed for archive/restore integration")
class CloudCheck(ArchiveBase):
    """Files deleted in Proton Drive after they were uploaded are noticed and uploaded again."""

    def setUp(self):
        super().setUp()
        due = patch.dict(cb.CLOUD_CHECK_DAYS, {"archive": -1, "plain": -1})  # check at every run
        due.start()
        self.addCleanup(due.stop)
        self.cfg = cb.load_config(self.cfg_path)
        self.pictures = self.remote / "my-files/Backup/Pictures"

    def pics(self) -> int:
        return cb.cmd_run(self.cfg, "pics", None)

    def test_a_file_and_a_folder_deleted_in_proton_drive_are_uploaded_again(self):
        write(self.src / "album" / "a.jpg")
        write(self.src / "album" / "deep" / "b.jpg")
        write(self.src / "c.jpg")
        self.assertEqual(self.pics(), 0)
        everything = self.uploaded()
        (self.pictures / "c.jpg").unlink()
        shutil.rmtree(self.pictures / "album")
        self.assertEqual(self.pics(), 0)
        self.assertEqual(self.uploaded(), everything)
        self.assertIn("3 uploaded file(s) are no longer in Proton Drive", self.log())
        calls = len((self.remote / ".calls").read_text().splitlines())
        self.assertEqual(self.pics(), 0)
        self.assertNotIn("upload", (self.remote / ".calls").read_text().split("\n", calls)[-1], "nothing is missing now")

    def test_it_is_not_repeated_at_every_run(self):
        with patch.dict(cb.CLOUD_CHECK_DAYS, {"plain": 27}):
            self.assertEqual(self.pics(), 0)
            (self.pictures / "original.txt").unlink()
            self.assertEqual(self.pics(), 0)
            self.assertEqual(self.uploaded(), set(), "checked a moment ago: not again for four weeks")
        self.assertEqual(self.pics(), 0)
        self.assertEqual(self.uploaded(), {"original.txt"})

    def test_an_incomplete_listing_changes_nothing(self):
        write(self.src / "b.jpg")
        self.assertEqual(self.pics(), 0)
        names = cb.Proton.names
        with patch.object(cb.Proton, "names", lambda proton, folder: [n for n in names(proton, folder) if n != "b.jpg"]):
            calls = len((self.remote / ".calls").read_text().splitlines())
            self.assertEqual(self.pics(), 0)
        after = (self.remote / ".calls").read_text().split("\n", calls)[-1]
        self.assertNotIn('"upload"', after, "a file that is in the cloud must not be sent again")
        self.assertIn("listing is not complete", self.log())

    def test_trouble_during_the_check_never_fails_the_backup(self):
        self.assertEqual(self.pics(), 0)
        write(self.src / "new.jpg")
        with patch.object(cb.Proton, "names", side_effect=cb.ProtonError("cannot list: timed out")):
            self.assertEqual(self.pics(), 0)
        self.assertIn("new.jpg", self.uploaded())
        self.assertIn("could not be completed", self.log())
        # A download that fails while Proton Drive does not answer proves nothing: the record is kept.
        (self.pictures / "new.jpg").unlink()
        with patch.object(cb.Proton, "check_signed_in", side_effect=[None, cb.ProtonError("offline")]):
            self.assertEqual(self.pics(), 0)
        self.assertNotIn("new.jpg", self.uploaded())
        self.assertIn("could not be checked this time", self.log())

    def test_archive_files_deleted_in_proton_drive_are_put_back(self):
        self.assertEqual(self.run_backup(), 0)
        self.original.write_text("version 1")
        self.assertEqual(self.run_backup(), 0)
        first, second = sorted(self.snapshot_files(), key=lambda path: path.stat().st_mtime)
        pack = next(path for path in (self.cloud / "data").rglob("*") if path.is_file())
        record = next(path for path in (self.cloud / "restore-points").iterdir() if first.name in path.name)
        for path in (pack, first, record, self.cloud / "keys"):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        self.assertFalse(self.restorable())
        self.original.write_text("version 2")
        self.assertEqual(self.run_backup(), 0)
        self.assertTrue(all(path.exists() for path in (pack, first, record)))
        self.assertEqual(len(self.snapshot_files()), 3)
        self.assertTrue(self.restorable())
        self.assertIn("was missing from Proton Drive and is uploaded again", self.log())


@unittest.skipUnless(shutil.which("restic"), "real restic needed for archive/restore integration")
class ReadBackSwitch(ArchiveBase):
    """The owner can switch the read-back of archives off in the app. It is on unless switched off."""

    def setUp(self):
        super().setUp()
        self.state_dir = self.tmp / "state"
        self.marker = self.state_dir / cb.NO_READ_BACK

    def downloads(self) -> list:
        calls = [json.loads(line) for line in (self.remote / ".calls").read_text().splitlines()]
        return [call[-2] for call in calls if call[:2] == ["filesystem", "download"]]

    def waiting(self) -> list:
        state = cb.State(self.state_dir)
        self.addCleanup(state.db.close)
        return [path for _, path in state.db.execute("SELECT job, path FROM not_read_back")]

    def switch_off(self):
        self.state_dir.mkdir(exist_ok=True)
        self.marker.write_text("off")

    def test_on_by_default_every_archive_file_is_read_back(self):
        self.assertEqual(self.run_backup(), 0)
        packs = [path for path in self.downloads() if "/data/" in path]
        self.assertEqual(len(packs), len([p for p in (self.cloud / "data").rglob("*") if p.is_file()]))
        self.assertEqual(self.waiting(), [])
        self.assertIn("verified restore point", self.log())

    def test_switched_off_nothing_big_is_downloaded_and_the_restore_point_says_so(self):
        self.switch_off()
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual([path for path in self.downloads() if "/snapshots/" not in path and "/restore-points/" not in path], [])
        self.assertEqual(len(self.downloads()), 2, "the two small files that make the restore point are always read back")
        self.assertEqual(len(self.waiting()), len(self.cloud_tree()) - 2)
        self.assertIn("archive files are NOT read back", self.log())
        self.assertNotIn("verified restore point", self.log())
        self.assertTrue(self.restorable())

    def test_switched_on_again_the_next_backup_reads_back_what_was_skipped(self):
        self.switch_off()
        self.assertEqual(self.run_backup(), 0)
        skipped = self.waiting()
        self.marker.unlink()
        self.original.write_text("version 1")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.waiting(), [])
        self.assertTrue(all(any(path.endswith("/" + name) for path in self.downloads()) for name in skipped))
        self.assertIn("finished: ok. archive: verified restore point", self.log().splitlines()[-1][20:])
        self.assertEqual(len(self.snapshot_files()), 2)

    def test_a_file_stored_wrongly_while_the_check_was_off_is_found_and_uploaded_again(self):
        self.switch_off()
        self.assertEqual(self.run_backup(), 0)
        pack = next(path for path in (self.cloud / "data").rglob("*") if path.is_file())
        good = pack.read_bytes()
        pack.write_bytes(b"damaged in transit")
        self.assertFalse(self.restorable())
        self.marker.unlink()
        self.original.write_text("version 1")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(pack.read_bytes(), good)
        self.assertIn("not stored correctly in Proton Drive", self.log())
        self.assertEqual(self.waiting(), [])
        self.assertTrue(self.restorable())

    def test_a_read_back_that_cannot_be_done_yet_stays_for_the_next_run(self):
        self.switch_off()
        self.assertEqual(self.run_backup(), 0)
        skipped = len(self.waiting())
        self.marker.unlink()
        self.original.write_text("version 1")
        verify = cb.Proton.verify

        def offline_for_old_files(proton, local, remote, work_dir):
            if "/data/" in remote and local.stat().st_mtime < started:
                raise cb.ProtonError("archive verification download failed: timed out")
            return verify(proton, local, remote, work_dir)

        started = time.time()
        with patch.object(cb.Proton, "verify", offline_for_old_files):
            self.assertEqual(self.run_backup(), 1)
        self.assertIn("could not be read back yet", self.log())
        self.assertTrue(0 < len(self.waiting()) <= skipped)
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.waiting(), [])
        self.assertTrue(self.restorable())


class SmallThings(Base):
    @unittest.skipUnless(sys.platform == "linux", "scheduled runs are a systemd service and wait through flock")
    def test_a_scheduled_run_waits_for_its_turn_and_a_manual_one_does_not(self):
        import fcntl
        import threading

        write(self.src / "original.txt")
        (self.tmp / "state").mkdir(exist_ok=True)
        with open(self.tmp / "state" / "lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(SystemExit):
                cb.cmd_run(cb.load_config(self.cfg_path), None, None)
            result = []
            with patch.dict(os.environ, {"PROTON_CLOUD_PUSH_SERVICE": "1"}), patch.object(cb, "Awake") as awake, \
                    patch.object(cb, "notify"):
                thread = threading.Thread(target=lambda: result.append(cb.cmd_run(cb.load_config(self.cfg_path), None, None)))
                thread.start()
                time.sleep(0.5)
                self.assertEqual((result, self.uploaded()), ([], set()), "it must wait while the other backup runs")
                fcntl.flock(lock, fcntl.LOCK_UN)
                thread.join(timeout=30)
        self.assertEqual((result, self.uploaded()), ([0], {"original.txt"}))
        awake.return_value.keep.assert_called()
        awake.return_value.release.assert_called_once()

    def test_unreadable_files_are_named(self):
        output = "\n".join([
            json.dumps({"message_type": "status", "files_done": 3}),
            json.dumps({"message_type": "error", "error": {"message": "open /a/b: permission denied"}, "during": "archival", "item": "/a/b"}),
            "not json", json.dumps({"message_type": "summary", "snapshot_id": "abc"}),
        ])
        self.assertEqual(cb.Runner.unreadable(output), ["/a/b (open /a/b: permission denied)"])


@unittest.skipUnless(sys.platform == "linux", "sleep is blocked through systemd")
class KeepAwake(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tool = self.tmp / "systemd-inhibit"
        self.started = self.tmp / "started"
        self.messages = []
        path = patch.dict(os.environ, {"PATH": f"{self.tmp}{os.pathsep}{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)

    def stand_in(self, body: str) -> None:
        self.tool.write_text(f"#!/bin/sh\necho \"$@\" >> {self.started}\n{body}\n")
        self.tool.chmod(0o755)
        quick = self.tmp / "sleep"  # the loop looks at the pause marker every 20 seconds; not in a test
        quick.write_text("#!/bin/sh\nexec /bin/sleep 0.05\n")
        quick.chmod(0o755)

    def count(self) -> int:
        return len(self.started.read_text().splitlines()) if self.started.exists() else 0

    def wait(self, condition) -> bool:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not condition():
            time.sleep(0.02)
        return condition()

    def test_sleep_is_blocked_while_the_backup_works_and_not_while_it_is_paused(self):
        self.stand_in('while [ "${1#--}" != "$1" ]; do shift; done; exec "$@"')  # runs the command it is given
        marker = self.tmp / "paused"
        awake = cb.Awake(self.messages.append, marker)
        self.addCleanup(awake.release)
        awake.keep()
        awake.keep()
        self.assertTrue(self.wait(lambda: self.count() == 1))
        self.assertIn("--what=sleep", self.started.read_text())
        self.assertIn("--mode=block", self.started.read_text())

        def blocking() -> bool:  # the command that the sleep block is held for
            found = subprocess.run(["pgrep", "-s", str(awake.process.pid), "-f", "^sh -c while"], capture_output=True)
            return bool(found.stdout)

        self.assertTrue(self.wait(blocking))
        marker.write_text("paused")  # Pause in the desktop app: the block is given up, so the PC may sleep
        self.assertTrue(self.wait(lambda: not blocking()))
        time.sleep(0.3)
        self.assertEqual((blocking(), self.count()), (False, 1))
        awake.keep()
        self.assertEqual(self.count(), 1, "the loop itself keeps running through a pause")
        marker.unlink()  # Resume
        self.assertTrue(self.wait(lambda: self.count() == 2))
        process = awake.process
        awake.release()
        self.assertIsNotNone(process.poll())
        self.assertEqual(subprocess.run(["pgrep", "-s", str(process.pid)], capture_output=True).stdout, b"")
        self.assertEqual(self.messages, [])

    def test_a_refusal_is_reported_once_and_the_backup_goes_on(self):
        self.stand_in('exit 1')
        awake = cb.Awake(self.messages.append, self.tmp / "paused")
        awake.keep()
        awake.process.wait(timeout=5)
        for _ in range(5):
            awake.keep()
        self.assertEqual(self.count(), 1)
        self.assertEqual(len(self.messages), 1)
        awake.release()

    def test_a_missing_tool_is_not_an_error(self):
        with patch.object(cb.shutil, "which", return_value=None):
            awake = cb.Awake(self.messages.append, self.tmp / "paused")
            awake.keep()
            awake.release()
        self.assertEqual((awake.process, self.messages), (None, []))


if __name__ == "__main__":
    unittest.main()
