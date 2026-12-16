# coding=utf-8
from __future__ import absolute_import

__author__ = "Nate Henjes"
__license__ = "GNU Affero General Public License http://www.gnu.org/licenses/agpl.html"
__copyright__ = "Copyright (C) 2026 Nate Henjes - Released under terms of the AGPLv3 License"

import datetime
import os
import threading
import time
from collections.abc import Mapping

import octoprint.plugin

from . import archive as ar
from . import importers, spools

THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024
SNAPSHOT_MAX_BYTES = 8 * 1024 * 1024
CLEANUP_SECONDS = 6 * 3600
DAY = 86400

# A cancelled print can be followed by a PrintFailed event for the same print.
CANCEL_FAIL_WINDOW = 30

_END_EVENTS = {
    "PrintDone": ar.OUTCOME_FINISHED,
    "PrintCancelled": ar.OUTCOME_CANCELLED,
    "PrintFailed": ar.OUTCOME_FAILED,
}


class PrintArchivePlugin(octoprint.plugin.StartupPlugin,
                         octoprint.plugin.ShutdownPlugin,
                         octoprint.plugin.SettingsPlugin,
                         octoprint.plugin.AssetPlugin,
                         octoprint.plugin.TemplatePlugin,
                         octoprint.plugin.EventHandlerPlugin,
                         octoprint.plugin.BlueprintPlugin):

    def __init__(self):
        self._archive = None
        self._folder = None
        self._timer = None
        self._current = None
        self._last_cancel = None  # (print_id, time)
        self._clock = time.time
        self._async = True  # tests run background work inline
        self._import_lock = threading.Lock()

    # ---- lifecycle ----

    def get_settings_defaults(self):
        return dict(snapshot_on_end=True, snapshot_retention_days=ar.RETENTION_DEFAULT,
                    record_spool=True, currency="")

    def get_settings_version(self):
        return 1

    def on_settings_migrate(self, target, current=None):
        pass

    def on_after_startup(self):
        self._open(self.get_plugin_data_folder())
        from octoprint.util import RepeatedTimer
        self._timer = RepeatedTimer(CLEANUP_SECONDS, self._cleanup, daemon=True, run_first=True)
        self._timer.start()

    def _open(self, folder):
        """Open the archive in folder and recover from an unclean stop. Separate for tests."""
        self._folder = folder
        for sub in ("thumbnails", "snapshots"):
            os.makedirs(os.path.join(folder, sub), exist_ok=True)
        self._archive = ar.Archive(os.path.join(folder, "archive.sqlite3"))
        self._logger.info("Print archive at {}".format(folder))
        closed = self._archive.close_open()
        if closed:
            self._logger.info("Marked {} print(s) left open by a restart as interrupted".format(closed))
        self._background(self._backfill_estimates, None, "printarchive-estimates")

    def on_shutdown(self):
        if self._timer:
            self._timer.cancel()
        if self._archive:
            self._archive.close()
            self._archive = None

    def _image_path(self, kind, filename):
        # File names are generated here ("<id>.<ext>"), never taken from a request.
        return os.path.join(self._folder, kind, os.path.basename(filename))

    def _cleanup(self):
        try:
            days = ar.clamp_retention(self._settings.get(["snapshot_retention_days"]))
            for print_id, filename in self._archive.expired_snapshots(self._clock() - days * DAY):
                self._remove_file("snapshots", filename)
                self._archive.set_snapshot(print_id, None)
        except Exception:
            self._logger.exception("Could not remove old snapshots")

    def _remove_file(self, kind, filename):
        try:
            os.remove(self._image_path(kind, filename))
        except FileNotFoundError:
            pass

    # ---- recording prints ----

    def on_event(self, event, payload):
        if self._archive is None:
            return
        payload = payload or {}
        now = self._clock()
        try:
            if event == "PrintStarted":
                self._start(payload, now)
            elif event in _END_EVENTS:
                self._end(event, payload, now)
            elif event == "MetadataAnalysisFinished":
                self._fill_estimates(payload.get("origin"), payload.get("path"),
                                     {"analysis": payload.get("result")})
        except Exception:
            self._logger.exception("Could not record {} in the print archive".format(event))

    def _start(self, payload, now):
        if self._current is not None:
            self._archive.finish(self._current, now, ar.OUTCOME_INTERRUPTED)
        origin, path = payload.get("origin"), payload.get("path")
        metadata = None
        try:
            metadata = self._file_manager.get_metadata(origin, path)
        except Exception:
            self._logger.debug("No metadata for {}:{}".format(origin, path), exc_info=True)
        est_time, est_filament = ar.estimates_from_metadata(metadata)
        size = payload.get("size")
        self._current = self._archive.start(
            now, payload.get("name"), path, origin,
            size=size if isinstance(size, int) else None,
            owner=payload.get("owner") or payload.get("user"),
            est_time=est_time, est_filament_mm=est_filament,
            uploader=_uploader(metadata))
        self._copy_thumbnail(self._current, origin, path, metadata)
        if self._settings.get(["record_spool"]):
            self._background(self._record_spool, self._current, "printarchive-spool")

    def _file_changed(self, origin, path):
        """When the file was last changed, or None if that can't be told."""
        if origin != "local" or not path:
            return None
        try:
            return os.path.getmtime(self._file_manager.path_on_disk(origin, path))
        except Exception:
            return None  # file gone: can't tell whether archived prints used this version

    def _fill_estimates(self, origin, path, metadata):
        """Give prints of this file the slicer estimate if they started without one."""
        est_time, est_filament = ar.estimates_from_metadata(metadata)
        if self._archive is None or (est_time is None and est_filament is None):
            return 0
        changed = self._file_changed(origin, path)
        if changed is None:
            return 0
        return self._archive.fill_estimates(origin, path, est_time, est_filament, changed)

    def _backfill_estimates(self, _=None):
        """At startup, add estimates that finished after their print started, and the
        uploader for prints recorded before it was kept."""
        estimates = uploaders = 0
        for origin, path in self._archive.files_missing_details():
            try:
                metadata = self._file_manager.get_metadata(origin, path)
            except Exception:
                continue
            estimates += self._fill_estimates(origin, path, metadata)
            changed = self._file_changed(origin, path)
            if changed is not None:
                uploaders += self._archive.fill_uploader(origin, path, _uploader(metadata), changed)
        if estimates or uploaders:
            self._logger.info("Added the slicer estimate to {} and the uploader to {} earlier"
                              " print(s)".format(estimates, uploaders))

    def _background(self, fn, arg, name):
        if self._async:
            threading.Thread(target=fn, args=(arg,), name=name, daemon=True).start()
        else:
            fn(arg)

    def _plugin(self, identifier):
        info = self._plugin_manager.get_plugin_info(identifier, require_enabled=True)
        return getattr(info, "implementation", None) if info else None

    def _current_spool(self):
        """The spool selected for the first tool in Spoolman or SpoolManager, or None."""
        spoolman = self._plugin("Spoolman")
        if spoolman is not None:
            selected = (spoolman._settings.get(["selectedSpoolIds"]) or {}).get("0") or {}
            spool_id = selected.get("spoolId")
            if spool_id is not None:
                result = spoolman.getSpoolmanConnector().handleGetSpoolsAvailable() or {}
                for spool in ((result.get("data") or {}).get("spools") or []):
                    if str(spool.get("id")) == str(spool_id):
                        return spools.from_spoolman(spool)
        manager = self._plugin("SpoolManager")
        if manager is not None:
            selected = manager.api_getSelectedSpoolInformations() or []
            if selected and selected[0]:
                return spools.from_spoolmanager(selected[0])
        return None

    def _record_spool(self, print_id):
        try:
            spool = self._current_spool()
            if spool and self._archive is not None:
                self._archive.set_spool(print_id, spool)
        except Exception:
            self._logger.info("Could not read the selected spool", exc_info=True)

    def _copy_thumbnail(self, print_id, origin, path, metadata=None):
        """Keep the file's thumbnail, so it still shows after the file is deleted."""
        try:
            if hasattr(self._file_manager, "read_thumbnail"):  # OctoPrint 2.0+
                image = self._read_thumbnail(origin, path)
            else:  # OctoPrint 1.x: thumbnails come from a plugin such as Slicer Thumbnails
                image = self._read_plugin_thumbnail(path, metadata)
            if not image:
                return
            data, mime = image
            ext = ar.IMAGE_TYPES.get(mime)
            if not ext or len(data) > THUMBNAIL_MAX_BYTES:
                return
            filename = "{}.{}".format(print_id, ext)
            with open(self._image_path("thumbnails", filename), "wb") as f:
                f.write(data)
            self._archive.set_thumbnail(print_id, filename, mime)
        except Exception:
            self._logger.debug("Could not copy thumbnail for {}".format(path), exc_info=True)

    def _read_thumbnail(self, origin, path):
        if not self._file_manager.has_thumbnail(origin, path):
            return None
        result = self._file_manager.read_thumbnail(origin, path)
        if not result:
            return None
        info, handle = result
        with handle:
            data = handle.read(THUMBNAIL_MAX_BYTES + 1)
        return data, getattr(info, "mime", None)

    def _read_plugin_thumbnail(self, path, metadata):
        """On OctoPrint 1.x, thumbnail plugins store a PNG named after the file, either in
        their own data folder or next to the file, and record themselves as thumbnail_src."""
        metadata = metadata or {}
        source = metadata.get("thumbnail_src")
        if not metadata.get("thumbnail") or not path:
            return None
        png = os.path.splitext(path)[0] + ".png"
        candidates = []
        if source and source.replace("_", "").isalnum():
            folder = os.path.join(self._data_root(), source)
            candidates.append((folder, os.path.join(folder, png)))
        try:
            uploads = self._file_manager.path_on_disk("local", "")
            candidates.append((uploads, self._file_manager.path_on_disk("local", png)))
        except Exception:
            pass
        for folder, candidate in candidates:
            real_folder = os.path.realpath(folder)
            real = os.path.realpath(candidate)
            if not real.startswith(real_folder + os.sep):  # never read outside that folder
                continue
            image = importers.read_image(real)
            if image:
                return image
        return None

    def _end(self, event, payload, now):
        outcome = _END_EVENTS[event]
        if self._current is None:
            return
        if outcome == ar.OUTCOME_FAILED and self._last_cancel \
                and self._last_cancel[0] == self._current \
                and now - self._last_cancel[1] <= CANCEL_FAIL_WINDOW:
            return
        progress = payload.get("progress")
        progress = int(progress) if isinstance(progress, (int, float)) else None
        if outcome == ar.OUTCOME_FINISHED:
            progress = 100
        detail = None
        if outcome == ar.OUTCOME_FAILED and payload.get("reason"):
            detail = str(payload.get("reason"))[:200]
        print_time = payload.get("time")
        print_time = float(print_time) if isinstance(print_time, (int, float)) else None
        print_id = self._current
        self._archive.finish(print_id, now, outcome, detail, progress, print_time)
        if outcome == ar.OUTCOME_CANCELLED:
            self._last_cancel = (print_id, now)
        self._current = None
        if self._settings.get(["snapshot_on_end"]):
            self._background(self._take_snapshot, print_id, "printarchive-snapshot")

    def _take_snapshot(self, print_id):
        """Save one webcam frame for this print, if a webcam that can take snapshots is set up."""
        try:
            from octoprint.webcams import get_snapshot_webcam
            webcam = get_snapshot_webcam()
            if webcam is None or not getattr(webcam.config, "canSnapshot", False):
                return
            data = bytearray()
            for chunk in webcam.providerPlugin.take_webcam_snapshot(webcam.config.name):
                if chunk:
                    data.extend(chunk)
                    if len(data) > SNAPSHOT_MAX_BYTES:
                        self._logger.warning("Webcam snapshot too large, not saved")
                        return
            if not data.startswith(b"\xff\xd8"):
                self._logger.warning("Webcam snapshot is not a JPEG image, not saved")
                return
            filename = "{}.jpg".format(print_id)
            with open(self._image_path("snapshots", filename), "wb") as f:
                f.write(data)
            if self._archive is not None:
                self._archive.set_snapshot(print_id, filename)
        except Exception:
            self._logger.info("Could not take a webcam snapshot for the print archive", exc_info=True)

    # ---- permissions ----

    def get_additional_permissions(self):
        from octoprint.access import ADMIN_GROUP, USER_GROUP
        return [dict(
            key="EDIT", name="Edit print archive",
            description="Allows adding notes to archived prints and deleting them.",
            default_groups=[USER_GROUP, ADMIN_GROUP], roles=["edit"],
        )]

    def _require(self, permission):
        import flask
        if not permission.can():
            flask.abort(403)
        if self._archive is None:
            flask.abort(503, description="The print archive is still starting up")

    def _can_view(self):
        from octoprint.access.permissions import Permissions
        self._require(Permissions.FILES_LIST)

    def _edit_permission(self):
        """The plugin's own EDIT permission, registered through get_additional_permissions."""
        from octoprint.access.permissions import OctoPrintPermission, Permissions
        permission = getattr(Permissions, "PLUGIN_PRINTARCHIVE_EDIT", None)
        # If it isn't registered, OctoPrint returns a placeholder whose check raises
        # instead of answering. Only accept the real, registered permission.
        return permission if isinstance(permission, OctoPrintPermission) else None

    def _can_edit(self):
        import flask
        permission = self._edit_permission()
        if permission is None:  # not registered: deny rather than fail open
            flask.abort(403)
        self._require(permission)

    def _get_or_404(self, print_id):
        import flask
        row = self._archive.get(print_id)
        if row is None:
            flask.abort(404)
        return row

    # ---- API: /plugin/printarchive/... ----

    def is_blueprint_csrf_protected(self):
        return True

    @octoprint.plugin.BlueprintPlugin.route("/prints", methods=["GET"])
    def api_list(self):
        import flask
        self._can_view()
        args = flask.request.args
        total, prints = self._archive.list(
            limit=args.get("limit"), offset=args.get("offset"),
            outcome=args.get("outcome") or None, query=(args.get("q") or "").strip() or None,
            problem=args.get("problem") or None)
        return flask.jsonify(total=total, prints=prints)

    @octoprint.plugin.BlueprintPlugin.route("/prints/<int:print_id>", methods=["GET"])
    def api_get(self, print_id):
        import flask
        self._can_view()
        row = self._get_or_404(print_id)
        result = ar.to_public([row[c] for c in ar._COLUMNS])
        result["file_exists"] = self._file_exists(row)
        return flask.jsonify(result)

    @octoprint.plugin.BlueprintPlugin.route("/prints/<int:print_id>", methods=["POST"])
    def api_update(self, print_id):
        import flask
        self._can_edit()
        data = flask.request.get_json(silent=True)
        if not isinstance(data, dict) or not ("note" in data or "problem" in data):
            flask.abort(400, description="send note and/or problem")
        note, problem = data.get("note"), data.get("problem")
        if "note" in data:
            if not isinstance(note, str):
                flask.abort(400, description="note must be text")
            if len(note) > ar.NOTE_MAX:
                flask.abort(400, description="note is longer than {} characters".format(ar.NOTE_MAX))
        if "problem" in data and problem is not None and problem not in ar.PROBLEM_KEYS:
            flask.abort(400, description="unknown problem")
        self._get_or_404(print_id)
        if "note" in data:
            self._archive.set_note(print_id, note)
        if "problem" in data:
            self._archive.set_problem(print_id, problem)
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/prints/<int:print_id>", methods=["DELETE"])
    def api_delete(self, print_id):
        import flask
        self._can_edit()
        if print_id == self._current:
            flask.abort(409, description="This print is still running")
        files = self._archive.delete(print_id)
        if files is None:
            flask.abort(404)
        for kind, filename in files:
            self._remove_file(kind, filename)
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/prints/<int:print_id>/thumbnail", methods=["GET"])
    def api_thumbnail(self, print_id):
        self._can_view()
        row = self._get_or_404(print_id)
        return self._send_image("thumbnails", row["thumbnail"], row["thumbnail_mime"])

    @octoprint.plugin.BlueprintPlugin.route("/prints/<int:print_id>/snapshot", methods=["GET"])
    def api_snapshot(self, print_id):
        self._can_view()
        row = self._get_or_404(print_id)
        return self._send_image("snapshots", row["snapshot"], "image/jpeg")

    def _send_image(self, kind, filename, mime):
        import flask
        if not filename or mime not in ar.IMAGE_TYPES:
            flask.abort(404)
        path = self._image_path(kind, filename)
        if not os.path.isfile(path):
            flask.abort(404)
        response = flask.send_file(path, mimetype=mime, max_age=3600)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, max-age=3600"
        return response

    def _file_exists(self, row):
        try:
            return bool(row["path"]) and self._file_manager.file_exists(row["origin"], row["path"])
        except Exception:
            return False

    @octoprint.plugin.BlueprintPlugin.route("/prints/<int:print_id>/load", methods=["POST"])
    def api_load(self, print_id):
        """Select an archived print's file again, ready to print. Does not start printing."""
        import flask
        from octoprint.access.permissions import Permissions
        self._require(Permissions.FILES_SELECT)
        row = self._get_or_404(print_id)
        if not self._file_exists(row):
            flask.abort(409, description="The file no longer exists")
        if not self._printer.is_ready():
            flask.abort(409, description="The printer is not ready (disconnected or busy)")
        try:
            import flask_login
            user = flask_login.current_user.get_name()
        except Exception:
            user = None
        if hasattr(self._file_manager, "create_job"):  # OctoPrint 2.0+
            job = self._file_manager.create_job(row["origin"], row["path"], owner=user)
            self._printer.set_job(job, print_after_select=False, user=user)
        else:  # OctoPrint 1.x
            self._printer.select_file(row["path"], row["origin"] != "local",
                                      printAfterSelect=False, user=user)
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/summary", methods=["GET"])
    def api_summary(self):
        import flask
        self._can_view()
        prints = self._archive.all_public()
        since = self._clock() - 30 * DAY
        return flask.jsonify(all_time=ar.summarize(prints),
                             last_30_days=ar.summarize([p for p in prints if p["started"] >= since]),
                             currency=self._currency())

    def _currency(self):
        return (self._settings.get(["currency"]) or "")[:8]

    @octoprint.plugin.BlueprintPlugin.route("/stats", methods=["GET"])
    def api_stats(self):
        import flask
        self._can_view()
        result = ar.statistics(self._archive.all_public(), self._clock(),
                               flask.request.args.get("months"))
        result["problem_labels"] = dict(ar.PROBLEMS)
        result["currency"] = self._currency()
        return flask.jsonify(result)

    def _data_root(self):
        # Other plugins keep their data next to ours, in OctoPrint's plugin data folder.
        return os.path.dirname(os.path.normpath(self._folder))

    def _can_import(self):
        from octoprint.access.permissions import Permissions
        self._require(Permissions.SETTINGS)

    @octoprint.plugin.BlueprintPlugin.route("/import", methods=["GET"])
    def api_import_sources(self):
        import flask
        self._can_import()
        return flask.jsonify(sources=importers.detect(self._data_root()))

    @octoprint.plugin.BlueprintPlugin.route("/import", methods=["POST"])
    def api_import(self):
        import flask
        self._can_import()
        data = flask.request.get_json(silent=True) or {}
        source = data.get("source")
        if source not in importers.SOURCES:
            flask.abort(400, description="unknown source")
        if not self._import_lock.acquire(False):
            flask.abort(409, description="An import is already running")
        try:
            try:
                records = importers.read(source, self._data_root())
            except Exception:
                self._logger.exception("Could not read {} for import".format(source))
                flask.abort(422, description="Could not read that plugin's history")
            added = skipped = 0
            for record, images in records:
                print_id = self._archive.import_print(record)
                if print_id is None:
                    skipped += 1
                    continue
                added += 1
                self._import_images(print_id, images)
        finally:
            self._import_lock.release()
        self._logger.info("Imported {} print(s) from {} ({} already imported)".format(
            added, source, skipped))
        return flask.jsonify(added=added, skipped=skipped)

    def _import_images(self, print_id, images):
        for kind, column in (("thumbnail", "thumbnails"), ("snapshot", "snapshots")):
            path = images.get(kind)
            image = path and importers.read_image(path)
            if not image:
                continue
            data, mime = image
            if kind == "snapshot" and mime != "image/jpeg":
                continue
            filename = "{}.{}".format(print_id, ar.IMAGE_TYPES[mime])
            with open(self._image_path(column, filename), "wb") as f:
                f.write(data)
            if kind == "thumbnail":
                self._archive.set_thumbnail(print_id, filename, mime)
            else:
                self._archive.set_snapshot(print_id, filename)

    @octoprint.plugin.BlueprintPlugin.route("/export.csv", methods=["GET"])
    def api_export(self):
        import flask
        self._can_view()
        stamp = datetime.datetime.fromtimestamp(self._clock()).strftime("%Y%m%d-%H%M")
        return flask.Response(
            csv_lines(self._archive.all_public()), mimetype="text/csv",
            headers={"Content-Disposition": 'attachment; filename="print-archive-{}.csv"'.format(stamp)})

    # ---- UI ----

    def get_template_configs(self):
        return [
            dict(type="tab", name="Print archive", custom_bindings=True),
            dict(type="settings", custom_bindings=True),
        ]

    def is_template_autoescaped(self):
        return True

    def get_assets(self):
        return dict(js=["js/printarchive.js"])

    # ---- Software update ----

    def get_update_information(self):
        return dict(
            printarchive=dict(
                displayName="Print Archive",
                displayVersion=self._plugin_version,
                type="github_release",
                user="nhenjes",
                repo="OctoPrint-PrintArchive",
                current=self._plugin_version,
                pip="https://github.com/nhenjes/OctoPrint-PrintArchive/archive/{target_version}.zip",
            )
        )


