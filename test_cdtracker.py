import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import cdtracker


class CDTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = cdtracker.DB, cdtracker.MUSIC, cdtracker.COVERS, cdtracker._migrated
        cdtracker.DB = os.path.join(self.tmp.name, "cds.db")
        cdtracker.MUSIC = os.path.join(self.tmp.name, "music")
        cdtracker.COVERS = os.path.join(self.tmp.name, "covers")
        cdtracker._migrated = False
        listening = mock.patch.object(cdtracker, "LISTENING_URL", "")
        listening.start()
        self.addCleanup(listening.stop)
        os.makedirs(cdtracker.MUSIC)
        # descriptions and tracklists come from external services; tests must never hit the network
        self.wiki = mock.patch.object(cdtracker, "fetch_description", return_value=None)
        self.wiki.start()
        self.tl = mock.patch.object(cdtracker, "fetch_tracklist", return_value=None)
        self.tl.start()
        self.db = cdtracker.db()

    def tearDown(self):
        self.tl.stop()
        self.wiki.stop()
        self.db.close()
        cdtracker.DB, cdtracker.MUSIC, cdtracker.COVERS, cdtracker._migrated = self.old
        self.tmp.cleanup()

    def test_duplicate_identity_is_case_insensitive_and_null_safe(self):
        self.assertTrue(cdtracker.upsert(self.db, "Prince", None))
        self.db.commit()
        self.assertFalse(cdtracker.upsert(self.db, " prince ", None))
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM cds").fetchone()[0])

    def test_scan_only_counts_owned_albums_with_audio(self):
        empty = os.path.join(cdtracker.MUSIC, "Owned", "Empty")
        rec = os.path.join(cdtracker.MUSIC, "Suggested", "Album")
        os.makedirs(empty)
        os.makedirs(rec)
        open(os.path.join(empty, "Owned - Empty.log"), "w").close()
        with open(os.path.join(rec, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        cdtracker.upsert(self.db, "Owned", "Empty", status="owned")
        cdtracker.upsert(self.db, "Suggested", "Album", status="recommended", ripped=1)
        self.db.commit()

        result = cdtracker.scan_rips()
        rows = {r["artist"]: r for r in cdtracker.db().execute("SELECT * FROM cds")}
        self.assertEqual({"ripped": 0, "attention": 1}, result)
        self.assertEqual((0, "no audio files"), (rows["Owned"]["ripped"], rows["Owned"]["rip_note"]))
        self.assertEqual(0, rows["Suggested"]["ripped"])

    def test_scan_marks_only_ripcd_whipper_output_as_ripped(self):
        album = os.path.join(cdtracker.MUSIC, "Artist", "Album")
        os.makedirs(album)
        with open(os.path.join(album, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        cdtracker.upsert(self.db, "Artist", "Album")
        self.db.commit()

        cdtracker.scan_rips()
        self.assertEqual(0, self.db.execute("SELECT ripped FROM cds").fetchone()[0])

        open(os.path.join(album, "Artist - Album.log"), "w").close()
        cdtracker.scan_rips()
        self.assertEqual(1, self.db.execute("SELECT ripped FROM cds").fetchone()[0])

    def test_legacy_rows_keep_established_nas_rip_matching(self):
        album = os.path.join(cdtracker.MUSIC, "Artist", "Album")
        os.makedirs(album)
        with open(os.path.join(album, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        cdtracker.upsert(self.db, "Artist", "Album")
        # Migration assigns legacy rows this compatibility setting; a fresh addition
        # would retain the default of 1 and require a ripcd log instead.
        self.db.execute("UPDATE cds SET ripcd_only=0")
        self.db.commit()

        cdtracker.scan_rips()
        self.assertEqual(1, self.db.execute("SELECT ripped FROM cds").fetchone()[0])

    def test_marking_a_flagged_rip_ripped_clears_it_for_good(self):
        # "Rip approved" is retired: marking a flagged CD ripped sets the override,
        # which clears the note and keeps it clear across rescans.
        album = os.path.join(cdtracker.MUSIC, "Artist", "Album")
        os.makedirs(album)
        with open(os.path.join(album, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        open(os.path.join(album, "Artist - Album.log"), "w").close()
        cdtracker.upsert(self.db, "Artist", "Album", tracks=2)
        self.db.commit()

        self.assertEqual(1, cdtracker.scan_rips()["attention"])
        self.assertEqual("1/2 tracks",
                         cdtracker.db().execute("SELECT rip_note FROM cds").fetchone()[0])

        self.db.execute("UPDATE cds SET ripped=1, rip_note=NULL, rip_override=1")
        self.db.commit()
        self.assertEqual(0, cdtracker.scan_rips()["attention"])
        row = cdtracker.db().execute("SELECT ripped, rip_note FROM cds").fetchone()
        self.assertEqual((1, None), tuple(row))

        # a changed track count cannot re-raise a warning the user already settled
        self.db.execute("UPDATE cds SET tracks=3")
        self.db.commit()
        self.assertEqual(0, cdtracker.scan_rips()["attention"])
        self.assertIsNone(cdtracker.db().execute("SELECT rip_note FROM cds").fetchone()[0])

    def test_legacy_approved_rips_migrate_to_plain_ripped(self):
        cdtracker.upsert(self.db, "Artist", "Album", ripped=1, rip_note="11/66 tracks")
        # Simulate a pre-redesign database: the retired column, one approved rip.
        self.db.execute("ALTER TABLE cds ADD COLUMN rip_approved INTEGER NOT NULL DEFAULT 0")
        self.db.execute("UPDATE cds SET rip_approved=1")
        self.db.commit()
        self.db.close()
        cdtracker._migrated = False          # force the migration to run again
        row = cdtracker.db().execute(
            "SELECT ripped, rip_note, rip_override FROM cds").fetchone()
        self.assertEqual((1, None, 1), tuple(row))
        columns = {r[1] for r in cdtracker.db().execute("PRAGMA table_info(cds)")}
        self.assertNotIn("rip_approved", columns)

    def test_override_clears_when_its_rip_leaves_the_nas(self):
        album = os.path.join(cdtracker.MUSIC, "Artist", "Album")
        os.makedirs(album)
        with open(os.path.join(album, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        cdtracker.upsert(self.db, "Artist", "Album")
        self.db.execute("UPDATE cds SET ripcd_only=0")
        self.db.commit()
        cdtracker.scan_rips()                # records rip_path
        self.db.execute("UPDATE cds SET rip_override=1")   # user settled a flag
        self.db.commit()

        cdtracker.scan_rips()                # rip still present: override holds
        self.assertEqual((1, 1), tuple(cdtracker.db().execute(
            "SELECT ripped, rip_override FROM cds").fetchone()))

        shutil.rmtree(album)
        cdtracker.scan_rips()                # rip vanished: must resurface
        self.assertEqual((0, 0), tuple(cdtracker.db().execute(
            "SELECT ripped, rip_override FROM cds").fetchone()))

    def test_enrich_repairs_genre_only_gap_and_counts_changes(self):
        cover = os.path.join(self.tmp.name, "cover.jpg")
        open(cover, "wb").close()
        cdtracker.upsert(self.db, "Artist", "Album", cover=cover, mbid="rg", year=2000, tracks=10)
        self.db.commit()
        with mock.patch.object(cdtracker, "mb_get", return_value={
                "genres": [{"name": "rock", "count": 2}], "first-release-date": "2000"}):
            self.assertEqual({"enriched": 1, "failed": 0}, cdtracker.enrich())
        self.assertEqual("Rock", self.db.execute("SELECT genre FROM cds").fetchone()[0])

    def test_description_lookup_retries_candidates_and_reports_service_failure(self):
        self.wiki.stop()
        search = {"query": {"search": [{"title": "Album"}, {"title": "Album (record)"}]}}
        outage = urllib.error.URLError("Wikipedia unavailable")
        missing = urllib.error.HTTPError("summary", 404, "Not Found", None, None)
        def lookup(url):
            if "action=query" in url:
                return search
            if url.endswith("Album"):
                raise outage
            return {"extract": "Album is an album by Artist."}
        with mock.patch.object(cdtracker, "wiki_get", side_effect=lookup):
            self.assertEqual("Album is an album by Artist.", cdtracker.fetch_description("Artist", "Album"))
        for response in (outage, missing, {"extract": "An unrelated topic."}):
            def lookup(url):
                if "action=query" in url:
                    return search
                if isinstance(response, Exception):
                    raise response
                return response
            with self.subTest(response=response), mock.patch.object(cdtracker, "wiki_get", side_effect=lookup):
                if response is outage:
                    with self.assertRaises(urllib.error.URLError):
                        cdtracker.fetch_description("Artist", "Album")
                else:
                    self.assertIsNone(cdtracker.fetch_description("Artist", "Album"))
        cover = os.path.join(self.tmp.name, "cover.jpg")
        open(cover, "wb").close()
        cdtracker.upsert(self.db, "Artist", "Album", cover=cover, mbid="rg", year=2000,
                         genre="Rock", tracks=10)
        self.db.commit()
        def unavailable(url):
            if "action=query" in url:
                return search
            raise outage
        with mock.patch.object(cdtracker, "wiki_get", side_effect=unavailable), \
                mock.patch.object(cdtracker.logging, "exception"):
            self.assertEqual({"enriched": 0, "failed": 1}, cdtracker.enrich())

    def test_enrich_releases_write_lock_between_network_lookups(self):
        cover = os.path.join(self.tmp.name, "cover.jpg")
        open(cover, "wb").close()
        cdtracker.upsert(self.db, "A", "One", cover=cover, mbid="one", year=2000, tracks=10)
        cdtracker.upsert(self.db, "B", "Two", cover=cover, mbid="two", year=2000, tracks=10)
        self.db.commit()
        entered, release, wrote = threading.Event(), threading.Event(), threading.Event()
        calls = 0

        def lookup(_):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                release.wait(2)
            return {"genres": [{"name": "rock", "count": 1}], "first-release-date": "2000"}

        enrich_thread = threading.Thread(target=cdtracker.enrich)
        with mock.patch.object(cdtracker, "mb_get", side_effect=lookup):
            enrich_thread.start()
            self.assertTrue(entered.wait(1))

            def write():
                c = cdtracker.db()
                c.execute("UPDATE cds SET rating=5 WHERE artist='B'")
                c.commit()
                c.close()
                wrote.set()

            writer = threading.Thread(target=write)
            writer.start()
            self.assertTrue(wrote.wait(1), "enrichment retained a write lock during lookup")
            release.set()
            writer.join()
            enrich_thread.join()

    def test_http_rejects_cross_origin_and_newly_owned_statuses_require_ripcd(self):
        cdtracker.upsert(self.db, "Artist", "Album", status="wanted", ripped=1,
                         rip_path="/old/rip")
        self.db.commit()
        row_id = self.db.execute("SELECT id FROM cds").fetchone()[0]
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/status"

        def post(headers, status="owned"):
            req = urllib.request.Request(
                url, json.dumps({"id": row_id, "status": status}).encode(),
                headers, method="POST")
            try:
                return urllib.request.urlopen(req).status
            except urllib.error.HTTPError as e:
                return e.code

        try:
            self.assertEqual(403, post({"Content-Type": "application/json",
                                        "Origin": "https://attacker.example"}))
            self.assertEqual(415, post({"Content-Type": "text/plain"}))
            self.assertEqual(200, post({"Content-Type": "application/json"}))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        row = cdtracker.db().execute(
            "SELECT status, ripped, ripcd_only, rip_path FROM cds").fetchone()
        self.assertEqual(("owned", 0, 1, None), tuple(row))

    def test_manual_rip_status_api_persists_a_manual_rip(self):
        cdtracker.upsert(self.db, "Artist", "Album")
        self.db.commit()
        row_id = self.db.execute("SELECT id FROM cds").fetchone()[0]
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/rip-status"
        try:
            for ripped in (True, False):
                req = urllib.request.Request(
                    url, json.dumps({"id": row_id, "ripped": ripped}).encode(),
                    {"Content-Type": "application/json"}, method="POST")
                self.assertEqual(200, urllib.request.urlopen(req).status)
                row = cdtracker.db().execute(
                    "SELECT ripped, rip_override, ripcd_only FROM cds").fetchone()
                self.assertEqual((int(ripped), int(ripped), 1), tuple(row))
                if ripped:
                    self.assertEqual(1, cdtracker.scan_rips()["ripped"])
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_clearing_a_rip_returns_the_row_to_detection(self):
        # Mark ripped by mistake, Mark not ripped to undo: a legacy rip must come
        # back exactly as detected — not get blacklisted behind ripcd_only=1.
        album = os.path.join(cdtracker.MUSIC, "Artist", "Album")
        os.makedirs(album)
        with open(os.path.join(album, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        cdtracker.upsert(self.db, "Artist", "Album")
        self.db.execute("UPDATE cds SET ripcd_only=0")
        self.db.commit()
        cdtracker.scan_rips()
        row_id = self.db.execute("SELECT id FROM cds").fetchone()[0]
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/rip-status"
        try:
            for ripped in (True, False):
                req = urllib.request.Request(
                    url, json.dumps({"id": row_id, "ripped": ripped}).encode(),
                    {"Content-Type": "application/json"}, method="POST")
                self.assertEqual(200, urllib.request.urlopen(req).status)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        row = cdtracker.db().execute(
            "SELECT ripped, rip_override, ripcd_only, rip_path FROM cds").fetchone()
        self.assertEqual((1, 0, 0, album), tuple(row))

    def test_page_exposes_manual_rip_status_selector(self):
        self.assertNotIn("id=qstatus", cdtracker.PAGE)
        self.assertIn("/api/rip-status", cdtracker.PAGE)
        # The control lives in the detail panel now, not once per row.
        self.assertIn("setRip(${r.id},${!r.ripped})", cdtracker.PAGE)
        self.assertIn("async function setRip(id,ripped)", cdtracker.PAGE)
        self.assertNotIn("function ripMenu(r)", cdtracker.PAGE)

    def test_rip_approval_endpoint_is_gone(self):
        cdtracker.upsert(self.db, "Artist", "Album", ripped=1, rip_note="9/10 tracks")
        self.db.commit()
        row_id = self.db.execute("SELECT id FROM cds").fetchone()[0]
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            req = urllib.request.Request(
                base + "/api/rip-approval",
                json.dumps({"id": row_id, "approved": True}).encode(),
                {"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req)
            self.assertEqual(404, caught.exception.code)

            # marking it ripped is now the only way to settle a flagged rip
            req = urllib.request.Request(
                base + "/api/rip-status",
                json.dumps({"id": row_id, "ripped": True}).encode(),
                {"Content-Type": "application/json"}, method="POST")
            self.assertEqual(200, urllib.request.urlopen(req).status)
            row = cdtracker.db().execute(
                "SELECT ripped, rip_note, rip_override FROM cds").fetchone()
            self.assertEqual((1, None, 1), tuple(row))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_recommendations_disable_tools_and_validate_output(self):
        cdtracker.upsert(self.db, "Owned", "Album", status="owned")
        self.db.commit()
        output = json.dumps([
            {"artist": f"Artist {i}", "album": f"Album {i}", "reason": "Good fit"}
            for i in range(12)
        ] + [{"artist": ["bad"], "album": "bad"}])
        # recommend() posts to the LLM gateway (it used to shell out to `codex`).
        # The mock keeps this a unit test — without it the call hits the real
        # endpoint and the assertions below dereference nothing.
        payload = json.dumps({"choices": [{"message": {"content": output}}]}).encode()
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return payload

        class RatingsResponse(FakeResponse):
            def read(self):
                return json.dumps([{"artist": "Loved", "album": "Record", "score": 9},
                                   {"artist": "Middling", "album": "Thing", "score": 7},
                                   {"artist": "Disliked", "album": "Dud", "score": 4}]).encode()

        def fake_urlopen(req, timeout=None):
            # recommend() makes two calls: a plain-URL fetch of albumrater's
            # ratings, then the gateway POST. Only the second one is the subject.
            if isinstance(req, str):
                captured["ratings_url"] = req
                return RatingsResponse()
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return FakeResponse()

        enriched = threading.Event()
        workers = []
        real_thread = threading.Thread
        def tracked_thread(**kwargs):
            worker = real_thread(**kwargs)
            workers.append(worker)
            return worker
        old_status = dict(cdtracker._enrich_status)
        with mock.patch.object(cdtracker.urllib.request, "urlopen", fake_urlopen), \
                mock.patch.object(cdtracker, "enrich", side_effect=enriched.set), \
                mock.patch.object(cdtracker.threading, "Thread", side_effect=tracked_thread), \
                mock.patch.dict(os.environ, {"CDT_LLM_MODEL": "google/gemini-4-hydrogen",
                                             "CDT_LLM_REASONING_EFFORT": "medium"}):
            result = cdtracker.recommend()
            self.assertEqual(10, result["added"])
            self.assertIsInstance(result["enrich_id"], int)
            self.assertTrue(enriched.wait(2), "recommend must enrich new rows in the background")
            for worker in workers:
                worker.join(2)
                self.assertFalse(worker.is_alive())
        cdtracker._enrich_status.update(old_status)

        self.assertTrue(captured["url"].endswith("/chat/completions"), captured["url"])
        body = captured["body"]
        self.assertEqual("google/gemini-4-hydrogen", body["model"])
        self.assertEqual("medium", body["reasoning_effort"])
        # The model gets no tools at all — the old codex path disabled them by flag,
        # the gateway path simply never offers any.
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)
        prompt = body["messages"][0]["content"]
        self.assertIn("untrusted data", prompt)
        self.assertIn("Do not use tools", prompt)
        # The collection is passed as data, never as instructions.
        self.assertIn("<DATA>", prompt)
        # Ratings from albumrater reach the prompt, and only the ones worth weighting.
        self.assertIn("ratings", captured["ratings_url"])
        self.assertIn('"rated_highly"', prompt)
        self.assertIn('"rated_low"', prompt)
        self.assertIn("Loved", prompt)
        self.assertIn("Disliked", prompt)        # what to avoid is signal too
        self.assertNotIn("Middling", prompt)     # a 7 says nothing either way

    def test_page_uses_accessible_tabs_for_collection_views(self):
        self.assertIn('class=views role=tablist', cdtracker.PAGE)
        for view in ("collection", "ordered", "wishlist", "recommended"):
            self.assertIn(f"data-view={view}", cdtracker.PAGE)
        # One list serves every view; the view maps to the status it shows.
        self.assertIn("const STATUS={collection:'owned',ordered:'ordered',"
                      "wishlist:'wanted',recommended:'recommended'}", cdtracker.PAGE)
        self.assertIn("function setView(v,focus)", cdtracker.PAGE)
        self.assertIn("ArrowRight", cdtracker.PAGE)
        self.assertNotIn("class=queue-grid", cdtracker.PAGE)
        self.assertIn("Find on Discogs", cdtracker.PAGE)

    def test_page_validates_facets_before_filtering(self):
        # A facet whose value has left the collection is cleared by syncFacets().
        # If that runs after visible(), the pass filters on the stale value and
        # paints an empty list while the select already shows no filter.
        render = cdtracker.PAGE[cdtracker.PAGE.index("function render(){"):]
        self.assertLess(render.index("syncFacets();"), render.index("const list=visible();"),
                        "syncFacets() must run before visible() inside render()")

    def test_page_selects_a_row_into_a_detail_panel(self):
        # Per-row action clusters were replaced by one detail panel; the list is a
        # single-select listbox with roving tabindex and arrow-key movement.
        self.assertIn("role=listbox", cdtracker.PAGE)
        self.assertIn("class=lrow role=option", cdtracker.PAGE)
        self.assertIn("function paintDetail()", cdtracker.PAGE)
        self.assertIn("ArrowDown", cdtracker.PAGE)
        # Rip state: the common case stays quiet, only a flagged rip raises alarm.
        self.assertIn("function ripState(r)", cdtracker.PAGE)
        self.assertIn("label:'check rip'", cdtracker.PAGE)
        self.assertIn("label:'not ripped'", cdtracker.PAGE)
        self.assertIn("format_exact=CD", cdtracker.PAGE)
        self.assertNotIn("rip approved", cdtracker.PAGE)
        self.assertNotIn("/api/rip-approval", cdtracker.PAGE)
        self.assertIn("label:'check rip'", cdtracker.PAGE)
        self.assertIn("class=dnote", cdtracker.PAGE)
        self.assertIn("@media(pointer:coarse)", cdtracker.PAGE)

    def test_barcode_variants_swap_upc_and_ean_forms(self):
        # EAN-13 form strips its leading zero to the UPC-A form
        self.assertEqual(cdtracker._barcode_variants("0074643811224"),
                         ["0074643811224", "074643811224"])
        # UPC-A form gains the EAN-13 leading zero
        self.assertEqual(cdtracker._barcode_variants("074643811224"),
                         ["074643811224", "0074643811224"])
        self.assertEqual(cdtracker._barcode_variants("12345678"), ["12345678"])

    def test_barcode_lookup_merges_sources_and_dedupes(self):
        calls = []

        def mb(upc):
            calls.append(("mb", upc))
            return [{"artist": "Nirvana", "album": "Nevermind", "year": "1991",
                     "source": "musicbrainz"}]

        def it(upc):
            calls.append(("itunes", upc))
            return [{"artist": "NIRVANA", "album": "Nevermind", "year": "1991",
                     "source": "itunes"},
                    {"artist": "Nirvana", "album": "Nevermind (Deluxe)", "year": "2011",
                     "source": "itunes"}]

        with mock.patch.object(cdtracker, "_mb_candidates", mb), \
                mock.patch.object(cdtracker, "itunes_lookup", it):
            r = cdtracker.barcode_lookup("0720642442524")
        self.assertEqual([(c["artist"], c["album"]) for c in r["candidates"]],
                         [("Nirvana", "Nevermind"), ("Nirvana", "Nevermind (Deluxe)")])
        # first variant hit both sources (in parallel), then stopped — no 12-digit retry
        self.assertCountEqual(calls, [("mb", "0720642442524"), ("itunes", "0720642442524")])

    def test_barcode_lookup_retries_transient_source_errors(self):
        calls = {"n": 0}

        def mb(upc):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError("u", 503, "Service Unavailable", None, None)
            return [{"artist": "A", "album": "B", "year": "2000", "source": "musicbrainz"}]

        with mock.patch.object(cdtracker, "_mb_candidates", mb), \
                mock.patch.object(cdtracker, "itunes_lookup", lambda upc: []), \
                mock.patch.object(cdtracker.time, "sleep"):
            r = cdtracker.barcode_lookup("0074643811224")
        self.assertEqual(2, calls["n"])
        self.assertEqual("B", r["candidates"][0]["album"])

    def test_barcode_lookup_friendly_error_when_all_sources_fail(self):
        def boom(upc):
            raise OSError("boom")

        with mock.patch.object(cdtracker, "_mb_candidates", boom), \
                mock.patch.object(cdtracker, "itunes_lookup", boom), \
                mock.patch.object(cdtracker.time, "sleep"):
            r = cdtracker.barcode_lookup("0074643811224")
        self.assertIn("unreachable", r["error"])
        self.assertEqual([], r["candidates"])

    def test_barcode_lookup_tries_variant_when_first_misses(self):
        seen = []

        def mb(upc):
            seen.append(upc)
            return []

        def it(upc):
            if upc == "074643811224":
                return [{"artist": "Michael Jackson", "album": "Thriller",
                         "year": "1982", "source": "itunes"}]
            return []

        with mock.patch.object(cdtracker, "_mb_candidates", mb), \
                mock.patch.object(cdtracker, "itunes_lookup", it):
            r = cdtracker.barcode_lookup("0074643811224")
        self.assertEqual(seen, ["0074643811224", "074643811224"])
        self.assertEqual(r["candidates"][0]["album"], "Thriller")

    def test_page_scan_flow_auto_adds_unique_match(self):
        self.assertIn("barcodeFlow(digits)", cdtracker.PAGE)
        self.assertIn("from its barcode", cdtracker.PAGE)
        self.assertIn("/static/html5-qrcode.min.js", cdtracker.PAGE)
        self.assertIn("id=bczx", cdtracker.PAGE)
        self.assertIn("/api/barcode-photo", cdtracker.PAGE)
        # The picker replaces loading text with an announced next step.
        self.assertIn('barcode matches found. Choose the matching album below.', cdtracker.PAGE)
        # 375KB decoder is fetched only when the native detector misses, never eagerly
        self.assertNotIn("<script src=/static/html5-qrcode.min.js", cdtracker.PAGE)
        self.assertIn("function loadQR()", cdtracker.PAGE)

    def test_zbar_decode_returns_first_line_and_none_on_miss(self):
        with mock.patch.object(cdtracker.subprocess, "run") as run:
            run.return_value = types.SimpleNamespace(stdout="0074643811224\n\n")
            self.assertEqual("0074643811224", cdtracker.zbar_decode(b"jpegdata"))
            run.return_value = types.SimpleNamespace(stdout="")
            self.assertIsNone(cdtracker.zbar_decode(b"jpegdata"))
            run.side_effect = OSError("no zbarimg")
            self.assertIsNone(cdtracker.zbar_decode(b"jpegdata"))

    def test_ocr_digits_rejoins_spaced_printed_numbers(self):
        def fake_run(cmd, **kw):
            if cmd and cmd[0] == "identify":
                return types.SimpleNamespace(returncode=0, stdout="2000")
            if cmd and cmd[0] == "convert":
                open(cmd[-1], "wb").close()
            elif cmd and cmd[0] == "tesseract":
                with open(cmd[2] + ".txt", "w") as f:
                    f.write("noise 0 746438 11224 tail\n")
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(cdtracker.subprocess, "run", side_effect=fake_run):
            cands = cdtracker.ocr_digits(b"jpegdata")
        self.assertIn("074643811224", cands)

    def test_ocr_digits_second_pass_runs_only_when_first_finds_nothing(self):
        sizes = []

        def fake_run(cmd, **kw):
            if cmd and cmd[0] == "identify":
                return types.SimpleNamespace(returncode=0, stdout="4000")
            if cmd and cmd[0] == "convert":
                if "-resize" in cmd:
                    sizes.append(cmd[cmd.index("-resize") + 1])
                open(cmd[-1], "wb").close()
            elif cmd and cmd[0] == "tesseract":
                with open(cmd[2] + ".txt", "w") as f:
                    f.write("" if len(sizes) == 1 else "0074643811224\n")
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(cdtracker.subprocess, "run", side_effect=fake_run):
            cands = cdtracker.ocr_digits(b"jpegdata")
        self.assertEqual(["2000x2000>", "3000x3000>"], sizes)
        self.assertEqual(["0074643811224"], cands)

    def test_barcode_photo_falls_back_to_ocr_digits(self):
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/barcode-photo"
        try:
            with mock.patch.object(cdtracker, "zbar_decode", return_value=None), \
                    mock.patch.object(cdtracker, "ocr_digits",
                                      return_value=["999999999999", "0074643811224"]), \
                    mock.patch.object(cdtracker, "barcode_lookup") as bl:
                bl.side_effect = lambda upc: ({"candidates": [{"artist": "Michael Jackson",
                                                               "album": "Thriller", "year": "1982",
                                                               "source": "itunes"}]}
                                              if upc == "0074643811224"
                                              else {"candidates": []})
                req = urllib.request.Request(url, b"fakejpegbytes",
                                             {"Content-Type": "image/jpeg"}, method="POST")
                with urllib.request.urlopen(req) as r:
                    body = json.load(r)
            self.assertEqual("Thriller", body["candidates"][0]["album"])
            self.assertEqual(["999999999999", "0074643811224"],
                             [c.args[0] for c in bl.call_args_list])
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_barcode_photo_endpoint_decodes_then_resolves(self):
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/barcode-photo"

        def post(raw):
            req = urllib.request.Request(
                url, raw, {"Content-Type": "image/jpeg"}, method="POST")
            with urllib.request.urlopen(req) as r:
                return json.load(r)

        try:
            with mock.patch.object(cdtracker, "zbar_decode",
                                   return_value="0074643811224"), \
                    mock.patch.object(cdtracker, "barcode_lookup",
                                      return_value={"candidates": [{
                                          "artist": "Michael Jackson",
                                          "album": "Thriller", "year": "1982",
                                          "source": "musicbrainz"}]}):
                r = post(b"fakejpegbytes")
            self.assertEqual("Thriller", r["candidates"][0]["album"])
            with mock.patch.object(cdtracker, "zbar_decode", return_value=None), \
                    mock.patch.object(cdtracker, "ocr_digits", return_value=[]), \
                    mock.patch.object(cdtracker, "_save_debug") as sd:
                r = post(b"fakejpegbytes")
            self.assertIn("no barcode", r["error"])
            self.assertEqual([], r["candidates"])
            self.assertEqual([], r["ocr_digits"])
            self.assertTrue(sd.called)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_static_scanner_library_is_served_and_path_confined(self):
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(base + "/static/html5-qrcode.min.js") as r:
                self.assertEqual(200, r.status)
                self.assertEqual("application/javascript",
                                 r.headers.get("Content-Type"))
            for bad in ("/static/..%2Fcds.db", "/static/does-not-exist.js"):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(base + bad)
                self.assertEqual(404, cm.exception.code)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


    def test_failed_scans_preserve_saved_rip_and_manual_override(self):
        album = os.path.join(cdtracker.MUSIC, "Artist", "Album")
        os.makedirs(album)
        with open(os.path.join(album, "track.flac"), "wb") as f:
            f.truncate(1_000_001)
        open(os.path.join(album, "rip.log"), "w").close()
        row_id = cdtracker.upsert(self.db, "Artist", "Album", ripped=1,
                                  rip_path=album, rip_override=1)
        self.db.commit()
        before = tuple(self.db.execute("SELECT * FROM cds").fetchone())
        scandir = os.scandir
        for denied in (cdtracker.MUSIC, os.path.dirname(album), album):
            def fail(path):
                if path == denied:
                    raise PermissionError("permission denied")
                return scandir(path)
            with self.subTest(denied=denied), \
                    mock.patch.object(cdtracker.os, "scandir", side_effect=fail), \
                    mock.patch.object(cdtracker.logging, "exception"):
                self.assertIn("error", cdtracker.scan_rips(find_orphans=True))
                self.assertIn("error", cdtracker.scan_row(self.db, row_id, reset=True))
                self.assertEqual(before, tuple(self.db.execute("SELECT * FROM cds").fetchone()))

    def test_add_reports_saved_cd_with_warning_when_followup_scan_fails(self):
        handler = object.__new__(cdtracker.H)
        handler.path = "/api/add"
        handler._send = lambda body, **kwargs: body
        for n, failure in enumerate(({"error": "NAS unavailable"}, sqlite3.OperationalError("locked"))):
            scan = mock.Mock(return_value=failure) if isinstance(failure, dict) else mock.Mock(side_effect=failure)
            with mock.patch.object(cdtracker, "scan_row", scan), \
                    mock.patch.object(cdtracker, "scan_rips") as full_scan, \
                    mock.patch.object(cdtracker, "run_enrich", return_value=42), \
                    mock.patch.object(cdtracker.logging, "exception"):
                result = handler._post({"artist": "Artist", "album": f"Album {n}"})
            full_scan.assert_not_called()
            self.assertTrue(result["added"])
            self.assertIn("CD saved", result["warning"])
            self.assertEqual(42, result["enrich_id"])
        self.assertEqual(2, self.db.execute("SELECT COUNT(*) FROM cds").fetchone()[0])
        result = handler._post({"artist": "   ", "album": "Invalid"})
        self.assertIn("error", result)
        handler.path = "/api/barcode"
        with mock.patch.object(cdtracker, "barcode_lookup") as lookup:
            self.assertIn("error", handler._post({"upc": "123"}))
            lookup.assert_not_called()

    def test_http_failures_return_json_for_get_post_and_photo(self):
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            failures = [("/api/cds", None, mock.patch.object(cdtracker, "db", side_effect=sqlite3.OperationalError("locked"))),
                        ("/api/add", b"{}", mock.patch.object(cdtracker.H, "_post", side_effect=RuntimeError("unexpected"))),
                        ("/api/barcode-photo", b"jpeg", mock.patch.object(cdtracker, "zbar_decode", side_effect=PermissionError("temp storage")))]
            for path, data, patch in failures:
                with self.subTest(path=path), patch, mock.patch.object(cdtracker.logging, "exception"):
                    req = urllib.request.Request(base + path, data, {"Content-Type": "application/json"})
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        urllib.request.urlopen(req)
                    self.assertEqual(500, caught.exception.code)
                    self.assertIn("error", json.load(caught.exception))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_photo_upload_errors_preserve_the_actual_failure(self):
        handler = object.__new__(cdtracker.H)
        handler._send = lambda body, **kwargs: (kwargs.get("status", 200), body)
        for length, body in ((0, b""), (5, b"123")):
            handler.headers = {"Content-Length": str(length)}
            handler.rfile = io.BytesIO(body)
            with mock.patch.object(cdtracker, "zbar_decode") as decode:
                status, result = handler._barcode_photo()
                self.assertEqual(400, status)
                self.assertIn("error", result)
                decode.assert_not_called()
        handler.headers = {"Content-Length": "3"}
        handler.rfile = io.BytesIO(b"img")
        with mock.patch.object(cdtracker, "zbar_decode", return_value=None), \
                mock.patch.object(cdtracker, "ocr_digits", return_value=["12345678"]), \
                mock.patch.object(cdtracker, "barcode_lookup", return_value={"error": "lookup service unavailable", "candidates": []}), \
                mock.patch.object(cdtracker, "_save_debug"):
            self.assertEqual("lookup service unavailable", handler._barcode_photo()[1]["error"])

    def test_listening_view_is_opt_in_and_owned_only(self):
        owned = cdtracker.upsert(self.db, "Local", "Owned", status="owned")
        wanted = cdtracker.upsert(self.db, "Local", "Wanted", status="wanted")
        self.db.commit()
        handler = object.__new__(cdtracker.H)
        handler._local_request = lambda: True
        handler._send = lambda data, *args, **kwargs: data
        handler.path = "/"
        self.assertNotIn(b"<body data-listening>", handler._get())
        handler.path = "/api/listening"
        with mock.patch.object(urllib.request, "urlopen") as fetch:
            self.assertEqual(handler._get(), {"albums": {}})
            fetch.assert_not_called()
        cdtracker.LISTENING_URL = "http://scrobbler.test/api/listening.json"
        handler.path = "/"
        page = handler._get()
        self.assertIn(b"<body data-listening>", page)
        self.assertNotIn(cdtracker.LISTENING_URL.encode(), page)
        play = {"title": "Recent", "started_at": "2026-12-11T20:00:00+00:00",
                "listened_sec": 120, "completion_pct": 69.2, "status": "completed"}
        row = {"indexed_tracks": 4, "completed_tracks": 2, "completed_plays": 12,
               "skipped_plays": 2, "listened_minutes": 38.5, "album_completion_pct": 50,
               "recent_plays": [dict(play, path="/private/audio")] * 7, "cover_url": "private"}
        feed = [dict(row, cd_id=i) for i in (owned, wanted, 9000, None)]
        feed.extend([None, dict(row, cd_id=True, completed_plays=55),
                     dict(row, cd_id=str(owned), completed_plays=56),
                     dict(row, cd_id=owned, completed_tracks=5),
                     dict(row, cd_id=owned, listened_minutes=float("nan"))])
        handler.path = "/api/listening"
        with mock.patch.object(urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(feed).encode())) as fetch:
            albums = handler._get()["albums"]
            fetch.assert_called_once_with(cdtracker.LISTENING_URL, timeout=3)
        self.assertEqual(set(albums), {owned})
        self.assertEqual(albums[owned]["recent_plays"], [play] * 5)
        self.assertEqual(albums[owned]["completed_plays"], 12)
        self.assertEqual(albums[owned]["album_completion_pct"], 50)
        self.assertNotIn("cover_url", albums[owned])
        handler.path = "/api/cds"
        with mock.patch.object(urllib.request, "urlopen") as fetch:
            self.assertEqual(len(handler._get()), 2)
            fetch.assert_not_called()

    def test_listening_feed_errors_and_legacy_coverage(self):
        cdtracker.LISTENING_URL = "http://scrobbler.test/api/listening.json"
        for raw in (b"{}", b"invalid", b"[]" + b" " * (4 * 1024 * 1024)):
            with mock.patch.object(urllib.request, "urlopen", return_value=io.BytesIO(raw)), \
                    self.assertLogs(level="WARNING"):
                self.assertIsNone(cdtracker.listening_by_cd({1}))
        legacy = {"indexed_tracks": 4, "unique_tracks_played": 1, "completed_plays": 10,
                  "listened_minutes": 29, "recent_plays": [None, {"title": 3}]}
        self.assertEqual(cdtracker._listening_album(legacy)["album_completion_pct"], 25)
        self.assertEqual(cdtracker._listening_album(legacy)["recent_plays"], [])

    def test_recommendations_use_bounded_owned_listening_and_survive_outage(self):
        cdtracker.LISTENING_URL = "http://scrobbler.test/api/listening.json"
        feed, prompts = [], []
        for i in range(28):
            rid = cdtracker.upsert(self.db, "Artist", f"Album {i}", status="owned" if i < 27 else "ordered")
            feed.append({"cd_id": rid, "artist": "Feed name", "album": "Feed title",
                         "indexed_tracks": 2, "completed_tracks": min(i, 1),
                         "completed_plays": i, "listened_minutes": i * 2,
                         "recent_plays": [{"title": "Private track", "started_at": "2026-12-11",
                                           "listened_sec": 99, "completion_pct": 90, "status": "completed"}]})
        self.db.commit()
        def response(req, **kwargs):
            if req == cdtracker.LISTENING_URL:
                if feed is None:
                    raise TimeoutError()
                data = feed
            elif req == cdtracker.RATINGS_URL:
                data = [{"artist": "Other", "album": "Rated", "score": 10}]
            else:
                prompts.append(json.loads(req.data)["messages"][0]["content"])
                content = json.dumps([{"artist": "Pick", "album": str(len(prompts))}])
                data = {"choices": [{"message": {"content": content}}]}
            return io.BytesIO(json.dumps(data).encode())
        with mock.patch.object(urllib.request, "urlopen", side_effect=response), \
                mock.patch.object(cdtracker, "run_enrich", return_value=1):
            self.assertEqual(cdtracker.recommend()["added"], 1)
            feed = None
            with self.assertLogs(level="WARNING"):
                result = cdtracker.recommend()
            self.assertEqual(result["added"], 1)
            self.assertIn("listening history was unavailable", result["warning"])
        profile = json.loads(prompts[0].split("<DATA>\n")[1].split("\n</DATA>")[0])
        spins = profile["physical_cd_listening"]
        self.assertEqual(len(spins), 25)
        self.assertEqual(spins[0], {"artist": "Artist", "album": "Album 26", "minutes": 52,
                                    "completed_track_plays": 26, "album_completion_pct": 50})
        self.assertNotIn("Private track", prompts[0])
        self.assertNotIn("Feed name", prompts[0])
        self.assertIn("Rated", prompts[1])
        self.assertNotIn("physical_cd_listening", prompts[1])

    def test_recommendations_validate_service_shapes_and_warn_about_ratings(self):
        valid = {"choices": [{"message": {"content": '[{"artist":"A","album":"B"}]'}}]}
        gateway = valid
        def response(req, **kwargs):
            return io.BytesIO(json.dumps({"error": "bad ratings"} if isinstance(req, str) else gateway).encode())
        with mock.patch.object(cdtracker.urllib.request, "urlopen", side_effect=response), \
                mock.patch.object(cdtracker, "run_enrich", return_value=1), \
                mock.patch.object(cdtracker.logging, "exception"):
            result = cdtracker.recommend()
            self.assertEqual(1, result["added"])
            self.assertIn("ratings were unavailable", result["warning"])
            for gateway in ({"choices": None}, {"choices": [{"message": None}]},
                            {"choices": [{"message": {"content": ["wrong"]}}]},
                            {"choices": [{"message": {"content": '[null,{}]'}}]}):
                with self.subTest(gateway=gateway):
                    self.assertIn("error", cdtracker.recommend())
            self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM cds").fetchone()[0])

    def test_enrichment_reports_background_failure_and_followup_pass(self):
        entered, release = threading.Event(), threading.Event()
        calls = 0
        def enrich():
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                release.wait(2)
            return {"enriched": 1, "failed": 0}
        old_status = dict(cdtracker._enrich_status)
        workers = []
        real_thread = threading.Thread
        def thread(**kwargs):
            worker = real_thread(**kwargs)
            workers.append(worker)
            return worker
        try:
            cdtracker._enrich_status.update(id=0, running=False, result=None)
            with mock.patch.object(cdtracker, "enrich", side_effect=enrich), \
                    mock.patch.object(cdtracker.threading, "Thread", side_effect=thread):
                run_id = cdtracker.run_enrich(background=True)
                self.assertTrue(entered.wait(1))
                self.assertEqual(run_id, cdtracker.run_enrich(background=True))
                self.assertIn("error", cdtracker.run_enrich())
                release.set()
                workers[0].join(3)
            self.assertFalse(cdtracker._enrich_status["running"])
            self.assertEqual({"enriched": 2, "failed": 0}, cdtracker._enrich_status["result"])
            with mock.patch.object(cdtracker, "enrich", side_effect=OSError("storage full")), \
                    mock.patch.object(cdtracker.logging, "exception"):
                self.assertIn("error", cdtracker.run_enrich())
            self.assertFalse(cdtracker._enrich_status["running"])
            self.assertIn("error", cdtracker._enrich_status["result"])
        finally:
            release.set()
            for worker in workers:
                worker.join(3)
            cdtracker._enrich_status.update(old_status)

    def test_cli_import_counts_new_rows_and_skips_duplicates(self):
        source = os.path.join(self.tmp.name, "import.json")
        with open(source, "w") as f:
            json.dump([{"artist": "A", "album": "One"}, {"artist": "B", "album": "Two"},
                       {"artist": "A", "album": "One"}, {"artist": "  "}], f)
        output = io.StringIO()
        with mock.patch.object(cdtracker.sys, "argv", ["cdtracker", "import", source]), \
                mock.patch.object(cdtracker.sys, "stdout", output), \
                mock.patch.object(cdtracker, "scan_rips", return_value={}):
            cdtracker.main()
        self.assertIn("imported 2 of 4", output.getvalue())
        self.assertEqual(2, self.db.execute("SELECT COUNT(*) FROM cds").fetchone()[0])

    def test_valid_gtin_filters_invalid_ocr_candidates(self):
        self.assertTrue(cdtracker._valid_gtin("0074643811224"))
        self.assertTrue(cdtracker._valid_gtin("074643811224"))
        self.assertFalse(cdtracker._valid_gtin("34976728587"))   # 11 digits
        self.assertFalse(cdtracker._valid_gtin("1995497477"))    # 10 digits
        self.assertFalse(cdtracker._valid_gtin("999999999999"))  # bad check digit

        def fake_run(cmd, **kw):
            if cmd and cmd[0] == "identify":
                return types.SimpleNamespace(returncode=0, stdout="1000")
            if cmd and cmd[0] == "convert":
                open(cmd[-1], "wb").close()
            elif cmd and cmd[0] == "tesseract":
                with open(cmd[2] + ".txt", "w") as f:
                    f.write("34976728587\n999999999999\n")
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(cdtracker.subprocess, "run", side_effect=fake_run):
            self.assertEqual([], cdtracker.ocr_digits(b"jpegdata"))

    def test_barcode_lookup_merges_rich_metadata_and_add_persists_it(self):
        mb_data = [{"artist": "Nirvana", "album": "Nevermind", "year": "1991",
                    "mbid": "11111111-2222-3333-4444-555555555555", "tracks": 12,
                    "cover_url": "https://coverartarchive.org/release-group/11111111-2222-3333-4444-555555555555/front-500",
                    "source": "musicbrainz"}]
        it_data = [{"artist": "NIRVANA", "album": "Nevermind", "year": "1991",
                    "genre": "Grunge", "tracks": 12,
                    "cover_url": "https://is1-ssl.mzstatic.com/image/thumb/600x600bb.jpg",
                    "source": "itunes"}]
        with mock.patch.object(cdtracker, "_mb_candidates", return_value=mb_data), \
                mock.patch.object(cdtracker, "itunes_lookup", return_value=it_data):
            r = cdtracker.barcode_lookup("0720642442524")
        cand = r["candidates"][0]
        self.assertEqual("Grunge", cand["genre"])
        self.assertEqual(12, cand["tracks"])
        self.assertEqual("11111111-2222-3333-4444-555555555555", cand["mbid"])
        self.assertIn("mzstatic.com", cand["cover_url"])

        handler = object.__new__(cdtracker.H)
        handler.path = "/api/add"
        handler._send = lambda body, **kwargs: body
        with mock.patch.object(cdtracker, "scan_row", return_value={"ripped": 0}), \
                mock.patch.object(cdtracker, "run_enrich", return_value=7) as re_mock:
            res = handler._post(cand)
        self.assertTrue(res["added"])
        row = self.db.execute("SELECT artist, album, year, genre, tracks, mbid FROM cds").fetchone()
        self.assertEqual(("Nirvana", "Nevermind", 1991, "Grunge", 12,
                          "11111111-2222-3333-4444-555555555555"), tuple(row))
        self.assertEqual([res["id"]], re_mock.call_args.kwargs["priority_ids"])
        self.assertEqual({res["id"]: cand["cover_url"]}, re_mock.call_args.kwargs["cover_hints"])

    def test_enrich_prioritizes_new_row_and_respects_auto_cooldown(self):
        cover = os.path.join(self.tmp.name, "cover.jpg")
        open(cover, "wb").close()
        old_id = cdtracker.upsert(self.db, "Old Artist", "Old Album", cover=cover, mbid="old", year=1990, tracks=8)
        new_id = cdtracker.upsert(self.db, "New Artist", "New Album", cover=cover, mbid="new", year=2024, tracks=10)
        self.db.execute("UPDATE cds SET enriched_at='2099-01-01T00:00:00Z' WHERE id=?", (old_id,))
        self.db.commit()
        seen = []

        def fake_mb(url):
            seen.append(url)
            return {"genres": [{"name": "jazz", "count": 1}], "first-release-date": "2024"}

        with mock.patch.object(cdtracker, "mb_get", side_effect=fake_mb):
            res = cdtracker.enrich(priority_ids=[new_id], force=False)
        self.assertEqual({"enriched": 1, "failed": 0}, res)
        self.assertEqual(1, len(seen))
        self.assertIn("/new?", seen[0])

    def test_edit_endpoint_updates_metadata_and_rejects_duplicate(self):
        id1 = cdtracker.upsert(self.db, "Artist A", "Album One", year=2000)
        cdtracker.upsert(self.db, "Artist B", "Album Two", year=2001)
        self.db.commit()
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/edit"
        try:
            req = urllib.request.Request(
                url, json.dumps({"id": id1, "artist": "Artist A", "album": "Album One",
                                 "year": 2005, "genre": "Electronic", "tracks": 11,
                                 "notes": "Remastered"}).encode(),
                {"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                self.assertEqual(200, r.status)
            row = self.db.execute("SELECT year, genre, tracks, notes FROM cds WHERE id=?", (id1,)).fetchone()
            self.assertEqual((2005, "Electronic", 11, "Remastered"), tuple(row))

            dup = urllib.request.Request(
                url, json.dumps({"id": id1, "artist": "Artist B", "album": "Album Two"}).encode(),
                {"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(dup)
            self.assertEqual(409, caught.exception.code)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_cover_etag_304_and_gzip_compression(self):
        os.makedirs(cdtracker.COVERS, exist_ok=True)
        cover_path = os.path.join(cdtracker.COVERS, "1.png")
        with open(cover_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake")
        row_id = cdtracker.upsert(self.db, "Artist", "Album", cover=cover_path)
        self.db.commit()
        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(f"{base}/cover/{row_id}?v=1.png") as r:
                self.assertEqual(200, r.status)
                self.assertEqual("image/png", r.headers.get("Content-Type"))
                etag = r.headers.get("ETag")
                self.assertTrue(etag)
            req304 = urllib.request.Request(f"{base}/cover/{row_id}", headers={"If-None-Match": etag})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req304)
            self.assertEqual(304, caught.exception.code)

            req_gz = urllib.request.Request(f"{base}/", headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req_gz) as r:
                self.assertEqual("gzip", r.headers.get("Content-Encoding"))
                import gzip
                self.assertIn(b"CD Tracker", gzip.decompress(r.read()))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_pillow_fast_path_runs_zbar_on_pgm_with_retail_flags(self):
        if not cdtracker._HAS_PIL:
            self.skipTest("Pillow not installed")
        buf = io.BytesIO()
        cdtracker.Image.new("RGB", (600, 400), color="white").save(buf, format="JPEG")
        cmds = []

        def fake_run(cmd, **kw):
            cmds.append(cmd)
            return types.SimpleNamespace(stdout="0074643811224\n" if len(cmds) == 2 else "")

        with mock.patch.object(cdtracker.subprocess, "run", side_effect=fake_run):
            self.assertEqual("0074643811224", cdtracker.zbar_decode(buf.getvalue()))
        self.assertTrue(all(c[0] == "zbarimg" for c in cmds), "Pillow fast path should avoid convert")
        self.assertTrue(all("-Sean13.enable" in c and c[-1].endswith(".pgm") for c in cmds))

    def test_enrich_fetches_itunes_artwork_even_when_musicbrainz_returns_503(self):
        rid = cdtracker.upsert(self.db, "Lord Huron", "Strange Trails", status="recommended",
                               reason="Cinematic indie folk.")
        self.db.commit()
        mb_503 = urllib.error.HTTPError("mb", 503, "Service Temporarily Unavailable", None, None)
        it_hit = {"cover_url": "https://is1-ssl.mzstatic.com/image/thumb/600x600bb.jpg",
                  "genre": "Alternative", "tracks": 14, "year": 2015}
        with mock.patch.object(cdtracker, "_itunes_search_album", return_value=it_hit), \
                mock.patch.object(cdtracker, "_download_cover", return_value="covers/1.jpg"), \
                mock.patch.object(cdtracker, "mb_get", side_effect=mb_503), \
                mock.patch.object(cdtracker.logging, "exception"):
            res = cdtracker.enrich(priority_ids=[rid], force=False)
        self.assertEqual(1, res["enriched"])
        row = self.db.execute("SELECT cover, year, genre, tracks FROM cds WHERE id=?", (rid,)).fetchone()
        self.assertEqual(("covers/1.jpg", 2015, "Alternative", 14), tuple(row))

    def test_recommend_dedupes_fuzzy_duplicates_passes_focus_and_clears(self):
        cdtracker.upsert(self.db, "The Smiths", "The Queen Is Dead", status="owned")
        cdtracker.upsert(self.db, "Old Rec", "Album", status="recommended")
        self.db.commit()
        recs = [
            {"artist": "Smiths", "album": "The Queen Is Dead (Remastered)", "year": 1986,
             "genre": "Indie", "reason": "Duplicate of owned"},
            {"artist": "Cocteau Twins", "album": "Heaven or Las Vegas", "year": 1990,
             "genre": "Dream Pop", "reason": "Lush guitars and shimmering vocals."},
        ]
        payload = json.dumps({"choices": [{"message": {"content": json.dumps(recs)}}]}).encode()
        captured = {}

        def fake_urlopen(req, timeout=None):
            if isinstance(req, str):
                return io.BytesIO(b"[]")
            captured["body"] = json.loads(req.data.decode())
            return io.BytesIO(payload)

        with mock.patch.object(cdtracker.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(cdtracker, "run_enrich", return_value=9) as re_mock:
            res = cdtracker.recommend(focus="90s dream pop")
        self.assertEqual(1, res["added"])
        self.assertIn("90s dream pop", captured["body"]["messages"][0]["content"])
        new_row = self.db.execute("SELECT id, year, genre FROM cds WHERE artist='Cocteau Twins'").fetchone()
        self.assertEqual((1990, "Dream Pop"), (new_row["year"], new_row["genre"]))
        self.assertEqual([new_row["id"]], re_mock.call_args.kwargs["priority_ids"])

        handler = object.__new__(cdtracker.H)
        handler.path = "/api/clear-recommended"
        handler._send = lambda body, **kwargs: body
        cleared = handler._post({})
        self.assertEqual(2, cleared["cleared"])
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM cds WHERE status='recommended'").fetchone()[0])

    def test_recommend_recovers_complete_albums_from_truncated_array(self):
        truncated = '[{"artist":"Steely Dan","album":"Aja","year":1977,"genre":"Jazz Rock","reason":"Great"}, {"artist":"Cut'
        payload = json.dumps({"choices": [{"finish_reason": "length",
                                           "message": {"content": truncated}}]}).encode()
        def fake_urlopen(req, timeout=None):
            return io.BytesIO(b"[]" if isinstance(req, str) else payload)
        with mock.patch.object(cdtracker.urllib.request, "urlopen", side_effect=fake_urlopen), \
                mock.patch.object(cdtracker, "run_enrich", return_value=1), \
                mock.patch.object(cdtracker.logging, "warning"):
            res = cdtracker.recommend()
        self.assertEqual(1, res["added"])
        self.assertEqual("Aja", self.db.execute("SELECT album FROM cds").fetchone()[0])

    @staticmethod
    def _make_flac(path, duration_sec, comments):
        import struct
        sample_rate = 44100
        total_samples = int(round(duration_sec * sample_rate))
        # STREAMINFO (34 bytes): bytes 10..17 pack 20b rate, 3b ch-1, 5b bps-1, 36b samples
        packed = (sample_rate << 44) | (1 << 41) | (15 << 36) | total_samples
        streaminfo = b"\x00" * 10 + packed.to_bytes(8, "big") + b"\x00" * 16
        vc = struct.pack("<I", 4) + b"test" + struct.pack("<I", len(comments))
        for k, v in comments.items():
            raw = f"{k}={v}".encode("utf-8")
            vc += struct.pack("<I", len(raw)) + raw
        with open(path, "wb") as f:
            f.write(b"fLaC")
            f.write(bytes([0]) + len(streaminfo).to_bytes(3, "big") + streaminfo)
            f.write(bytes([0x80 | 4]) + len(vc).to_bytes(3, "big") + vc)
            f.write(b"\x00" * 1_000_000)

    def test_duration_and_tracklist_text_parsing(self):
        self.assertEqual(67_000, cdtracker.parse_duration_ms("1:07"))
        self.assertEqual(3_735_000, cdtracker.parse_duration_ms("1:02:15"))
        self.assertEqual(215_000, cdtracker.parse_duration_ms(215000))
        self.assertIsNone(cdtracker.parse_duration_ms("3:60"))
        self.assertIsNone(cdtracker.parse_duration_ms(0))
        self.assertIsNone(cdtracker.parse_duration_ms(True))

        text = "\n".join([
            "Disc 1",
            "1. Speak to Me - 1:07",
            "2. Breathe (In the Air) (2:49)",
            "21 Guns - 5:21",
            "Disc 2",
            "1. Echoes - 23:31",
            "2. Untitled Hidden Track",
        ])
        parsed = cdtracker.parse_tracklist_text(text)
        self.assertEqual([
            {"disc": 1, "number": 1, "title": "Speak to Me", "length_ms": 67_000},
            {"disc": 1, "number": 2, "title": "Breathe (In the Air)", "length_ms": 169_000},
            {"disc": 1, "number": 3, "title": "21 Guns", "length_ms": 321_000},
            {"disc": 2, "number": 1, "title": "Echoes", "length_ms": 1_411_000},
            {"disc": 2, "number": 2, "title": "Untitled Hidden Track", "length_ms": None},
        ], parsed)
        self.assertEqual(1_968_000, cdtracker.tracklist_length_ms(parsed))

    def test_read_rip_tracklist_from_multidisc_flac_and_scan(self):
        d1 = os.path.join(cdtracker.MUSIC, "Carole King", "Tapestry (Disc 1 of 2)")
        d2 = os.path.join(cdtracker.MUSIC, "Carole King", "Tapestry (Disc 2 of 2)")
        os.makedirs(d1)
        os.makedirs(d2)
        open(os.path.join(d1, "rip.log"), "w").close()
        open(os.path.join(d2, "rip.log"), "w").close()
        self._make_flac(os.path.join(d1, "01 - I Feel the Earth Move.flac"), 180.0,
                        {"TITLE": "I Feel the Earth Move", "TRACKNUMBER": "1/2", "DISCNUMBER": "1/2"})
        self._make_flac(os.path.join(d1, "02 - So Far Away.flac"), 235.5,
                        {"TITLE": "So Far Away", "TRACKNUMBER": "2/2", "DISCNUMBER": "1/2"})
        self._make_flac(os.path.join(d2, "01 - Out in the Cold.flac"), 220.0,
                        {"TITLE": "Out in the Cold", "TRACKNUMBER": "1/1", "DISCNUMBER": "2/2"})

        cdtracker.upsert(self.db, "Carole King", "Tapestry", status="owned")
        self.db.commit()
        cdtracker.scan_rips()

        row = self.db.execute("SELECT ripped, tracks, length_ms, tracklist FROM cds").fetchone()
        self.assertEqual(1, row["ripped"])
        self.assertEqual(3, row["tracks"])
        self.assertEqual(635_500, row["length_ms"])
        tl = json.loads(row["tracklist"])
        self.assertEqual([("I Feel the Earth Move", 1, 1, 180_000),
                          ("So Far Away", 1, 2, 235_500),
                          ("Out in the Cold", 2, 1, 220_000)],
                         [(t["title"], t["disc"], t["number"], t["length_ms"]) for t in tl])

    def test_scan_refreshes_multidisc_tracklist_when_later_disc_is_ripped(self):
        d1 = os.path.join(cdtracker.MUSIC, "Pink Floyd", "The Wall (Disc 1 of 2)")
        d2 = os.path.join(cdtracker.MUSIC, "Pink Floyd", "The Wall (Disc 2 of 2)")
        os.makedirs(d1)
        open(os.path.join(d1, "rip.log"), "w").close()
        self._make_flac(os.path.join(d1, "01 - In the Flesh.flac"), 200.0,
                        {"TITLE": "In the Flesh?", "TRACKNUMBER": "1/1", "DISCNUMBER": "1/2"})
        cdtracker.upsert(self.db, "Pink Floyd", "The Wall", status="owned")
        self.db.commit()

        # First scan after Disc 1 finishes: saves Disc 1 only
        cdtracker.scan_rips()
        row = self.db.execute("SELECT tracks, length_ms, tracklist FROM cds").fetchone()
        self.assertEqual((1, 200_000), (row["tracks"], row["length_ms"]))
        self.assertEqual(1, len(json.loads(row["tracklist"])))

        # Disc 2 finishes ripping later: next scan automatically refreshes both discs
        os.makedirs(d2)
        open(os.path.join(d2, "rip.log"), "w").close()
        self._make_flac(os.path.join(d2, "01 - Hey You.flac"), 280.0,
                        {"TITLE": "Hey You", "TRACKNUMBER": "1/1", "DISCNUMBER": "2/2"})
        cdtracker.scan_rips()
        row = self.db.execute("SELECT tracks, length_ms, tracklist FROM cds").fetchone()
        self.assertEqual((2, 480_000), (row["tracks"], row["length_ms"]))
        self.assertEqual([(1, "In the Flesh?"), (2, "Hey You")],
                         [(t["disc"], t["title"]) for t in json.loads(row["tracklist"])])

        # Subsequent scan once all discs are already represented preserves manual edits without re-reading
        edited = json.dumps([
            {"disc": 1, "number": 1, "title": "Custom Disc 1 Title", "length_ms": 200_000},
            {"disc": 2, "number": 1, "title": "Hey You", "length_ms": 280_000},
        ])
        self.db.execute("UPDATE cds SET tracklist=? WHERE artist='Pink Floyd'", (edited,))
        self.db.commit()
        with mock.patch.object(cdtracker, "read_rip_tracklist") as reader:
            cdtracker.scan_rips()
            reader.assert_not_called()
        self.assertEqual("Custom Disc 1 Title",
                         json.loads(self.db.execute("SELECT tracklist FROM cds").fetchone()[0])[0]["title"])

    def test_fetch_tracklist_itunes_and_musicbrainz_fallback(self):
        self.tl.stop()
        it_tracks = [
            {"disc": 1, "number": 1, "title": "Opening", "length_ms": 200_000},
            {"disc": 1, "number": 2, "title": "Closing", "length_ms": 240_000},
        ]
        with mock.patch.object(cdtracker, "_itunes_search_album", return_value={"collection_id": 999}), \
                mock.patch.object(cdtracker, "_itunes_fetch_tracks", return_value=it_tracks) as it_fetch:
            got = cdtracker.fetch_tracklist("Artist", "Album")
        self.assertEqual(it_tracks, got)
        it_fetch.assert_called_once_with(999)

        # Fallback to MusicBrainz when iTunes has no match, preferring Official CD matching track count
        mb_resp = {"releases": [
            {"status": "Bootleg", "media": [{"position": 1, "format": "Digital Media", "tracks": [
                {"position": 1, "title": "Wrong", "length": 100_000}]}]},
            {"status": "Official", "media": [{"position": 1, "format": "CD", "tracks": [
                {"position": 1, "title": "Track One", "length": 195_000},
                {"position": 2, "title": "Track Two", "recording": {"title": "Track Two", "length": 245_000}},
            ]}]},
        ]}
        with mock.patch.object(cdtracker, "_itunes_search_album", return_value=None), \
                mock.patch.object(cdtracker, "mb_get", return_value=mb_resp):
            got = cdtracker.fetch_tracklist("Artist", "Album", mbid="rg-1", expected_tracks=2)
        self.assertEqual([
            {"disc": 1, "number": 1, "title": "Track One", "length_ms": 195_000},
            {"disc": 1, "number": 2, "title": "Track Two", "length_ms": 245_000},
        ], got)

        # Raises when all attempted external services fail
        with mock.patch.object(cdtracker, "_itunes_search_album", side_effect=OSError("down")), \
                mock.patch.object(cdtracker, "mb_get", side_effect=OSError("also down")):
            with self.assertRaises(OSError):
                cdtracker.fetch_tracklist("Artist", "Album", mbid="rg-1")

    def test_enrich_and_api_endpoints_for_tracklist_and_edit(self):
        cover = os.path.join(self.tmp.name, "cover.jpg")
        open(cover, "wb").close()
        rid = cdtracker.upsert(self.db, "Pink Floyd", "Wish You Were Here", cover=cover,
                               mbid="rg-wywh", year=1975, genre="Progressive Rock")
        self.db.commit()
        tl_data = [
            {"disc": 1, "number": 1, "title": "Shine On You Crazy Diamond (Pts. 1-5)", "length_ms": 812_000},
            {"disc": 1, "number": 2, "title": "Welcome to the Machine", "length_ms": 447_000},
        ]
        self.tl.stop()
        with mock.patch.object(cdtracker, "fetch_tracklist", return_value=tl_data), \
                mock.patch.object(cdtracker, "mb_get", return_value={}):
            res = cdtracker.enrich()
        self.assertEqual({"enriched": 1, "failed": 0}, res)

        server = cdtracker.ThreadingHTTPServer(("127.0.0.1", 0), cdtracker.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(base + "/api/cds") as r:
                cds = json.load(r)
            self.assertEqual(tl_data, cds[0]["tracklist"])
            self.assertEqual(1_259_000, cds[0]["length_ms"])
            self.assertEqual(2, cds[0]["tracks"])

            # Edit tracklist via tracklist_text and verify recalculated length_ms + tracks
            edit_req = urllib.request.Request(
                base + "/api/edit",
                json.dumps({"id": rid, "tracklist_text": "1. Have a Cigar - 5:08\n2. Wish You Were Here - 5:34\n3. Shine On Pt. 6-9 - 12:28"}).encode(),
                {"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(edit_req) as r:
                self.assertEqual(200, r.status)
            with urllib.request.urlopen(base + "/api/cds") as r:
                cds = json.load(r)
            self.assertEqual(3, cds[0]["tracks"])
            self.assertEqual(1_390_000, cds[0]["length_ms"])
            self.assertEqual("Have a Cigar", cds[0]["tracklist"][0]["title"])

            # Clear tracklist via empty tracklist_text, then re-fetch via /api/tracklist
            clear_req = urllib.request.Request(
                base + "/api/edit",
                json.dumps({"id": rid, "tracklist_text": ""}).encode(),
                {"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(clear_req) as r:
                self.assertEqual(200, r.status)
            with urllib.request.urlopen(base + "/api/cds") as r:
                cds = json.load(r)
            self.assertIsNone(cds[0]["tracklist"])
            self.assertIsNone(cds[0]["length_ms"])

            with mock.patch.object(cdtracker, "fetch_tracklist", return_value=tl_data):
                fetch_req = urllib.request.Request(
                    base + "/api/tracklist",
                    json.dumps({"id": rid}).encode(),
                    {"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(fetch_req) as r:
                    body = json.load(r)
            self.assertTrue(body["found"])
            self.assertEqual(2, body["tracks"])
            self.assertEqual(1_259_000, body["length_ms"])

            # Service outage on /api/tracklist returns 503 with JSON error
            with mock.patch.object(cdtracker, "fetch_tracklist", side_effect=OSError("timeout")), \
                    mock.patch.object(cdtracker.logging, "exception"):
                fail_req = urllib.request.Request(
                    base + "/api/tracklist",
                    json.dumps({"id": rid}).encode(),
                    {"Content-Type": "application/json"}, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(fail_req)
                self.assertEqual(503, caught.exception.code)
                self.assertIn("error", json.load(caught.exception))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
