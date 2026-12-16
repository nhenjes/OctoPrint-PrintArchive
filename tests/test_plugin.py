"""Tests for the plugin inside real OctoPrint (skipped when OctoPrint isn't installed).

CI installs OctoPrint, so these always run there. The file manager, printer and
webcam are stand-ins; everything else is the real plugin.
"""
import io
import logging
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _ROOT)

try:
    import octoprint.plugin  # noqa: F401
    HAVE_OCTOPRINT = True
except ImportError:
    HAVE_OCTOPRINT = False

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100


class FakeSettings(object):
    def __init__(self, **values):
        self.values = values

    def get(self, path):
        return self.values.get(path[0])


class FakeFileManagerV1(object):
    """The file manager functions OctoPrint 1.x has. Thumbnails come from a plugin."""

    def __init__(self, root):
        self.root = root  # OctoPrint's plugin data folder
        self.uploads = os.path.join(root, "uploads")
        self.files = {("local", "Calibration/cube.gcode"): {
            "analysis": {"estimatedPrintTime": 1200.0,
                         "filament": {"tool0": {"length": 2000.0, "volume": 4.8}}}}}
        self.thumbnail = (SimpleNamespace(mime="image/png"), PNG)

    def get_metadata(self, origin, path):
        meta = self.files.get((origin, path))
        if meta is None:
            return None
        meta = dict(meta)
        if self.thumbnail is not None:
            # what the Slicer Thumbnails plugin does on OctoPrint 1.x
            png = os.path.join(self.root, "prusaslicerthumbnails", os.path.splitext(path)[0] + ".png")
            os.makedirs(os.path.dirname(png), exist_ok=True)
            with open(png, "wb") as f:
                f.write(self.thumbnail[1])
            meta["thumbnail"] = "plugin/prusaslicerthumbnails/thumbnail/" + path
            meta["thumbnail_src"] = "prusaslicerthumbnails"
        return meta

    def file_exists(self, origin, path):
        return (origin, path) in self.files

    def path_on_disk(self, origin, path):
        return os.path.join(self.uploads, path)


class FakeFileManagerV2(FakeFileManagerV1):
    """OctoPrint 2.0 added thumbnails and print jobs to the file manager."""

    def get_metadata(self, origin, path):
        return self.files.get((origin, path))

    def has_thumbnail(self, origin, path):
        return (origin, path) in self.files and self.thumbnail is not None

    def read_thumbnail(self, origin, path):
        info, data = self.thumbnail
        return info, io.BytesIO(data)

    def create_job(self, origin, path, owner=None):
        return ("job", origin, path, owner)


class FakePrinterV1(object):
    def __init__(self):
        self.ready = True
        self.jobs = []

    def is_ready(self):
        return self.ready

    def select_file(self, path, sd, printAfterSelect=False, user=None):
        self.jobs.append((("select", path, sd), printAfterSelect))


class FakePrinterV2(FakePrinterV1):
    def set_job(self, job, print_after_select=False, user=None):
        self.jobs.append((job, print_after_select))


def octoprint_is_2():
    from octoprint.filemanager import FileManager
    return hasattr(FileManager, "create_job")


class FakePluginManager(object):
    def __init__(self, plugins=None):
        self.plugins = plugins or {}

    def get_plugin_info(self, identifier, require_enabled=True):
        impl = self.plugins.get(identifier)
        return SimpleNamespace(implementation=impl) if impl is not None else None


def fake_spoolman(selected="3"):
    spool = {"id": 3, "initial_weight": 1000, "filament": {
        "name": "Galaxy Black", "material": "PLA", "price": 20.0, "weight": 1000,
        "density": 1.24, "diameter": 1.75, "color_hex": "222222"}}
    connector = SimpleNamespace(handleGetSpoolsAvailable=lambda: {"data": {"spools": [spool]}})
    return SimpleNamespace(
        _settings=FakeSettings(selectedSpoolIds={"0": {"spoolId": selected}}),
        getSpoolmanConnector=lambda: connector)


