"""Core logic: tracked rows, downloads, installation into kiwix-serve, updates.

Life of a row:

    add / update ──► downloading ──► installing ──► served ──► ready_to_delete
                       │   ▲             │                         │
               pause   ▼   │ resume      └─► error (retry)         │
                     paused                    │                   │
                       └───────────────────────┴──── delete ◄──────┘
                                     (explicit, confirmed user action only)

- downloading: handed to aria2; shown as "Queued" while aria2 keeps it waiting.
- installing:  the file is complete; it is moved from incoming/ to zim/ (atomic rename),
               added to library.xml, and the row waits until kiwix-serve lists it.
- served:      once served, older served rows of the same edition become
               ready_to_delete. Files are never deleted by the manager.
- "Update available" is derived: a served row whose edition has a newer upstream
  version that no row tracks yet.
- Untracked files: .zim files in zim/ or incoming/ that no row tracks (copied by hand,
  database lost…). They are listed so the user can adopt them (zim/ only) or delete
  them; never touched otherwise.
"""

import logging
import os
import shutil
import stat
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

from . import settings as settings_module
from . import store as st
from .aria2 import Aria2, Aria2Error, new_gid
from .config import Config
from .library import Library, LibraryError
from .store import Row, Store
from .upstream import USER_AGENT, Edition, UpstreamCatalog, ZimFile, parse_filename

log = logging.getLogger(__name__)


class UserError(Exception):
    """A request that cannot be done; shown in the UI.

    `code` and `params` let the page translate the message; `str(exc)` is the English
    text (logs, API fallback). Sizes in `params` are bytes, formatted by the page.
    """

    def __init__(self, message: str, code: str = "error", **params) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


# Rows the user may delete (with explicit confirmation). Never "downloading": pause it
# first.
DELETABLE = (st.PAUSED, st.ERROR, st.SERVED, st.READY_TO_DELETE)

# Upstream sizes are rounded ("52G"): keep a margin when checking free space.
SIZE_MARGIN = 1.05

# "Check now" may not fetch the upstream listing more often than this.
MIN_FORCED_REFRESH_SECONDS = 60

# The health check fails if the background loop has not run for this long.
HEALTH_MAX_TICK_AGE = 60

UNTRACKED_LOCATIONS = ("zim", "incoming")


def human_size(n: int) -> str:
    """Bytes to a short decimal string, as in the UI: 55438794004 -> "55.4 GB"."""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1000 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1000
    raise AssertionError("unreachable")


def _http_get_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def is_valid_torrent(data: bytes) -> bool:
    """Cheap sanity check: a bencoded dict with an info key (not an HTML error page)."""
    return data[:1] == b"d" and b"4:info" in data


