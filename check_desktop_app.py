"""Check of the desktop app without showing a window and without a tray icon. Its own config and state in a
scratch folder; nothing of the real backup is read or changed. Run: python3 -B ui-check.py <folder with the app>"""
import json, shutil, sqlite3, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import proton_cloud_push as cb
import proton_cloud_push_desktop as d
from proton_cloud_push_desktop import Desktop, Gtk, control

root = Path(tempfile.mkdtemp(dir=Path.home() / ".cache/pcp-smoke"))
try:
    state, src = root / "state", root / "src"
    src.mkdir(); (src / "a.jpg").write_text("x")
    config = root / "config.toml"
    config.write_text(
        f'[proton]\ncli = "proton-drive"\nremote_root = "/my-files/Backup"\n[state]\ndir = {json.dumps(str(state))}\n'
        f'[restic]\npassword_file = {json.dumps(str(root / "password"))}\n'
        f'[[plain]]\nname = "Pictures"\nsource = {json.dumps(str(src))}\n'
        f'[[archive]]\nname = "docs"\nsources = {json.dumps([str(src)])}\nrepo = {json.dumps(str(root / "repo"))}\n')
    d.CONFIG = config
    ledger = "archive-v2:docs:/my-files/Backup/Archives/docs"
    st = cb.State(state)
    st.mark(ledger, [("data/aa/aa1", 10, 1), ("data/bb/bb1", 10, 1)])
    st.add_archive_point(ledger, "a" * 64, "2026-12-24T13:13:49.1-06:00", "20261224T191349Z-" + "a" * 64 + ".json")
    st.set_archive_point(ledger, "a" * 64, "complete")
    run = st.start_run(); st.end_run(run, "ok", "all good")
    st.db.close()
    (state / "proton-cloud-push.log").write_text(
        "2026-12-24 18:18:01 [Pictures] 3 files chosen (1.0 MB); to upload: 3 (1.0 MB)\n")

    def no_tray(*_):
        raise ValueError("no tray in this check")
    d.StatusItem = no_tray
    d.Tray = lambda *_: (_ for _ in ()).throw(RuntimeError("no tray in this check"))
    d.run_command = lambda argv, callback: None

    d.DESKTOP_ID = "local.proton_cloud_push.Check"  # never the running app: this is a separate, private instance

    class Check(Desktop):
        def do_startup(self):
            Gtk.Application.do_startup(self)
            self.load_style()

    app = Check()
    app.register(None)
    app.build_window()
    app.service = {"ActiveState": "inactive", "LoadState": "loaded"}
    app.render()

    def cards():
        return {c[0]: (c[3], c[5]) for c in app.location_cards(False, False)}

    # On by default.
    assert app.read_back_switch.get_active() and app.read_back_switch.get_sensitive()
    assert app.read_back_text.get_text().startswith("On · every archive file is downloaded again"), app.read_back_text.get_text()
    assert control.read_back_enabled(state)
    assert cards()["docs"][0] == "Backed up", cards()
    assert cards()["Pictures"][0] == "Not finished", cards()

    # The owner switches it off: saved at once, and the text says what that means.
    app.read_back_switch.set_active(False)
    assert not control.read_back_enabled(state) and (state / cb.NO_READ_BACK).is_file()
    assert app.read_back_text.get_text().startswith("Off · archives are uploaded without being downloaded again")

    # Files uploaded meanwhile are shown as not checked, on the card and under the switch.
    st = cb.State(state); st.mark_not_read_back(ledger, ["data/aa/aa1", "data/bb/bb1"]); st.db.close()
    app.locations_shown = None
    app.render()
    assert cards()["docs"][0] == "Backed up, not checked" and "2 files not read back" in cards()["docs"][1], cards()
    assert "2 archive files are not checked yet." in app.read_back_text.get_text()

    # Changed outside the app (or by another window): the switch follows the file without saving anything itself.
    (state / cb.NO_READ_BACK).unlink()
    app.render()
    assert app.read_back_switch.get_active() and control.read_back_enabled(state)
    assert "2 files uploaded without this check are checked by the next backup." in app.read_back_text.get_text()
    app.read_back_switch.set_active(False); app.read_back_switch.set_active(True)
    assert control.read_back_enabled(state)
    app.window.destroy()
    print("app check passed: read-back switch (default on, off, on again), archive and plain cards")
finally:
    shutil.rmtree(root, ignore_errors=True)
