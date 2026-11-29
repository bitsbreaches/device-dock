# Device Dock 1.2.1 — On My iPhone, by category (Public Beta)

**Device Dock** is a native GTK 4 / libadwaita application for managing iPhones, their files
and local iTunes/Finder backups on Linux. It is free software under the
[GNU General Public License v3.0 only](LICENSE) (GPL-3.0-only).

Copyright © 2026 Device Dock Contributors.

## Install

Ubuntu 24.04 is the supported platform.

```bash
sha256sum -c device-dock_1.2.1_amd64.deb.sha256
sudo apt install ./device-dock_1.2.1_amd64.deb
device-dock                     # or launch “Device Dock” from the application menu
```

The package carries its own CPython runtime and Python libraries and does not use or depend
on the system Python. GTK 4, libadwaita, libimobiledevice, ifuse, usbmuxd and GStreamer
remain distribution packages, listed in `Depends`.

## What changed in 1.2.1

* **On My iPhone, by category.** The live phone browser is now organised into Photos,
  Videos, Documents, Music and Applications. Each category lists every matching item in the
  phone's accessible storage instead of making you walk the on-device folder tree.
* **Applications.** Every app that enables File Sharing is listed with its shared storage,
  showing its documents, photos, music and videos. Shared app folders remain reachable from
  Documents as well.
* **Single and multiple selection everywhere.** Click selects, Ctrl-click adds or removes,
  Shift-click selects a range, and Ctrl+A/Esc work as expected.
* **Preview, export, import and delete for every category.** Preview photos, video and audio
  playback and documents; export a selection or a whole app folder; import into an app's
  shared Documents folder where iOS permits it; and delete files after an explicit
  confirmation.
* **Safer transfers.** A selection that mixes the media area and several apps exports with
  one mount per source. Delete re-checks that each file has not changed since it was listed,
  refuses folders, and warns that Camera Roll and Music library files are still tracked by
  iOS after the underlying file is removed.

## Upgrading from 1.2.0 or earlier

```bash
sudo apt install ./device-dock_1.2.1_amd64.deb
```

Existing backups, settings and saved passwords keep working; 1.2.1 needs no data migration.

## What shipped in 1.2.0

* **Renamed to Device Dock.** Package `device-dock`, command `device-dock`, Python package
  `devicedock`, application ID `io.github.bitsbreaches.DeviceDock`, repository
  [bitsbreaches/device-dock](https://github.com/bitsbreaches/device-dock).
* **Your data moves with you.** On first launch, settings, logs, cached data and the backup
  library are moved from the former `appledevices` directories to the new ones. The move is
  a rename, so backups are never copied or deleted, and an interrupted upgrade leaves either
  the old or the new location intact. Stored backup passwords remain available; entries from
  the old keyring schema are migrated on first read.
* **Clean upgrade.** The package `Breaks`/`Replaces` `apple-devices`, so `apt` removes the
  old launcher and desktop entry instead of leaving a duplicate.
* **New icon.** A neutral device-in-a-dock icon with scalable SVG and 48–512 px rasters.
* **Simpler navigation.** The Data categories page is no longer shown in the sidebar.
* **Open source.** The proprietary end-user licence agreement, its first-run acceptance
  dialog and all proprietary licensing notices are gone. The complete source code, tests,
  packaging and build scripts are published.

## Verification

* Backend test suite and headless UI smoke test pass (see `tests/`).
* The package installs and runs on Ubuntu 24.04 with no Python package installed, with
  encrypted-backup unlocking verified through the bundled engine.
* The On My iPhone browser was exercised headlessly against a connected iPhone: category
  counts and file listings for photos, videos and shared apps were read from the device.
* Physical-device write operations (restore, file import, delete, factory reset) require a
  connected iPhone and were not part of automated verification.

## Known limitations

See [README.md](README.md#known-limitations). Restore and factory reset need an unlocked
device with Find My iPhone turned off.

## Licence

GPL-3.0-only. Third-party components keep their own licences; see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Device Dock is not affiliated with, endorsed by or sponsored by Apple Inc.
