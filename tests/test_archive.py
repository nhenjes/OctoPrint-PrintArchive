"""Tests for the archive database. Plain Python, no OctoPrint needed."""
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, "octoprint_printarchive"))

import archive as ar  # noqa: E402  (imported directly so OctoPrint isn't required)


class NotADict(object):
    """A read-only mapping that isn't a dict subclass, like the compiled frozendict
    OctoPrint uses on some installs."""

    def __init__(self, **values):
        self._values = values

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def get(self, key, default=None):
        return self._values.get(key, default)

    def items(self):
        return self._values.items()

    def keys(self):
        return self._values.keys()

    def values(self):
        return self._values.values()


from collections.abc import Mapping  # noqa: E402
Mapping.register(NotADict)


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ar = ar.Archive(os.path.join(self.dir, "a.sqlite3"))

    def tearDown(self):
        self.ar.close()
        shutil.rmtree(self.dir)

    def add(self, ts, name, outcome=ar.OUTCOME_FINISHED, progress=None, est_mm=1000.0,
            print_time=600.0, ended=True):
        pid = self.ar.start(ts, name, "folder/" + name, "local", est_time=700.0,
                            est_filament_mm=est_mm)
        if ended:
            self.ar.finish(pid, ts + 600, outcome, None, progress, print_time)
        return pid


class EstimateTests(unittest.TestCase):
    def test_estimates_add_up_all_tools(self):
        meta = {"analysis": {"estimatedPrintTime": 4187.2,
                             "filament": {"tool0": {"length": 1640.3, "volume": 3.9},
                                          "tool1": {"length": 100.0}}}}
        self.assertEqual(ar.estimates_from_metadata(meta), (4187.2, 1740.3))

    def test_estimates_from_mappings_that_are_not_dicts(self):
        meta = NotADict(analysis=NotADict(estimatedPrintTime=60.0,
                                          filament=NotADict(tool0=NotADict(length=12.5))))
        self.assertEqual(ar.estimates_from_metadata(meta), (60.0, 12.5))

    def test_missing_analysis_gives_none(self):
        self.assertEqual(ar.estimates_from_metadata(None), (None, None))
        self.assertEqual(ar.estimates_from_metadata({"analysis": {"filament": {"tool0": "x"}}}),
                         (None, None))


class ArchiveTests(ArchiveTestCase):
    def test_finished_print_uses_full_filament(self):
        pid = self.add(1000, "cube.gcode")
        p = self.ar.list()[1][0]
        self.assertEqual((p["id"], p["outcome"], p["progress"], p["filament_used_mm"]),
                         (pid, "finished", 100, 1000.0))

    def test_cancelled_print_counts_filament_up_to_its_progress(self):
        self.add(1000, "bracket.gcode", outcome=ar.OUTCOME_CANCELLED, progress=41)
        p = self.ar.list()[1][0]
        self.assertEqual((p["progress"], p["filament_used_mm"]), (41, 410.0))

    def test_list_is_newest_first_with_paging(self):
        for i in range(5):
            self.add(1000 + i * 1000, "p{}.gcode".format(i))
        total, page = self.ar.list(limit=2, offset=1)
        self.assertEqual(total, 5)
        self.assertEqual([p["name"] for p in page], ["p3.gcode", "p2.gcode"])

    def test_filter_by_outcome_and_search(self):
        self.add(1000, "cube.gcode")
        self.add(2000, "bracket.gcode", outcome=ar.OUTCOME_FAILED)
        pid = self.add(3000, "tower.gcode")
        self.ar.set_note(pid, "stringing at 230")
        self.assertEqual([p["name"] for p in self.ar.list(outcome="failed")[1]], ["bracket.gcode"])
        self.assertEqual([p["name"] for p in self.ar.list(query="stringing")[1]], ["tower.gcode"])
        self.assertEqual([p["name"] for p in self.ar.list(query="folder/cube")[1]], ["cube.gcode"])
        self.assertEqual(self.ar.list(outcome="bogus")[0], 3, "unknown outcomes don't filter")

    def test_search_treats_wildcards_literally(self):
        self.add(1000, "a_b.gcode")
        self.add(2000, "axb.gcode")
        self.assertEqual([p["name"] for p in self.ar.list(query="a_b")[1]], ["a_b.gcode"])
        self.assertEqual(self.ar.list(query="%")[0], 0)

    def test_note_is_limited_and_missing_print_reported(self):
        pid = self.add(1000, "a.gcode")
        self.assertTrue(self.ar.set_note(pid, "x" * 5000))
        self.assertEqual(len(self.ar.get(pid)["note"]), ar.NOTE_MAX)
        self.assertFalse(self.ar.set_note(9999, "x"))

    def test_delete_returns_image_files(self):
        pid = self.add(1000, "a.gcode")
        self.ar.set_thumbnail(pid, "{}.png".format(pid), "image/png")
        self.ar.set_snapshot(pid, "{}.jpg".format(pid))
        self.assertEqual(self.ar.delete(pid),
                         [("thumbnails", "{}.png".format(pid)), ("snapshots", "{}.jpg".format(pid))])
        self.assertIsNone(self.ar.get(pid))
        self.assertIsNone(self.ar.delete(pid))

    def test_restart_marks_running_print_interrupted(self):
        self.add(1000, "a.gcode", ended=False)
        self.assertEqual(self.ar.close_open(), 1)
        self.assertEqual(self.ar.list()[1][0]["outcome"], ar.OUTCOME_INTERRUPTED)
        self.assertEqual(self.ar.close_open(), 0)

    def test_expired_snapshots(self):
        old = self.add(1000, "old.gcode")
        new = self.add(100000, "new.gcode")
        for pid in (old, new):
            self.ar.set_snapshot(pid, "{}.jpg".format(pid))
        self.assertEqual(self.ar.expired_snapshots(50000), [(old, "{}.jpg".format(old))])

    def test_public_rows_hide_file_names(self):
        pid = self.add(1000, "a.gcode")
        self.ar.set_snapshot(pid, "{}.jpg".format(pid))
        p = self.ar.list()[1][0]
        self.assertTrue(p["has_snapshot"])
        self.assertNotIn("snapshot", p)
        self.assertNotIn("thumbnail", p)