class Manager:
    def __init__(self, config: Config, store: Store, aria2: Aria2, library: Library,
                 catalog: UpstreamCatalog,
                 fetch_torrent: Callable[[str], bytes] = _http_get_bytes,
                 disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
                 clock: Callable[[], float] = time.time,
                 ) -> None:
        self.config = config
        self.store = store
        self.aria2 = aria2
        self.library = library
        self.catalog = catalog
        self._fetch_torrent = fetch_torrent
        self._disk_free = disk_free
        self._clock = clock
        self._lock = threading.RLock()
        self._last_tick: float | None = None
        self.settings = {**settings_module.DEFAULTS, **{
            k: v for k, v in store.settings().items() if k in settings_module.SETTINGS}}
        self.catalog.ttl = self.settings["upstream_check_hours"] * 3600

    # --- user actions -----------------------------------------------------

    def add_edition(self, project: str, lang: str, selection: str, flavour: str) -> Row:
        edition = Edition(project.strip(), lang.strip(), selection.strip(), flavour.strip())
        with self._lock:
            snapshot = self.catalog.snapshot(edition.project)
            zim = snapshot.latest().get(edition)
            if zim is None:
                hint = f" ({snapshot.error})" if snapshot.error else ""
                raise UserError(f"{edition.key} was not found upstream{hint}",
                                "not_found_upstream", edition=edition.key,
                                detail=snapshot.error)
            tracked = [r for r in self.store.all()
                       if r.edition == edition and r.status != st.READY_TO_DELETE]
            if tracked:
                raise UserError(f"{edition.label} is already in the list",
                                "already_tracked", edition=edition.label)
            return self._enqueue(zim)

    def update(self, row_id: int) -> Row:
        with self._lock:
            row = self._row(row_id)
            latest = self._update_target(row, self.catalog.snapshot(row.project).latest())
            if latest is None:
                raise UserError(f"{row.filename} has no newer version to download",
                                "no_update", file=row.filename)
            return self._enqueue(latest)

    def pause(self, row_id: int) -> Row:
        with self._lock:
            row = self._row(row_id, st.DOWNLOADING)
            try:
                self.aria2.pause(row.gid)
                live = self.aria2.tell_status(row.gid) or {}
            except (Aria2Error, OSError):  # aria2 lost it or is restarting: nothing runs,
                live = {}                   # resume hands the download over again
            done = int(live.get("completedLength") or 0) or row.done_bytes
            return self.store.update(row.id, status=st.PAUSED, done_bytes=done)

    def resume(self, row_id: int) -> Row:
        with self._lock:
            row = self._row(row_id, st.PAUSED)
            try:
                self.aria2.unpause(row.gid)
            except Aria2Error:  # aria2 lost it (restart): hand it over again
                self._start(row)
            return self.store.update(row.id, status=st.DOWNLOADING)

    def delete(self, row_id: int, confirm: str) -> list[str]:
        """Delete a row and all its files: the ZIM (served or partial), the aria2
        control file and the cached .torrent. Returns the deleted paths.

        Only ever called on an explicit user request, confirmed in the UI: the request
        must carry the exact file name in `confirm`. A running download must be paused
        first. Deleting the served version of an edition serves the newest older version
        still on disk again (it is no longer "ready to delete").
        """
        with self._lock:
            row = self._row(row_id, *DELETABLE)
            if confirm != row.filename:
                raise UserError(f"deletion of {row.filename} was not confirmed",
                                "not_confirmed", file=row.filename)
            if Path(row.filename).name != row.filename:  # never leave /data
                raise UserError(f"invalid file name {row.filename!r}",
                                "invalid_name", file=row.filename)
            if row.gid:
                self.aria2.forget(row.gid)
            zim = self.config.zim_dir / row.filename
            partial = self.config.incoming_dir / row.filename
            paths = [zim, partial, Path(f"{partial}.aria2"),
                     self.config.torrents_dir / f"{row.filename}.torrent"]
            deleted = []
            try:
                self.library.remove(zim)  # kiwix-serve stops listing it first
                for path in paths:
                    if path.exists():
                        path.unlink()
                        deleted.append(str(path))
                        log.warning("Deleted %s (user request)", path)
            except (LibraryError, OSError) as exc:
                raise UserError(f"cannot delete {row.filename}: {exc}",
                                "cannot_delete", file=row.filename, detail=str(exc)) from exc
            self.store.delete(row.id)
            if row.status == st.SERVED:
                self._serve_fallback(row.edition)
            return deleted

    def retry(self, row_id: int) -> Row:
        with self._lock:
            row = self._row(row_id, st.ERROR)
            if row.gid:
                self.aria2.forget(row.gid)
            if (self.config.zim_dir / row.filename).exists():  # failed while installing
                row = self.store.update(row.id, status=st.INSTALLING, error=None)
                self._install(row)
                return self.store.get(row.id)
            row = self.store.update(row.id, status=st.DOWNLOADING, gid=new_gid(), error=None)
            self._start_or_fail(row)
            return self.store.get(row.id)

    # --- untracked files --------------------------------------------------

    def untracked(self) -> list[dict]:
        """.zim files in zim/ or incoming/ that no row tracks.

        A file the container may not read (typically moved into the data directory by
        hand and keeping its SELinux label, e.g. user_home_t) is listed as unreadable,
        with the command that fixes it on the host, and offers no action.
        """
        tracked = {r.filename for r in self.store.all()}
        items = []
        for location in UNTRACKED_LOCATIONS:
            directory = self._location_dir(location)
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.zim")):
                if path.name in tracked:
                    continue
                try:
                    info = path.stat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    readable = os.access(path, os.R_OK)
                except OSError:
                    info, readable = None, False
                zim = parse_filename(path.name)
                actions = []
                if readable:
                    # Partial files cannot be adopted: nothing proves they are complete.
                    actions = (["adopt"] if zim and location == "zim" else []) + ["delete"]
                items.append({
                    "location": location,
                    "filename": path.name,
                    "size": info.st_size if info else None,
                    "edition": zim.edition.label if zim else None,
                    "version": zim.version if zim else None,
                    "readable": readable,
                    "fix_command": None if readable else self._fix_command(location),
                    "actions": actions,
                })
        return items

    def _fix_command(self, location: str) -> str:
        """Host command giving the files of a location the label the containers need."""
        base = self.config.host_data_dir or "<data directory>"
        return f"chcon -R -t container_file_t {base}/{location}"

    def adopt(self, location: str, filename: str) -> Row:
        """Track an untracked complete file of zim/: add it to the library, then it is
        served (or ready to delete, if a newer version of its edition is served)."""
        with self._lock:
            path = self._untracked_path(location, filename)
            if location != "zim":
                raise UserError(f"{filename} is not complete; it cannot be added",
                                "not_adoptable", file=filename)
            zim = parse_filename(filename)
            if zim is None:
                raise UserError(f"{filename} is not a Kiwix file name; it cannot be added",
                                "not_adoptable", file=filename)
            row = self.store.add(zim, status=st.INSTALLING)
            row = self.store.update(row.id, total_bytes=path.stat().st_size)
            log.info("Adopted %s", filename)
            self._install(row)
            return self.store.get(row.id)

    def delete_untracked(self, location: str, filename: str, confirm: str) -> list[str]:
        """Delete an untracked file (and its library entry or .aria2 control file).
        Explicit, confirmed user action only, like delete()."""
        with self._lock:
            path = self._untracked_path(location, filename)
            if confirm != filename:
                raise UserError(f"deletion of {filename} was not confirmed",
                                "not_confirmed", file=filename)
            deleted = []
            try:
                if location == "zim":
                    self.library.remove(path)  # kiwix-serve stops listing it first
                for p in (path, Path(f"{path}.aria2")):
                    if p.exists():
                        p.unlink()
                        deleted.append(str(p))
                        log.warning("Deleted %s (user request, untracked file)", p)
            except (LibraryError, OSError) as exc:
                raise UserError(f"cannot delete {filename}: {exc}",
                                "cannot_delete", file=filename, detail=str(exc)) from exc
            return deleted

    def _location_dir(self, location: str) -> Path:
        return self.config.zim_dir if location == "zim" else self.config.incoming_dir

    def _untracked_path(self, location: str, filename: str) -> Path:
        """The path of an untracked file, checked: never outside /data, never a
        tracked file (those go through the row actions)."""
        if (location not in UNTRACKED_LOCATIONS or Path(filename).name != filename
                or not filename.endswith(".zim")):
            raise UserError(f"invalid file name {filename!r}", "invalid_name", file=filename)
        path = self._location_dir(location) / filename
        try:
            is_file = stat.S_ISREG(path.stat().st_mode)
            readable = os.access(path, os.R_OK)
        except FileNotFoundError:
            is_file = readable = False
        except OSError:  # e.g. SELinux label of a file moved in by hand
            is_file, readable = True, False
        if not is_file or self.store.get_by_filename(filename) is not None:
            raise UserError(f"{filename} is not an untracked file",
                            "not_untracked", file=filename)
        if not readable:
            command = self._fix_command(location)
            raise UserError(f"the manager cannot read {filename}; restart the pod, or run "
                            f"on the server: {command}", "not_readable", file=filename,
                            command=command)
        return path

    # --- settings and upstream listing ----------------------------------------

    def settings_view(self) -> dict:
        snapshot = self.catalog.snapshot("wikipedia")
        return {
            "values": dict(self.settings),
            "limits": {k: {"min": s.minimum, "max": s.maximum, "zero_allowed": s.zero_allowed}
                       for k, s in settings_module.SETTINGS.items()},
            "upstream": {"fetched_at": snapshot.fetched_at, "error": snapshot.error},
        }

    def update_settings(self, values: dict) -> dict:
        """Validate all values first, then save and apply them."""
        clean = {}
        for key, value in values.items():
            try:
                clean[key] = settings_module.validate(key, value)
            except ValueError as exc:
                setting = settings_module.SETTINGS.get(key)
                raise UserError(str(exc), "invalid_setting", key=key,
                                min=setting.minimum if setting else None,
                                max=setting.maximum if setting else None,
                                zero_allowed=setting.zero_allowed if setting else None
                                ) from None
        with self._lock:
            self.store.save_settings(clean)
            self.settings.update(clean)
            log.info("Settings changed: %s", clean)
            self.catalog.ttl = self.settings["upstream_check_hours"] * 3600
            if "download_limit" in clean:
                try:
                    self.aria2.set_download_limit(self.settings["download_limit"])
                except (Aria2Error, OSError) as exc:  # applied again when aria2 restarts
                    log.warning("Cannot apply the download limit now: %s", exc)
        return self.settings_view()

    def projects(self) -> set[str]:
        return {r.project for r in self.store.all()} | {"wikipedia"}

    def refresh_upstream_if_stale(self) -> None:
        """Background thread: refetch the listings older than the check interval."""
        for project in sorted(self.projects()):
            self.catalog.refresh(project)

    def refresh_upstream_now(self) -> dict:
        """The "Check now" button: refetch at once, but at most once a minute."""
        last = self.catalog.last_attempt("wikipedia")
        wait = MIN_FORCED_REFRESH_SECONDS - (self._clock() - last) if last else 0
        if wait > 0:
            raise UserError(f"the list was refreshed less than a minute ago; try again in"
                            f" {int(wait) + 1} s", "refresh_too_soon", seconds=int(wait) + 1)
        for project in sorted(self.projects()):
            self.catalog.refresh(project, force=True)
        return self.settings_view()

    # --- health -----------------------------------------------------------

    def health(self) -> tuple[bool, str]:
        """For the container health check: aria2 runs and the background loop turns."""
        if not self.aria2.alive():
            return False, "aria2 is not running"
        if self._last_tick is None or self._clock() - self._last_tick > HEALTH_MAX_TICK_AGE:
            return False, "the background loop is stuck"
        return True, "ok"

    # --- background work --------------------------------------------------

    def restore(self) -> None:
        """On start-up (or after aria2 restarted): apply the settings to aria2, hand
        unfinished downloads back to it, finish installs."""
        with self._lock:
            self.aria2.set_download_limit(self.settings["download_limit"])
            for row in self.store.with_status(st.DOWNLOADING, st.PAUSED):
                log.info("Resuming %s (%s)", row.filename, row.status)
                self._start_or_fail(row, paused=row.status == st.PAUSED)
            for row in self.store.with_status(st.INSTALLING):
                self._install(row)

    def tick(self) -> None:
        """Called every few seconds: keep aria2 running, follow downloads and
        installations, retry failed rows when it is time."""
        with self._lock:
            if not self.aria2.alive():
                log.error("aria2 is not running; starting it again")
                self.aria2.start()
                self.restore()
            for row in self.store.with_status(st.DOWNLOADING):
                self._follow_download(row)
            for row in self.store.with_status(st.INSTALLING):
                self._check_served(row)
            self._retry_failed()
            self._last_tick = self._clock()

    def _retry_at(self, row: Row) -> float | None:
        """When a failed row will be retried automatically (None: never)."""
        minutes = self.settings["retry_minutes"]
        if row.status != st.ERROR or not minutes:
            return None
        return row.updated_at + minutes * 60

    def _retry_failed(self) -> None:
        now = self._clock()
        for row in self.store.with_status(st.ERROR):
            retry_at = self._retry_at(row)
            if retry_at is not None and now >= retry_at:
                log.info("Retrying %s automatically (%s)", row.filename, row.error)
                try:
                    self.retry(row.id)
                except Exception:  # noqa: BLE001 – the row stays in error; next time
                    log.exception("Automatic retry of %s failed", row.filename)
                    self.store.update(row.id, error=row.error)  # restarts the delay

    def _follow_download(self, row: Row) -> None:
        status = self.aria2.tell_status(row.gid)
        if status is None or status["status"] == "removed":
            log.warning("aria2 lost %s, adding it again", row.filename)
            self._start_or_fail(row)
            return
        total = int(status.get("totalLength") or 0)
        done = int(status.get("completedLength") or 0)
        if (total and total != row.total_bytes) or (done and done != row.done_bytes):
            row = self.store.update(row.id, total_bytes=total or row.total_bytes,
                                    done_bytes=done or row.done_bytes)
        if status["status"] == "complete":
            row = self.store.update(row.id, status=st.INSTALLING)
            self._install(row)
        elif status["status"] == "error":
            message = status.get("errorMessage") or "download failed"
            log.error("Download of %s failed: %s", row.filename, message)
            self.store.update(row.id, status=st.ERROR, error=message)

    # --- internals --------------------------------------------------------

    def _row(self, row_id: int, *allowed_statuses: str) -> Row:
        row = self.store.get(row_id)
        if row is None:
            raise UserError(f"row {row_id} does not exist", "no_row", id=row_id)
        if allowed_statuses and row.status not in allowed_statuses:
            raise UserError(f"{row.filename} is {row.status}; action not possible",
                            "wrong_status", file=row.filename, status=row.status)
        return row

    def _update_target(self, row: Row, latest: dict[Edition, ZimFile]) -> ZimFile | None:
        """The newer upstream file a served row could be updated to, if any."""
        if row.status != st.SERVED:
            return None
        newest = latest.get(row.edition)
        if newest is None or newest.version <= row.version:
            return None
        if self.store.get_by_filename(newest.filename) is not None:
            return None  # already tracked (downloading, served…)
        return newest

    def _check_disk_space(self, zim: ZimFile) -> None:
        """Refuse a download that would not fit, with an explicit message."""
        if not zim.approx_size:
            return
        free = self._disk_free(self.config.data_dir)
        # A started download has its whole file preallocated (falloc), so it is already
        # counted in `free`. Downloads not started yet are not: reserve their size.
        reserved = sum(
            r.total_bytes or 0 for r in self.store.with_status(st.DOWNLOADING, st.PAUSED)
            if not (self.config.incoming_dir / r.filename).exists())
        needed = int(zim.approx_size * SIZE_MARGIN)
        available = free - reserved
        if needed <= available:
            return
        detail = f"{human_size(free)} free on the disk"
        if reserved:
            detail += f", of which {human_size(reserved)} is reserved for queued downloads"
        raise UserError(
            f"Not enough disk space for {zim.filename}: it needs about "
            f"{human_size(needed)}, but only {human_size(max(available, 0))} is available "
            f"({detail}). Free up {human_size(needed - available)} and try again.",
            "disk_space", file=zim.filename, needed=needed, available=max(available, 0),
            free=free, reserved=reserved, to_free=needed - available)

    def _enqueue(self, zim: ZimFile) -> Row:
        self._check_disk_space(zim)
        row = self.store.add(zim, status=st.DOWNLOADING, gid=new_gid())
        log.info("Queued %s", zim.filename)
        self._start_or_fail(row)
        return self.store.get(row.id)

    def _start_or_fail(self, row: Row, paused: bool = False) -> None:
        try:
            self._start(row, paused)
        except Exception as exc:  # noqa: BLE001 – shown in the row, user can retry
            log.error("Cannot start %s: %s", row.filename, exc)
            self.store.update(row.id, status=st.ERROR, error=str(exc))

    def _start(self, row: Row, paused: bool = False) -> None:
        self.aria2.add_torrent(self._torrent(row), gid=row.gid, paused=paused)

    def _torrent(self, row: Row) -> bytes:
        """The .torrent of a row, from /data/torrents/ or downloaded once."""
        path = self.config.torrents_dir / f"{row.filename}.torrent"
        if path.exists():
            data = path.read_bytes()
            if is_valid_torrent(data):
                return data
        url = ZimFile(row.edition, row.version, row.filename).torrent_url
        data = self._fetch_torrent(url)
        if not is_valid_torrent(data):
            raise ValueError(f"{url} is not a valid .torrent file")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        return data

    def _install(self, row: Row) -> None:
        """Move the complete file into zim/ and add it to the library."""
        src = self.config.incoming_dir / row.filename
        dst = self.config.zim_dir / row.filename
        try:
            if not dst.exists():
                if not src.exists():
                    raise LibraryError(f"{src} is missing")
                # aria2 has verified every piece; its control file only disappears once
                # the download is complete. (Size is no check: falloc preallocates.)
                if Path(f"{src}.aria2").exists():
                    raise LibraryError(f"{src} is not complete (.aria2 control file present)")
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, dst)  # same filesystem: atomic, kiwix never sees a partial file
                log.info("Moved %s into %s", row.filename, dst.parent)
            self.library.add(dst)
        except (LibraryError, OSError) as exc:
            log.error("Cannot install %s: %s", row.filename, exc)
            self.store.update(row.id, status=st.ERROR, error=str(exc))
            return
        if row.gid:
            self.aria2.forget(row.gid)
        self._check_served(row)

    def _check_served(self, row: Row) -> None:
        books = self.library.served_books()
        if books is None or row.book not in books:
            return  # kiwix-serve has not reloaded the library yet; next tick
        served = [o for o in self.store.with_status(st.SERVED)
                  if o.edition == row.edition and o.id != row.id]
        if any(o.version > row.version for o in served):  # an older file was adopted
            self.store.update(row.id, status=st.READY_TO_DELETE, gid=None, error=None)
            log.info("%s is served, and ready to delete (a newer version is served)",
                     row.filename)
            return
        self.store.update(row.id, status=st.SERVED, gid=None, error=None)
        log.info("%s is served", row.filename)
        for other in served:
            if other.version < row.version:
                self.store.update(other.id, status=st.READY_TO_DELETE)
                log.info("%s is ready to delete", other.filename)

    def _serve_fallback(self, edition: Edition) -> None:
        """After the served version of an edition was deleted, the newest older version
        still on disk (old versions stay in the library) is the served one again."""
        rows = [r for r in self.store.all() if r.edition == edition]
        if any(r.status == st.SERVED for r in rows):
            return
        older = [r for r in rows if r.status == st.READY_TO_DELETE
                 and self.library.contains(self.config.zim_dir / r.filename)]
        if older:
            newest = max(older, key=lambda r: r.version)
            self.store.update(newest.id, status=st.SERVED)
            log.info("%s is served again", newest.filename)

    # --- view for the UI --------------------------------------------------

    def view(self) -> dict:
        with self._lock:
            rows = self.store.all()
            projects = {r.project for r in rows} | {"wikipedia"}
            snapshots = {p: self.catalog.snapshot(p) for p in projects}  # no network
            latest = {e: z for s in snapshots.values() for e, z in s.latest().items()}
            items = [self._row_view(r, latest) for r in rows]
            untracked = self.untracked()
        wiki = snapshots["wikipedia"]
        return {
            "rows": items,
            "untracked": untracked,
            "upstream": {"fetched_at": wiki.fetched_at, "error": wiki.error},
            "disk_free": self._disk_free(self.config.data_dir),
        }

    def _row_view(self, row: Row, latest: dict[Edition, ZimFile]) -> dict:
        view = {
            "id": row.id,
            "edition": row.edition.label,
            "filename": row.filename,
            "version": row.version,
            "size": row.total_bytes,
            "status": row.status,
            "error": row.error,
            "progress": None,
            "update_to": None,
            "retry_at": self._retry_at(row),
            "actions": [],
        }
        if row.status in (st.DOWNLOADING, st.PAUSED) and row.gid:
            try:
                live = self.aria2.tell_status(row.gid)
            except (Aria2Error, OSError):
                live = None
            if live:
                done = int(live.get("completedLength") or 0)
                if row.status == st.PAUSED:  # re-added paused after a restart: aria2 says 0
                    done = max(done, row.done_bytes or 0)
                total = int(live.get("totalLength") or 0) or row.total_bytes or 0
                speed = int(live.get("downloadSpeed") or 0)
                view["progress"] = {
                    "done": done, "total": total, "speed": speed,
                    "eta": (total - done) // speed if speed and total > done else None,
                }
                if row.status == st.DOWNLOADING and live["status"] == "waiting":
                    view["status"] = "queued"
        actions = {
            "queued": ["pause"],
            st.DOWNLOADING: ["pause"],
            st.PAUSED: ["resume", "delete"],
            st.ERROR: ["retry", "delete"],
            st.SERVED: ["delete"],
            st.READY_TO_DELETE: ["delete"],
        }
        view["actions"] = actions.get(view["status"], [])
        target = self._update_target(row, latest)
        if target is not None:
            view["status"] = "update_available"
            view["update_to"] = target.version
            view["actions"] = ["update", "delete"]
        return view

    def editions(self, project: str = "wikipedia") -> dict:
        """Latest upstream file of every edition, for the "Add" form."""
        snapshot = self.catalog.snapshot(project)
        items = [
            {"lang": e.lang, "selection": e.selection, "flavour": e.flavour,
             "version": z.version, "size": z.approx_size}
            for e, z in sorted(snapshot.latest().items())
        ]
        return {"project": project, "editions": items, "error": snapshot.error}
