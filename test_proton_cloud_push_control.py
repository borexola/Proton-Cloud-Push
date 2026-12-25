"""Tests for proton_cloud_push_control.py:  python -m unittest -v test_proton_cloud_push_control
Pause and resume are tried on throwaway systemd units with their own name pattern, never on a real backup."""
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import proton_cloud_push as cb  # noqa: E402
import proton_cloud_push_control as control  # noqa: E402
import proton_cloud_push_restore as rs  # noqa: E402

LINUX = unittest.skipUnless(sys.platform == "linux" and shutil.which("systemd-run"), "needs Linux with systemd")


def wait_for(condition, seconds: float = 10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    return condition()


@LINUX
class PauseAndResume(unittest.TestCase):
    """A stand-in uploader (Python) that keeps starting a stand-in "proton-drive", as its own systemd unit."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tag = f"pcp-test-{secrets.token_hex(4)}"
        self.pattern = self.tag + "*.service"
        self.assertFalse(self.pattern.startswith("proton-cloud-push"))  # can never match a real backup
        self.cli = self.tmp / "proton-drive"
        self.cli.write_text(f"#!{sys.executable}\nimport sys, time\ntime.sleep(float(sys.argv[4]))\n"
                            "open(sys.argv[3], 'a').write('call finished\\n')\n")
        self.cli.chmod(self.cli.stat().st_mode | stat.S_IEXEC)
        self.calls = self.tmp / "calls"
        self.worker = self.tmp / "worker.py"
        self.worker.write_text(
            "import subprocess, sys, time\n"
            "while True:\n"
            "    subprocess.run([sys.argv[1], 'filesystem', sys.argv[4], sys.argv[2], sys.argv[3]])\n"
            "    time.sleep(0.05)\n"
        )

    def start(self, call_seconds: float, unit: str | None = None, call: str = "upload") -> str:
        unit = unit or self.tag + ".service"
        subprocess.run(
            ["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}", sys.executable, "-B", str(self.worker),
             str(self.cli), str(self.calls), str(call_seconds), call], check=True)
        self.addCleanup(subprocess.run, ["systemctl", "--user", "stop", unit], capture_output=True)
        self.assertTrue(wait_for(lambda: control.backup_state(self.pattern, exclude=()) == "running"))
        return unit

    def finished(self) -> int:
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def test_pause_lets_the_call_in_flight_finish_starts_no_new_one_and_resume_continues(self):
        self.start(1.5)
        self.assertEqual(control.backup_state(self.pattern, exclude=()), "running")
        before = self.finished()
        self.assertTrue(wait_for(lambda: any(p.name == "proton-drive" for p in control.unit_processes(self.pattern))))
        self.assertEqual(control.pause(self.tmp, self.pattern), 1)
        self.assertTrue(control.pause_requested(self.tmp))
        self.assertEqual(control.backup_state(self.pattern, exclude=()), "pausing")
        self.assertTrue(wait_for(lambda: control.backup_state(self.pattern, exclude=()) == "paused"))
        self.assertEqual(self.finished(), before + 1)  # the call in flight was not cut off
        time.sleep(0.5)
        self.assertEqual(self.finished(), before + 1)  # and nothing new started
        self.assertEqual(control.backup_state(self.pattern, exclude=()), "paused")
        self.assertGreaterEqual(control.resume(self.tmp, self.pattern), 1)
        self.assertFalse(control.pause_requested(self.tmp))
        self.assertTrue(wait_for(lambda: self.finished() >= before + 2))
        self.assertEqual(control.backup_state(self.pattern, exclude=()), "running")
        shown = subprocess.run(["systemctl", "--user", "is-active", self.tag + ".service"], capture_output=True, text=True)
        self.assertEqual(shown.stdout.strip(), "active")  # the same process went on; nothing was restarted

    def test_only_matching_units_are_touched_and_excluded_units_are_left_alone(self):
        mine = self.start(0.2)
        other = self.start(0.2, f"pcp-other-{secrets.token_hex(4)}.service")
        spared = self.start(0.2, self.tag + "-restore.service")
        self.assertEqual(control.hold(self.pattern, exclude=(spared,)), 1)

        def state(unit):
            return {p.state for p in control.workers(control.unit_processes(unit))}

        self.assertEqual(state(mine), {"T"})
        self.assertNotIn("T", state(other))
        self.assertNotIn("T", state(spared))
        control.release(self.pattern)
        self.assertTrue(wait_for(lambda: "T" not in state(mine)))

    def test_a_hold_waits_for_a_short_proton_call_and_is_placed_during_a_download(self):
        # The uploader gives list, create-folder and trash calls two minutes; a hold must not outlast one.
        self.start(1.5, call="list")
        in_flight = lambda: any(p.name == "proton-drive" and p.state not in "ZX"  # noqa: E731
                                for p in control.unit_processes(self.pattern))
        self.assertTrue(wait_for(in_flight))
        self.assertEqual(control.pause(self.tmp, self.pattern), 0)
        self.assertTrue(control.pause_requested(self.tmp))
        self.assertEqual(control.backup_state(self.pattern, exclude=()), "running")  # nothing stayed held
        # keep_held is what the app calls every moment: it places the hold once the short call is over.
        self.assertTrue(wait_for(
            lambda: control.keep_held(self.tmp, self.pattern, exclude=()) in ("pausing", "paused"), 20))
        self.assertFalse(any(control.short_call(p, "proton-drive") for p in control.unit_processes(self.pattern)))
        control.resume(self.tmp, self.pattern)
        subprocess.run(["systemctl", "--user", "stop", self.tag + ".service"], capture_output=True)
        self.assertTrue(wait_for(lambda: control.backup_state(self.pattern, exclude=()) == "idle"))
        self.start(1.5, call="download")
        self.assertTrue(wait_for(in_flight))
        self.assertEqual(control.pause(self.tmp, self.pattern), 1)

    def test_a_program_the_backup_is_just_starting_is_not_taken_for_the_backup(self):
        processes = [control.Process(10, "python3", "S", "u", 1), control.Process(11, "bwrap", "S", "u", 10),
                     control.Process(12, "python3", "S", "u", 11), control.Process(13, "python3", "R", "u", 12),
                     control.Process(14, "proton-drive", "S", "u", 12)]
        self.assertEqual([p.pid for p in control.workers(processes)], [10, 12])
        self.assertTrue(control.starting(processes))
        self.assertFalse(control.starting(processes[:3] + processes[4:]))

    def test_the_process_that_reports_how_the_service_ended_is_never_held(self):
        report = control.Process(20, "python3", "S", "u", 1, ("/usr/bin/python3", "proton_cloud_push.py", "notify-service-exit"))
        backup = control.Process(21, "python3", "S", "u", 1, ("/usr/bin/python3", "proton_cloud_push.py", "run"))
        self.assertEqual([p.pid for p in control.workers([report, backup])], [21])
        self.assertEqual(control.workers([report]), [])

    def test_read_back_is_on_unless_switched_off(self):
        self.assertTrue(control.read_back_enabled(self.tmp))
        control.set_read_back(self.tmp, False)
        control.set_read_back(self.tmp, False)
        self.assertFalse(control.read_back_enabled(self.tmp))
        self.assertIn("switched off", (self.tmp / cb.NO_READ_BACK).read_text())
        control.set_read_back(self.tmp, True)
        control.set_read_back(self.tmp, True)
        self.assertTrue(control.read_back_enabled(self.tmp))

    def test_no_backup_means_idle_and_pause_holds_nothing(self):
        self.assertEqual(control.backup_state(self.pattern), "idle")
        self.assertEqual(control.pause(self.tmp, self.pattern), 0)
        self.assertEqual(control.resume(self.tmp, self.pattern), 0)

    def test_a_paused_backup_lets_a_restore_use_proton_and_a_resumed_one_stops_it(self):
        (self.tmp / "lock").write_text("")
        self.start(0.2)
        busy = lambda: rs.uploads_busy(self.tmp, "proton-drive", self.pattern, ())  # noqa: E731
        self.assertTrue(busy())
        control.pause(self.tmp, self.pattern)
        self.assertTrue(wait_for(lambda: not busy()))
        control.resume(self.tmp, self.pattern)
        self.assertTrue(wait_for(busy))


class AddLocation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pictures, self.documents, self.new = self.tmp / "pictures", self.tmp / "documents", self.tmp / "new stuff"
        for folder in (self.pictures, self.documents, self.new):
            folder.mkdir()
            (folder / "file.txt").write_text("x")
        self.repos = self.tmp / "repos"
        self.config = self.tmp / "config.toml"
        self.config.write_text(
            '# my settings\n[proton]\ncli = "proton-drive"\nremote_root = "/my-files/Backup"   # keep this comment\n'
            f'[state]\ndir = {json.dumps(str(self.tmp / "state"))}\n'
            f'[restic]\npassword_file = {json.dumps(str(self.tmp / "password"))}\n'
            f'[[plain]]\nname = "Pictures"\nsource = {json.dumps(str(self.pictures))}\n'
            f'[[archive]]\nname = "docs"\nsources = {json.dumps([str(self.documents)])}\n'
            f'repo = {json.dumps(str(self.repos / "docs"))}\n'
            f'[[archive]]\nname = "later"\nenabled = false\nsources = ["/nowhere"]\nrepo = {json.dumps(str(self.repos / "later"))}\n'
        )
        self.config.chmod(0o600)
        self.before = self.config.read_text()

    def test_plain_location_is_appended_and_everything_else_is_kept(self):
        job = control.add_location(self.config, "plain", "New Stuff", self.new)
        self.assertEqual((job["kind"], job["source"], job["remote"]), ("plain", str(self.new), "New Stuff"))
        text = self.config.read_text()
        self.assertTrue(text.startswith(self.before.rstrip("\n")))
        self.assertIn("# keep this comment", text)
        cfg = cb.load_config(self.config)
        self.assertEqual([j["name"] for j in cfg.plain], ["Pictures", "New Stuff"])
        if os.name != "nt":  # Windows has no owner-only permission bits
            self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        saved = list((cfg.state_dir / "config-backups").glob("config-*.toml"))
        self.assertEqual([p.read_text() for p in saved], [self.before])
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".config-")], [])
        self.assertTrue(any(job["name"] == "New Stuff" for job in rs.restore_jobs(cfg)))

    def test_archive_location_gets_its_own_repository_beside_the_others(self):
        job = control.add_location(self.config, "archive", "Projects (2026)", self.new)
        self.assertEqual(job["repo"], str(self.repos / "Projects (2026)"))
        self.assertEqual(job["sources"], [str(self.new)])
        self.assertEqual(job["remote"], "Archives/Projects (2026)")
        self.assertFalse((self.repos / "Projects (2026)").exists())  # made by the first backup, not here

    def test_bad_requests_change_nothing(self):
        nested = self.pictures / "trip"
        nested.mkdir()
        (nested / "a").write_text("a")
        empty = self.tmp / "empty"
        empty.mkdir()
        odd = self.tmp / "odd [1]"
        odd.mkdir()
        (odd / "a").write_text("a")
        used = self.repos / "taken"
        used.mkdir(parents=True)
        (used / "x").write_text("x")
        state = self.tmp / "state"
        state.mkdir()
        (state / "keep").write_text("k")
        cases = (
            ("plain", "pictures", self.new, "already a backup named"),
            ("plain", "LATER", self.new, "already a backup named"),
            ("plain", "bad/name", self.new, "short name"),
            ("plain", "", self.new, "short name"),
            ("zip", "Fine", self.new, "how to store"),
            ("plain", "Fine", self.tmp / "missing", "existing folder"),
            ("plain", "Fine", "relative", "existing folder"),
            ("plain", "Fine", empty, "is empty"),
            ("plain", "Fine", odd, "cannot upload from a folder"),
            ("plain", "Fine", nested, "already backed up as part of Pictures"),
            ("archive", "Fine", self.tmp, "contains"),
            ("archive", "taken", self.new, "not empty"),
            ("plain", "Fine", state, "cannot be added"),
            ("plain", "Archives", self.new, None),
        )
        for kind, name, source, message in cases:
            with self.subTest(name=name, source=source):
                if message is None:
                    continue
                with self.assertRaises(ValueError) as raised:
                    control.add_location(self.config, kind, name, source)
                self.assertIn(message, str(raised.exception))
                self.assertEqual(self.config.read_text(), self.before)
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith(".config-")], [])

    def test_a_plain_location_cannot_take_the_folder_of_the_archives(self):
        for name in ("Archives", "archives"):
            with self.assertRaisesRegex(ValueError, "Archives"):
                control.add_location(self.config, "plain", name, self.new)
        self.assertEqual(self.config.read_text(), self.before)
        control.add_location(self.config, "plain", "Archive photos", self.new)  # only the exact folder is taken

    def test_a_remote_folder_already_in_use_is_refused(self):
        text = self.before.replace('name = "Pictures"\n', 'name = "Pictures"\nremote = "Shared"\n')
        self.config.write_text(text)
        with self.assertRaises(ValueError) as raised:
            control.add_location(self.config, "plain", "shared", self.new)
        self.assertIn("already used by Pictures", str(raised.exception))
        self.assertEqual(self.config.read_text(), text)


if __name__ == "__main__":
    unittest.main()
