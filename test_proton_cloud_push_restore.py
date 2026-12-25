"""Tests for proton_cloud_push_restore.py:  python -m unittest -v test_proton_cloud_push_restore
A stand-in for the Proton CLI is used and the archives are made by the real uploader code with real restic,
so nothing touches Proton Drive. Linux only: the restore is started by the Ubuntu desktop app."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import fcntl
except ImportError:  # Windows: every test in this file is skipped there
    fcntl = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proton_cloud_push as cb  # noqa: E402
import proton_cloud_push_restore as rs  # noqa: E402

# Lists with the fields the real CLI gives (type, claimed size and SHA-1), downloads files and whole folders.
FAKE_CLI = textwrap.dedent(
    '''
    import hashlib, json, os, shutil, sys, time
    root = os.environ["FAKE_REMOTE"]; args = sys.argv[1:]
    assert args[-1] == "-j"; args = args[:-1]
    with open(os.path.join(root, ".calls"), "a") as fh: fh.write(json.dumps(args) + "\\n")
    def local(remote):
        parts = remote.replace("\\\\/", "\\0").strip("/").split("/")
        return os.path.join(root, *[p.replace("\\0", "_SLASH_") for p in parts])
    def broken(path): return os.path.exists(os.path.join(root, ".broken", os.path.basename(path)))
    if args[:2] == ["filesystem", "list"]:
        folder = local(args[2])
        if not os.path.isdir(folder): print("Node not found: x", file=sys.stderr); sys.exit(1)
        out = []
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            item = {"name": {"ok": True, "value": name.replace("_SLASH_", "/")}}
            if os.environ.get("FAKE_NAMES_ONLY") != "1":
                item["type"] = "folder" if os.path.isdir(path) else "file"
                if os.path.isfile(path):
                    data = open(path, "rb").read()
                    item["activeRevision"] = {"claimedSize": len(data), "claimedModificationTime": "2020-01-02T03:04:05.000Z",
                                              "claimedDigests": {"sha1": hashlib.sha1(data).hexdigest()}}
            out.append(item)
        print(json.dumps(out)); sys.exit(0)
    if args[:2] == ["filesystem", "download"]:
        assert args[2:6] == ["-f", "rename", "-d", "merge"], args
        src = local(args[-2]); dest = args[-1]
        assert os.listdir(dest) == [], "downloads must go into a new empty folder"
        if os.environ.get("FAKE_SLOW"): time.sleep(float(os.environ["FAKE_SLOW"]))
        def fetch(path, into):
            if broken(path):
                open(into, "wb").write(b"damaged in transit")
            else:
                shutil.copyfile(path, into)
        if os.path.isdir(src):
            if os.environ.get("FAKE_NO_FOLDERS") == "1": print("Error: folder download failed", file=sys.stderr); sys.exit(1)
            shutil.copytree(src, os.path.join(dest, os.path.basename(src)), copy_function=fetch)
        elif os.path.isfile(src):
            fetch(src, os.path.join(dest, os.path.basename(src)))
        else:
            print("Node not found: x", file=sys.stderr); sys.exit(1)
        print("{}"); sys.exit(0)
    if args[:2] == ["filesystem", "trash"]:
        src = local(args[2]); dest = os.path.join(root, "trash", args[2].strip("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True); shutil.move(src, dest); print("{}"); sys.exit(0)
    if args[:2] == ["filesystem", "create-folder"]:
        path = os.path.join(local(args[2]), args[3])
        if os.path.exists(path): print("A file or folder with that name already exists", file=sys.stderr); sys.exit(1)
        os.mkdir(path); print("{}"); sys.exit(0)
    if args[:2] == ["filesystem", "upload"]:
        rest = [a for a in args[2:] if a != "-t"][4:]
        dest = local(rest[-1]); n = b = 0
        for src in rest[:-1]:
            shutil.copyfile(src, os.path.join(dest, os.path.basename(src))); n += 1; b += os.path.getsize(src)
        print(json.dumps({"transferredItems": n, "transferredBytes": b, "skippedItems": 0, "failedItems": 0, "failures": []}))
        sys.exit(0)
    sys.exit(2)
    '''
)


def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@unittest.skipUnless(sys.platform == "linux", "the restore runs from the Linux desktop app")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = self.tmp / "remote"
        self.pictures, self.documents = self.tmp / "pictures", self.tmp / "documents"
        (self.remote / "my-files").mkdir(parents=True)
        fake = self.tmp / "fake_cli.py"
        fake.write_text(FAKE_CLI)
        self.cli = self.tmp / "proton-drive"
        self.cli.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
        self.cli.chmod(self.cli.stat().st_mode | stat.S_IEXEC)
        self.repo, self.password = self.tmp / "repository", self.tmp / "password"
        self.cfg_path = self.tmp / "config.toml"
        self.cfg_path.write_text(
            f'[proton]\ncli = {json.dumps(str(self.cli))}\nremote_root = "/my-files/Backup"\nbatch_files = 50\n'
            f'[state]\ndir = {json.dumps(str(self.tmp / "state"))}\n[notify]\ndesktop = false\n'
            f'[restic]\npassword_file = {json.dumps(str(self.password))}\n'
            f'[[plain]]\nname = "pics"\nsource = {json.dumps(str(self.pictures))}\nremote = "Pictures"\n'
            f'[[archive]]\nname = "docs"\nsources = {json.dumps([str(self.documents)])}\nrepo = {json.dumps(str(self.repo))}\n'
        )
        for patcher in (
            patch.dict(os.environ, {"FAKE_REMOTE": str(self.remote), "RESTIC_CACHE_DIR": str(self.tmp / "cache")}),
            patch.object(cb.time, "sleep"),
            patch.object(rs, "notify"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.where = self.tmp / "restores"
        self.cloud_archive = self.remote / "my-files/Backup/Archives/docs"
        self.cloud_pictures = self.remote / "my-files/Backup/Pictures"

    @property
    def cfg(self):
        return cb.load_config(self.cfg_path)

    def backup(self, job: str) -> None:
        self.assertEqual(cb.cmd_run(self.cfg, job, None), 0)

    def calls(self, verb: str | None = None) -> list:
        path = self.remote / ".calls"
        lines = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [line for line in lines if verb is None or line[1] == verb]

    def forget_calls(self) -> None:
        (self.remote / ".calls").unlink(missing_ok=True)

    def restore(self, job: str, point: str = "", path: str = "", **options) -> tuple:
        request = rs.make_request(self.cfg, job, point, path, self.where)
        rs.save_request(self.cfg, request)
        return self.again(**options)

    def again(self, **options) -> tuple:
        options.setdefault("busy", lambda: False)
        options.setdefault("sleep", lambda seconds: None)
        code = rs.cmd_run(self.cfg, **options)
        status = rs.read_json(self.cfg.state_dir / rs.STATUS)
        return code, status, Path(status["result_dir"])

    def break_in_cloud(self, path: Path) -> None:
        (self.remote / ".broken").mkdir(exist_ok=True)
        (self.remote / ".broken" / path.name).write_text("")

    def repair_cloud(self) -> None:
        shutil.rmtree(self.remote / ".broken")


class Archives(Base):
    def setUp(self):
        super().setUp()
        (self.documents / "letters").mkdir(parents=True)
        (self.documents / "letters" / "a.txt").write_text("version 0")
        (self.documents / "taxes [2024].txt").write_text("numbers")
        (self.documents / "big.bin").write_bytes(os.urandom(300_000))
        self.backup("docs")
        self.forget_calls()

    def restored(self, result: Path) -> dict:
        return tree(result / self.documents.relative_to("/"))

    def test_latest_point_restores_identical_files_without_touching_originals_or_the_local_repository(self):
        before = (tree(self.documents), tree(self.repo))
        code, status, result = self.restore("docs")
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(self.restored(result), tree(self.documents))
        self.assertEqual((tree(self.documents), tree(self.repo)), before)
        download = Path(status["download_dir"])
        self.assertTrue((download / rs.MARKER).is_file())
        self.assertNotEqual(download, self.repo)
        self.assertEqual([p.name for p in result.parent.glob("**/.incoming-*")], [])
        self.assertEqual({c[1] for c in self.calls()}, {"list", "download"})  # the cloud copy is only read

    def test_an_older_point_and_a_single_folder_can_be_chosen(self):
        first = sorted(p.name for p in (self.cloud_archive / "restore-points").iterdir())[0]
        (self.documents / "letters" / "a.txt").write_text("version 1")
        self.backup("docs")
        code, status, result = self.restore("docs", first, str(self.documents / "letters"))
        self.assertEqual(code, 0, status)
        self.assertEqual(self.restored(result), {"letters/a.txt": b"version 0"})
        code, status, latest = self.restore("docs", "latest", str(self.documents / "taxes [2024].txt"))
        self.assertEqual(code, 0, status)
        self.assertEqual(self.restored(latest), {"taxes [2024].txt": b"numbers"})
        self.assertNotEqual(result, latest)

    def test_a_complete_point_restores_although_files_of_another_point_are_missing_from_the_cloud(self):
        packs_before = {p.name for p in (self.cloud_archive / "data").rglob("*") if p.is_file()}
        first = sorted(p.name for p in (self.cloud_archive / "restore-points").iterdir())[0]
        expected = tree(self.documents)
        (self.documents / "new.bin").write_bytes(os.urandom(400_000))
        self.backup("docs")
        # A later upload lost one of its own data files (an older version of the uploader could leave this
        # behind after a failed batch; so can a file deleted in Proton Drive). The index still names it.
        lost = sorted(p for p in (self.cloud_archive / "data").rglob("*") if p.is_file() and p.name not in packs_before)[0]
        lost.unlink()
        code, status, result = self.restore("docs", first)
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(self.restored(result), expected)
        self.assertIn("did not need them", status["message"])
        self.assertEqual([p.name for p in result.glob(".incoming-*")], [])
        # Moving into a folder that already holds part of the same restore merges; it does not fail.
        again, target = self.tmp / "again", self.tmp / "target"
        for path, text in ((again / "d" / "new.txt", "new"), (again / "top.txt", "top"), (target / "d" / "old.txt", "old")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        rs.merge_into(again, target)
        self.assertEqual(sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()),
                         ["d/new.txt", "d/old.txt", "top.txt"])
        # The newest point does need that file: nothing half-restored is left, and it says so.
        code, status, result = self.restore("docs", "latest")
        self.assertEqual((code, status["state"]), (1, "incomplete"), status)
        self.assertIn("this restore point needs them", status["message"])
        self.assertEqual(tree(result), {})

    def test_second_restore_reuses_the_earlier_download(self):
        self.assertEqual(self.restore("docs")[0], 0)
        self.forget_calls()
        code, status, _ = self.restore("docs")
        self.assertEqual(code, 0, status)
        self.assertEqual([c for c in self.calls("download") if "/data/" in c[-2]], [])

    def test_damaged_cloud_file_stops_before_restoring_and_resume_fetches_only_what_is_missing(self):
        packs = sorted(p for p in (self.cloud_archive / "data").rglob("*") if p.is_file())
        self.break_in_cloud(packs[0])
        code, status, result = self.restore("docs")
        self.assertEqual((code, status["state"]), (1, "incomplete"), status)
        self.assertEqual(tree(result), {})
        self.assertFalse((Path(status["download_dir"]) / "data" / packs[0].name[:2] / packs[0].name).exists())
        self.repair_cloud()
        self.forget_calls()
        code, status, resumed = self.again()
        self.assertEqual((code, status["state"], resumed), (0, "done", result), status)
        self.assertEqual(self.restored(result), tree(self.documents))
        fetched = [c[-2] for c in self.calls("download") if "/data/" in c[-2]]
        self.assertEqual(len(fetched), 1)
        self.assertIn(packs[0].name[:2], fetched[0])

    def test_download_damaged_on_disk_later_is_fetched_again(self):
        code, status, _ = self.restore("docs")
        self.assertEqual(code, 0)
        pack = next(p for p in (Path(status["download_dir"]) / "data").rglob("*") if p.is_file())
        pack.write_bytes(b"bit rot")
        code, status, result = self.restore("docs")
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(hashlib.sha256(pack.read_bytes()).hexdigest(), pack.name)
        self.assertEqual(self.restored(result), tree(self.documents))

    def test_wrong_password_is_reported_before_the_data_is_downloaded(self):
        real = self.password.read_text()
        self.password.write_text("not the password\n")
        code, status, result = self.restore("docs")
        self.assertEqual((code, status["state"]), (1, "failed"))
        self.assertIn("password", status["message"])
        self.assertEqual([c for c in self.calls("download") if "/data/" in c[-2]], [])
        self.password.write_text(real)
        self.assertEqual(self.again()[1]["state"], "done")

    def test_missing_password_file_and_missing_path_fail_clearly(self):
        saved = self.password.read_text()
        self.password.unlink()
        code, status, _ = self.restore("docs")
        self.assertEqual(status["state"], "failed")
        self.assertIn("password file is missing", status["message"])
        self.assertEqual(self.calls(), [])
        self.password.write_text(saved)
        code, status, _ = self.restore("docs", "latest", "/no/such/folder")
        self.assertEqual(status["state"], "failed")
        self.assertIn("Nothing in this restore point", status["message"])

    def test_folder_downloads_failing_falls_back_to_single_files(self):
        with patch.dict(os.environ, {"FAKE_NO_FOLDERS": "1"}):
            code, status, result = self.restore("docs")
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(self.restored(result), tree(self.documents))

    def test_listing_with_names_only_still_restores_an_archive(self):
        with patch.dict(os.environ, {"FAKE_NAMES_ONLY": "1"}):
            code, status, result = self.restore("docs")
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(self.restored(result), tree(self.documents))

    def test_no_restore_point_yet_is_explained(self):
        shutil.rmtree(self.cloud_archive / "restore-points")
        (self.cloud_archive / "restore-points").mkdir()
        code, status, _ = self.restore("docs")
        self.assertEqual(status["state"], "failed")
        self.assertIn("no finished restore point", status["message"])

    def test_known_points_and_estimate_come_from_the_local_record_read_only(self):
        job = rs.find_job(self.cfg, "docs")
        database = self.cfg.state_dir / "state.sqlite"
        before = database.read_bytes()
        points = rs.known_points(self.cfg.state_dir, job)
        self.assertEqual(len(points), 1)
        self.assertTrue(rs.CATALOG.fullmatch(points[0][1]))
        files, size = rs.estimate(self.cfg.state_dir, job)
        self.assertGreater(files, 3)
        self.assertGreater(size, 300_000)
        self.assertEqual(database.read_bytes(), before)


class PlainFiles(Base):
    def setUp(self):
        super().setUp()
        files = {"2019/trip/a.jpg": b"aaa", "2019/trip/b (1) #x.jpg": b"bbbb", "2019/c.jpg": b"c", "top.png": b"top",
                 "2020/one/only.jpg": b"only"}
        for name, data in files.items():
            (self.pictures / name).parent.mkdir(parents=True, exist_ok=True)
            (self.pictures / name).write_bytes(data)
        self.files = files
        self.backup("pics")
        self.forget_calls()

    def test_whole_job_restores_identical_files_with_their_recorded_dates(self):
        before = tree(self.pictures)
        code, status, result = self.restore("pics")
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(tree(result), self.files)
        self.assertEqual(tree(self.pictures), before)
        self.assertEqual((status["done"], status["total"]), (5, 5))
        self.assertEqual(int((result / "top.png").stat().st_mtime), 1577934245)
        self.assertEqual({c[1] for c in self.calls()}, {"list", "download"})

    def test_one_folder_or_one_file_can_be_restored(self):
        code, status, result = self.restore("pics", path="2019/trip/")
        self.assertEqual(code, 0, status)
        self.assertEqual(sorted(tree(result)), ["2019/trip/a.jpg", "2019/trip/b (1) #x.jpg"])
        code, status, result = self.restore("pics", path="2019/c.jpg")
        self.assertEqual(code, 0, status)
        self.assertEqual(tree(result), {"2019/c.jpg": b"c"})
        code, status, _ = self.restore("pics", path="2019/nothing")
        self.assertEqual(status["state"], "failed")
        self.assertIn("was not found", status["message"])

    def test_damaged_download_is_never_kept_and_resume_fetches_only_that_file(self):
        self.break_in_cloud(self.cloud_pictures / "2019/trip/a.jpg")
        code, status, result = self.restore("pics")
        self.assertEqual((code, status["state"]), (1, "incomplete"), status)
        self.assertEqual(sorted(tree(result)), sorted(set(self.files) - {"2019/trip/a.jpg"}))
        self.repair_cloud()
        self.forget_calls()
        code, status, _ = self.again()
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(tree(result), self.files)
        self.assertEqual([c[-2].rsplit("/", 1)[-1] for c in self.calls("download")], ["a.jpg"])

    def test_existing_different_file_is_left_untouched(self):
        self.break_in_cloud(self.cloud_pictures / "top.png")
        _, _, result = self.restore("pics")
        (result / "top.png").write_bytes(b"something the owner put here")
        self.repair_cloud()
        code, status, _ = self.again()
        self.assertEqual(status["state"], "incomplete")
        self.assertEqual((result / "top.png").read_bytes(), b"something the owner put here")

    def test_names_that_could_escape_the_folder_are_refused(self):
        (self.cloud_pictures / "evil_SLASH_..").write_bytes(b"x")  # listed by the stand-in as "evil/.."
        code, status, result = self.restore("pics")
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual((result / "evil_..").read_bytes(), b"x")
        self.assertTrue(all(result in p.resolve().parents for p in result.rglob("*")))
        self.assertEqual(sorted(p.name for p in self.where.iterdir()), [result.name])


class UploadsGoFirst(Base):
    def setUp(self):
        super().setUp()
        (self.pictures / "a").mkdir(parents=True)
        (self.pictures / "a" / "one.jpg").write_bytes(b"1")
        (self.pictures / "a" / "two.jpg").write_bytes(b"22")
        self.backup("pics")
        self.forget_calls()

    def test_no_cli_call_is_made_while_a_backup_is_running_or_queued(self):
        checks = {"busy": 4}
        seen = []

        def busy():
            return checks["busy"] > 0

        def sleep(seconds):
            seen.append((self.calls(), (rs.read_json(self.cfg.state_dir / rs.STATUS) or {}).get("state")))
            checks["busy"] -= 1

        code, status, result = self.restore("pics", busy=busy, sleep=sleep)
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertGreaterEqual(len(seen), 4)
        self.assertTrue(all(calls == [] and state == "waiting" for calls, state in seen[:4]), seen)
        self.assertEqual(len(tree(result)), 2)

    def test_a_backup_starting_mid_download_stops_the_call_and_the_restore_resumes_afterwards(self):
        state = {"after_downloads": None}

        def busy():
            if state["after_downloads"] is None and self.calls("download"):
                state["after_downloads"] = 3  # a backup starts during the first download
            if state["after_downloads"]:
                state["after_downloads"] -= 1
                return True
            return False

        with patch.dict(os.environ, {"FAKE_SLOW": "0.6"}):
            code, status, result = self.restore("pics", busy=busy, poll=0.1)
        self.assertEqual((code, status["state"]), (0, "done"), status)
        self.assertEqual(tree(result), {"a/one.jpg": b"1", "a/two.jpg": b"22"})
        self.assertGreaterEqual(len(self.calls("download")), 2)  # the stopped call was made again
        self.assertEqual(list(result.glob(".incoming-*")), [])
        self.assertIn("Uploads go first", (self.cfg.state_dir / rs.LOG).read_text())

    def test_lock_probe_sees_a_held_lock_without_ever_taking_it(self):
        lock = self.tmp / "lock"
        lock.write_text("")
        self.assertFalse(rs.lock_is_held(lock))
        with lock.open() as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(rs.lock_is_held(lock))
            self.assertTrue(rs.uploads_busy(self.tmp, "proton-drive", "pcp-none-*.service", ()))
        self.assertFalse(rs.lock_is_held(lock))
        self.assertFalse(rs.lock_is_held(self.tmp / "missing"))
        with lock.open() as probe:  # the probe left the lock free for the uploader
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_queued_or_running_backup_units_count_as_busy_and_the_restore_unit_does_not(self):
        def shown(text):
            return patch.object(rs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, text, ""))

        idle = "Id=proton-cloud-push.service\nActiveState=inactive\nJob=\n"
        own = f"\nId={rs.UNIT}\nActiveState=active\nJob=7\n"
        with shown(idle + own):
            self.assertFalse(rs.backup_units_busy())
        with shown("Id=proton-cloud-push.service\nActiveState=activating\nJob=4059\n" + own):
            self.assertTrue(rs.backup_units_busy())
        with shown(idle + "\nId=proton-cloud-push-vms.service\nActiveState=inactive\nJob=4137\n"):
            self.assertTrue(rs.backup_units_busy())
        with shown("Id=proton-cloud-push.service\nActiveState=failed\n"):
            self.assertFalse(rs.backup_units_busy())

    def test_stopping_the_restore_is_recorded_and_can_be_resumed(self):
        def stop(seconds):
            raise rs.Cancelled()

        code, status, result = self.restore("pics", busy=lambda: True, sleep=stop)
        self.assertEqual((code, status["state"]), (130, "cancelled"))
        self.assertEqual(self.calls(), [])
        code, status, same = self.again()
        self.assertEqual((code, status["state"], same), (0, "done", result))


class Destinations(Base):
    def setUp(self):
        super().setUp()
        self.pictures.mkdir()
        self.documents.mkdir()

    def test_backup_sources_repositories_and_state_are_refused(self):
        self.repo.mkdir()
        alias = self.tmp / "alias"
        alias.symlink_to(self.pictures)
        for bad in (self.pictures, self.pictures / "sub", self.documents / "x", self.repo, self.cfg.state_dir,
                    alias / "deep", self.tmp / "odd [name]", "relative/folder"):
            with self.subTest(bad=bad), self.assertRaises(rs.RestoreError):
                rs.make_request(self.cfg, "pics", "", "", bad)
        self.assertFalse((self.tmp / "odd [name]").exists())

    def test_a_request_names_new_folders_and_creates_nothing(self):
        request = rs.make_request(self.cfg, "docs", "", "", self.where)
        self.assertFalse(self.where.exists())
        self.assertEqual(Path(request["result_dir"]).parent, self.where)
        self.assertEqual(request["point"], "latest")
        for job, point, path in (("nope", "", ""), ("docs", "20260101T000000Z-zz.json", ""), ("docs", "", "relative"),
                                 ("pics", "", "a/../b")):
            with self.subTest(job=job, point=point, path=path), self.assertRaises(rs.RestoreError):
                rs.make_request(self.cfg, job, point, path, self.where)

    def test_a_tampered_request_is_not_run(self):
        request = rs.make_request(self.cfg, "pics", "", "", self.where)
        request["result_dir"] = str(self.pictures / "Proton restore - x")
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        rs.write_json(self.cfg.state_dir / rs.REQUEST, request)
        self.assertEqual(rs.cmd_run(self.cfg, busy=lambda: False), 2)
        self.assertEqual(list(self.pictures.iterdir()), [])

    def test_folder_found_at_the_download_location_that_is_not_ours_is_left_alone(self):
        (self.documents / "a.txt").write_text("a")
        self.backup("docs")
        request = rs.make_request(self.cfg, "docs", "", "", self.where)
        theirs = Path(request["download_dir"])
        theirs.mkdir(parents=True)
        (theirs / "keep.txt").write_text("the owner's file")
        rs.save_request(self.cfg, request)
        code = rs.cmd_run(self.cfg, busy=lambda: False, sleep=lambda s: None)
        status = rs.read_json(self.cfg.state_dir / rs.STATUS)
        self.assertEqual((code, status["state"]), (1, "failed"))
        self.assertEqual(tree(theirs), {"keep.txt": b"the owner's file"})

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed")
    def test_sources_and_repositories_are_read_only_inside_the_restore_process(self):
        self.repo.mkdir()
        self.where.mkdir()
        probe = (
            "import os, sys\n"
            "for path in sys.argv[1:]:\n"
            "    try:\n"
            "        open(os.path.join(path, 'probe'), 'w').close(); print('writable')\n"
            "    except OSError:\n"
            "        print('read-only')\n"
        )
        command = rs.protected_command(self.cfg, shutil.which("bwrap"), [
            sys.executable, "-c", probe, str(self.pictures), str(self.documents), str(self.repo), str(self.where)])
        done = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(done.stdout.split(), ["read-only", "read-only", "read-only", "writable"], done.stderr)
        self.assertEqual([list(p.iterdir()) for p in (self.pictures, self.documents, self.repo)], [[], [], []])

    def test_launch_runs_this_worker_as_its_own_unit(self):
        argv = rs.launch_argv(self.cfg_path)
        self.assertEqual(argv[:2], ["systemd-run", "--user"])
        self.assertIn(f"--unit={rs.UNIT}", argv)
        self.assertEqual(argv[-3:], ["--config", str(self.cfg_path), "run"])


if __name__ == "__main__":
    unittest.main()
