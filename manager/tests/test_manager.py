"""Manager logic with fake aria2, fake kiwix and the saved upstream listing."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app import store as st
from app.aria2 import Aria2Error
from app.config import Config
from app.manager import Manager, UserError
from app.store import Store
from app.upstream import UpstreamCatalog, parse_filename

FIXTURE = Path(__file__).parent / "fixtures" / "listing_wikipedia_2026-12-20.html"
LISTING = FIXTURE.read_text(encoding="utf-8")
TORRENT = b"d8:announce36:https://tracker.openzim.org/announce4:infod6:lengthi10eee"

FR_CC = ("wikipedia", "fr", "climate-change", "mini")  # 2026-07 and 2026-10 upstream
FR_CC_OLD = "wikipedia_fr_climate-change_mini_2026-07.zim"
FR_CC_NEW = "wikipedia_fr_climate-change_mini_2026-10.zim"


class FakeAria2:
    def __init__(self):
        self.downloads = {}  # gid -> {"status", "torrent", ...}
        self.running = True
        self.starts = 0
        self.download_limit = None

    def alive(self):
        return self.running

    def start(self):
        self.running = True
        self.starts += 1
        self.downloads.clear()  # a new aria2 process knows nothing

    def set_download_limit(self, bytes_per_second):
        self.download_limit = bytes_per_second

    def add_torrent(self, torrent, gid, paused=False):
        self.downloads[gid] = {"status": "paused" if paused else "active", "torrent": torrent,
                               "totalLength": "10", "completedLength": "0",
                               "downloadSpeed": "0"}

    def tell_status(self, gid):
        return self.downloads.get(gid)

    def pause(self, gid):
        if gid not in self.downloads:
            raise Aria2Error(f"GID {gid} is not found")
        self.downloads[gid]["status"] = "paused"

    def unpause(self, gid):
        if gid not in self.downloads:
            raise Aria2Error(f"GID {gid} is not found")
        self.downloads[gid]["status"] = "active"

    def forget(self, gid):
        self.downloads.pop(gid, None)


class FakeLibrary:
    def __init__(self):
        self.books = []  # files added to library.xml
        self.kiwix_reloaded = True  # does kiwix-serve list new books immediately?
        self.served = set()

    def add(self, zim_path):
        assert zim_path.exists(), "only complete files in zim/ may be added"
        self.books.append(zim_path.name)
        if self.kiwix_reloaded:
            self.served.add(zim_path.name.removesuffix(".zim"))

    def contains(self, zim_path):
        return zim_path.name in self.books

    def remove(self, zim_path):
        if zim_path.name in self.books:
            self.books.remove(zim_path.name)
        self.served.discard(zim_path.name.removesuffix(".zim"))

    def served_books(self):
        return set(self.served)


class ManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.config = Config(data_dir=self.data, manager_port=8091, kiwix_port=8090)
        for d in (self.config.zim_dir, self.config.incoming_dir, self.config.state_dir):
            d.mkdir(parents=True)
        self.store = Store(self.config.state_dir / "manager.sqlite3")
        self.aria2 = FakeAria2()
        self.library = FakeLibrary()
        self.now = None  # None: real time; a number: frozen clock (manager and catalog)
        self.catalog = UpstreamCatalog(self.config.state_dir, fetch=lambda url: LISTING,
                                       clock=self.clock)
        self.catalog.refresh()
        self.torrent_requests = []
        self.free = 10**15
        self.manager = self.new_manager()

    def tearDown(self):
        self.tmp.cleanup()

    def new_manager(self):
        def fetch_torrent(url):
            self.torrent_requests.append(url)
            return TORRENT
        return Manager(self.config, self.store, self.aria2, self.library, self.catalog,
                       fetch_torrent=fetch_torrent, disk_free=lambda path: self.free,
                       clock=self.clock)

    def clock(self):
        return time.time() if self.now is None else self.now

    def complete_download(self, row):
        """Simulate aria2 finishing a download."""
        (self.config.incoming_dir / row.filename).write_bytes(b"x" * 10)
        self.aria2.downloads[row.gid]["status"] = "complete"

    def seed_served(self, filename):
        """A row that is already served (as after a previous download)."""
        row = self.store.add(parse_filename(filename), status=st.SERVED)
        (self.config.zim_dir / filename).write_bytes(b"old")
        self.library.books.append(filename)
        self.library.served.add(filename.removesuffix(".zim"))
        return row

    def row_view(self, row_id):
        return next(r for r in self.manager.view()["rows"] if r["id"] == row_id)


class AddTest(ManagerTestCase):
    def test_add_starts_latest_version(self):
        row = self.manager.add_edition(*FR_CC)
        self.assertEqual(row.filename, FR_CC_NEW)
        self.assertEqual(row.status, st.DOWNLOADING)
        self.assertEqual(self.aria2.downloads[row.gid]["torrent"], TORRENT)
        self.assertEqual(self.torrent_requests,
                         [f"https://download.kiwix.org/zim/wikipedia/{FR_CC_NEW}.torrent"])
        self.assertTrue((self.config.torrents_dir / f"{FR_CC_NEW}.torrent").exists())

    def test_unknown_edition(self):
        with self.assertRaises(UserError):
            self.manager.add_edition("wikipedia", "fr", "all", "full")

    def test_already_tracked(self):
        self.manager.add_edition(*FR_CC)
        with self.assertRaises(UserError) as caught:
            self.manager.add_edition(*FR_CC)
        self.assertEqual(caught.exception.code, "already_tracked")

    def test_not_enough_disk_space(self):
        self.free = 1000
        with self.assertRaises(UserError) as caught:
            self.manager.add_edition(*FR_CC)
        self.assertEqual(self.store.all(), [])
        message = str(caught.exception)
        self.assertIn(FR_CC_NEW, message)
        self.assertIn("needs about 6.9 MB", message)  # "6.3M" listing size + 5 % margin
        self.assertIn("only 1.0 KB is available", message)
        # The page translates it from the code and raw byte counts.
        error = caught.exception
        self.assertEqual(error.code, "disk_space")
        self.assertEqual((error.params["file"], error.params["available"]), (FR_CC_NEW, 1000))
        self.assertEqual(error.params["to_free"], error.params["needed"] - 1000)

    def test_queued_downloads_reserve_disk_space(self):
        self.free = 10 * 1024**2
        self.manager.add_edition(*FR_CC)  # ~6.6 MB, not started yet: no file in incoming/
        with self.assertRaises(UserError) as caught:
            self.manager.add_edition("wikipedia", "fr", "climate-change", "nopic")
        self.assertIn("reserved for queued downloads", str(caught.exception))

    def test_invalid_torrent_puts_row_in_error(self):
        self.manager._fetch_torrent = lambda url: b"<html>not found</html>"
        row = self.manager.add_edition(*FR_CC)
        self.assertEqual(row.status, st.ERROR)
        self.assertIn("not a valid .torrent", row.error)

    def test_queued_while_aria2_waits(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads[row.gid]["status"] = "waiting"
        view = self.row_view(row.id)
        self.assertEqual(view["status"], "queued")
        self.assertEqual(view["actions"], ["pause"])


class DownloadCycleTest(ManagerTestCase):
    def test_complete_download_is_moved_and_served(self):
        row = self.manager.add_edition(*FR_CC)
        self.complete_download(row)
        self.manager.tick()
        row = self.store.get(row.id)
        self.assertEqual(row.status, st.SERVED)
        self.assertTrue((self.config.zim_dir / FR_CC_NEW).exists())
        self.assertFalse((self.config.incoming_dir / FR_CC_NEW).exists())
        self.assertEqual(self.library.books, [FR_CC_NEW])
        self.assertNotIn(row.gid, self.aria2.downloads)

    def test_installing_until_kiwix_lists_the_book(self):
        self.library.kiwix_reloaded = False
        row = self.manager.add_edition(*FR_CC)
        self.complete_download(row)
        self.manager.tick()
        self.assertEqual(self.store.get(row.id).status, st.INSTALLING)
        self.library.served.add(FR_CC_NEW.removesuffix(".zim"))
        self.manager.tick()
        self.assertEqual(self.store.get(row.id).status, st.SERVED)

    def test_partial_file_is_never_installed(self):
        row = self.manager.add_edition(*FR_CC)
        self.complete_download(row)
        Path(f"{self.config.incoming_dir / FR_CC_NEW}.aria2").write_bytes(b"")
        self.manager.tick()
        row = self.store.get(row.id)
        self.assertEqual(row.status, st.ERROR)
        self.assertFalse((self.config.zim_dir / FR_CC_NEW).exists())
        self.assertEqual(self.library.books, [])

    def test_aria2_error_then_retry(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads[row.gid].update(status="error", errorMessage="boom")
        self.manager.tick()
        row = self.store.get(row.id)
        self.assertEqual((row.status, row.error), (st.ERROR, "boom"))
        self.assertEqual(self.row_view(row.id)["actions"], ["retry", "delete"])
        retried = self.manager.retry(row.id)
        self.assertEqual(retried.status, st.DOWNLOADING)
        self.assertNotEqual(retried.gid, row.gid)
        self.assertIn(retried.gid, self.aria2.downloads)

    def test_aria2_lost_download_is_added_again(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads.clear()
        self.manager.tick()
        self.assertIn(row.gid, self.aria2.downloads)


class PauseTest(ManagerTestCase):
    def test_pause_and_resume(self):
        row = self.manager.add_edition(*FR_CC)
        self.assertEqual(self.row_view(row.id)["actions"], ["pause"])
        self.assertEqual(self.manager.pause(row.id).status, st.PAUSED)
        self.assertEqual(self.aria2.downloads[row.gid]["status"], "paused")
        self.assertEqual(self.row_view(row.id)["actions"], ["resume", "delete"])
        self.assertEqual(self.manager.resume(row.id).status, st.DOWNLOADING)
        self.assertEqual(self.aria2.downloads[row.gid]["status"], "active")

    def test_pause_when_aria2_lost_the_download(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads.clear()  # aria2 restarted, not handed over yet
        self.assertEqual(self.manager.pause(row.id).status, st.PAUSED)
        self.assertEqual(self.manager.resume(row.id).status, st.DOWNLOADING)
        self.assertEqual(self.aria2.downloads[row.gid]["status"], "active")


class DeleteTest(ManagerTestCase):
    def paused_download(self):
        row = self.manager.add_edition(*FR_CC)
        (self.config.incoming_dir / FR_CC_NEW).write_bytes(b"part")
        Path(f"{self.config.incoming_dir / FR_CC_NEW}.aria2").write_bytes(b"ctl")
        return self.manager.pause(row.id)

    def test_delete_paused_download_removes_all_its_files(self):
        row = self.paused_download()
        deleted = self.manager.delete(row.id, confirm=FR_CC_NEW)
        self.assertIsNone(self.store.get(row.id))
        self.assertNotIn(row.gid, self.aria2.downloads)
        self.assertEqual(list(self.config.incoming_dir.iterdir()), [])
        self.assertFalse((self.config.torrents_dir / f"{FR_CC_NEW}.torrent").exists())
        self.assertEqual(len(deleted), 3)  # partial file, .aria2, .torrent

    def test_delete_requires_the_exact_file_name(self):
        row = self.paused_download()
        for confirm in ("", "yes", FR_CC_OLD):
            with self.subTest(confirm=confirm), self.assertRaises(UserError):
                self.manager.delete(row.id, confirm=confirm)
        self.assertIsNotNone(self.store.get(row.id))
        self.assertTrue((self.config.incoming_dir / FR_CC_NEW).exists())

    def test_downloading_rows_cannot_be_deleted(self):
        downloading = self.manager.add_edition(*FR_CC)
        (self.config.incoming_dir / FR_CC_NEW).write_bytes(b"part")
        with self.assertRaises(UserError):
            self.manager.delete(downloading.id, confirm=FR_CC_NEW)
        self.assertTrue((self.config.incoming_dir / FR_CC_NEW).exists())

    def test_delete_served_edition(self):
        row = self.seed_served("wikipedia_en_all_maxi_2026-08.zim")
        self.assertEqual(self.row_view(row.id)["actions"], ["delete"])
        with self.assertRaises(UserError):  # still needs the exact file name
            self.manager.delete(row.id, confirm="")
        self.assertTrue((self.config.zim_dir / row.filename).exists())

        self.manager.delete(row.id, confirm=row.filename)
        self.assertIsNone(self.store.get(row.id))
        self.assertNotIn(row.filename, self.library.books)
        self.assertFalse((self.config.zim_dir / row.filename).exists())

    def test_served_row_with_update_available_offers_delete(self):
        old = self.seed_served(FR_CC_OLD)
        self.assertEqual(self.row_view(old.id)["actions"], ["update", "delete"])

    def test_deleting_the_served_version_serves_the_older_one_again(self):
        old = self.seed_served(FR_CC_OLD)
        new = self.manager.update(old.id)
        self.complete_download(new)
        self.manager.tick()
        self.assertEqual(self.store.get(old.id).status, st.READY_TO_DELETE)

        self.manager.delete(new.id, confirm=FR_CC_NEW)
        self.assertEqual(self.store.get(old.id).status, st.SERVED)
        self.assertIn(FR_CC_OLD, self.library.books)
        self.assertTrue((self.config.zim_dir / FR_CC_OLD).exists())

    def test_delete_ready_to_delete_removes_it_from_library_and_disk(self):
        old = self.seed_served(FR_CC_OLD)
        new = self.manager.update(old.id)
        self.complete_download(new)
        self.manager.tick()
        self.assertEqual(self.row_view(old.id)["actions"], ["delete"])

        self.manager.delete(old.id, confirm=FR_CC_OLD)
        self.assertIsNone(self.store.get(old.id))
        self.assertNotIn(FR_CC_OLD, self.library.books)
        self.assertFalse((self.config.zim_dir / FR_CC_OLD).exists())
        # The new version is untouched.
        self.assertEqual(self.store.get(new.id).status, st.SERVED)
        self.assertTrue((self.config.zim_dir / FR_CC_NEW).exists())
        self.assertIn(FR_CC_NEW, self.library.books)


class UpdateTest(ManagerTestCase):
    def test_update_flow(self):
        old = self.seed_served(FR_CC_OLD)
        view = self.row_view(old.id)
        self.assertEqual((view["status"], view["update_to"]), ("update_available", "2026-10"))
        self.assertEqual(view["actions"], ["update", "delete"])

        new = self.manager.update(old.id)
        self.assertEqual((new.filename, new.status), (FR_CC_NEW, st.DOWNLOADING))
        self.assertEqual(self.store.get(old.id).status, st.SERVED)  # still served meanwhile
        self.assertEqual(self.row_view(old.id)["actions"], ["delete"])  # no second update

        self.complete_download(new)
        self.manager.tick()
        self.assertEqual(self.store.get(new.id).status, st.SERVED)
        self.assertEqual(self.store.get(old.id).status, st.READY_TO_DELETE)
        self.assertTrue((self.config.zim_dir / FR_CC_OLD).exists())  # never deleted

    def test_old_row_stays_served_until_kiwix_serves_the_new_one(self):
        old = self.seed_served(FR_CC_OLD)
        new = self.manager.update(old.id)
        self.library.kiwix_reloaded = False
        self.complete_download(new)
        self.manager.tick()
        self.assertEqual(self.store.get(old.id).status, st.SERVED)

    def test_up_to_date_row_has_no_update(self):
        row = self.seed_served("wikipedia_en_all_maxi_2026-08.zim")
        self.assertEqual(self.row_view(row.id)["status"], st.SERVED)
        with self.assertRaises(UserError):
            self.manager.update(row.id)

    def test_add_again_after_update_is_refused(self):
        self.seed_served(FR_CC_OLD)
        with self.assertRaises(UserError):
            self.manager.add_edition(*FR_CC)


class RestoreTest(ManagerTestCase):
    def test_restart_resumes_downloads_with_same_gid(self):
        downloading = self.manager.add_edition(*FR_CC)
        paused = self.manager.add_edition("wikipedia", "en", "ray-charles", "mini")
        self.manager.pause(paused.id)

        self.aria2 = FakeAria2()  # aria2 restarted with the container: knows nothing
        self.torrent_requests.clear()
        manager = self.new_manager()
        manager.restore()

        self.assertEqual(self.aria2.downloads[downloading.gid]["status"], "active")
        self.assertEqual(self.aria2.downloads[paused.gid]["status"], "paused")
        self.assertEqual(self.torrent_requests, [])  # cached .torrent files are reused

    def test_paused_progress_survives_restart(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads[row.gid].update(completedLength="7", totalLength="10")
        self.manager.pause(row.id)
        self.aria2 = FakeAria2()  # re-added paused: reports completedLength 0
        self.manager = self.new_manager()
        self.manager.restore()
        self.assertEqual(self.row_view(row.id)["progress"]["done"], 7)

    def test_restart_finishes_installation(self):
        row = self.manager.add_edition(*FR_CC)
        self.complete_download(row)
        self.store.update(row.id, status=st.INSTALLING)  # crash right after completion
        self.new_manager().restore()
        self.assertEqual(self.store.get(row.id).status, st.SERVED)


class ViewTest(ManagerTestCase):
    def test_progress(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads[row.gid].update(
            totalLength="1000", completedLength="250", downloadSpeed="50")
        progress = self.row_view(row.id)["progress"]
        self.assertEqual(progress, {"done": 250, "total": 1000, "speed": 50, "eta": 15})

    def test_upstream_unreachable_still_renders(self):
        self.seed_served(FR_CC_OLD)

        def down(url):
            raise OSError("no network")
        catalog = UpstreamCatalog(self.config.state_dir / "other", fetch=down)
        self.manager.catalog = catalog
        self.manager.refresh_upstream_if_stale()  # background thread
        view = self.manager.view()
        self.assertIn("no network", view["upstream"]["error"])
        self.assertEqual(view["rows"][0]["status"], st.SERVED)

    def test_view_never_fetches_the_listing(self):
        def fail(url):
            raise AssertionError("a web request must not fetch the listing")
        self.catalog._fetch = fail
        self.catalog.ttl = 0  # expired
        self.manager.view()
        self.manager.editions()

    def test_editions(self):
        editions = self.manager.editions()["editions"]
        fr_maxi = next(e for e in editions
                       if (e["lang"], e["selection"], e["flavour"]) == ("fr", "all", "maxi"))
        self.assertEqual(fr_maxi["version"], "2026-05")


class Aria2WatchTest(ManagerTestCase):
    def test_crashed_aria2_is_restarted_and_downloads_handed_back(self):
        downloading = self.manager.add_edition(*FR_CC)
        self.manager.update_settings({"download_limit": 2_000_000})
        self.aria2.running = False  # crash
        self.manager.tick()
        self.assertEqual(self.aria2.starts, 1)
        self.assertEqual(self.aria2.downloads[downloading.gid]["status"], "active")
        self.assertEqual(self.aria2.download_limit, 2_000_000)  # settings applied again

    def test_health(self):
        self.assertEqual(self.manager.health()[0], False)  # no tick yet
        self.manager.tick()
        self.assertEqual(self.manager.health(), (True, "ok"))
        self.aria2.running = False
        self.assertEqual(self.manager.health()[0], False)


class AutoRetryTest(ManagerTestCase):
    def failed_download(self):
        row = self.manager.add_edition(*FR_CC)
        self.aria2.downloads[row.gid].update(status="error", errorMessage="timeout")
        self.manager.tick()
        return self.store.get(row.id)

    def test_failed_download_is_retried_after_the_delay(self):
        row = self.failed_download()
        self.assertEqual(row.status, st.ERROR)
        view = self.row_view(row.id)
        self.assertAlmostEqual(view["retry_at"], row.updated_at + 15 * 60)

        self.now = row.updated_at + 14 * 60
        self.manager.tick()
        self.assertEqual(self.store.get(row.id).status, st.ERROR)
        self.now = row.updated_at + 15 * 60
        self.manager.tick()
        self.assertEqual(self.store.get(row.id).status, st.DOWNLOADING)

    def test_retry_can_be_turned_off(self):
        self.manager.update_settings({"retry_minutes": 0})
        row = self.failed_download()
        self.assertIsNone(self.row_view(row.id)["retry_at"])
        self.now = row.updated_at + 10**6
        self.manager.tick()
        self.assertEqual(self.store.get(row.id).status, st.ERROR)


class SettingsTest(ManagerTestCase):
    def test_defaults(self):
        values = self.manager.settings_view()["values"]
        self.assertEqual(values, {"download_limit": 0, "retry_minutes": 15,
                                  "upstream_check_hours": 24})
        self.assertEqual(self.catalog.ttl, 24 * 3600)

    def test_saved_applied_and_kept_after_restart(self):
        self.manager.update_settings({"download_limit": 5_000_000,
                                      "upstream_check_hours": 6})
        self.assertEqual(self.aria2.download_limit, 5_000_000)
        self.assertEqual(self.catalog.ttl, 6 * 3600)
        manager = self.new_manager()
        self.assertEqual(manager.settings["download_limit"], 5_000_000)
        self.assertEqual(self.catalog.ttl, 6 * 3600)

    def test_unknown_stored_settings_are_ignored(self):
        self.store.save_settings({"no_such_setting": 30})  # e.g. a removed setting
        self.assertNotIn("no_such_setting", self.new_manager().settings)

    def test_invalid_values_are_refused_and_nothing_is_saved(self):
        for values in ({"upstream_check_hours": 0}, {"upstream_check_hours": 169},
                       {"retry_minutes": 2}, {"retry_minutes": "x"},
                       {"retry_minutes": 1.5}, {"unknown": 1},
                       {"retry_minutes": 30, "download_limit": -1}):
            with self.subTest(values=values), self.assertRaises(UserError) as caught:
                self.manager.update_settings(values)
            self.assertEqual(caught.exception.code, "invalid_setting")
        self.assertEqual(self.manager.settings["retry_minutes"], 15)

    def test_refresh_now_is_limited_to_once_a_minute(self):
        calls = []
        self.catalog._fetch = lambda url: calls.append(url) or LISTING
        self.now = time.time() + 120  # setUp fetched the listing just now
        self.manager.refresh_upstream_now()
        self.assertEqual(len(calls), 1)
        with self.assertRaises(UserError) as caught:
            self.manager.refresh_upstream_now()
        self.assertEqual(caught.exception.code, "refresh_too_soon")
        self.now += 61
        self.manager.refresh_upstream_now()
        self.assertEqual(len(calls), 2)


class UntrackedTest(ManagerTestCase):
    def test_untracked_files_are_listed(self):
        self.seed_served(FR_CC_OLD)
        (self.config.zim_dir / FR_CC_NEW).write_bytes(b"copied by hand")
        (self.config.zim_dir / "my-own-file.zim").write_bytes(b"?")
        (self.config.incoming_dir / "wikipedia_en_100_2026-08.zim").write_bytes(b"part")
        items = {i["filename"]: i for i in self.manager.view()["untracked"]}
        self.assertEqual(set(items), {FR_CC_NEW, "my-own-file.zim",
                                      "wikipedia_en_100_2026-08.zim"})  # not FR_CC_OLD
        self.assertEqual(items[FR_CC_NEW]["actions"], ["adopt", "delete"])
        self.assertEqual(items["my-own-file.zim"]["actions"], ["delete"])  # unknown name
        self.assertEqual(items["wikipedia_en_100_2026-08.zim"]["actions"], ["delete"])

    def test_adopt_newer_version_serves_it(self):
        old = self.seed_served(FR_CC_OLD)
        (self.config.zim_dir / FR_CC_NEW).write_bytes(b"copied by hand")
        row = self.manager.adopt("zim", FR_CC_NEW)
        self.assertEqual(row.status, st.SERVED)
        self.assertIn(FR_CC_NEW, self.library.books)
        self.assertEqual(self.store.get(old.id).status, st.READY_TO_DELETE)
        self.assertEqual(self.manager.view()["untracked"], [])

    def test_adopt_older_version_marks_it_ready_to_delete(self):
        new = self.seed_served(FR_CC_NEW)
        (self.config.zim_dir / FR_CC_OLD).write_bytes(b"old copy")
        row = self.manager.adopt("zim", FR_CC_OLD)
        self.assertEqual(row.status, st.READY_TO_DELETE)
        self.assertEqual(self.store.get(new.id).status, st.SERVED)

    def test_partial_files_and_tracked_files_cannot_be_adopted(self):
        self.seed_served(FR_CC_OLD)
        (self.config.incoming_dir / FR_CC_NEW).write_bytes(b"part")
        for location, name in (("incoming", FR_CC_NEW), ("zim", FR_CC_OLD),
                               ("zim", "../state/manager.sqlite3"), ("nowhere", FR_CC_NEW)):
            with self.subTest(name=name), self.assertRaises(UserError):
                self.manager.adopt(location, name)

    def test_file_with_unknown_name_cannot_be_adopted(self):
        (self.config.zim_dir / "my-own-file.zim").write_bytes(b"?")
        with self.assertRaises(UserError) as caught:
            self.manager.adopt("zim", "my-own-file.zim")
        self.assertEqual(caught.exception.code, "not_adoptable")
        self.assertEqual(self.store.all(), [])

    def test_read_only_file_can_be_adopted(self):
        path = self.config.zim_dir / FR_CC_NEW
        path.write_bytes(b"copied by hand")
        path.chmod(0o444)
        self.assertEqual(self.manager.view()["untracked"][0]["actions"], ["adopt", "delete"])
        self.assertEqual(self.manager.adopt("zim", FR_CC_NEW).status, st.SERVED)

    def test_delete_untracked_file_needs_confirmation(self):
        path = self.config.zim_dir / FR_CC_NEW
        path.write_bytes(b"copied by hand")
        self.library.books.append(FR_CC_NEW)  # listed in library.xml
        with self.assertRaises(UserError):
            self.manager.delete_untracked("zim", FR_CC_NEW, confirm="")
        self.assertTrue(path.exists())
        self.manager.delete_untracked("zim", FR_CC_NEW, confirm=FR_CC_NEW)
        self.assertFalse(path.exists())
        self.assertNotIn(FR_CC_NEW, self.library.books)

    def test_delete_untracked_partial_file_removes_control_file(self):
        partial = self.config.incoming_dir / FR_CC_NEW
        partial.write_bytes(b"part")
        Path(f"{partial}.aria2").write_bytes(b"ctl")
        deleted = self.manager.delete_untracked("incoming", FR_CC_NEW, confirm=FR_CC_NEW)
        self.assertEqual(len(deleted), 2)
        self.assertEqual(list(self.config.incoming_dir.iterdir()), [])

    def test_unreadable_file_is_listed_with_the_fix_and_no_action(self):
        path = self.config.zim_dir / FR_CC_NEW
        path.write_bytes(b"moved by hand")
        path.chmod(0)  # like a file keeping a foreign SELinux label
        item = self.manager.view()["untracked"][0]
        self.assertEqual((item["readable"], item["actions"]), (False, []))
        self.assertEqual(item["fix_command"],
                         "chcon -R -t container_file_t <data directory>/zim")
        for action in (lambda: self.manager.adopt("zim", FR_CC_NEW),
                       lambda: self.manager.delete_untracked("zim", FR_CC_NEW, FR_CC_NEW)):
            with self.assertRaises(UserError) as caught:
                action()
            self.assertEqual(caught.exception.code, "not_readable")
        self.assertTrue(path.exists())

    def test_file_that_cannot_even_be_stat_does_not_break_the_view(self):
        (self.config.zim_dir / FR_CC_NEW).write_bytes(b"moved by hand")
        real_stat = Path.stat

        def denied(path, *args, **kwargs):
            if path.name == FR_CC_NEW:
                raise PermissionError(13, "Permission denied", str(path))
            return real_stat(path, *args, **kwargs)
        self.config = Config(self.config.data_dir, 8091, 8090, host_data_dir="/srv/wz")
        self.manager = self.new_manager()
        with mock.patch.object(Path, "stat", denied):
            item = self.manager.view()["untracked"][0]
            with self.assertRaises(UserError) as caught:
                self.manager.adopt("zim", FR_CC_NEW)
        self.assertEqual((item["size"], item["readable"]), (None, False))
        self.assertEqual(item["fix_command"], "chcon -R -t container_file_t /srv/wz/zim")
        self.assertEqual(caught.exception.code, "not_readable")

    def test_tracked_files_cannot_be_deleted_as_untracked(self):
        self.seed_served(FR_CC_OLD)
        with self.assertRaises(UserError):
            self.manager.delete_untracked("zim", FR_CC_OLD, confirm=FR_CC_OLD)
        self.assertTrue((self.config.zim_dir / FR_CC_OLD).exists())


if __name__ == "__main__":
    unittest.main()
