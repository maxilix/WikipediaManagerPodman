"""Upstream Kiwix catalog: parse the download.kiwix.org listing, find latest versions.

File names follow <project>_<lang>_<selection>[_<flavour>]_<version>.zim, e.g.
    wikipedia_fr_all_maxi_2026-05.zim
    wikipedia_en_climate-change_mini_2026-10.zim
    wikipedia_ar_for_schools_maxi_2024-06.zim   (selection contains "_")
    wikipedia_en_100_2026-08.zim                (no flavour)
    wikipedia_zh_all_mini_2026-07b.zim          (re-release suffix)
Versions sort correctly as plain strings: 2026-07 < 2026-07a < 2026-07b < 2026-08.

The listing is cached on disk and refreshed in the background (see UpstreamCatalog), so
download.kiwix.org is never fetched on a page load.
"""

import logging
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

BASE_URL = "https://download.kiwix.org/zim"
FLAVOURS = ("maxi", "nopic", "mini", "full")
USER_AGENT = "wikipedia-manager (self-hosted kiwix mirror manager)"

_VERSION_RE = re.compile(r"^\d{4}-\d{2}[a-z]?$")
# One row of the Apache index: <a href="X.zim">X.zim</a>   2026-11-13 13:02  5.3G
_ROW_RE = re.compile(
    r'<a href="(?P<name>[^"/?]+\.zim)">[^<]*</a>\s+'
    r"(?P<modified>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s+(?P<size>[\d.]+[KMGT]?|-)"
)
_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


@dataclass(frozen=True, order=True)
class Edition:
    """A ZIM series, independent of its version (e.g. Wikipedia FR all maxi)."""

    project: str
    lang: str
    selection: str  # "all", or a topic such as "climate-change"
    flavour: str  # "maxi", "nopic", "mini", "full", or "" when the name has none

    @property
    def key(self) -> str:
        """File name without the version, e.g. "wikipedia_fr_all_maxi"."""
        parts = [self.project, self.lang, self.selection]
        if self.flavour:
            parts.append(self.flavour)
        return "_".join(parts)

    @property
    def label(self) -> str:
        """Human readable, e.g. "Wikipedia · FR · all · maxi"."""
        parts = [self.project.capitalize(), self.lang.upper(), self.selection]
        if self.flavour:
            parts.append(self.flavour)
        return " · ".join(parts)


@dataclass(frozen=True)
class ZimFile:
    """One upstream file: an edition at a given version."""

    edition: Edition
    version: str
    filename: str
    modified: str = ""  # upstream "Last modified", e.g. "2026-11-13 13:02"
    approx_size: int | None = None  # bytes, rounded by the listing ("5.3G")

    @property
    def url(self) -> str:
        return f"{BASE_URL}/{self.edition.project}/{self.filename}"

    @property
    def torrent_url(self) -> str:
        return self.url + ".torrent"


def parse_filename(filename: str) -> ZimFile | None:
    """Split a ZIM file name into edition + version; None if it does not match."""
    if not filename.endswith(".zim"):
        return None
    parts = filename[: -len(".zim")].split("_")
    if len(parts) < 4 or not _VERSION_RE.match(parts[-1]):
        return None
    project, lang, middle, version = parts[0], parts[1], parts[2:-1], parts[-1]
    if len(middle) >= 2 and middle[-1] in FLAVOURS:
        flavour, middle = middle[-1], middle[:-1]
    else:
        flavour = ""
    if not (project and lang and all(middle)):
        return None
    edition = Edition(project, lang, "_".join(middle), flavour)
    return ZimFile(edition=edition, version=version, filename=filename)


def parse_size(text: str) -> int | None:
    """Apache human readable size ("743K", "5.3G", "-") to bytes (approximate)."""
    match = re.fullmatch(r"([\d.]+)([KMGT]?)", text.strip())
    if not match:
        return None
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2)])


def parse_listing(html: str) -> list[ZimFile]:
    """All ZIM files found in a download.kiwix.org directory listing."""
    files = []
    for row in _ROW_RE.finditer(html):
        parsed = parse_filename(row.group("name"))
        if parsed is None:
            continue
        files.append(ZimFile(
            edition=parsed.edition,
            version=parsed.version,
            filename=parsed.filename,
            modified=row.group("modified"),
            approx_size=parse_size(row.group("size")),
        ))
    return files


