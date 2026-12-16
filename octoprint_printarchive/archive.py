# coding=utf-8
"""The print archive: one row per print, kept in a small SQLite database.

Plain Python with no OctoPrint imports, so it can be tested on its own. Image files
(thumbnails, webcam snapshots) are stored next to the database by the plugin; this
module only records their file names.
"""
from __future__ import absolute_import

import datetime
import math
import sqlite3
import threading
from collections.abc import Mapping

OUTCOME_PRINTING = "printing"
OUTCOME_FINISHED = "finished"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_FAILED = "failed"
# OctoPrint stopped while the print was running, so how it ended is unknown.
OUTCOME_INTERRUPTED = "interrupted"
OUTCOMES = (OUTCOME_PRINTING, OUTCOME_FINISHED, OUTCOME_CANCELLED, OUTCOME_FAILED,
            OUTCOME_INTERRUPTED)

# What went wrong, picked by the user. Keys are stored; the labels are for the UI.
PROBLEMS = (
    ("adhesion", "Didn't stick or came loose"),
    ("warping", "Warping"),
    ("spaghetti", "Spaghetti"),
    ("layer_shift", "Layer shift"),
    ("clog", "Clog or under-extrusion"),
    ("stringing", "Stringing or blobs"),
    ("filament", "Filament ran out or tangled"),
    ("power", "Power or connection lost"),
    ("other", "Other"),
)
PROBLEM_KEYS = tuple(k for k, _ in PROBLEMS)

NOTE_MAX = 2000
QUERY_MAX = 100
LIMIT_DEFAULT = 50
LIMIT_MAX = 200
RETENTION_DEFAULT = 365
RETENTION_MIN = 1
RETENTION_MAX = 3650
MONTHS_DEFAULT = 12
MONTHS_MAX = 60

# Only these image types are stored and served back, each with a fixed extension.
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}

# Column name -> SQL type. Columns after the first release's set are added to older
# databases on open (see _migrate), so this list may only grow.
_COLUMN_TYPES = (
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("name", "TEXT"), ("path", "TEXT"), ("origin", "TEXT"), ("size", "INTEGER"),
    ("owner", "TEXT"), ("started", "INTEGER NOT NULL"), ("ended", "INTEGER"),
    ("outcome", "TEXT NOT NULL"), ("detail", "TEXT"), ("progress", "INTEGER"),
    ("print_time", "REAL"), ("est_time", "REAL"), ("est_filament_mm", "REAL"),
    ("thumbnail", "TEXT"), ("thumbnail_mime", "TEXT"), ("snapshot", "TEXT"),
    ("note", "TEXT NOT NULL DEFAULT ''"),
    # added in 0.2.0
    ("problem", "TEXT"),
    ("filament_used_mm", "REAL"),   # measured or imported; else estimated from progress
    ("filament_g", "REAL"),         # imported weight; else computed from the spool
    ("cost", "REAL"),               # imported cost; else computed from the spool
    ("spool_name", "TEXT"), ("spool_material", "TEXT"), ("spool_color", "TEXT"),
    ("spool_source", "TEXT"), ("spool_diameter", "REAL"), ("spool_density", "REAL"),
    ("spool_cost_per_kg", "REAL"),
    ("import_key", "TEXT"),         # "<source>:<id>" for imported prints, so re-imports skip them
    ("uploader", "TEXT"),           # who uploaded the file; shown when OctoPrint names no starter
)
_COLUMNS = tuple(name for name, _ in _COLUMN_TYPES)
_SPOOL_FIELDS = ("spool_name", "spool_material", "spool_color", "spool_source",
                 "spool_diameter", "spool_density", "spool_cost_per_kg")

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS prints_started ON prints (started)",
    "CREATE UNIQUE INDEX IF NOT EXISTS prints_import_key ON prints (import_key)",
)


def clamp_int(value, default, low, high):
    try:
        value = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def clamp_retention(value):
    return clamp_int(value, RETENTION_DEFAULT, RETENTION_MIN, RETENTION_MAX)


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value) else None


def estimates_from_metadata(metadata):
    """(estimated print time in s, estimated filament in mm) from OctoPrint's file analysis."""
    analysis = (metadata or {}).get("analysis") or {}
    if not isinstance(analysis, Mapping):
        return None, None
    est_time = _number(analysis.get("estimatedPrintTime"))
    total = 0.0
    found = False
    filament = analysis.get("filament")
    for tool in (filament.values() if isinstance(filament, Mapping) else ()):
        length = _number(tool.get("length")) if isinstance(tool, Mapping) else None
        if length is not None:
            total += length
            found = True
    return est_time, (round(total, 1) if found else None)


