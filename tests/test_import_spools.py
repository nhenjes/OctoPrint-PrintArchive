"""Tests for importing other plugins' history and reading spools. No OctoPrint needed."""
import datetime
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(_ROOT, "octoprint_printarchive"))

import archive as ar  # noqa: E402
import importers  # noqa: E402
import spools  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 50
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 50


def make_printjobhistory(root):
    folder = os.path.join(root, "PrintJobHistory")
    os.makedirs(os.path.join(folder, "snapshots"))
    conn = sqlite3.connect(os.path.join(folder, "printJobHistory.db"))
    conn.execute('CREATE TABLE pjh_printjobmodel ("databaseId" INTEGER PRIMARY KEY, "created" DATETIME,'
                 ' "userName" VARCHAR, "fileOrigin" VARCHAR, "fileName" VARCHAR, "filePathName" VARCHAR,'
                 ' "fileSize" INTEGER, "printStartDateTime" DATETIME, "printEndDateTime" DATETIME,'
                 ' "duration" INTEGER, "printStatusResult" VARCHAR, "noteText" VARCHAR)')
    conn.execute('CREATE TABLE pjh_filamentmodel ("databaseId" INTEGER PRIMARY KEY, "printJob_id" INTEGER,'
                 ' "toolId" VARCHAR, "usedLength" REAL, "calculatedLength" REAL, "usedWeight" REAL,'
                 ' "usedCost" REAL, "spoolName" VARCHAR, "material" VARCHAR, "diameter" REAL, "density" REAL)')
    conn.execute("INSERT INTO pjh_printjobmodel VALUES (1, NULL, 'nate', 'local', 'cube.gcode',"
                 " 'parts/cube.gcode', 1000, '2024-05-01 10:00:00.123456', '2024-05-01 11:00:00',"
                 " 3600, 'success', 'nice')")
    conn.execute("INSERT INTO pjh_printjobmodel VALUES (2, NULL, 'nate', 'local', 'tall.gcode',"
                 " 'tall.gcode', 2000, '2024-05-02 10:00:00', '2024-05-02 10:30:00', 1800,"
                 " 'canceled', '')")
    conn.execute("INSERT INTO pjh_filamentmodel VALUES (1, 1, 'total', 3000, 3000, 9.0, 0.18,"
                 " 'Red PLA', 'PLA', 1.75, 1.24)")
    conn.execute("INSERT INTO pjh_filamentmodel VALUES (2, 2, 'tool0', 500, 4000, NULL, NULL,"
                 " NULL, NULL, NULL, NULL)")
    conn.commit()
    conn.close()
    with open(os.path.join(folder, "snapshots", "20240501-100000.jpg"), "wb") as f:
        f.write(JPEG)
    with open(os.path.join(folder, "snapshots", "20240501-100000.png"), "wb") as f:
        f.write(PNG)


