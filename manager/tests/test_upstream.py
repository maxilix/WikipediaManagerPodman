import tempfile
import unittest
from pathlib import Path

from app.upstream import (
    Edition,
    UpstreamCatalog,
    latest_versions,
    parse_filename,
    parse_listing,
    parse_size,
)

FIXTURE = Path(__file__).parent / "fixtures" / "listing_wikipedia_2026-12-20.html"
LISTING = FIXTURE.read_text(encoding="utf-8")
FIXTURE_ROWS = 44  # number of .zim rows in the fixture

FR_ALL_MAXI = Edition("wikipedia", "fr", "all", "maxi")


class ParseFilenameTest(unittest.TestCase):
    def test_standard_name(self):
        f = parse_filename("wikipedia_fr_all_maxi_2026-05.zim")
        self.assertEqual(f.edition, FR_ALL_MAXI)
        self.assertEqual(f.version, "2026-05")
        self.assertEqual(f.edition.key, "wikipedia_fr_all_maxi")

    def test_topic_selection(self):
        f = parse_filename("wikipedia_en_climate-change_mini_2026-10.zim")
        self.assertEqual(f.edition, Edition("wikipedia", "en", "climate-change", "mini"))

    def test_selection_with_underscore(self):
        f = parse_filename("wikipedia_ar_for_schools_maxi_2024-06.zim")
        self.assertEqual(f.edition, Edition("wikipedia", "ar", "for_schools", "maxi"))

    def test_no_flavour(self):
        f = parse_filename("wikipedia_en_100_2026-08.zim")
        self.assertEqual(f.edition, Edition("wikipedia", "en", "100", ""))
        self.assertEqual(f.edition.key, "wikipedia_en_100")

    def test_language_with_hyphen(self):
        f = parse_filename("wikipedia_be-tarask_all_maxi_2026-10.zim")
        self.assertEqual(f.edition.lang, "be-tarask")

    def test_rerelease_suffix(self):
        self.assertEqual(parse_filename("wikipedia_zh_all_mini_2026-07b.zim").version, "2026-07b")

    def test_rejects_other_names(self):
        for name in ("wikipedia_fr_all_maxi_2026-05.zim.torrent", "README", "a_b_2026-05.zim",
                     "wikipedia_fr_all_maxi_latest.zim", "wikipedia__all_maxi_2026-05.zim"):
            with self.subTest(name=name):
                self.assertIsNone(parse_filename(name))

    def test_urls(self):
        f = parse_filename("wikipedia_fr_all_maxi_2026-05.zim")
        self.assertEqual(f.url, "https://download.kiwix.org/zim/wikipedia/wikipedia_fr_all_maxi_2026-05.zim")
        self.assertEqual(f.torrent_url, f.url + ".torrent")

    def test_label(self):
        self.assertEqual(FR_ALL_MAXI.label, "Wikipedia · FR · all · maxi")


class ParseSizeTest(unittest.TestCase):
    def test_units(self):
        self.assertEqual(parse_size("743K"), 743 * 1024)
        self.assertEqual(parse_size("2.0M"), 2 * 1024**2)
        self.assertEqual(parse_size("119G"), 119 * 1024**3)
        self.assertEqual(parse_size("12"), 12)

    def test_unknown(self):
        self.assertIsNone(parse_size("-"))


class ParseListingTest(unittest.TestCase):
    def test_all_rows_parsed(self):
        files = parse_listing(LISTING)
        self.assertEqual(len(files), FIXTURE_ROWS)
        names = {f.filename for f in files}
        self.assertIn("wikipedia_fr_all_maxi_2026-05.zim", names)
        self.assertIn("speedtest_en_blob-mini_2024-05.zim", names)

    def test_row_metadata(self):
        f = next(f for f in parse_listing(LISTING)
                 if f.filename == "wikipedia_fr_all_maxi_2026-05.zim")
        self.assertEqual(f.modified, "2026-05-25 06:01")
        self.assertEqual(f.approx_size, 52 * 1024**3)

    def test_latest_versions(self):
        latest = latest_versions(parse_listing(LISTING))
        expected = {
            FR_ALL_MAXI: "2026-05",
            Edition("wikipedia", "fr", "all", "mini"): "2026-11",
            Edition("wikipedia", "en", "all", "maxi"): "2026-08",
            Edition("wikipedia", "en", "ray-charles", "mini"): "2026-10",
            Edition("wikipedia", "zh", "all", "mini"): "2026-07b",
            Edition("wikipedia", "fa", "top", "maxi"): "2026-07a",
            Edition("wikipedia", "en", "100", ""): "2026-08",
        }
        for edition, version in expected.items():
            with self.subTest(edition=edition.key):
                self.assertEqual(latest[edition].version, version)


