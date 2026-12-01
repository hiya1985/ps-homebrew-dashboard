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

Open **Settings** and set your console's IP and ports (saved to `config.json`,
created on first run). Typical ports:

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

## Making a release

Push a version tag and GitHub Actions does the rest: it checks the app starts,
builds `PS-Homebrew-Dashboard-<tag>.zip` (without `config.json`, `data/` or
screenshots) and publishes it as a release.

```
git tag v1.1.0
git push origin v1.1.0
```

## Changelog

### Unreleased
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
