"""Regression tests using only real search indexes on disposable staging."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import unittest

import latest_search
import qualify_revision_fields
import revision_fields


@unittest.skipUnless(os.getenv("PROVIDER_REVIEW"), "requires an isolated multi-provider index")
class ProviderRevisions(unittest.TestCase):
    def test_search_and_owner_binding(self):
        root = Path(os.environ["PROVIDER_REVIEW"]).resolve(strict=True)
        report = qualify_revision_fields.qualify_providers(root / "work", root)
        self.assertGreater(report["positive"], 0)
        self.assertGreater(report["negative"], 0)
        self.assertGreater(report["encoded"], 0)
        with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            rows = list(db.execute("SELECT path,hash FROM search_files WHERE path LIKE '%/t3-code/%/threads.jsonl'"))
            self.assertGreater(len(rows), 1)
            source = root / "objects" / rows[0][1]
            self.assertTrue(revision_fields.metadata(rows[0][0], source, "t3-code"))
            self.assertFalse(revision_fields.metadata(rows[1][0], source, "t3-code"))


@unittest.skipUnless(os.getenv("REVISION_REVIEW"), "requires a staged metadata publication")
class Revisions(unittest.TestCase):
    def test_retry_requires_unchanged_observations(self):
        work = Path(os.environ["REVISION_REVIEW"]) / "work"
        with closing(sqlite3.connect(":memory:")) as db:
            with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as reader:
                reader.backup(db)
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            latest_search.track_observations(db)
            db.commit()
            for table, field in (("session_objects", "links"), ("publications", "stamp"),
                                 ("attestations", "manifest"), ("files", "member"), ("files", "local")):
                with self.subTest(table=table, field=field):
                    # Touch actual rows without manufacturing receipt data.
                    db.execute(f"UPDATE {table} SET {field}={field} "
                               f"WHERE snapshot=(SELECT snapshot FROM {table} LIMIT 1)")
                    self.assertGreater(db.execute("SELECT changes()").fetchone()[0], 0)
                    self.assertEqual(bool(latest_search.observations_unchanged(db)), field == "local")
                    db.rollback()
                    self.assertTrue(latest_search.observations_unchanged(db))

    @unittest.skipUnless(os.getenv("REVISION_POLICY_REVIEW"), "requires independently pinned exclusions")
    def test_current_and_historical_policy(self):
        from prepare_session_archive import verify_exclusions
        from thread_purge import exclusions, observation_token, source_token

        work = Path(os.environ["REVISION_REVIEW"]) / "work"
        report = qualify_revision_fields.qualify_policy(work, Path(os.environ["REVISION_POLICY_REVIEW"]))
        self.assertGreater(report["historical"], 0)
        with closing(sqlite3.connect(":memory:")) as db:
            with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as reader:
                reader.backup(db)
            blocked = exclusions(db)
            path, pin, original = db.execute("""SELECT path,hash,original FROM search_versions
                JOIN files USING(path,hash) JOIN origins USING(snapshot,member) LIMIT 1""").fetchone()
            for denied in (source_token(pin), observation_token(original, pin)):
                with self.assertRaises(ValueError):
                    verify_exclusions(db, blocked | {denied})
            db.execute("""DELETE FROM origins WHERE (snapshot,member) IN
                (SELECT snapshot,member FROM files WHERE path=? AND hash=?)""", (path, pin))
            with self.assertRaises(ValueError):
                verify_exclusions(db, blocked)

    def test_backfill_and_retirement(self):
        root = Path(os.environ["REVISION_REVIEW"])
        with closing(sqlite3.connect(":memory:")) as db:
            with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as reader:
                reader.backup(db)
            db.row_factory = sqlite3.Row
            rows = list(latest_search.observations(db))
            heads = list(latest_search.search_members(rows))
            retained = set(map(tuple, db.execute("SELECT path,hash FROM search_versions")))
            db.execute("BEGIN IMMEDIATE")
            # No objects supplied. Replaying this publication must hit the existing cache.
            revision_fields.publish(db, rows, heads, retained, {})
            self.assertEqual(db.total_changes, 0)
            pair = db.execute("""SELECT path,hash FROM search_versions v WHERE EXISTS
                (SELECT 1 FROM revision_facts WHERE source=v.path AND digest=v.hash) LIMIT 1""").fetchone()
            self.assertIsNotNone(pair)
            db.execute("DELETE FROM search_versions WHERE path=? AND hash=?", tuple(pair))
            for table, clause in (("revision_info", "path=? AND pin=?"), ("revision_links", "path=? AND pin=?"),
                                  ("revision_links", "source=? AND digest=?"), ("revision_facts", "source=? AND digest=?")):
                self.assertFalse(db.execute(f"SELECT 1 FROM {table} WHERE {clause}", tuple(pair)).fetchone())
            db.rollback()
            self.assertTrue(db.execute("SELECT 1 FROM revision_info WHERE path=? AND pin=?", tuple(pair)).fetchone())
            self.assertTrue(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok")

    def test_native_metadata_and_filters(self):
        root = Path(os.environ["REVISION_REVIEW"])
        result = qualify_revision_fields.qualify(root / "work", root)
        self.assertGreater(result["positive"], 0)
        self.assertGreater(result["negative"], 0)


@unittest.skipUnless(os.getenv("STREAM_REVIEW"), "requires a staged native stream publication")
class StreamRevisions(unittest.TestCase):
    def test_verified_prefix_settings_match_separate_reads(self):
        from collections import defaultdict
        import tempfile
        from qualify_revision_backfill import blocks, prefixes

        root = Path(os.environ["STREAM_REVIEW"])
        objects = root / "objects"
        groups = defaultdict(dict)
        with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            for path, digest, sid in db.execute("SELECT path,pin,snapshot FROM revision_stream_inputs"):
                n = (objects / digest).stat().st_size
                if n > 8 << 20:
                    continue
                claims = tuple(db.execute("""SELECT DISTINCT owner,links FROM session_objects
                    WHERE path=? AND hash=? AND snapshot=? ORDER BY owner,links""", (path, digest, sid)))
                groups[path, claims][digest] = n
        reused = 0
        for (path, claims), sizes in groups.items():
            if len(sizes) < 2:
                continue
            largest = max(sizes, key=sizes.get)
            with tempfile.TemporaryDirectory(dir="/dev/shm") as scratch:
                file = Path(scratch) / "prefix"
                continuation = {}
                seen = set()
                for h in prefixes(blocks(objects / largest), file, largest, sizes, sizes, lambda: None):
                    self.assertEqual(file.stat().st_size, sizes[h])
                    independent = revision_fields.stream_settings(path, objects / h, claims)
                    incremental = revision_fields.stream_settings(path, file, claims, continuation=continuation)
                    self.assertTrue(set(independent) == set(incremental))
                    seen.add(h)
                self.assertIn(largest, seen)
                reused += len(seen) - 1
                # An unrelated real digest must not be accepted at a smaller boundary.
                foreign = next(other for group in groups.values() for other in group if other not in sizes)
                candidates = {largest: sizes[largest], foreign: min(sizes.values())}
                checked = prefixes(blocks(objects / largest), file.with_name("divergent"), largest,
                                   candidates, candidates, lambda: None)
                self.assertTrue(list(checked) == [largest])
                with self.assertRaisesRegex(ValueError, "unverified-member"):
                    list(prefixes(blocks(objects / min(sizes, key=sizes.get)), file.with_name("truncated"),
                                  largest, sizes, sizes, lambda: None))
        self.assertGreater(reused, 0)

    def test_native_append_during_profile_outage(self):
        from qualify_profile_replay import exercise
        report = exercise(Path(os.environ["STREAM_REVIEW"]).resolve(strict=True))
        self.assertTrue(report["missing_base_refused"] and report["inaccessible_alert"])
        self.assertEqual(report["base"] + report["appended"], report["verified"])
        self.assertEqual(report["unchanged_files"], 0)

    def test_withdrawn_alias_invalidates_cached_metadata(self):
        root = Path(os.environ["STREAM_REVIEW"])
        with closing(sqlite3.connect(":memory:")) as db:
            with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as reader:
                reader.backup(db)
            db.row_factory = sqlite3.Row
            rows = list(latest_search.observations(db))
            heads = list(latest_search.search_members(rows))
            retained = set(map(tuple, db.execute("SELECT path,hash FROM search_versions")))
            path, pin = db.execute("""SELECT v.path,v.hash FROM search_versions v
                JOIN session_objects USING(path,hash) WHERE links LIKE '%bridge-alias%' LIMIT 1""").fetchone()
            fields = "SELECT 1 FROM revision_fields WHERE path=? AND pin=? AND field='model'"
            self.assertTrue(db.execute(fields, (path, pin)).fetchone())
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE session_objects SET links=NULL WHERE path=? AND hash=?", (path, pin))
            revision_fields.publish(db, rows, heads, retained, {pin: root / "objects" / pin})
            self.assertFalse(db.execute(fields, (path, pin)).fetchone())
            db.rollback()
            self.assertTrue(db.execute(fields, (path, pin)).fetchone())

    def test_text_and_model_on_the_same_revision(self):
        root = Path(os.environ["STREAM_REVIEW"])
        qualify_revision_fields.qualify_streams(root / "work", root)

    def test_version_directories_do_not_supply_current_fields(self):
        root = Path(os.environ["STREAM_REVIEW"])
        with closing(sqlite3.connect((root / "work/locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            count = 0
            for path, source in db.execute("SELECT path,source FROM revision_links WHERE source LIKE '%/versions/%'"):
                self.assertTrue(revision_fields.version(path) == revision_fields.version(source))
                self.assertTrue(revision_fields.session_key(path) == revision_fields.session_key(source))
                count += 1
            self.assertGreater(count, 0)
