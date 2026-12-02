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
| FTP file manager (browse, upload files/folders by drag and drop, download, rename/move, delete, mkdir, edit text files, recursive search) | ✅ | ✅ | `ftplib` |
| Installed games & apps (title, version, update, size, icon) | ✅ | ✅ | FTP (`app.pkg` / `param.json`) |
| Check installed games for newer updates; uninstall a game or its update | ✅ | — | Sony update server; RPI |
| Save backup / restore (zip on this PC, automatic backup before restore); back up all saves at once | ✅ | — | FTP |
| Automatic save backups of chosen games when the PS4 turns on (keeps the newest N) | ✅ | — | ping + FTP |
| Captures: screenshots and videos per game, full-size viewer, download | ✅ | — | FTP |
| Package browser + upload to `/data/pkg` (firmware check, progress, cancel) | ✅ | ✅ | FTP |
| Install packages straight from this PC (with Remote Package Installer on the PS4) | ✅ | — | RPI, port 12800 |
| Homebrew store: browse a catalog, show only updates, install on the PS4 or download the .pkg to this PC | ✅† | — | PKG-Zone catalog or store.db + RPI |
| GoldHEN plugins: turn on/off per game, add, remove | ✅ | — | `plugins.ini` over FTP |
| GoldHEN game patches (60 FPS, resolution, …): get them for your games and turn each on/off | ✅ | — | PS-Game-Patch list from GitHub + `game_patch` plugin |
| Cheat downloads for your installed games | ✅ | — | GoldHEN cheat repository on GitHub |
| Trophy viewer (per user, per game) | ✅ | — | `trophy_local.db` over FTP, read-only |
| Live kernel log (klog) with filter and save | ✅ | ✅ | port 3232 / 9081 |
| Tools page: where to get common homebrew (`tools.json`), add payloads to favourites, add your own | ✅ | ✅ | links |
| Storage overview | ✅ | — | FTP |
| Activity log | ✅ | ✅ | `data/activity.json` |
| Process list, kernel base, notifications, reboot | ✅ | — | PS4Debug |
| Memory hex view, memory map, region paging and download | ✅ | — | PS4Debug |
| Memory search (int, float, text, bytes; first scan + narrow down) | ✅ | — | PS4Debug + numpy |
| Memory editor: write values, saved addresses, freeze, undo, write history | ✅ | — | PS4Debug |
| Pointer scan: paths to a value that survive a game restart, Re-find | ✅ | — | PS4Debug + numpy |
| Cheat files: GoldHEN `.json` / `.shn` on/off, PS4 Cheater `.cht` import | ✅ | — | PS4Debug |
| Phone access (opt-in): use it from a phone on your home network after pairing | ✅ | ✅ | pairing code |
| Several consoles: save PS4s / PS5s by name and switch | ✅ | ✅ | `data/profiles.json` |
| Desktop notifications when backups, installs or auto-send finish | ✅ | ✅ | Windows notifications |
| One-click update of the dashboard (Windows .exe; checked against GitHub's SHA-256) | ✅ | ✅ | GitHub releases |

\* auto-send is PS4 only.

† The default store source is the PKG-Zone website (`https://pkg-zone.com`); the
dashboard reads the same app list its pages show. You can also enter an address
that serves a `store.db` (Settings → Store source). The old `https://api.pkg-zone.com`
is behind a Cloudflare bot check and refuses downloads from the dashboard
("HTTP Error 403"), so leave the field empty instead of using it.

## Screenshots

| | |
|---|---|
| **Connection status**<br>![Status](docs/screenshots/status.png) | **Payload sender** with favourites and auto-send<br>![Payload sender](docs/screenshots/payload.png) |
| **FTP file manager** with recursive search<br>![File manager](docs/screenshots/files.png) | **Tools**: where to get common homebrew<br>![Tools](docs/screenshots/tools.png) |

**PS4Debug**: process memory hex view, memory map paging, and the memory editor (locked until you tick *I understand*)

![PS4Debug](docs/screenshots/ps4debug.png)

## Run

**Windows, easiest:** download `PS-Homebrew-Dashboard-<version>.exe` from
[Releases](https://github.com/hiya1985/ps-homebrew-dashboard/releases/latest), put it in its own
folder and double-click it. No Python needed. It keeps `config.json` and `data/` next to
the .exe. Windows SmartScreen may warn about an unsigned app: *More info → Run anyway*.

The dashboard **stops by itself when you close its page** (a reload is fine), so it
doesn't keep running in the background. Auto-send and automatic save backups need it
running: turn on **Settings → Dashboard → keep running in the background** for those.

**Windows with Python 3.10+:** double-click `start.bat`. The first time, it installs the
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
addresses, activity log, icon cache) lives in the `data/` folder next to `app.py`
(or next to the .exe).

## Phone access

Off by default. Turn it on in **Settings → Phone access** and restart the dashboard;
then open the address it shows on your phone and type the pairing code shown on the PC.
Each device pairs once and can be removed again. Only devices on your home network
(private addresses) are accepted, and traffic there is plain HTTP, so use it at home.

## Pointer scan and cheat files

- **Pointer scan** (PS4Debug page): find the value with Memory search, build the pointer
  map (reads the game's memory once), find paths to the address, restart the game, find
  the value again, and keep only the paths that still lead to it. Save one and use
  **↻ Re-find** after the next restart.
- **Cheat files**: import a GoldHEN `.json`/`.shn` for the game you're running and turn
  cheats on or off. Every patch asks before changing game code and can be undone.
  PS4 Cheater `.cht` entries go to Saved addresses.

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

### [v1.5.0](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.5.0) (2026-12-02)

- **Back up all saves** at once: every game and user, one restorable backup per game plus one zip with all of them.
- **Store:** "only updates" filter, and "Download to PC" saves the .pkg to your packages folder.
- **GoldHEN game patches:** download the PS-Game-Patch list, copy a game's patches to the console and turn each one on or off.
- **Cheat downloads:** find GoldHEN cheat files for your installed games and put them on the console.
- **Trophy viewer:** each user's trophies per game (read-only).
- **One-click update** in the Windows .exe: downloads the new version, checks its SHA-256 and restarts.

### [v1.4.1](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.4.1) (2026-12-02)
- **Store works again:** the store now reads the PKG-Zone website's catalog
  (`https://pkg-zone.com`, the new default), since `api.pkg-zone.com` blocks the
  dashboard behind a bot check. Sources that serve a `store.db` still work.
- **Clearer Store page:** a refused download explains why and offers a button to change
  the source; the search and type filter appear once a catalog is loaded; loading no
  longer waits for the console's game list.

### [v1.4.0](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.4.0) (2026-12-01)
- **File manager:** rename and move, upload several files or whole folders (drag and drop),
  view and edit small text files.
- **Desktop notifications:** a Windows notification when an automatic backup, a remote
  install or an auto-send finishes, or when the PS4 comes online. There's a switch and
  a test button in Settings.
- **Several consoles:** save each console by name and switch between them from the top bar.
- **GoldHEN page:**
  - **Plugin manager:** turn plugins on for all games or one game, add and remove plugins.
    `plugins.ini` is backed up to this PC before each change.
  - **Live kernel log:** with filter and save.
- **Game manager:** "Check for updates" asks Sony's public update server for each PS4
  game, and warns when an update needs newer firmware. Uninstall a game or only its
  update (through Remote Package Installer).
- **Homebrew store:** browse a homebrew catalog (the source is set in Settings) and install
  on the PS4 with Remote Package Installer.
- **PS5 (etaHEN):** games list, save listing and save backups. Restoring to a PS5 isn't
  enabled yet.
- **Safer console switching:** switching to another console (saved console, PS4/PS5
  toggle or a new address in Settings) stops frozen values, clears memory searches,
  frees the old console's PS4Debug slot, and never lets a page or a running install act
  on the wrong console.

### [v1.3.0](https://github.com/hiya1985/ps-homebrew-dashboard/releases/tag/v1.3.0) (2026-12-01)
- **Windows .exe:** every release now includes `PS-Homebrew-Dashboard-<version>.exe`,
  so no Python is needed. It's built and smoke-tested by GitHub Actions.
- **Automated tests:** a test suite runs on Windows and Linux for every push, and before
  every release.
- **Captures page:** screenshots and videos per game, with a full-size viewer and download.
- **Automatic save backups:** tick games, and their saves are backed up when the PS4
  turns on, keeping the newest copies.
- **Pointer scan:** finds paths to a value that survive a game restart, then Re-find
  them in Saved addresses.
- **Cheat files:** GoldHEN `.json`/`.shn` cheats can be turned on and off with the editor's
  safety checks and undo. PS4 Cheater `.cht` files import into Saved addresses.
- **Remote package install:** installs a `.pkg` straight from this PC with Remote Package
  Installer.
- **Phone access (opt-in):** pair a phone with a code to use the dashboard on your home
  network.
- **Stops with its page:** the dashboard exits about 10 seconds after its last page is
  closed, unless a job is still running (an upload, scan, remote install or automatic
  backup). The option to keep it running in the background is in Settings.
- **Safety:**
  - Freezing a value now requires that it was just written through the checked write.
  - Starting the dashboard twice no longer runs two copies on the same port.
  - `ps4debug` is pinned below 1.0, whose API differs.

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
