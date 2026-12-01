# PS Homebrew Dashboard

A local web control panel for your **own jailbroken PS4 / PS5**. It runs on your PC
and talks to the console over your LAN using homebrew services that are already
running on it (GoldHEN / etaHEN FTP, a payload loader, PS4Debug).

It is **not** a jailbreak or an exploit: the console must already be running a HEN.
For offline use only; don't use the memory editor in online games.

![Games & saves](docs/screenshots/games.png)

## Features

| Tool | PS4 | PS5 | How |
|------|-----|-----|-----|
| Connection status (port probes) | ✅ | ✅ | TCP connect test |
| Payload / ELF sender, favourites, auto-send when the console boots | ✅ | ✅* | raw TCP to loader port |
| FTP file manager (browse, upload, download, delete, mkdir, filter, recursive search) | ✅ | ✅ | `ftplib` |
| Installed games & apps (title, version, update, size, icon) | ✅ | — | FTP, reads `app.pkg` headers |
| Save backup / restore (zip on this PC, automatic backup before restore) | ✅ | — | FTP |
| Package browser + upload to `/data/pkg` (firmware check, progress, cancel) | ✅ | ✅ | FTP |
| Tools page: where to get common homebrew (`tools.json`), add payloads to favourites, add your own | ✅ | ✅ | links |
| Storage overview | ✅ | — | FTP |
| Activity log | ✅ | ✅ | `data/activity.json` |
| Process list, kernel base, notifications, reboot | ✅ | — | PS4Debug |
| Memory hex view, memory map, region paging and download | ✅ | — | PS4Debug |
| Memory search (int, float, text, bytes; first scan + narrow down) | ✅ | — | PS4Debug + numpy |
| Memory editor: write values, saved addresses, freeze, undo, write history | ✅ | — | PS4Debug |

\* auto-send is PS4 only.

## Screenshots

| | |
|---|---|
| **Connection status**<br>![Status](docs/screenshots/status.png) | **Payload sender** with favourites and auto-send<br>![Payload sender](docs/screenshots/payload.png) |
| **FTP file manager** with recursive search<br>![File manager](docs/screenshots/files.png) | **Tools**: where to get common homebrew<br>![Tools](docs/screenshots/tools.png) |

**PS4Debug**: process memory hex view, memory map paging, and the memory editor (locked until you tick *I understand*)

![PS4Debug](docs/screenshots/ps4debug.png)

## Run

Needs Python 3.10+.

**Windows:** double-click `start.bat`. The first time, it installs the
requirements. Then it starts the dashboard and opens it in your browser. Keep its
window open while you use the dashboard; close the window to stop it.

**Any OS:**

```
pip install -r requirements.txt
python app.py
```

Then open http://127.0.0.1:8777

## Configure

The first time you open the dashboard, a short setup finds your console on the
network and tests the connection. You can run it again, or press **Search network**,
in **Settings**, where you can also set the IP and ports by hand (saved to
`config.json`). Typical ports:

- **PS4 (GoldHEN)**: FTP `2121`, payload loader `9090`, PS4Debug `744`
- **PS4 / PS5 (etaHEN)**: FTP `1337`, payload `9020` / `9021`

Also in Settings: your console **firmware** (used to check whether a package will
run) and the **package folders** on this PC to list `.pkg` files from.

Everything the dashboard stores (save backups, payload favourites, saved
addresses, activity log, icon cache) lives in the `data/` folder next to `app.py`.

## PS4Debug notes

- Load the PS4Debug payload first (Payload sender, or as a GoldHEN plugin).
- PS4Debug serves **one client at a time**, so the dashboard keeps a single shared
  connection. Close other PS4Debug tools (PS4 Cheater, etc.) while using it.
- The memory editor is locked until you tick *I understand*. Writes to system
  processes or code regions ask for confirmation, and every write is read back to
  verify it. Back up your saves before editing a game.

## Security

- The server only listens on `127.0.0.1`, so it isn't exposed to your network.
- Requests from other websites are rejected (Host, Origin and `Sec-Fetch-Site`
  checks), so a web page open in your browser can't drive the dashboard.