def latest_versions(files: list[ZimFile]) -> dict[Edition, ZimFile]:
    """The newest file of each edition."""
    latest: dict[Edition, ZimFile] = {}
    for f in files:
        current = latest.get(f.edition)
        if current is None or f.version > current.version:
            latest[f.edition] = f
    return latest


# --- Cached access to the listing ------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """What we know about upstream for one project."""

    files: list[ZimFile]
    fetched_at: float | None  # epoch seconds of the listing used; None if none
    error: str | None = None  # set when the last refresh failed (data may be stale)

    def latest(self) -> dict[Edition, ZimFile]:
        return latest_versions(self.files)


def _http_get(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace")


class UpstreamCatalog:
    """Listing of download.kiwix.org/zim/<project>/, cached on disk and in memory.

    - snapshot() never touches the network: it returns the cached listing (parsed once
      per download) and the error of the last refresh, if it failed. Web requests use it.
    - refresh() refetches the listing if it is older than `ttl` (or if forced). On
      failure, the cache is kept and no new attempt is made for `retry_after` seconds.
      Called by a background thread and by the "Check now" button.
    """

    def __init__(self, cache_dir: Path, ttl: float = 30 * 60, retry_after: float = 5 * 60,
                 fetch: Callable[[str], str] = _http_get,
                 clock: Callable[[], float] = time.time) -> None:
        self.cache_dir = cache_dir
        self.ttl = ttl
        self.retry_after = retry_after
        self._fetch = fetch
        self._clock = clock
        self._fetch_lock = threading.Lock()  # one download of a listing at a time
        self._lock = threading.Lock()  # protects the dicts below (held briefly)
        self._last_failure: dict[str, tuple[float, str]] = {}
        self._last_attempt: dict[str, float] = {}
        self._parsed: dict[str, tuple[float, list[ZimFile]]] = {}  # project -> (mtime, files)

    def _cache_file(self, project: str) -> Path:
        return self.cache_dir / f"listing_{project}.html"

    def snapshot(self, project: str = "wikipedia") -> Snapshot:
        """The cached listing (no network)."""
        cache = self._cache_file(project)
        cached_at = cache.stat().st_mtime if cache.exists() else None
        with self._lock:
            failure = self._last_failure.get(project)
            error = failure[1] if failure else None
            if cached_at is None:
                return Snapshot([], None, error)
            parsed = self._parsed.get(project)
            if parsed is None or parsed[0] != cached_at:
                parsed = (cached_at, parse_listing(cache.read_text(encoding="utf-8")))
                self._parsed[project] = parsed
            return Snapshot(parsed[1], cached_at, error)

    def last_attempt(self, project: str = "wikipedia") -> float | None:
        """When the listing was last fetched or tried (this run), epoch seconds."""
        with self._lock:
            return self._last_attempt.get(project)

    def refresh(self, project: str = "wikipedia", force: bool = False) -> Snapshot:
        """Refetch the listing if it is stale (or `force`), then return the snapshot."""
        with self._fetch_lock:
            cache = self._cache_file(project)
            cached_at = cache.stat().st_mtime if cache.exists() else None
            now = self._clock()
            with self._lock:
                failure = self._last_failure.get(project)
            fresh = cached_at is not None and now - cached_at < self.ttl
            backing_off = failure is not None and now - failure[0] < self.retry_after
            if not force and (fresh or backing_off):
                return self.snapshot(project)

            url = f"{BASE_URL}/{project}/"
            with self._lock:
                self._last_attempt[project] = now
            try:
                html = self._fetch(url)
                if not parse_listing(html):
                    raise ValueError("listing contains no ZIM file")
            except Exception as exc:  # network error, HTTP error, unexpected page
                message = f"cannot refresh {url}: {exc}"
                log.warning("%s", message)
                with self._lock:
                    self._last_failure[project] = (now, message)
                return self.snapshot(project)

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(html, encoding="utf-8")
            os.utime(tmp, (now, now))
            tmp.replace(cache)
            with self._lock:
                self._last_failure.pop(project, None)
            log.info("Refreshed upstream listing %s", url)
            return self.snapshot(project)