def _csv_field(value):
    """Quote a CSV field; neutralise leading = + - @ so spreadsheets don't run it as a formula."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@") and not _is_number(text):
        text = "'" + text
    if any(ch in text for ch in (",", '"', "\n", "\r")):
        text = '"' + text.replace('"', '""') + '"'
    return text


def _is_number(text):
    try:
        float(text)
        return True
    except ValueError:
        return False


def _hms(seconds):
    if seconds is None:
        return None
    seconds = int(round(seconds))
    return "{}:{:02d}:{:02d}".format(seconds // 3600, seconds % 3600 // 60, seconds % 60)


def _uploader(metadata):
    """Who uploaded the file, as OctoPrint stored it in the file's metadata."""
    user = metadata.get("user") if isinstance(metadata, Mapping) else None
    return user if isinstance(user, str) and user else None


def _iso(ts):
    return None if ts is None else datetime.datetime.fromtimestamp(ts).isoformat(sep=" ")


def csv_lines(prints):
    yield ("started,ended,file,path,result,detail,progress_percent,print_time_seconds,"
           "print_time_hms,estimated_seconds,filament_used_mm,filament_estimated_total_mm,"
           "filament_g,cost,spool,material,problem,started_by,uploaded_by,note\r\n")
    for p in prints:
        values = (_iso(p["started"]), _iso(p["ended"]), p["name"], p["path"], p["outcome"],
                  p["detail"], p["progress"],
                  None if p["print_time"] is None else int(round(p["print_time"])),
                  _hms(p["print_time"]),
                  None if p["est_time"] is None else int(round(p["est_time"])),
                  p["filament_used_mm"], p["est_filament_mm"], p["filament_g"], p["cost"],
                  (p["spool"] or {}).get("name"), (p["spool"] or {}).get("material"),
                  p["problem"], p["owner"], p["uploader"], p["note"])
        yield ",".join(_csv_field(v) for v in values) + "\r\n"


__plugin_name__ = "Print Archive"
__plugin_pythoncompat__ = ">=3.7,<4"


def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = PrintArchivePlugin()

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information,
        "octoprint.access.permissions": __plugin_implementation__.get_additional_permissions,
    }