def grams(length_mm, diameter_mm, density):
    """Weight of a length of filament, or None if anything needed is missing."""
    if not length_mm or not diameter_mm or not density:
        return None
    volume_cm3 = length_mm * math.pi * (diameter_mm / 2.0) ** 2 / 1000.0
    return volume_cm3 * density


def to_public(row):
    """A stored row as the API returns it (no internal file names)."""
    d = row if isinstance(row, dict) else dict(zip(_COLUMNS, row))
    progress = d["progress"]
    if d["outcome"] == OUTCOME_FINISHED:
        progress = 100
    used = d["filament_used_mm"]
    if used is None and d["est_filament_mm"] is not None and progress is not None:
        used = d["est_filament_mm"] * max(0, min(100, progress)) / 100.0
    weight = d["filament_g"]
    if weight is None:
        weight = grams(used, d["spool_diameter"], d["spool_density"])
    cost = d["cost"]
    if cost is None and weight is not None and d["spool_cost_per_kg"] is not None:
        cost = weight / 1000.0 * d["spool_cost_per_kg"]
    spool = None
    if d["spool_name"] or d["spool_material"]:
        spool = dict(name=d["spool_name"], material=d["spool_material"],
                     color=d["spool_color"], source=d["spool_source"])
    return dict(
        id=d["id"], name=d["name"], path=d["path"], origin=d["origin"], size=d["size"],
        owner=d["owner"], uploader=d["uploader"], started=d["started"], ended=d["ended"], outcome=d["outcome"],
        detail=d["detail"], progress=progress, print_time=d["print_time"],
        est_time=d["est_time"], est_filament_mm=d["est_filament_mm"],
        filament_used_mm=None if used is None else round(used, 1),
        filament_g=None if weight is None else round(weight, 1),
        cost=None if cost is None else round(cost, 2),
        spool=spool, problem=d["problem"], imported=bool(d["import_key"]),
        has_thumbnail=bool(d["thumbnail"]), has_snapshot=bool(d["snapshot"]), note=d["note"],
    )


def summarize(prints):
    """Totals for a list of public print dicts."""
    ended = [p for p in prints if p["outcome"] != OUTCOME_PRINTING]
    finished = [p for p in ended if p["outcome"] == OUTCOME_FINISHED]
    costs = [p["cost"] for p in ended if p["cost"] is not None]
    return dict(
        prints=len(prints),
        finished=len(finished),
        success_rate=round(100.0 * len(finished) / len(ended)) if ended else None,
        print_hours=round(sum(p["print_time"] or 0 for p in ended) / 3600.0, 1),
        filament_m=round(sum(p["filament_used_mm"] or 0 for p in ended) / 1000.0, 2),
        filament_g=round(sum(p["filament_g"] or 0 for p in ended)),
        cost=round(sum(costs), 2) if costs else None,
    )


