# coding=utf-8
"""Read print records kept by other history plugins, so people can switch without
losing their history. Their databases are only ever opened read-only.

Plain Python with no OctoPrint imports, so it can be tested on its own.
"""
from __future__ import absolute_import

import datetime
import os
import sqlite3
import time

try:
    from . import archive as ar
except ImportError:  # imported on its own by the tests
    import archive as ar

# id -> (display name, database path relative to OctoPrint's plugin data folder)
SOURCES = {
    "printjobhistory": ("PrintJobHistory", os.path.join("PrintJobHistory", "printJobHistory.db")),
    "printhistory": ("Print History", os.path.join("printhistory", "history.db")),
}

IMAGE_MAX_BYTES = 8 * 1024 * 1024


def _connect(path):
    uri = "file:{}?mode=ro".format(path.replace("?", "%3f").replace("#", "%23"))
    return sqlite3.connect(uri, uri=True)


def _columns(conn, table):
    return set(r[1] for r in conn.execute("PRAGMA table_info({})".format(table)))


def detect(data_root):
    """Other plugins' history databases found under data_root, with how many prints each has."""
    found = []
    for source_id in sorted(SOURCES):
        name, rel = SOURCES[source_id]
        path = os.path.join(data_root, rel)
        if not os.path.isfile(path):
            continue
        try:
            conn = _connect(path)
            try:
                table = "pjh_printjobmodel" if source_id == "printjobhistory" else "print_history"
                count = conn.execute("SELECT COUNT(*) FROM {}".format(table)).fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        found.append(dict(id=source_id, name=name, prints=count))
    return found


def read(source_id, data_root):
    """(record, images) for each print in a source. images maps "thumbnail"/"snapshot"
    to a file path that may exist."""
    path = os.path.join(data_root, SOURCES[source_id][1])
    conn = _connect(path)
    try:
        if source_id == "printjobhistory":
            return list(_read_printjobhistory(conn, os.path.dirname(path)))
        return list(_read_printhistory(conn))
    finally:
        conn.close()


def _timestamp(value):
    """PrintJobHistory stores local date-times as text."""
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(time.mktime(datetime.datetime.strptime(str(value), fmt).timetuple()))
        except ValueError:
            pass
    return None


_PJH_OUTCOMES = {"success": ar.OUTCOME_FINISHED, "failed": ar.OUTCOME_FAILED,
                 "canceled": ar.OUTCOME_CANCELLED, "cancelled": ar.OUTCOME_CANCELLED}


def _read_printjobhistory(conn, folder):
    have = _columns(conn, "pjh_printjobmodel")
    wanted = ["databaseId", "userName", "fileOrigin", "fileName", "filePathName", "fileSize",
              "printStartDateTime", "printEndDateTime", "duration", "printStatusResult",
              "noteText"]
    cols = [c for c in wanted if c in have]
    filament = {}
    if _columns(conn, "pjh_filamentmodel"):
        fcols = _columns(conn, "pjh_filamentmodel")
        fwanted = [c for c in ("printJob_id", "toolId", "usedLength", "calculatedLength",
                               "usedWeight", "usedCost", "spoolName", "material", "diameter",
                               "density") if c in fcols]
        if "printJob_id" in fwanted:
            for frow in conn.execute("SELECT {} FROM pjh_filamentmodel".format(", ".join(fwanted))):
                f = dict(zip(fwanted, frow))
                tools = filament.setdefault(f["printJob_id"], {})
                tools[f.get("toolId") or "tool0"] = f
    for row in conn.execute("SELECT {} FROM pjh_printjobmodel".format(", ".join(cols))):
        r = dict(zip(cols, row))
        started = _timestamp(r.get("printStartDateTime"))
        if started is None:
            continue
        ended = _timestamp(r.get("printEndDateTime"))
        status = (r.get("printStatusResult") or "").lower()
        tools = filament.get(r.get("databaseId"), {})
        f = tools.get("total") or (next(iter(tools.values())) if len(tools) == 1 else None)
        if f is None and tools:  # several tools and no total: add them up
            f = dict(usedLength=sum(t.get("usedLength") or 0 for t in tools.values()),
                     calculatedLength=sum(t.get("calculatedLength") or 0 for t in tools.values()),
                     usedWeight=sum(t.get("usedWeight") or 0 for t in tools.values()) or None,
                     usedCost=sum(t.get("usedCost") or 0 for t in tools.values()) or None)
        f = f or {}
        record = dict(
            import_key="printjobhistory:{}".format(r.get("databaseId")),
            name=r.get("fileName"), path=r.get("filePathName") or r.get("fileName"),
            origin=r.get("fileOrigin") or "local", size=_int(r.get("fileSize")),
            owner=r.get("userName"), started=started, ended=ended,
            outcome=_PJH_OUTCOMES.get(status, ar.OUTCOME_FAILED),
            detail=None if status in _PJH_OUTCOMES else (status or None),
            print_time=_float(r.get("duration")) or (ended - started if ended else None),
            est_filament_mm=_float(f.get("calculatedLength")) or None,
            filament_used_mm=_float(f.get("usedLength")),
            filament_g=_float(f.get("usedWeight")),
            cost=_float(f.get("usedCost")),
            spool_name=f.get("spoolName"), spool_material=f.get("material"),
            spool_diameter=_float(f.get("diameter")), spool_density=_float(f.get("density")),
            spool_source="PrintJobHistory" if f.get("spoolName") or f.get("material") else None,
            note=r.get("noteText") or "",
        )
        if record["outcome"] == ar.OUTCOME_FINISHED:
            record["progress"] = 100
        stamp = datetime.datetime.fromtimestamp(started).strftime("%Y%m%d-%H%M%S")
        images = dict(snapshot=os.path.join(folder, "snapshots", stamp + ".jpg"),
                      thumbnail=os.path.join(folder, "snapshots", stamp + ".png"))
        yield record, images


def _read_printhistory(conn):
    have = _columns(conn, "print_history")
    wanted = ["id", "fileName", "note", "spool", "filamentLength", "printTime", "success",
              "timestamp", "user"]
    cols = [c for c in wanted if c in have]
    for row in conn.execute("SELECT {} FROM print_history".format(", ".join(cols))):
        r = dict(zip(cols, row))
        ended = _int(r.get("timestamp"))
        if ended is None:
            continue
        print_time = _float(r.get("printTime"))
        success = bool(r.get("success"))
        length = _float(r.get("filamentLength")) or None
        record = dict(
            import_key="printhistory:{}".format(r.get("id")),
            name=os.path.basename(r.get("fileName") or "") or None, path=r.get("fileName"),
            origin="local", owner=r.get("user") or None,
            started=ended - int(print_time or 0), ended=ended,
            outcome=ar.OUTCOME_FINISHED if success else ar.OUTCOME_FAILED,
            progress=100 if success else None, print_time=print_time,
            est_filament_mm=length,
            filament_used_mm=length if success else None,
            spool_name=r.get("spool") or None,
            spool_source="Print History" if r.get("spool") else None,
            note=r.get("note") or "",
        )
        yield record, {}


def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _float(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def image_type(data):
    """Image type from the file's first bytes, or None if it isn't one we keep."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def read_image(path):
    """(bytes, mime) of a small image file, or None."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > IMAGE_MAX_BYTES:
            return None
        with open(path, "rb") as f:
            data = f.read(IMAGE_MAX_BYTES + 1)
    except OSError:
        return None
    mime = image_type(data)
    return (data, mime) if mime else None