class NewFeatureTests(ArchiveTestCase):
    def test_old_database_gets_new_columns(self):
        path = os.path.join(self.dir, "old.sqlite3")
        import sqlite3
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE prints (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT,"
                     " path TEXT, origin TEXT, size INTEGER, owner TEXT, started INTEGER NOT NULL,"
                     " ended INTEGER, outcome TEXT NOT NULL, detail TEXT, progress INTEGER,"
                     " print_time REAL, est_time REAL, est_filament_mm REAL, thumbnail TEXT,"
                     " thumbnail_mime TEXT, snapshot TEXT, note TEXT NOT NULL DEFAULT '')")
        conn.execute("INSERT INTO prints (name, started, ended, outcome) VALUES ('a', 1, 2, 'finished')")
        conn.commit()
        conn.close()
        old = ar.Archive(path)
        try:
            p = old.list()[1][0]
            self.assertEqual((p["name"], p["problem"], p["spool"], p["cost"]), ("a", None, None, None))
            self.assertTrue(old.set_problem(p["id"], "warping"))
        finally:
            old.close()

    def test_problem_tags_and_filter(self):
        a = self.add(1000, "a.gcode", outcome=ar.OUTCOME_FAILED)
        self.add(2000, "b.gcode")
        self.assertTrue(self.ar.set_problem(a, "adhesion"))
        with self.assertRaises(ValueError):
            self.ar.set_problem(a, "bogus")
        self.assertEqual([p["name"] for p in self.ar.list(problem="adhesion")[1]], ["a.gcode"])
        self.assertEqual(self.ar.list(problem="any")[0], 1)
        self.assertTrue(self.ar.set_problem(a, None))
        self.assertEqual(self.ar.list(problem="any")[0], 0)

    def test_spool_gives_weight_and_cost(self):
        pid = self.add(1000, "a.gcode", outcome=ar.OUTCOME_CANCELLED, progress=50, est_mm=2000.0)
        self.ar.set_spool(pid, dict(spool_name="#3 Generic PLA", spool_material="PLA",
                                    spool_color="#ff0000", spool_source="Spoolman",
                                    spool_diameter=1.75, spool_density=1.24,
                                    spool_cost_per_kg=20.0))
        p = self.ar.list()[1][0]
        # 1000 mm of 1.75 mm filament = 2.405 cm3 -> 2.98 g at 1.24 g/cm3 -> 0.06 at 20/kg
        self.assertEqual((p["filament_used_mm"], p["filament_g"], p["cost"]), (1000.0, 3.0, 0.06))
        self.assertEqual(p["spool"], dict(name="#3 Generic PLA", material="PLA",
                                          color="#ff0000", source="Spoolman"))
        self.assertEqual(self.ar.list(query="generic")[0], 1)

    def test_import_is_skipped_the_second_time(self):
        record = dict(import_key="x:1", name="old.gcode", started=500, ended=900,
                      outcome="finished", filament_used_mm=10.0, filament_g=1.5, cost=0.2,
                      note="n" * 3000, bogus_column=1)
        pid = self.ar.import_print(record)
        self.assertIsNotNone(pid)
        self.assertIsNone(self.ar.import_print(record))
        p = self.ar.list()[1][0]
        self.assertEqual((p["filament_g"], p["cost"], p["imported"], len(p["note"])),
                         (1.5, 0.2, True, ar.NOTE_MAX))
        with self.assertRaises(ValueError):
            self.ar.import_print(dict(name="no key", started=1))

    def test_statistics_by_month(self):
        import datetime
        import time
        now = time.mktime(datetime.datetime(2026, 3, 15, 12).timetuple())
        jan = time.mktime(datetime.datetime(2026, 1, 10, 12).timetuple())
        mar = time.mktime(datetime.datetime(2026, 3, 2, 12).timetuple())
        old = time.mktime(datetime.datetime(2025, 1, 2, 12).timetuple())
        self.add(jan, "a.gcode", print_time=3600.0)
        b = self.add(mar, "b.gcode", outcome=ar.OUTCOME_FAILED, print_time=1800.0)
        self.ar.set_problem(b, "spaghetti")
        self.add(old, "c.gcode")
        stats = ar.statistics(self.ar.all_public(), now, months=3)
        self.assertEqual([m["month"] for m in stats["months"]], ["2026-01", "2026-02", "2026-03"])
        self.assertEqual([(m["finished"], m["not_finished"]) for m in stats["months"]],
                         [(1, 0), (0, 0), (0, 1)])
        self.assertEqual(stats["months"][0]["hours"], 1.0)
        counts = dict((p["key"], p["count"]) for p in stats["problems"])
        self.assertEqual(counts["spaghetti"], 1)
        self.assertEqual(sum(counts.values()), 1)

    def test_months_cross_the_new_year(self):
        import datetime
        import time
        now = time.mktime(datetime.datetime(2026, 2, 1).timetuple())
        self.assertEqual(ar.last_months(now, 3), ["2025-12", "2026-01", "2026-02"])


if __name__ == "__main__":
    unittest.main()