def month_key(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m")


def last_months(now_ts, count):
    """The count most recent month keys ("YYYY-MM"), oldest first, ending with now's."""
    d = datetime.datetime.fromtimestamp(now_ts)
    year, month = d.year, d.month
    keys = []
    for _ in range(count):
        keys.append("{:04d}-{:02d}".format(year, month))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return keys[::-1]


def statistics(prints, now_ts, months=MONTHS_DEFAULT):
    """Per-month totals for the last `months` months, plus how often each problem was tagged."""
    months = clamp_int(months, MONTHS_DEFAULT, 1, MONTHS_MAX)
    keys = last_months(now_ts, months)
    buckets = dict((k, dict(month=k, finished=0, not_finished=0, hours=0.0, filament_m=0.0,
                            cost=0.0)) for k in keys)
    problems = dict((k, 0) for k in PROBLEM_KEYS)
    for p in prints:
        if p["problem"] in problems:
            problems[p["problem"]] += 1
        if p["outcome"] == OUTCOME_PRINTING:
            continue
        b = buckets.get(month_key(p["started"]))
        if b is None:
            continue
        b["finished" if p["outcome"] == OUTCOME_FINISHED else "not_finished"] += 1
        b["hours"] += (p["print_time"] or 0) / 3600.0
        b["filament_m"] += (p["filament_used_mm"] or 0) / 1000.0
        b["cost"] += p["cost"] or 0
    rows = []
    for k in keys:
        b = buckets[k]
        b["hours"] = round(b["hours"], 1)
        b["filament_m"] = round(b["filament_m"], 2)
        b["cost"] = round(b["cost"], 2)
        rows.append(b)
    return dict(months=rows, problems=[dict(key=k, label=label, count=problems[k])
                                       for k, label in PROBLEMS])


class Archive(object):
    """Thread-safe access to the archive database (one shared connection)."""

    def __init__(self, path):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("CREATE TABLE IF NOT EXISTS prints ({})".format(
                ", ".join("{} {}".format(n, t) for n, t in _COLUMN_TYPES)))
            self._migrate()
            for statement in _INDEXES:
                self._conn.execute(statement)

    def _migrate(self):
        """Add columns introduced after a database was created."""
        have = set(r[1] for r in self._conn.execute("PRAGMA table_info(prints)"))
        for name, sqltype in _COLUMN_TYPES:
            if name not in have:
                self._conn.execute("ALTER TABLE prints ADD COLUMN {} {}".format(name, sqltype))

    def close(self):
        with self._lock:
            self._conn.close()

    def _exec(self, sql, args=()):
        with self._lock:
            return self._conn.execute(sql, args)

    # ---- writing ----

    def start(self, ts, name, path, origin, size=None, owner=None, est_time=None,
              est_filament_mm=None, uploader=None):
        return self._exec(
            "INSERT INTO prints (name, path, origin, size, owner, started, outcome, est_time,"
            " est_filament_mm, uploader) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, path, origin, size, owner, int(ts), OUTCOME_PRINTING, est_time,
             est_filament_mm, uploader)).lastrowid

    def fill_estimates(self, origin, path, est_time, est_filament_mm, file_changed):
        """Add the slicer estimate to prints of this file that have none.

        OctoPrint stops analysing a file when a print starts and analyses it again
        afterwards, so a print started right after upload begins without an estimate.
        Only prints that started after the file last changed (file_changed, a
        timestamp) get it: an older print may have used a different file of the same
        name. Imported prints are left alone. Returns how many prints changed."""
        if est_time is None and est_filament_mm is None:
            return 0
        return self._exec(
            "UPDATE prints SET est_time = ?, est_filament_mm = ? WHERE origin = ? AND path = ?"
            " AND est_time IS NULL AND est_filament_mm IS NULL AND import_key IS NULL"
            " AND started >= ?",
            (est_time, est_filament_mm, origin, path, int(file_changed))).rowcount

    def fill_uploader(self, origin, path, uploader, file_changed):
        """Record who uploaded the file for prints of it that name nobody, with the
        same rule as fill_estimates. Returns how many prints changed."""
        if not uploader:
            return 0
        return self._exec(
            "UPDATE prints SET uploader = ? WHERE origin = ? AND path = ? AND owner IS NULL"
            " AND uploader IS NULL AND import_key IS NULL AND started >= ?",
            (uploader, origin, path, int(file_changed))).rowcount

    def files_missing_details(self):
        """(origin, path) of recorded prints without a slicer estimate or without
        anyone named as starter or uploader."""
        return self._exec(
            "SELECT DISTINCT origin, path FROM prints WHERE import_key IS NULL AND"
            " path IS NOT NULL AND ((est_time IS NULL AND est_filament_mm IS NULL) OR"
            " (owner IS NULL AND uploader IS NULL))").fetchall()

    def finish(self, print_id, ts, outcome, detail=None, progress=None, print_time=None):
        self._exec(
            "UPDATE prints SET ended = ?, outcome = ?, detail = ?, progress = ?, print_time = ?"
            " WHERE id = ?", (int(ts), outcome, detail, progress, print_time, print_id))

    def set_thumbnail(self, print_id, filename, mime):
        self._exec("UPDATE prints SET thumbnail = ?, thumbnail_mime = ? WHERE id = ?",
                   (filename, mime, print_id))

    def set_snapshot(self, print_id, filename):
        self._exec("UPDATE prints SET snapshot = ? WHERE id = ?", (filename, print_id))

    def set_spool(self, print_id, spool):
        """Record the spool a print used (a dict with the _SPOOL_FIELDS keys)."""
        self._exec("UPDATE prints SET {} WHERE id = ?".format(
            ", ".join("{} = ?".format(f) for f in _SPOOL_FIELDS)),
            [spool.get(f) for f in _SPOOL_FIELDS] + [print_id])

    def set_note(self, print_id, note):
        """Returns False if there is no such print."""
        note = (note or "")[:NOTE_MAX]
        return self._exec("UPDATE prints SET note = ? WHERE id = ?",
                          (note, print_id)).rowcount > 0

    def set_problem(self, print_id, problem):
        """problem is one of PROBLEM_KEYS or None. Returns False if there is no such print."""
        if problem is not None and problem not in PROBLEM_KEYS:
            raise ValueError("unknown problem: {}".format(problem))
        return self._exec("UPDATE prints SET problem = ? WHERE id = ?",
                          (problem, print_id)).rowcount > 0

    def delete(self, print_id):
        """Delete a print. Returns its image files to remove as (folder, file name)
        pairs, or None if there is no such print."""
        with self._lock:
            row = self._conn.execute("SELECT thumbnail, snapshot FROM prints WHERE id = ?",
                                     (print_id,)).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM prints WHERE id = ?", (print_id,))
        return [(kind, name) for kind, name in zip(("thumbnails", "snapshots"), row) if name]

    def close_open(self):
        """Mark prints left open by a restart or crash as interrupted. Returns how many."""
        return self._exec("UPDATE prints SET outcome = ? WHERE ended IS NULL AND outcome = ?",
                          (OUTCOME_INTERRUPTED, OUTCOME_PRINTING)).rowcount

    def expired_snapshots(self, before_ts):
        """(id, file name) of snapshots from prints that ended before before_ts."""
        return self._exec(
            "SELECT id, snapshot FROM prints WHERE snapshot IS NOT NULL AND ended < ?",
            (int(before_ts),)).fetchall()

    def import_print(self, record):
        """Add a print from another plugin. record has an "import_key" and any of the
        columns. Returns the new id, or None if that key was imported before."""
        record = dict((k, v) for k, v in record.items() if k in _COLUMNS and k != "id")
        if not record.get("import_key") or record.get("started") is None:
            raise ValueError("an import needs import_key and started")
        record.setdefault("outcome", OUTCOME_FINISHED)
        record["note"] = (record.get("note") or "")[:NOTE_MAX]
        names = sorted(record)
        cursor = self._exec(
            "INSERT OR IGNORE INTO prints ({}) VALUES ({})".format(
                ", ".join(names), ", ".join("?" for _ in names)),
            [record[n] for n in names])
        return cursor.lastrowid if cursor.rowcount else None

    # ---- reading ----

    def get(self, print_id):
        row = self._exec("SELECT {} FROM prints WHERE id = ?".format(", ".join(_COLUMNS)),
                         (print_id,)).fetchone()
        return row and dict(zip(_COLUMNS, row))

    def list(self, limit=LIMIT_DEFAULT, offset=0, outcome=None, query=None, problem=None):
        """Newest first. Returns (total matching, [public dicts])."""
        where, args = [], []
        if outcome in OUTCOMES:
            where.append("outcome = ?")
            args.append(outcome)
        if problem == "any":
            where.append("problem IS NOT NULL")
        elif problem in PROBLEM_KEYS:
            where.append("problem = ?")
            args.append(problem)
        if query:
            pattern = "%" + query[:QUERY_MAX].replace("\\", "\\\\").replace("%", "\\%") \
                .replace("_", "\\_") + "%"
            where.append("(name LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\'"
                         " OR note LIKE ? ESCAPE '\\' OR spool_name LIKE ? ESCAPE '\\')")
            args.extend([pattern] * 4)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        limit = clamp_int(limit, LIMIT_DEFAULT, 1, LIMIT_MAX)
        offset = clamp_int(offset, 0, 0, 10 ** 9)
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM prints" + clause, args).fetchone()[0]
            rows = self._conn.execute(
                "SELECT {} FROM prints{} ORDER BY started DESC, id DESC LIMIT ? OFFSET ?".format(
                    ", ".join(_COLUMNS), clause), args + [limit, offset]).fetchall()
        return total, [to_public(r) for r in rows]

    def all_public(self):
        """Every print, oldest first (for export and statistics)."""
        rows = self._exec("SELECT {} FROM prints ORDER BY started, id".format(
            ", ".join(_COLUMNS))).fetchall()
        return [to_public(r) for r in rows]
