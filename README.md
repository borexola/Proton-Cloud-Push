<div align="center">

<img src="icons/proton-cloud-push.svg" width="96" alt="Proton Cloud Push logo">

# Proton Cloud Push

**Weekly backups of chosen folders to Proton Drive, with a tray app for Linux.**

</div>

Proton Drive has no rsync, SFTP, WebDAV or S3 access. This app drives Proton's official command-line tool
(`proton-drive`) instead: it decides which files go, remembers what was uploaded and checks the result.

- **Plain folders** are uploaded file by file and stay browsable in Proton Drive.
- **Archive folders** go into a compressed, encrypted [restic](https://restic.net) repository, uploaded with
  three dated restore points.
- **Runs by itself:** weekly from a systemd timer, and it carries on after an interruption or a restart.
- **Window and tray icon:** progress and speed, pause, add a folder, restore from the cloud.
- **Source folders are only read:** they are mounted read-only for the backup.

## Needs

Linux with systemd, Python 3 with the GTK 3 bindings (tested on Python 3.14), Proton's `proton-drive` tool
signed in, `restic` and `bubblewrap`. The app itself uses only Python's standard library.

## Set up

```bash
git clone https://github.com/borexola/Proton-Cloud-Push ~/repos/proton-cloud-push   # the units expect this folder
cd ~/repos/proton-cloud-push
cp config.example.toml config.toml   # then edit it: your folders
python3 proton_cloud_push.py plan    # shows what would be uploaded, uploads nothing
bash install-desktop.sh              # the app, and start at login
bash install-timer.sh                # the weekly run, Sundays 03:00
```

Keep a copy of the archive password file somewhere else: without it the archives cannot be opened.

This is not an official Proton product.
