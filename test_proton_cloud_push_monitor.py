"""Cross-platform tests of the GUI's read-only log/progress model."""
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import proton_cloud_push_monitor as monitor
from proton_cloud_push_monitor import Progress, TransferMonitor, activity_row, history_progress

START = "2026-12-24 13:00:00"
STEP = "2026-12-24 13:05:00"
JOB = "archive-v2:small-folders:/my-files/NAS-Backup/Archives/small-folders"


class Formatting(unittest.TestCase):
    def test_archive_names_are_readable_and_full_identifiers_remain_expandable(self):
        line = f"{STEP} [{JOB}] verifying data/aa/" + "a" * 64
        row = activity_row(line)
        self.assertEqual((row.time, row.job, row.action), ("13:05:00", "small-folders", "Verify"))
        self.assertEqual(row.detail, "data/aa/" + "a" * 64)
        self.assertEqual(row.raw, line)

    def test_json_summary_is_human_readable(self):
        row = activity_row(f"{STEP} [restic] " + json.dumps({
            "message_type": "summary", "total_files_processed": 3456, "data_added_packed": 2_000_000_000,
        }))
        self.assertEqual(row.action, "Prepared")
        self.assertEqual(row.detail, "3,456 source files archived · 2.00 GB added")

    def test_malformed_or_non_object_json_does_not_break_activity(self):
        for message in ('{"message_type":', '[]', 'null', '"hello"', 'unstructured journal line'):
            self.assertTrue(activity_row(f"{STEP} [restic] {message}").detail)

    def test_errors_and_retries_remain_visible(self):
        self.assertEqual(activity_row(f"{STEP} PROBLEM [Pictures] unreadable file").action, "Error")
        self.assertEqual(activity_row(f"{STEP} [Pictures] attempt 2 in album: network timeout").action, "Retry")

    def test_completed_run_is_100_and_unknown_historical_progress_not_invented(self):
        self.assertEqual(history_progress("ok", None)[:2], (100, "100%"))
        self.assertEqual(history_progress("problems", None)[:2], (0, "-"))
        self.assertEqual(history_progress(None, Progress("Pictures", "Upload", 1, 4))[:2], (25, "25.0%"))


