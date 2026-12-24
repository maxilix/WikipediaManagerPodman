"""kiwix-serve side: the library.xml file and the books kiwix-serve actually serves."""

import logging
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from xml.etree import ElementTree

log = logging.getLogger(__name__)

_CONTENT_LINK_RE = re.compile(r'href="/content/([^"/]+)"')


class LibraryError(Exception):
    pass


class Library:
    def __init__(self, library_file: Path, kiwix_url: str,
                 kiwix_manage: str = "kiwix-manage") -> None:
        self.library_file = library_file
        self.kiwix_url = kiwix_url
        self.kiwix_manage = kiwix_manage

    def contains(self, zim_path: Path) -> bool:
        return bool(self._book_ids(self.library_file, zim_path.name))

    def add(self, zim_path: Path) -> None:
        """Add a ZIM to library.xml (atomically, see _edit)."""
        if self.contains(zim_path):
            return
        self._edit(["add", str(zim_path)], zim_path.name, expect_present=True)
        log.info("Added %s to %s", zim_path.name, self.library_file)

    def remove(self, zim_path: Path) -> None:
        """Remove a ZIM from library.xml (atomically, see _edit). The file is untouched."""
        ids = self._book_ids(self.library_file, zim_path.name)
        if not ids:
            return
        self._edit(["remove", *ids], zim_path.name, expect_present=False)
        log.info("Removed %s from %s", zim_path.name, self.library_file)

    def _edit(self, arguments: list[str], filename: str, expect_present: bool) -> None:
        """Run kiwix-manage on library.xml without kiwix-serve ever seeing a
        half-written file: kiwix-manage edits a copy next to it (relative book paths
        stay valid), which then replaces the original with an atomic rename."""
        tmp = self.library_file.with_name(".library.xml.tmp")
        shutil.copyfile(self.library_file, tmp)
        result = subprocess.run([self.kiwix_manage, str(tmp), *arguments],
                                capture_output=True, text=True)
        present = bool(self._book_ids(tmp, filename))
        if result.returncode != 0 or present != expect_present:
            tmp.unlink(missing_ok=True)
            output = (result.stdout + result.stderr).strip()
            raise LibraryError(f"kiwix-manage {arguments[0]} failed for {filename}: {output}")
        os.replace(tmp, self.library_file)

    @staticmethod
    def _book_ids(library_file: Path, filename: str) -> list[str]:
        """Ids of the books of library_file whose path ends with filename."""
        root = ElementTree.parse(library_file).getroot()
        return [book.get("id", "") for book in root.iter("book")
                if Path(book.get("path", "")).name == filename]

    def served_books(self) -> set[str] | None:
        """Dated book names served by kiwix-serve, or None if it does not answer."""
        url = f"{self.kiwix_url}/catalog/v2/entries?count=100000"
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                body = response.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError):
            return None
        return set(_CONTENT_LINK_RE.findall(body))