def make_printhistory(root):
    folder = os.path.join(root, "printhistory")
    os.makedirs(folder)
    conn = sqlite3.connect(os.path.join(folder, "history.db"))
    conn.execute("CREATE TABLE print_history (id INTEGER PRIMARY KEY AUTOINCREMENT, fileName TEXT,"
                 " note TEXT, spool TEXT, filamentVolume REAL, filamentLength REAL, printTime REAL,"
                 " success INTEGER, timestamp REAL, user TEXT, parameters TEXT)")
    conn.execute("INSERT INTO print_history (fileName, note, spool, filamentLength, printTime,"
                 " success, timestamp, user) VALUES ('benchy.gcode', 'ok', 'Blue PETG', 4500, 5400,"
                 " 1, 1700000000, 'nate')")
    conn.execute("INSERT INTO print_history (fileName, note, spool, filamentLength, printTime,"
                 " success, timestamp, user) VALUES ('fail.gcode', '', '', 900, 600, 0, 1700100000, '')")
    conn.commit()
    conn.close()


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_detect_finds_both(self):
        self.assertEqual(importers.detect(self.root), [])
        make_printjobhistory(self.root)
        make_printhistory(self.root)
        self.assertEqual(importers.detect(self.root), [
            dict(id="printhistory", name="Print History", prints=2),
            dict(id="printjobhistory", name="PrintJobHistory", prints=2)])

    def test_printjobhistory_records(self):
        make_printjobhistory(self.root)
        rows = importers.read("printjobhistory", self.root)
        (cube, images), (tall, _) = rows
        start = int(time.mktime(datetime.datetime(2024, 5, 1, 10).timetuple()))
        self.assertEqual((cube["import_key"], cube["started"], cube["ended"] - cube["started"]),
                         ("printjobhistory:1", start, 3600))
        self.assertEqual((cube["outcome"], cube["filament_used_mm"], cube["filament_g"],
                          cube["cost"], cube["spool_name"], cube["note"], cube["path"]),
                         ("finished", 3000.0, 9.0, 0.18, "Red PLA", "nice", "parts/cube.gcode"))
        self.assertEqual((tall["outcome"], tall["filament_used_mm"], tall["est_filament_mm"]),
                         ("cancelled", 500.0, 4000.0))
        self.assertEqual(importers.read_image(images["snapshot"]), (JPEG, "image/jpeg"))
        self.assertEqual(importers.read_image(images["thumbnail"]), (PNG, "image/png"))

    def test_printhistory_records(self):
        make_printhistory(self.root)
        (ok, _), (bad, _) = importers.read("printhistory", self.root)
        self.assertEqual((ok["started"], ok["ended"], ok["outcome"], ok["filament_used_mm"],
                          ok["spool_name"], ok["owner"]),
                         (1700000000 - 5400, 1700000000, "finished", 4500.0, "Blue PETG", "nate"))
        self.assertEqual((bad["outcome"], bad["filament_used_mm"], bad["spool_name"], bad["owner"]),
                         ("failed", None, None, None))

    def test_import_into_archive_twice_adds_once(self):
        make_printhistory(self.root)
        archive = ar.Archive(os.path.join(self.root, "a.sqlite3"))
        try:
            for _ in range(2):
                for record, _images in importers.read("printhistory", self.root):
                    archive.import_print(record)
            self.assertEqual(archive.list()[0], 2)
        finally:
            archive.close()

    def test_source_database_is_not_changed(self):
        make_printhistory(self.root)
        path = os.path.join(self.root, "printhistory", "history.db")
        before = open(path, "rb").read()
        importers.read("printhistory", self.root)
        self.assertEqual(open(path, "rb").read(), before)

    def test_non_images_are_refused(self):
        path = os.path.join(self.root, "x.png")
        with open(path, "wb") as f:
            f.write(b"<svg onload=alert(1)>")
        self.assertIsNone(importers.read_image(path))
        self.assertIsNone(importers.read_image(os.path.join(self.root, "missing.png")))


class SpoolTests(unittest.TestCase):
    def test_spoolman_spool(self):
        spool = {"id": 3, "price": None, "initial_weight": 1000,
                 "filament": {"name": "Galaxy Black", "material": "PLA", "price": 25.0,
                              "weight": 1000, "density": 1.24, "diameter": 1.75,
                              "color_hex": "1A1A1A", "vendor": {"name": "Acme"}}}
        self.assertEqual(spools.from_spoolman(spool), dict(
            spool_name="#3 Acme Galaxy Black", spool_material="PLA", spool_color="#1a1a1a",
            spool_source="Spoolman", spool_diameter=1.75, spool_density=1.24,
            spool_cost_per_kg=25.0))

    def test_spoolman_spool_price_wins_and_bad_values_are_dropped(self):
        spool = {"id": 4, "price": 30, "initial_weight": 750,
                 "filament": {"price": 25.0, "weight": 1000, "color_hex": "red; x"}}
        s = spools.from_spoolman(spool)
        self.assertEqual((s["spool_cost_per_kg"], s["spool_color"], s["spool_density"]),
                         (40.0, None, None))

    def test_spoolmanager_spool(self):
        info = {"toolIndex": 0, "databaseId": 7, "spoolName": "PETG white", "material": "PETG",
                "diameter": 1.75, "density": 1.27, "color": "#FFFFFF", "cost": 22.0,
                "weight": 1000.0}
        s = spools.from_spoolmanager(info)
        self.assertEqual((s["spool_name"], s["spool_cost_per_kg"], s["spool_color"], s["spool_source"]),
                         ("PETG white", 22.0, "#ffffff", "SpoolManager"))
        self.assertIsNone(spools.from_spoolmanager({"cost": 10, "weight": 0})["spool_cost_per_kg"])


if __name__ == "__main__":
    unittest.main()