class FakeClock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class UpstreamCatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.tmp.name)
        self.clock = FakeClock()
        self.calls = 0
        self.fail = False

    def tearDown(self):
        self.tmp.cleanup()

    def fetch(self, url):
        self.calls += 1
        if self.fail:
            raise OSError("network down")
        self.assertEqual(url, "https://download.kiwix.org/zim/wikipedia/")
        return LISTING

    def catalog(self):
        return UpstreamCatalog(self.cache_dir, ttl=1800, retry_after=300,
                               fetch=self.fetch, clock=self.clock)

    def test_first_call_fetches_and_caches(self):
        snap = self.catalog().refresh()
        self.assertEqual(self.calls, 1)
        self.assertIsNone(snap.error)
        self.assertEqual(snap.fetched_at, self.clock.now)
        self.assertEqual(snap.latest()[FR_ALL_MAXI].version, "2026-05")
        self.assertTrue((self.cache_dir / "listing_wikipedia.html").exists())

    def test_fresh_cache_is_not_refetched_even_after_restart(self):
        self.catalog().refresh()
        self.clock.now += 1000
        snap = self.catalog().refresh()  # new instance = manager restart
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(snap.files), FIXTURE_ROWS)

    def test_expired_cache_is_refetched(self):
        catalog = self.catalog()
        catalog.refresh()
        self.clock.now += 1801
        catalog.refresh()
        self.assertEqual(self.calls, 2)

    def test_force_refetches(self):
        catalog = self.catalog()
        catalog.refresh()
        catalog.refresh(force=True)
        self.assertEqual(self.calls, 2)

    def test_failure_returns_stale_listing_with_error(self):
        catalog = self.catalog()
        catalog.refresh()
        self.clock.now += 1801
        self.fail = True
        snap = catalog.refresh()
        self.assertIn("network down", snap.error)
        self.assertEqual(len(snap.files), FIXTURE_ROWS)
        self.assertEqual(snap.fetched_at, self.clock.now - 1801)

    def test_failure_backs_off(self):
        catalog = self.catalog()
        catalog.refresh()
        self.clock.now += 1801
        self.fail = True
        catalog.refresh()
        catalog.refresh()  # within retry_after: no new request
        self.assertEqual(self.calls, 2)
        self.clock.now += 301
        catalog.refresh()
        self.assertEqual(self.calls, 3)

    def test_failure_without_cache(self):
        self.fail = True
        snap = self.catalog().refresh()
        self.assertEqual(snap.files, [])
        self.assertIsNone(snap.fetched_at)
        self.assertIsNotNone(snap.error)

    def test_page_without_zim_is_an_error_and_keeps_cache(self):
        catalog = self.catalog()
        catalog.refresh()
        self.clock.now += 1801
        catalog._fetch = lambda url: "<html>maintenance</html>"
        snap = catalog.refresh()
        self.assertIsNotNone(snap.error)
        self.assertEqual(len(snap.files), FIXTURE_ROWS)

    def test_snapshot_never_fetches(self):
        catalog = self.catalog()
        snap = catalog.snapshot()
        self.assertEqual((snap.files, snap.fetched_at, self.calls), ([], None, 0))
        catalog.refresh()
        self.clock.now += 10 * 1800  # long expired: snapshot still does not fetch
        self.assertEqual(len(catalog.snapshot().files), FIXTURE_ROWS)
        self.assertEqual(self.calls, 1)

    def test_snapshot_parses_the_listing_once(self):
        catalog = self.catalog()
        catalog.refresh()
        self.assertIs(catalog.snapshot().files, catalog.snapshot().files)

    def test_snapshot_reports_the_last_failure(self):
        catalog = self.catalog()
        catalog.refresh()
        self.clock.now += 1801
        self.fail = True
        catalog.refresh()
        self.assertIn("network down", catalog.snapshot().error)
        self.fail = False
        self.clock.now += 301
        catalog.refresh()
        self.assertIsNone(catalog.snapshot().error)

    def test_ttl_can_change_at_runtime(self):
        catalog = self.catalog()
        catalog.refresh()
        self.clock.now += 1000
        catalog.ttl = 900  # setting lowered: the listing is now stale
        catalog.refresh()
        self.assertEqual(self.calls, 2)


if __name__ == "__main__":
    unittest.main()
