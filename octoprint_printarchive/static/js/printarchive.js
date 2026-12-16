/*
 * Print Archive: every print with its thumbnail, result, time, filament, spool,
 * cost, end-of-print webcam picture, a problem tag and a note.
 */
$(function () {
    var PAGE = 50;
    var RESULT_TEXT = {
        printing: "Printing now",
        finished: "Finished",
        cancelled: "Cancelled",
        failed: "Failed",
        interrupted: "Interrupted (OctoPrint restarted)"
    };
    var PROBLEMS = [
        ["adhesion", "Didn't stick or came loose"],
        ["warping", "Warping"],
        ["spaghetti", "Spaghetti"],
        ["layer_shift", "Layer shift"],
        ["clog", "Clog or under-extrusion"],
        ["stringing", "Stringing or blobs"],
        ["filament", "Filament ran out or tangled"],
        ["power", "Power or connection lost"],
        ["other", "Other"]
    ];
    var PROBLEM_LABEL = {};
    PROBLEMS.forEach(function (p) { PROBLEM_LABEL[p[0]] = p[1]; });
    var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

    // Chart colors: categorical slots 1 and 2 (validated: CVD and normal-vision
    // separation pass; orange is under 3:1 on white, so a table view is provided).
    var COLOR_FINISHED = "#257de0";
    var COLOR_NOT_FINISHED = "#f47230";

    function duration(seconds) {
        if (seconds === null || seconds === undefined) return "–";
        seconds = Math.round(seconds);
        var h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60);
        if (h) return h + " h " + m + " min";
        if (m) return m + " min";
        return seconds + " s";
    }

    function when(ts) {
        var d = new Date(ts * 1000);
        return d.toLocaleDateString([], {weekday: "short", year: "numeric", month: "short", day: "numeric"}) +
            ", " + d.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
    }

    function monthLabel(key, withYear) {
        var parts = key.split("-");
        var label = MONTHS[parseInt(parts[1], 10) - 1];
        return withYear ? label + " " + parts[0] : label;
    }

    // A bar with its two top corners rounded, standing on the baseline.
    function barPath(x, y, w, h, r) {
        if (h <= 0) return "";
        r = Math.min(r, w / 2, h);
        return "M" + x + "," + (y + h) + "V" + (y + r) + "Q" + x + "," + y + " " + (x + r) + "," + y +
            "H" + (x + w - r) + "Q" + (x + w) + "," + y + " " + (x + w) + "," + (y + r) +
            "V" + (y + h) + "Z";
    }

    function niceMax(value) {
        if (value <= 0) return 1;
        var step = Math.pow(10, Math.floor(Math.log(value) / Math.LN10));
        var candidates = [1, 2, 2.5, 5, 10];
        for (var i = 0; i < candidates.length; i++) {
            if (candidates[i] * step >= value) return candidates[i] * step;
        }
        return 10 * step;
    }

    function PrintArchiveViewModel(parameters) {
        var self = this;
        self.loginState = parameters[0];
        self.access = parameters[1];

        self.base = function () {
            return OctoPrint.getBlueprintUrl("printarchive");
        };
        self.problemOptions = PROBLEMS.map(function (p) { return {key: p[0], label: p[1]}; });
        self.prints = ko.observableArray([]);
        // Hide the thumbnail column when nothing in the list has one (e.g. the slicer
        // doesn't embed thumbnails), instead of a column of empty boxes.
        self.anyThumbnails = ko.pureComputed(function () {
            return self.prints().some(function (p) { return p.has_thumbnail; });
        });
        self.total = ko.observable(0);
        self.loading = ko.observable(false);
        self.error = ko.observable("");
        self.query = ko.observable("").extend({rateLimit: {timeout: 400, method: "notifyWhenChangesStop"}});
        self.outcome = ko.observable("");
        self.problem = ko.observable("");
        self.currency = ko.observable("");
        self.summary = ko.observable({prints: 0, success_rate: null, print_hours: 0, filament_m: 0, cost: null});
        self.visible = false;
        self.hasTempHistory = null;

        self.money = function (value) {
            if (value === null || value === undefined) return "–";
            return self.currency() + value.toFixed(2);
        };

        self.canEdit = ko.pureComputed(function () {
            var p = self.access.permissions && self.access.permissions.PLUGIN_PRINTARCHIVE_EDIT;
            return !!p && self.loginState.hasPermission(p);
        });
        // The permission the server checks. Not loginState.isUser(): that only means
        // "in the Users group", and an admin added from the command line isn't.
        self.canView = function () {
            var p = self.access.permissions && self.access.permissions.FILES_LIST;
            return !!p && self.loginState.hasPermission(p);
        };
        self.canLoad = ko.pureComputed(function () {
            var p = self.access.permissions && self.access.permissions.FILES_SELECT;
            return !!p && self.loginState.hasPermission(p);
        });

        self.exportUrl = ko.pureComputed(function () {
            return OctoPrint.getBaseUrl() + self.base() + "export.csv";
        });

        self.wrap = function (p) {
            var bad = ["cancelled", "failed", "interrupted"].indexOf(p.outcome) >= 0;
            var result = RESULT_TEXT[p.outcome] || p.outcome;
            if (p.outcome === "cancelled" && p.progress !== null) result += " at " + p.progress + "%";
            if (p.detail) result += ": " + p.detail;
            var url = OctoPrint.getBaseUrl() + self.base() + "prints/" + p.id + "/";
            var filament = "–";
            if (p.filament_used_mm !== null) {
                filament = (p.filament_used_mm / 1000).toFixed(2) + " m";
                if (p.outcome !== "finished" && p.est_filament_mm !== null && !p.imported) {
                    filament += " of " + (p.est_filament_mm / 1000).toFixed(2) + " m";
                }
                if (p.filament_g !== null) filament += " · " + Math.round(p.filament_g) + " g";
                if (!p.imported) filament += " (estimated from the slicer)";
            }
            var spool = "–";
            if (p.spool) {
                spool = [p.spool.name, p.spool.material].filter(Boolean).join(" · ");
                if (p.spool.source) spool += " (" + p.spool.source + ")";
            }
            var row = $.extend({}, p, {
                bad: bad,
                resultText: result,
                whenText: when(p.started) + (p.print_time !== null ? " · " + duration(p.print_time) : ""),
                printTimeText: duration(p.print_time),
                estimateText: duration(p.est_time),
                filamentText: filament,
                spoolText: spool,
                spoolColor: p.spool && p.spool.color,
                costText: self.money(p.cost),
                // OctoPrint names no starter for prints started by a slicer's "upload and
                // print"; who uploaded the file is the best we know then.
                whoLabel: p.owner || !p.uploader ? "Started by" : "Uploaded by",
                whoText: p.owner || p.uploader || "–",
                thumbnailUrl: url + "thumbnail",
                snapshotUrl: url + "snapshot",
                open: ko.observable(false),
                note: ko.observable(p.note || ""),
                noteDraft: ko.observable(p.note || ""),
                problem: ko.observable(p.problem || ""),
                problemDraft: ko.observable(p.problem || ""),
                confirming: ko.observable(false),
                message: ko.observable(""),
                fileExists: ko.observable(null),
                temps: ko.observableArray([])
            });
            row.problemText = ko.pureComputed(function () {
                return row.problem() ? PROBLEM_LABEL[row.problem()] || row.problem() : "";
            });
            row.changed = ko.pureComputed(function () {
                return row.noteDraft() !== row.note() || row.problemDraft() !== row.problem();
            });
            return row;
        };

        self.fetch = function (append) {
            if (!self.canView()) return;
            self.loading(true);
            OctoPrint.getWithQuery(self.base() + "prints", {
                limit: PAGE,
                offset: append ? self.prints().length : 0,
                outcome: self.outcome(),
                problem: self.problem(),
                q: self.query()
            })
                .done(function (data) {
                    self.error("");
                    self.total(data.total);
                    var rows = data.prints.map(self.wrap);
                    if (append) {
                        ko.utils.arrayPushAll(self.prints, rows);
                    } else {
                        self.prints(rows);
                    }
                })
                .fail(function (xhr) {
                    self.error("Could not load the print archive (" + (xhr && xhr.status) + ").");
                })
                .always(function () {
                    self.loading(false);
                });
            if (!append) {
                self.loadSummary();
                if (self.statsOpen()) self.loadStats();
            }
        };
        self.loadSummary = function () {
            OctoPrint.get(self.base() + "summary").done(function (data) {
                self.currency(data.currency || "");
                self.summary(data.last_30_days);
            });
        };
        self.refresh = function () {
            self.fetch(false);
        };
        self.loadMore = function () {
            self.fetch(true);
        };
        self.query.subscribe(self.refresh);
        self.outcome.subscribe(self.refresh);
        self.problem.subscribe(self.refresh);

        self.toggle = function (row) {
            row.open(!row.open());
            if (!row.open()) return;
            OctoPrint.get(self.base() + "prints/" + row.id).done(function (data) {
                row.fileExists(!!data.file_exists);
            });
            self.loadTemps(row);
        };

        self.loadTemps = function (row) {
            if (self.hasTempHistory === false || row.temps().length || !row.ended) return;
            OctoPrint.getWithQuery(OctoPrint.getBlueprintUrl("temphistory") + "history", {
                start: row.started, end: row.ended, points: 150
            })
                .done(function (data) {
                    self.hasTempHistory = true;
                    var span = Math.max(1, data.end - data.start), lines = [];
                    [["tool0", COLOR_NOT_FINISHED, ""], ["bed", COLOR_FINISHED, "5 3"]].forEach(function (s) {
                        var pts = (data.sensors[s[0]] || []).map(function (p) {
                            var x = ((p[0] - data.start) / span) * 300;
                            var y = 76 - (Math.min(p[1], 300) / 300) * 72;
                            return x.toFixed(1) + "," + y.toFixed(1);
                        });
                        if (pts.length) lines.push({points: pts.join(" "), color: s[1], dash: s[2]});
                    });
                    row.temps(lines);
                })
                .fail(function (xhr) {
                    if (xhr && xhr.status === 404) self.hasTempHistory = false;
                });
        };

        self.save = function (row) {
            var data = {note: row.noteDraft(), problem: row.problemDraft() || null};
            OctoPrint.postJson(self.base() + "prints/" + row.id, data)
                .done(function () {
                    row.note(data.note);
                    row.problem(data.problem || "");
                    row.message("Saved.");
                    setTimeout(function () { row.message(""); }, 3000);
                    if (self.statsOpen()) self.loadStats();
                })
                .fail(function (xhr) {
                    row.message("");
                    self.error("Could not save (" + (xhr && xhr.status) + ").");
                });
        };

        self.deletePrint = function (row) {
            OctoPrint.delete(self.base() + "prints/" + row.id)
                .done(function () {
                    self.prints.remove(row);
                    self.total(self.total() - 1);
                    self.loadSummary();
                    if (self.statsOpen()) self.loadStats();
                })
                .fail(function (xhr) {
                    row.confirming(false);
                    self.error("Could not delete the print (" + (xhr && xhr.status) + ").");
                });
        };

        self.loadFile = function (row) {
            OctoPrint.post(self.base() + "prints/" + row.id + "/load")
                .done(function () {
                    row.message("Loaded. Start the print from the main page when you're ready.");
                })
                .fail(function (xhr) {
                    var text = (xhr && xhr.responseJSON && xhr.responseJSON.error) || "";
                    self.error("Could not load the file. " + text);
                });
        };

        // ---- statistics ----

        self.statsOpen = ko.observable(false);
        self.stats = ko.observable(null);
        self.chartWidth = 600;
        self.chartHeight = 170;

        self.toggleStats = function () {
            self.statsOpen(!self.statsOpen());
            if (self.statsOpen()) self.loadStats();
        };
        self.loadStats = function () {
            OctoPrint.getWithQuery(self.base() + "stats", {months: 12}).done(function (data) {
                self.currency(data.currency || "");
                self.stats(data);
            });
        };

        // Bars for one or two stacked values per month, in a 600 x 170 view box.
        function monthChart(values) {
            var data = self.stats();
            if (!data) return null;
            var left = 36, right = 8, top = 10, bottom = 24;
            var plotW = self.chartWidth - left - right, plotH = self.chartHeight - top - bottom;
            var months = data.months, n = months.length;
            var max = niceMax(Math.max.apply(null, months.map(function (m) {
                return values.reduce(function (sum, v) { return sum + v.get(m); }, 0);
            })));
            var slot = plotW / n, barW = Math.max(4, Math.min(28, slot * 0.6));
            var bars = months.map(function (m, i) {
                var x = left + i * slot + (slot - barW) / 2, base = top + plotH, segs = [];
                var stack = values.filter(function (v) { return v.get(m) > 0; });
                stack.forEach(function (v, j) {
                    var h = (v.get(m) / max) * plotH;
                    var gap = j > 0 ? 2 : 0;  // 2px surface gap between stacked segments
                    var isTop = j === stack.length - 1;
                    segs.push({
                        d: isTop ? barPath(x, base - h + gap, barW, h - gap, 4)
                            : "M" + x + "," + base + "V" + (base - h + gap) + "H" + (x + barW) + "V" + base + "Z",
                        fill: v.color
                    });
                    base -= h;
                });
                return {
                    segs: segs,
                    hitX: left + i * slot, hitW: slot,
                    labelX: left + i * slot + slot / 2,
                    label: monthLabel(m.month, false),
                    title: monthLabel(m.month, true) + ": " + values.map(function (v) {
                        return v.name + " " + v.format(v.get(m));
                    }).join(", ")
                };
            });
            return {
                bars: bars, left: left, top: top, baseY: top + plotH, right: self.chartWidth - right,
                maxLabel: values[0].format(max), midLabel: values[0].format(max / 2),
                midY: top + plotH / 2
            };
        }

        self.printsChart = ko.pureComputed(function () {
            return monthChart([
                {name: "Finished", color: COLOR_FINISHED, get: function (m) { return m.finished; },
                    format: function (v) { return String(Math.round(v * 10) / 10); }},
                {name: "Didn't finish", color: COLOR_NOT_FINISHED, get: function (m) { return m.not_finished; },
                    format: function (v) { return String(Math.round(v * 10) / 10); }}
            ]);
        });
        self.filamentChart = ko.pureComputed(function () {
            return monthChart([
                {name: "Filament", color: COLOR_FINISHED, get: function (m) { return m.filament_m; },
                    format: function (v) { return (Math.round(v * 10) / 10) + " m"; }}
            ]);
        });
        self.problemBars = ko.pureComputed(function () {
            var data = self.stats();
            if (!data) return [];
            var used = data.problems.filter(function (p) { return p.count > 0; })
                .sort(function (a, b) { return b.count - a.count; });
            var max = used.length ? used[0].count : 1;
            return used.map(function (p) {
                return {label: p.label, count: p.count, width: Math.max(2, (p.count / max) * 100) + "%"};
            });
        });
        self.monthRows = ko.pureComputed(function () {
            var data = self.stats();
            if (!data) return [];
            return data.months.slice().reverse().map(function (m) {
                return {
                    month: monthLabel(m.month, true), finished: m.finished, notFinished: m.not_finished,
                    hours: m.hours, filament: m.filament_m.toFixed(2), cost: self.money(m.cost || null)
                };
            });
        });

        // ---- lifecycle ----

        self.onAfterTabChange = function (current) {
            self.visible = current === "#tab_plugin_printarchive";
            if (self.visible) self.refresh();
        };

        // The tab can already be open when the page loads, before OctoPrint knows
        // who is logged in; load again once it does.
        self.onStartupComplete = self.onUserLoggedIn = function () {
            if (self.visible) self.refresh();
        };

        self.onEventPrintStarted = self.onEventPrintDone = self.onEventPrintFailed =
            self.onEventPrintCancelled = function () {
                if (self.visible) setTimeout(self.refresh, 1500);
            };
    }

    function PrintArchiveSettingsViewModel(parameters) {
        var self = this;
        self.settingsViewModel = parameters[0];
        self.settings = null;
        self.sources = ko.observableArray([]);
        self.importing = ko.observable(false);
        self.importMessage = ko.observable("");

        self.onBeforeBinding = function () {
            self.settings = self.settingsViewModel.settings.plugins.printarchive;
        };

        self.onSettingsShown = function () {
            self.importMessage("");
            OctoPrint.get(OctoPrint.getBlueprintUrl("printarchive") + "import")
                .done(function (data) { self.sources(data.sources); })
                .fail(function () { self.sources([]); });
        };

        self.importFrom = function (source) {
            self.importing(true);
            self.importMessage("Importing from " + source.name + "…");
            OctoPrint.postJson(OctoPrint.getBlueprintUrl("printarchive") + "import", {source: source.id})
                .done(function (data) {
                    var text = "Imported " + data.added + " print" + (data.added === 1 ? "" : "s") +
                        " from " + source.name + ".";
                    if (data.skipped) text += " " + data.skipped + " had been imported before.";
                    self.importMessage(text);
                })
                .fail(function (xhr) {
                    var text = (xhr && xhr.responseJSON && xhr.responseJSON.error) || ("error " + (xhr && xhr.status));
                    self.importMessage("Import failed: " + text);
                })
                .always(function () { self.importing(false); });
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: PrintArchiveViewModel,
        dependencies: ["loginStateViewModel", "accessViewModel"],
        elements: ["#tab_plugin_printarchive"]
    });
    OCTOPRINT_VIEWMODELS.push({
        construct: PrintArchiveSettingsViewModel,
        dependencies: ["settingsViewModel"],
        elements: ["#settings_plugin_printarchive"]
    });
});