class LiveProgress(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log = self.root / "proton-cloud-push.log"
        self.db = sqlite3.connect(self.root / "state.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE files(job TEXT, path TEXT, size INTEGER, mtime INTEGER, uploaded TEXT)")
        self.monitor = TransferMonitor()

    def append(self, text):
        with self.log.open("a", encoding="utf-8") as f:
            f.write(text)

    def checkpoint(self, path, stamp=STEP, job=JOB):
        self.db.execute("INSERT INTO files VALUES(?,?,?,0,?)", (job, path, 1000, stamp))
        self.db.commit()

    def queue(self, total=4, identity=JOB, stamp=STEP):
        self.append(f"{stamp} [{identity}] {total + 2} files chosen (1.0 GB); to upload: {total} (0.8 GB)\n")

    def test_percent_counts_only_committed_current_step_files(self):
        self.append(f"{START} [small-folders] start (archive)\n")
        self.queue()
        self.checkpoint("old-pack", "2026-12-23 12:00:00")
        self.checkpoint("data/aa/new-pack")
        self.checkpoint("snapshots/old", STEP)
        self.checkpoint("unrelated", STEP, "Pictures")
        self.append(f"{STEP} [{JOB}] verifying data/aa/not-yet-confirmed\n")
        progress = self.monitor.update(self.root, START)
        self.assertEqual((progress.done, progress.total, progress.percent, progress.bytes_done), (1, 4, 25, 1000))
        self.assertIn("not the whole backup", progress.detail)
        self.checkpoint("data/aa/second")
        self.assertEqual(self.monitor.update(self.root, START).percent, 50)

    def test_resumed_upload_uses_remaining_denominator(self):
        self.queue(total=2)
        for n in range(20):
            self.checkpoint(f"data/old{n}", "2026-12-23 12:00:00")
        self.checkpoint("data/new")
        self.assertEqual(self.monitor.update(self.root, START).percent, 50)

    def test_step_transitions_do_not_count_dependencies_as_snapshots(self):
        self.queue()
        self.checkpoint("data/confirmed")
        self.monitor.update(self.root, START)
        self.queue(1, stamp="2026-12-24 13:06:00")
        p = self.monitor.update(self.root, START)
        self.assertEqual((p.phase, p.done, p.percent), ("Publish snapshot", 0, 0))
        self.checkpoint("snapshots/new", "2026-12-24 13:06:01")
        self.assertEqual(self.monitor.update(self.root, START).percent, 100)

    def test_switch_to_pictures_discards_archive_progress(self):
        self.queue()
        self.monitor.update(self.root, START)
        self.append("2026-12-24 14:00:00 [Pictures] start (plain)\n")
        self.assertIsNone(self.monitor.update(self.root, START).percent)
        self.queue(10, "Pictures", "2026-12-24 14:01:00")
        self.checkpoint("photo.jpg", "2026-12-24 14:02:00", "Pictures")
        p = self.monitor.update(self.root, START)
        self.assertEqual((p.job, p.percent), ("Pictures", 10))

    def test_partial_log_line_is_not_lost_or_parsed_early(self):
        text = f"{STEP} [{JOB}] 4 files chosen (1.0 GB); to upload: 4 (1.0 GB)\n"
        self.append(text[:45])
        self.assertIsNone(self.monitor.update(self.root, START).total)
        self.append(text[45:])
        self.assertEqual(self.monitor.update(self.root, START).total, 4)

    def test_windows_crlf_log_queue_is_recognized(self):
        self.log.write_bytes(
            f"{STEP} [{JOB}] 4 files chosen (1.0 GB); to upload: 4 (1.0 GB)\r\n".encode()
        )
        self.checkpoint("data/new")
        self.assertEqual(self.monitor.update(self.root, START).percent, 25)

    def test_new_run_ignores_prior_run_queue(self):
        self.queue()
        self.monitor.update(self.root, START)
        self.append("2026-12-25 10:00:00 [small-folders] start (archive)\n")
        p = self.monitor.update(self.root, "2026-12-25 10:00:00")
        self.assertIsNone(p.percent)
        self.assertEqual(p.phase, "Preparing archive")

    def test_rotated_or_truncated_log_resets_progress(self):
        self.queue()
        self.monitor.update(self.root, START)
        self.log.write_text(f"{STEP} [Pictures] start (plain)\n", encoding="utf-8")
        p = self.monitor.update(self.root, START)
        self.assertIsNone(p.percent)
        self.assertEqual(p.job, "Pictures")

    def test_missing_state_is_not_created(self):
        other = self.root / "missing"
        p = self.monitor.update(other, START)
        self.assertIsNone(p.percent)
        self.assertFalse(other.exists())

    def test_database_is_never_modified(self):
        self.queue()
        before = (self.root / "state.sqlite").read_bytes()
        self.monitor.update(self.root, START)
        self.assertEqual((self.root / "state.sqlite").read_bytes(), before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    def test_ambiguous_checkpoint_count_shows_unknown_not_false_completion(self):
        self.queue(1)
        self.checkpoint("data/one")
        self.checkpoint("data/two")
        self.assertIsNone(self.monitor.update(self.root, START).percent)



SS_LINE = ("ESTAB 0 0 192.0.2.10:{port} 185.70.42.1:443 uid:1000 ino:{port} sk:{sk} "
           "cgroup:/user.slice/user-1000.slice/user@1000.service/app.slice/{unit} <-> ts sack cubic "
           "bytes_sent:{sent} bytes_acked:{sent} bytes_received:{received} segs_out:5 send 5bps")


def ss(*sockets):
    return "\n".join(SS_LINE.format(port=40000 + n, sk=sk, unit=unit, sent=sent, received=received)
                     for n, (sk, unit, sent, received) in enumerate(sockets))


class SpeedTests(unittest.TestCase):
    PATTERN, EXCLUDE = "proton-cloud-push*.service", ("proton-cloud-push-restore.service",)

    def test_only_the_backups_own_connections_are_read(self):
        text = ss(("a1", "proton-cloud-push.service", 100, 7), ("a2", "proton-cloud-push-vms.service", 200, 9),
                  ("b1", "proton-cloud-push-restore.service", 999, 999), ("c1", "app-firefox.scope", 5, 5))
        text += "\nESTAB 0 0 1.2.3.4:1 5.6.7.8:443 ino:1 sk:d1 cgroup:/x/proton-cloud-push.service <->"  # just opened
        text += "\nnot a socket line"
        self.assertEqual(monitor.parse_sockets(text, self.PATTERN, self.EXCLUDE),
                         {"a1": (100, 7), "a2": (200, 9), "d1": (0, 0)})

    def test_speed_is_the_bytes_moved_over_the_last_seconds(self):
        meter = monitor.SpeedMeter(window=10)
        self.assertIsNone(meter.speeds())
        meter.add({"a": (5_000_000, 100)}, 100.0)  # what was sent before measuring started is not counted
        self.assertIsNone(meter.speeds())
        meter.add({"a": (9_000_000, 100), "b": (2_000_000, 0)}, 102.0)  # a new connection counts from zero
        self.assertEqual(meter.speeds(), (3_000_000.0, 0.0))
        meter.add({"b": (4_000_000, 0)}, 104.0)  # a closed connection is not subtracted
        self.assertEqual(meter.speeds(), (2_000_000.0, 0.0))
        meter.add({"b": (1_000_000, 8_000_000)}, 106.0)  # identifier reused by a new connection
        up, down = meter.speeds()
        self.assertEqual((round(up), round(down)), (1_500_000, 1_333_333))
        for second in range(108, 131, 2):
            meter.add({"b": (1_000_000, 8_000_000)}, float(second))
        self.assertEqual(meter.speeds(), (0.0, 0.0))  # old traffic has left the 10-second window

    def test_a_long_gap_starts_the_measurement_again(self):
        meter = monitor.SpeedMeter(window=10, gap=8)
        meter.add({"a": (0, 0)}, 0.0)
        meter.add({"a": (1_000_000, 0)}, 2.0)
        meter.add({"a": (900_000_000, 0)}, 600.0)  # the window was hidden for ten minutes
        self.assertIsNone(meter.speeds())
        meter.add({"a": (902_000_000, 0)}, 602.0)
        self.assertEqual(meter.speeds(), (1_000_000.0, 0.0))

    def test_texts(self):
        self.assertEqual(monitor.speed_text(5_234_000), "5.2 MB/s")
        self.assertEqual(monitor.speed_text(640_000), "640 kB/s")
        self.assertEqual([monitor.duration(s) for s in (20, 59 * 60, 3900, 50 * 3600)],
                         ["1 min", "59 min", "1 h 05 min", "2 days 2 h"])


class PaceTests(unittest.TestCase):
    def test_average_and_time_left_come_from_the_recent_checkpoints_of_this_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = "archive-v2:docs:/my-files/Backup/Archives/docs"
            (root / "proton-cloud-push.log").write_text(
                "2026-12-24 10:00:00 [docs] start (archive)\n"
                f"2026-12-24 10:00:10 [{job}] 1000 files chosen (10.0 GB); to upload: 1000 (10.0 GB)\n")
            db = sqlite3.connect(root / "state.sqlite")
            db.execute("CREATE TABLE files(job TEXT, path TEXT, size INTEGER, mtime INTEGER, uploaded TEXT)")
            rows = [(job, "data/old", 4_000_000_000, 0, "2026-12-24 10:30:00"),   # before the last 15 minutes
                    (job, "data/a", 600_000_000, 0, "2026-12-24 11:50:00"),
                    (job, "data/b", 300_000_000, 0, "2026-12-24 11:58:00"),
                    (job, "snapshots/s", 50_000_000, 0, "2026-12-24 11:59:00"),   # another step of the job
                    ("other", "x", 900_000_000, 0, "2026-12-24 11:59:00")]
            db.executemany("INSERT INTO files VALUES(?,?,?,?,?)", rows)
            db.commit()
            db.close()
            transfer = monitor.TransferMonitor()
            progress = transfer.update(root, "2026-12-24 10:00:00")
            self.assertEqual((progress.done, progress.total, progress.bytes_done), (3, 1000, 4_900_000_000))
            self.assertEqual(transfer.total_bytes, 10_000_000_000)
            rate, left = transfer.pace(root, progress, "2026-12-24 12:00:00")
            self.assertEqual(rate, 900_000_000 / 900)  # 1 MB/s
            self.assertEqual(left, 5_100_000_000 / rate)
            self.assertEqual(monitor.duration(left), "1 h 25 min")
            # Too early in a step, or nothing confirmed lately: no number rather than a wrong one.
            self.assertEqual(transfer.pace(root, progress, "2026-12-24 10:01:00"), (None, None))
            self.assertEqual(transfer.pace(root, progress, "2026-12-24 13:00:00"), (0.0, None))
            self.assertEqual(monitor.TransferMonitor().pace(root, progress, "2026-12-24 12:00:00"), (None, None))



class LocationCards(unittest.TestCase):
    """A plain-files location is "Backed up" only when the upload after its last count ended with nothing failed."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "proton-cloud-push.log"
        self.scans = monitor.PlainScans()

    def add(self, *lines):
        with self.log.open("a") as handle:
            handle.write("".join(line + "\n" for line in lines))
        return self.scans.update(self.tmp)

    def card(self, count, size="100.4 GB", queued=False):
        return monitor.plain_card(self.scans.update(self.tmp).get("Pictures"), count, size, "2026-12-24 21:38:34", queued)

    def test_a_partly_uploaded_folder_is_never_called_uploaded(self):
        self.assertEqual(self.card(0)[0], "Waiting for its first backup")
        self.add("2026-12-24 18:17:59 [Pictures] start (plain)",
                 "2026-12-24 18:18:01 [Pictures] 84876 files chosen (977.6 GB); to upload: 84876 (977.6 GB)",
                 "2026-12-24 21:38:34 [Pictures] uploading 50 files (4.1 GB) in Camera Roll/2024/12")
        chip, style, line = self.card(11427)
        self.assertEqual((chip, style), ("Not finished", "warn"))
        self.assertEqual(line, "11,427 of 84,876 files (13%) · 100.4 GB of 977.6 GB · continues at the next backup")
        self.assertIn("waiting for its turn in the running backup", self.card(11427, queued=True)[2])
        # Another location finishing, or an archive with the same words, says nothing about this one.
        self.add("2026-12-24 22:11:00 small-folders: verified restore point x.json; uploaded 27 data files (0.5 GB); keeping latest 3",
                 "2026-12-24 22:23:10 [archive-v2:Pictures:/my-files/A/Pictures] 5510 files chosen (96.3 GB); to upload: 5510 (96.3 GB)",
                 "2026-12-24 22:30:00 Other: uploaded 5 files (0.1 GB), failed 0")
        self.assertEqual(self.card(11427)[0], "Not finished")

    def test_failed_files_keep_it_unfinished_and_a_clean_end_makes_it_backed_up(self):
        self.add("2026-12-24 18:18:01 [Pictures] 84876 files chosen (977.6 GB); to upload: 84876 (977.6 GB)",
                 "2026-12-26 09:00:00 Pictures: uploaded 84870 files (977.5 GB), failed 6")
        chip, _, line = self.card(84870, "977.5 GB")
        self.assertEqual(chip, "Not finished")
        self.assertIn("84,870 of 84,876 files (100%)", line)
        self.assertIn("6 failed in the last backup", line)
        self.add("2026-12-27 03:10:00 [Pictures] 84880 files chosen (977.9 GB); to upload: 10 (0.4 GB)")
        self.assertEqual(self.card(84870)[0], "Not finished", "a new count starts a new upload")
        self.add("2026-12-27 03:12:00 Pictures: uploaded 10 files (0.4 GB), failed 0")
        self.assertEqual(self.card(84880), ("Backed up", "ok", "84,880 files · 977.9 GB · last backup 2026-12-27 03:12:00"))

    def test_the_log_is_read_incrementally_and_a_replaced_log_starts_again(self):
        self.add("2026-12-24 18:18:01 [Pictures] 10 files chosen (1.0 MB); to upload: 10 (1.0 MB)")
        with self.log.open("a") as handle:
            handle.write("2026-12-24 18:19:00 Pictures: uploaded 10 files (0.0 GB), fail")  # a line still being written
        self.assertEqual(self.card(10)[0], "Not finished")
        offset = self.scans.offset
        self.add("ed 0")
        self.assertGreater(self.scans.offset, offset)
        self.assertEqual(self.card(10)[0], "Backed up")
        self.log.unlink()
        self.assertEqual(self.card(10)[0], "Backed up", "a log that is briefly missing changes nothing")
        self.add("2026-12-25 18:18:01 [Pictures] 20 files chosen (2.0 MB); to upload: 10 (1.0 MB)")
        self.assertEqual(self.card(10)[0], "Not finished")
        self.assertEqual(monitor.plain_card(None, 7, "1.0 GB", None, False)[0], "Not confirmed")


class Overdue(unittest.TestCase):
    def test_days_since_the_last_good_backup(self):
        from proton_cloud_push_monitor import overdue_days

        good = ("2026-12-01 03:00:00", "2026-12-01 05:00:00", "ok", "")
        bad = ("2026-12-08 03:00:00", "2026-12-08 03:01:00", "problems", "")
        cut = ("2026-12-09 03:00:00", None, None, None)
        self.assertIsNone(overdue_days([], "2026-12-24 12:00:00"))
        self.assertIsNone(overdue_days([good], "2026-12-08 12:00:00"))
        self.assertIsNone(overdue_days([cut, bad, good], "2026-12-10 04:59:00"))
        self.assertEqual(overdue_days([cut, bad, good], "2026-12-10 05:00:00"), 9)
        self.assertEqual(overdue_days([cut, bad, good], "2026-12-24 12:00:00"), 23)
        self.assertEqual(overdue_days([cut, bad], "2026-12-24 12:00:00"), 16, "never a good one: since the first run")
        self.assertIsNone(overdue_days([cut, bad], "2026-12-10 12:00:00"))
        self.assertIsNone(overdue_days([("garbled", None, None, None)], "2026-12-24 12:00:00"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
