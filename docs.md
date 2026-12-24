# Technical documentation

## Architecture

```
          LAN (browser)
         :8090       :8091
           │           │
   ┌───────▼──────┐ ┌──▼──────────────────────────┐
   │ kiwix-serve  │ │ manager: Python web app,    │
   │ (official)   │ │ aria2, kiwix-manage         │
   └───────┬──────┘ └──┬──────────────────────────┘
       read-only    read-write
           └─────┬─────┘
          data directory
```

One rootless Podman pod, two containers, started by systemd (Quadlet units). kiwix-serve serves the ZIM files listed in `library.xml`; the manager decides which ZIM files exist. In separate containers, a manager restart or crash never interrupts reading.

| Tool                            | Why                                                 |
| ------------------------------- | --------------------------------------------------- |
| Kiwix ZIM + kiwix-serve         | one file per edition, full-text search, any browser |
| Podman rootless + Quadlet       | no root, no daemon, systemd restarts                |
| Python standard library, SQLite | nothing to install or update                        |
| aria2 + BitTorrent              | Kiwix torrents are web-seeded, resumable, verified  |
| Plain HTML/JS modules           | no build step                                       |

Both containers share the same base: the manager image is the official kiwix-serve image (same tag, set once in `install.sh`) plus Python and aria2. The manager registers ZIM files with `kiwix-manage`, which writes `library.xml`; kiwix-serve reads that file. Taking `kiwix-manage` from the very image that runs kiwix-serve guarantees the writer and the reader are the same version, so `library.xml` is always understood, and both are upgraded together.

## Data directory

Default `~/wikipedia-zim`, outside the checkout, mounted at `/data`.

```
zim/          served ZIM files
incoming/     downloads in progress + aria2 control files
torrents/     cached .torrent files
state/        manager.sqlite3, cached upstream listing
library.xml   books served by kiwix-serve
```

The pod maps the containers' user to the host user (`UserNS=keep-id`); `:z` sets the SELinux label where relevant.

## How it works

```
add / update ─► downloading ─► installing ─► served ─► ready_to_delete
                  │  ▲             └─► error ─► retry (manual or automatic)
          pause   ▼  │ resume
                paused
```

1. **Versions**: the listing of `download.kiwix.org/zim/wikipedia/` is cached; the newest file name of an edition (`wikipedia_fr_all_maxi_2026-05.zim`) is its latest version.
2. **Download**: disk space is checked, the manager fetches the `.torrent` (cached in `torrents/`), then aria2 (driven over JSON-RPC, one download at a time, file preallocated) downloads the ZIM into `incoming/`.
3. **Install**: the complete file is renamed into `zim/` and added to `library.xml` (edited on a copy, replaced atomically); kiwix-serve (`--monitorLibrary`) picks it up without restart.
4. **Update**: the new version downloads while the old one is served; once the new one is served, the old one is marked "ready to delete". The dateless URL (`--nodatealiases`) always serves the newest.
5. **Delete**: removes the files and the library entry.

**Resilience**: SQLite is the only state; unfinished downloads are handed back to aria2 on start and resume from their control files. aria2 is restarted if it dies; a health check restarts a stuck manager. Failed downloads are retried automatically.

**Files added by hand** in `zim/` appear as "untracked" and can be added to the list. Copy them with `cp`: a moved file keeps its SELinux label and cannot be read (the UI shows the fix).

**Web app**: two pages (`/`, `/settings`), static files polling a JSON API (`/api/state`, `/api/rows/…`, `/api/settings`…). Language and theme are stored in the browser; settings (speed limit, retry delay, check interval) on the server. No authentication: trusted home network only.