- FTP logs in anonymously, as PS4/PS5 homebrew FTP servers need no credentials.
- The only internet request is the update check (`api.github.com`, at most every
  6 hours). Turn it off in **Settings → Dashboard**.

## Making a release

Set `VERSION` in `app.py`, move the changelog's *Unreleased* entries under the
new version, then push a matching tag. GitHub Actions checks the app starts,
builds `PS-Homebrew-Dashboard-<tag>.zip` (without `config.json`, `data/` or
screenshots) and publishes it as a release.

```
git tag v1.1.0
git push origin v1.1.0
```

## Changelog

### [v1.2.0](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.2.0) (2026-12-01)
- **First-run setup:** on a fresh install the dashboard asks which console you have,
  finds it on your network, tests FTP (and PS4Debug) and saves it.
- **Find consoles on my network** in Settings: scans this PC's network for GoldHEN /
  etaHEN FTP and PS4Debug and fills in the IP. Payload loaders are never probed.
- **Light / dark theme:** switch in the header (auto follows your system), also in Settings.
- **Works in narrow windows:** menu becomes a scrolling bar, forms and tables fit the screen.
- **Update check:** a badge in the header when a newer GitHub release exists
  (can be turned off in Settings). The version is shown in the header.
- **Safer saves:** a backup cut short by a dropped connection is thrown away
  instead of being kept, and restore refuses incomplete or damaged backups, so it
  can never delete saves because of a bad backup.
- **Safer freezes:** frozen values stop when the PS4Debug connection is lost
  (e.g. the console rebooted), so they're never written to a reused PID.
- Errors no longer leave buttons or "loading…" stuck; ports are checked (0–65535)
  and the setup test never touches payload loader ports.
- **Reliability pass** (11 review rounds, tested on a PS4):
  - **Save backups:** a backup now fails rather than silently missing a folder.
  - **Memory edits:** undo only writes to the same process it edited, and changing the PID of a frozen value turns the freeze off.
  - **PS4Debug:** recovers by itself after the payload is reloaded, and Reboot no longer reports a timeout.
  - **Downloads:** stream instead of loading into memory.
  - **Package uploads:** cancelled uploads leave no partial file.
  - **Payloads:**
    - A payload is never sent twice after a partial transfer.
    - Auto-send ignores a single lost ping and doesn't re-send when the dashboard starts.
    - Favourites send to the selected console.
  - **Saved files:** all of them are written atomically. A damaged file is kept as a `.bad` copy instead of being reset.
  - **Game icons:** load one at a time, so GoldHEN's FTP doesn't run out of slots.
- Releases fail if the tag doesn't match the version in `app.py`.
- Release zips no longer include the GitHub workflow file.

### [v1.1.0](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.1.0) (2026-12-01)
- Releases are now built by GitHub Actions: pushing a `v*` tag checks that the app
  starts, builds the zip, makes sure no private files are in it, and publishes the release.

### [v1.0.0](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.0.0) (2026-12-01)
First public release.
- **Console tools:** connection status, payload sender with favourites and auto-send
  on boot, FTP file manager with recursive search, installed games & apps, save
  backup / restore, package upload with firmware check, storage overview,
  activity log.
- **PS4Debug:** process list, memory map, hex view with region paging and download,
  memory search, memory editor with saved addresses, freeze and undo (locked until
  you tick *I understand*).
- **Tools page** listing where to get common homebrew, with your own entries.
- **`start.bat`** launcher for Windows.
- **Security:** requests from other websites are rejected (Host, Origin and
  `Sec-Fetch-Site` checks), the console IP must be a real IP address, and names from
  the console are escaped in the page.
- **Reliability:** one shared PS4Debug connection (PS4Debug serves one client at a
  time), FTP connections are always closed, and fixes for races in freeze,
  auto-send and memory search.
- **Save restore** replaces the save instead of merging into it, removing files
  only after every backup file is uploaded and verified.

## License

MIT, see [LICENSE](LICENSE).