class Clock(object):
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@unittest.skipUnless(HAVE_OCTOPRINT, "OctoPrint is not installed")
class PluginTests(unittest.TestCase):
    def setUp(self):
        import octoprint_printarchive as mod
        self.mod = mod
        # <root> stands for OctoPrint's plugin data folder; ours is <root>/printarchive
        self.root = tempfile.mkdtemp()
        self.dir = os.path.join(self.root, "printarchive")
        self.plugin = mod.PrintArchivePlugin()
        self.plugin._settings = FakeSettings(snapshot_on_end=True, snapshot_retention_days=365)
        self.plugin._logger = logging.getLogger("test.printarchive")
        # Stand-ins with the same functions as the OctoPrint the tests run against
        v2 = octoprint_is_2()
        self.plugin._file_manager = self.files = (FakeFileManagerV2 if v2 else FakeFileManagerV1)(self.root)
        self.plugin._printer = self.printer = (FakePrinterV2 if v2 else FakePrinterV1)()
        self.plugin._plugin_manager = FakePluginManager()
        self.clock = Clock(1000000)
        self.plugin._clock = self.clock
        self.plugin._async = False
        self.plugin._open(self.dir)
        self.webcam = SimpleNamespace(
            config=SimpleNamespace(name="classic", canSnapshot=True),
            providerPlugin=SimpleNamespace(take_webcam_snapshot=lambda name: iter([JPEG[:50], JPEG[50:]])))

    def tearDown(self):
        self.plugin.on_shutdown()
        shutil.rmtree(self.root)

    def at(self, ts, event, **payload):
        self.clock.now = ts
        with mock.patch("octoprint.webcams.get_snapshot_webcam", return_value=self.webcam):
            self.plugin.on_event(event, payload)

    def start(self, ts=1000, path="Calibration/cube.gcode"):
        self.at(ts, "PrintStarted", name=path.rsplit("/", 1)[-1], path=path, origin="local",
                size=12345, owner="nate")

    def rows(self):
        return self.plugin._archive.list()[1]

    # --- loading ---

    def test_plugin_class_is_a_valid_octoprint_plugin(self):
        import octoprint.plugin as op
        for kind in (op.StartupPlugin, op.ShutdownPlugin, op.SettingsPlugin, op.AssetPlugin,
                     op.TemplatePlugin, op.EventHandlerPlugin, op.BlueprintPlugin):
            self.assertIsInstance(self.plugin, kind)
        self.mod.__plugin_load__()
        self.assertIn("octoprint.access.permissions", self.mod.__plugin_hooks__)
        perms = self.plugin.get_additional_permissions()
        self.assertEqual([p["key"] for p in perms], ["EDIT"])

    def test_web_files_exist(self):
        pkg = os.path.join(_ROOT, "octoprint_printarchive")
        for path in self.plugin.get_assets()["js"]:
            self.assertTrue(os.path.isfile(os.path.join(pkg, "static", path)), path)
        for name in ("printarchive_tab.jinja2", "printarchive_settings.jinja2"):
            self.assertTrue(os.path.isfile(os.path.join(pkg, "templates", name)), name)
        js = open(os.path.join(pkg, "static", "js", "printarchive.js")).read()
        self.assertIn('"#tab_plugin_printarchive"', js)
        self.assertIn("PLUGIN_PRINTARCHIVE_EDIT", js)
        self.assertIn('"#settings_plugin_printarchive"', js)
        # The problem list in the UI must match the one the server accepts.
        from octoprint_printarchive import archive
        for key, label in archive.PROBLEMS:
            self.assertIn('["{}", "{}"]'.format(key, label), js)

    # --- recording ---

    def test_finished_print_with_estimates_thumbnail_and_snapshot(self):
        self.start()
        self.at(2300, "PrintDone", name="cube.gcode", time=1250.4)
        p = self.rows()[0]
        self.assertEqual((p["name"], p["outcome"], p["progress"], p["owner"], p["size"]),
                         ("cube.gcode", "finished", 100, "nate", 12345))
        self.assertEqual((p["est_time"], p["est_filament_mm"], p["filament_used_mm"], p["print_time"]),
                         (1200.0, 2000.0, 2000.0, 1250.4))
        self.assertTrue(p["has_thumbnail"] and p["has_snapshot"])
        row = self.plugin._archive.get(p["id"])
        with open(os.path.join(self.dir, "thumbnails", row["thumbnail"]), "rb") as f:
            self.assertEqual(f.read(), PNG)
        with open(os.path.join(self.dir, "snapshots", row["snapshot"]), "rb") as f:
            self.assertEqual(f.read(), JPEG)

    def test_cancel_records_progress_and_ignores_following_failure(self):
        self.start()
        self.at(1500, "PrintCancelled", name="cube.gcode", progress=41, time=500.0)
        self.at(1505, "PrintFailed", name="cube.gcode", reason="cancelled", time=500.0)
        p = self.rows()[0]
        self.assertEqual((p["outcome"], p["progress"], p["filament_used_mm"], p["ended"]),
                         ("cancelled", 41, 820.0, 1500))

    def test_failure_reason_is_kept(self):
        self.start()
        self.at(1200, "PrintFailed", name="cube.gcode", reason="error", time=200.0)
        self.assertEqual((self.rows()[0]["outcome"], self.rows()[0]["detail"]), ("failed", "error"))

    def test_file_without_analysis_or_thumbnail(self):
        self.files.thumbnail = None
        self.start(path="other.gcode")
        self.at(1200, "PrintDone", name="other.gcode", time=200.0)
        p = self.rows()[0]
        self.assertEqual((p["est_time"], p["filament_used_mm"], p["has_thumbnail"]), (None, None, False))

    def upload(self, path, mtime, analysis=None, user="admin"):
        """A file uploaded at mtime; analysis None means OctoPrint hasn't analysed it yet."""
        meta = {"user": user}
        if analysis is not None:
            meta["analysis"] = analysis
        self.files.files[("local", path)] = meta
        disk = self.files.path_on_disk("local", path)
        os.makedirs(os.path.dirname(disk), exist_ok=True)
        with open(disk, "w") as f:
            f.write("G28\n")
        os.utime(disk, (mtime, mtime))

    ANALYSIS = {"estimatedPrintTime": 600.0, "filament": {"tool0": {"length": 1500.0}}}

    def test_estimate_added_when_analysis_finishes_after_the_start(self):
        """OctoPrint stops analysing a file when a print starts; the result comes later."""
        self.upload("cup.gcode", mtime=995)
        # a slicer's "upload and print": OctoPrint names no owner or user
        self.at(1000, "PrintStarted", name="cup.gcode", path="cup.gcode", origin="local")
        self.assertEqual(self.rows()[0]["est_time"], None)
        self.at(1100, "PrintDone", name="cup.gcode", time=100.0)
        self.at(1160, "MetadataAnalysisFinished", name="cup.gcode", path="cup.gcode",
                origin="local", result=self.ANALYSIS)
        p = self.rows()[0]
        self.assertEqual((p["est_time"], p["est_filament_mm"], p["filament_used_mm"]),
                         (600.0, 1500.0, 1500.0))
        self.assertEqual((p["owner"], p["uploader"]), (None, "admin"))

    def test_estimate_is_not_added_to_prints_of_an_earlier_version_of_the_file(self):
        self.upload("cup.gcode", mtime=995)
        self.at(1000, "PrintStarted", name="cup.gcode", path="cup.gcode", origin="local")
        self.at(1100, "PrintDone", name="cup.gcode", time=100.0)
        self.upload("cup.gcode", mtime=1500)  # sliced again and uploaded under the same name
        self.at(1560, "MetadataAnalysisFinished", name="cup.gcode", path="cup.gcode",
                origin="local", result=self.ANALYSIS)
        self.assertEqual(self.rows()[0]["est_time"], None)

    def test_estimates_finished_while_octoprint_was_off_are_added_at_startup(self):
        self.upload("cup.gcode", mtime=995)
        self.at(1000, "PrintStarted", name="cup.gcode", path="cup.gcode", origin="local")
        self.at(1100, "PrintDone", name="cup.gcode", time=100.0)
        self.plugin.on_shutdown()
        self.files.files[("local", "cup.gcode")]["analysis"] = self.ANALYSIS
        self.plugin._open(self.dir)
        self.assertEqual(self.rows()[0]["est_time"], 600.0)

    def test_uploader_of_earlier_prints_is_added_at_startup_if_the_file_is_unchanged(self):
        self.upload("cup.gcode", mtime=995, analysis=self.ANALYSIS)
        self.upload("old.gcode", mtime=1500, analysis=self.ANALYSIS)  # replaced after its print
        for ts, path in ((1000, "cup.gcode"), (1100, "old.gcode")):
            self.at(ts, "PrintStarted", name=path, path=path, origin="local")
            self.at(ts + 50, "PrintDone", name=path, time=50.0)
        self.plugin._archive._exec("UPDATE prints SET uploader = NULL")  # recorded by 0.1.0
        self.plugin.on_shutdown()
        self.plugin._open(self.dir)
        self.assertEqual({p["name"]: p["uploader"] for p in self.rows()},
                         {"cup.gcode": "admin", "old.gcode": None})

    def test_unsupported_thumbnail_type_is_not_kept(self):
        self.files.thumbnail = (SimpleNamespace(mime="image/svg+xml"), b"<svg/>")
        self.start()
        self.assertFalse(self.rows()[0]["has_thumbnail"])

    def test_no_webcam_or_bad_image_means_no_snapshot(self):
        self.start()
        self.webcam = None
        self.at(1200, "PrintDone", time=200.0)
        self.assertFalse(self.rows()[0]["has_snapshot"])
        self.start(ts=3000)
        self.webcam = SimpleNamespace(
            config=SimpleNamespace(name="c", canSnapshot=True),
            providerPlugin=SimpleNamespace(take_webcam_snapshot=lambda n: iter([b"<html>"])))
        self.at(3200, "PrintDone", time=200.0)
        self.assertFalse(self.rows()[0]["has_snapshot"])

    def test_snapshot_setting_off(self):
        self.plugin._settings.values["snapshot_on_end"] = False
        self.start()
        self.at(1200, "PrintDone", time=200.0)
        self.assertFalse(self.rows()[0]["has_snapshot"])

    def test_old_snapshots_are_removed_but_prints_kept(self):
        self.start()
        self.at(1200, "PrintDone", time=200.0)
        self.plugin._settings.values["snapshot_retention_days"] = 1
        self.clock.now = 1200 + 2 * 86400
        self.plugin._cleanup()
        p = self.rows()[0]
        self.assertFalse(p["has_snapshot"])
        self.assertEqual(os.listdir(os.path.join(self.dir, "snapshots")), [])

    # --- endpoints ---

    def _client(self):
        import flask
        app = flask.Flask(__name__)
        p = self.plugin
        app.add_url_rule("/prints", "list", p.api_list)
        app.add_url_rule("/prints/<int:print_id>", "get", p.api_get, methods=["GET"])
        app.add_url_rule("/prints/<int:print_id>", "update", p.api_update, methods=["POST"])
        app.add_url_rule("/prints/<int:print_id>", "delete", p.api_delete, methods=["DELETE"])
        app.add_url_rule("/prints/<int:print_id>/thumbnail", "thumb", p.api_thumbnail)
        app.add_url_rule("/prints/<int:print_id>/snapshot", "snap", p.api_snapshot)
        app.add_url_rule("/prints/<int:print_id>/load", "load", p.api_load, methods=["POST"])
        app.add_url_rule("/summary", "summary", p.api_summary)
        app.add_url_rule("/stats", "stats", p.api_stats)
        app.add_url_rule("/import", "sources", p.api_import_sources, methods=["GET"])
        app.add_url_rule("/import", "import", p.api_import, methods=["POST"])
        app.add_url_rule("/export.csv", "export", p.api_export)
        # Keep the app: with Flask 2.2 (Python 3.7) a response only holds a weak reference to it.
        self.app = app
        return app.test_client()

    def _perms(self, view=True, edit=True):
        from octoprint.access.permissions import Permissions
        patches = [mock.patch.object(type(Permissions.FILES_LIST), "can", return_value=view),
                   mock.patch.object(self.plugin, "_edit_permission",
                                     return_value=SimpleNamespace(can=lambda: edit))]

        class Both(object):
            def __enter__(self_):
                for p in patches:
                    p.__enter__()

            def __exit__(self_, *exc):
                for p in reversed(patches):
                    p.__exit__(*exc)
        return Both()

    def finished(self):
        self.start()
        self.at(2300, "PrintDone", name="cube.gcode", time=1250.0)
        return self.rows()[0]["id"]

    def test_list_get_and_images(self):
        pid = self.finished()
        with self._perms():
            c = self._client()
            data = c.get("/prints?limit=10").get_json()
            self.assertEqual((data["total"], data["prints"][0]["id"]), (1, pid))
            one = c.get("/prints/{}".format(pid)).get_json()
            self.assertTrue(one["file_exists"])
            r = c.get("/prints/{}/thumbnail".format(pid))
            self.assertEqual((r.status_code, r.mimetype, r.data), (200, "image/png", PNG))
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            r.close()
            r = c.get("/prints/{}/snapshot".format(pid))
            self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"))
            r.close()
            self.assertEqual(c.get("/prints/999").status_code, 404)
            self.assertEqual(c.get("/prints/999/thumbnail").status_code, 404)

    def test_viewing_needs_permission(self):
        self.finished()
        with self._perms(view=False):
            self.assertEqual(self._client().get("/prints").status_code, 403)

    def test_note_and_delete_need_edit_permission(self):
        pid = self.finished()
        with self._perms(edit=False):
            c = self._client()
            self.assertEqual(c.post("/prints/{}".format(pid), json={"note": "x"}).status_code, 403)
            self.assertEqual(c.delete("/prints/{}".format(pid)).status_code, 403)

    def test_edit_is_denied_if_permission_is_not_registered(self):
        pid = self.finished()
        with self._perms(), mock.patch.object(self.plugin, "_edit_permission", return_value=None):
            self.assertEqual(self._client().delete("/prints/{}".format(pid)).status_code, 403)

    def test_unregistered_permission_placeholder_is_not_accepted(self):
        # OctoPrint returns an allow-everyone placeholder for unknown plugin permissions.
        self.assertIsNone(self.plugin._edit_permission())

    def test_note_is_saved_and_validated(self):
        pid = self.finished()
        with self._perms():
            c = self._client()
            self.assertEqual(c.post("/prints/{}".format(pid), json={"note": "good"}).status_code, 200)
            self.assertEqual(self.plugin._archive.get(pid)["note"], "good")
            self.assertEqual(c.post("/prints/{}".format(pid), json={"note": 5}).status_code, 400)
            self.assertEqual(c.post("/prints/{}".format(pid), json={"note": "x" * 2001}).status_code, 400)
            self.assertEqual(c.post("/prints/999", json={"note": "x"}).status_code, 404)

    def test_delete_removes_images_but_not_a_running_print(self):
        pid = self.finished()
        with self._perms():
            c = self._client()
            self.assertEqual(c.delete("/prints/{}".format(pid)).status_code, 200)
            self.assertEqual(os.listdir(os.path.join(self.dir, "thumbnails")), [])
            self.assertEqual(os.listdir(os.path.join(self.dir, "snapshots")), [])
            self.start(ts=5000)
            running = self.rows()[0]["id"]
            self.assertEqual(c.delete("/prints/{}".format(running)).status_code, 409)

    def test_load_selects_the_file_without_printing(self):
        pid = self.finished()
        from octoprint.access.permissions import Permissions
        with self._perms(), mock.patch.object(type(Permissions.FILES_SELECT), "can", return_value=True):
            c = self._client()
            self.assertEqual(c.post("/prints/{}/load".format(pid)).status_code, 200)
            self.assertEqual(self.printer.jobs[0][1], False, "must not start printing")
            self.printer.ready = False
            self.assertEqual(c.post("/prints/{}/load".format(pid)).status_code, 409)
            self.printer.ready = True
            del self.files.files[("local", "Calibration/cube.gcode")]
            self.assertEqual(c.post("/prints/{}/load".format(pid)).status_code, 409)

    def test_summary_and_csv(self):
        self.finished()
        self.start(ts=3000)
        self.at(3500, "PrintCancelled", progress=50, time=500.0)
        self.clock.now = 4000
        with self._perms():
            c = self._client()
            s = c.get("/summary").get_json()["all_time"]
            self.assertEqual((s["prints"], s["finished"], s["success_rate"]), (2, 1, 50))
            self.assertEqual(s["filament_m"], 3.0)
            r = c.get("/export.csv")
            lines = r.get_data(as_text=True).strip().split("\r\n")
            self.assertTrue(lines[0].startswith("started,ended,file,path,result"))
            self.assertIn(",finished,,100,1250,0:20:50,1200,2000.0,2000.0,,,,,,nate,", lines[1])
            self.assertIn(",cancelled,,50,500,0:08:20,1200,1000.0,2000.0,,,,,,nate,", lines[2])


    # --- matches the installed OctoPrint ---

    def test_stand_ins_only_have_functions_real_octoprint_has(self):
        """So a function missing in some OctoPrint version can't hide behind a stand-in."""
        from octoprint.filemanager import FileManager
        from octoprint.printer.standard import Printer
        for fake, real in ((type(self.files), FileManager), (type(self.printer), Printer)):
            for name in dir(fake):
                if not name.startswith("_") and callable(getattr(fake, name)):
                    self.assertTrue(hasattr(real, name), "{}.{} is not in this OctoPrint".format(
                        real.__name__, name))

    def test_octoprint_1_thumbnail_from_thumbnail_plugin(self):
        self.plugin._file_manager = self.files = FakeFileManagerV1(self.root)
        self.start()
        p = self.rows()[0]
        self.assertTrue(p["has_thumbnail"])
        row = self.plugin._archive.get(p["id"])
        self.assertEqual((row["thumbnail_mime"], row["thumbnail"].endswith(".png")), ("image/png", True))

    def test_octoprint_1_thumbnail_next_to_the_file(self):
        self.plugin._file_manager = self.files = FakeFileManagerV1(self.root)
        png = os.path.join(self.files.uploads, "Calibration", "cube.png")
        os.makedirs(os.path.dirname(png))
        with open(png, "wb") as f:
            f.write(PNG)
        meta = {"thumbnail": "plugin/x/thumbnail/Calibration/cube.png", "thumbnail_src": "missingplugin"}
        self.assertEqual(self.plugin._read_plugin_thumbnail("Calibration/cube.gcode", meta), (PNG, "image/png"))

    def test_octoprint_1_thumbnail_never_reads_outside_its_folder(self):
        self.plugin._file_manager = self.files = FakeFileManagerV1(self.root)
        secret = os.path.join(self.root, "secret.png")
        with open(secret, "wb") as f:
            f.write(PNG)
        for meta, path in (({"thumbnail": "x", "thumbnail_src": "prusaslicerthumbnails"}, "../../secret.gcode"),
                           ({"thumbnail": "x", "thumbnail_src": ".."}, "secret.gcode"),
                           ({"thumbnail": "x", "thumbnail_src": "../prusaslicerthumbnails"}, "secret.gcode")):
            self.assertIsNone(self.plugin._read_plugin_thumbnail(path, meta), (meta, path))

    def test_octoprint_1_load_file_uses_select_file(self):
        self.plugin._file_manager = self.files = FakeFileManagerV1(self.root)
        self.plugin._printer = self.printer = FakePrinterV1()
        pid = self.finished()
        from octoprint.access.permissions import Permissions
        with self._perms(), mock.patch.object(type(Permissions.FILES_SELECT), "can", return_value=True):
            self.assertEqual(self._client().post("/prints/{}/load".format(pid)).status_code, 200)
        self.assertEqual(self.printer.jobs, [(("select", "Calibration/cube.gcode", False), False)])

    # --- 0.2.0 ---

    def test_spool_from_spoolman_gives_weight_and_cost(self):
        self.plugin._settings.values["record_spool"] = True
        self.plugin._plugin_manager = FakePluginManager({"Spoolman": fake_spoolman()})
        self.finished()
        p = self.rows()[0]
        self.assertEqual(p["spool"]["name"], "#3 Galaxy Black")
        # 2000 mm of 1.75 mm PLA = 5.96 g -> 0.12 at 20/kg
        self.assertEqual((p["filament_g"], p["cost"]), (6.0, 0.12))

    def test_spool_from_spoolmanager_and_broken_plugins(self):
        self.plugin._settings.values["record_spool"] = True
        manager = SimpleNamespace(api_getSelectedSpoolInformations=lambda: [
            {"spoolName": "White PETG", "material": "PETG", "cost": 25, "weight": 1000,
             "density": 1.27, "diameter": 1.75}])
        self.plugin._plugin_manager = FakePluginManager({"SpoolManager": manager})
        self.finished()
        self.assertEqual(self.rows()[0]["spool"]["name"], "White PETG")

        def boom():
            raise RuntimeError("server down")
        broken = SimpleNamespace(_settings=FakeSettings(selectedSpoolIds={"0": {"spoolId": 1}}),
                                 getSpoolmanConnector=boom)
        self.plugin._plugin_manager = FakePluginManager({"Spoolman": broken})
        self.start(ts=9000)
        self.assertIsNone(self.rows()[0]["spool"], "a failing spool plugin doesn't stop recording")

    def test_no_spool_plugin_or_setting_off(self):
        self.plugin._settings.values["record_spool"] = False
        self.plugin._plugin_manager = FakePluginManager({"Spoolman": fake_spoolman()})
        self.finished()
        self.assertIsNone(self.rows()[0]["spool"])

    def test_problem_is_saved_and_validated(self):
        pid = self.finished()
        with self._perms():
            c = self._client()
            self.assertEqual(c.post("/prints/{}".format(pid), json={"problem": "warping"}).status_code, 200)
            self.assertEqual(self.plugin._archive.get(pid)["problem"], "warping")
            self.assertEqual(c.post("/prints/{}".format(pid), json={"problem": "nope"}).status_code, 400)
            self.assertEqual(c.post("/prints/{}".format(pid), json={}).status_code, 400)
            self.assertEqual(c.post("/prints/{}".format(pid), json={"problem": None}).status_code, 200)
            self.assertIsNone(self.plugin._archive.get(pid)["problem"])
            self.assertEqual(c.get("/prints?problem=warping").get_json()["total"], 0)

    def test_stats_endpoint(self):
        self.finished()
        self.clock.now = 4000
        with self._perms():
            data = self._client().get("/stats?months=2").get_json()
        self.assertEqual(len(data["months"]), 2)
        self.assertEqual(sum(m["finished"] for m in data["months"]), 1)
        self.assertEqual(data["problem_labels"]["warping"], "Warping")

    def _import_perm(self, allowed=True):
        from octoprint.access.permissions import Permissions
        return mock.patch.object(type(Permissions.SETTINGS), "can", return_value=allowed)

    def test_import_from_printjobhistory_with_images(self):
        sys.path.insert(0, os.path.dirname(__file__))
        from test_import_spools import make_printjobhistory
        # Other plugins' data sits next to ours: <data>/PrintJobHistory, <data>/printarchive
        root = tempfile.mkdtemp()
        try:
            make_printjobhistory(root)
            self.plugin.on_shutdown()
            self.plugin._open(os.path.join(root, "printarchive"))
            with self._perms(), self._import_perm():
                c = self._client()
                sources = c.get("/import").get_json()["sources"]
                self.assertEqual([s["id"] for s in sources], ["printjobhistory"])
                r = c.post("/import", json={"source": "printjobhistory"}).get_json()
                self.assertEqual((r["added"], r["skipped"]), (2, 0))
                r = c.post("/import", json={"source": "printjobhistory"}).get_json()
                self.assertEqual((r["added"], r["skipped"]), (0, 2))
                self.assertEqual(c.post("/import", json={"source": "../etc"}).status_code, 400)
                cube = [p for p in self.rows() if p["name"] == "cube.gcode"][0]
                self.assertTrue(cube["has_snapshot"] and cube["has_thumbnail"] and cube["imported"])
                r = c.get("/prints/{}/thumbnail".format(cube["id"]))
                self.assertEqual(r.mimetype, "image/png")
                r.close()
        finally:
            self.plugin.on_shutdown()
            shutil.rmtree(root)

    def test_import_needs_settings_permission(self):
        with self._perms(), self._import_perm(False):
            c = self._client()
            self.assertEqual(c.get("/import").status_code, 403)
            self.assertEqual(c.post("/import", json={"source": "printhistory"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
