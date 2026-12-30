# OctoPrint Print Archive

Keeps a record of every print: what you printed, when, how long it took, how it ended, which spool it used, how much filament it took and what that cost, and what it looked like at the end. Tag what went wrong, add notes, see monthly statistics, and bring your history over from PrintJobHistory or Print History.

OctoPrint forgets a print as soon as the next one starts, and its file list only counts successes and failures. This plugin keeps the details, even after you delete the G-code file.

## What it does

- **Records every print** as soon as it starts: file name and folder, who started it, the slicer's time and filament estimates.
- **Keeps the slicer's thumbnail** (if the file has one), copied so it still shows after the file is deleted. On OctoPrint 1.11 thumbnails come from a thumbnail plugin such as Slicer Thumbnails.
- **Records how it ended**: finished, cancelled (with how far it got), failed (with the reason), or interrupted if OctoPrint restarted during it.
- **Estimates the filament used**, including for cancelled prints (the slicer's estimate × how far the print got).
- **Saves a webcam picture** when the print ends, if a webcam that can take snapshots is set up.
- **Records the spool** selected in the [Spoolman](https://plugins.octoprint.org/plugins/Spoolman/) or [SpoolManager](https://plugins.octoprint.org/plugins/SpoolManager/) plugin, and from its price, weight and density works out each print's filament weight and cost.
- **What went wrong**: tag a print with a problem (didn't stick, warping, spaghetti, layer shift, clog, stringing, filament, power or connection, other) and filter by it.
- **Notes**: write what worked and what didn't ("stringing at 230 °C, try 215"). Notes, file names and spools are searchable.
- **Load file again**: selects the archived print's file, ready to print. It never starts the print on its own.
- **Summary** of the last 30 days: number of prints, how many finished, hours printing, filament used and its cost.
- **Statistics**: prints and filament per month for the last year, and which problems happen most, with a table view of the same numbers.
- **Imports your history** from the PrintJobHistory and Print History plugins, including their notes, spools, costs and pictures. Their data is only read, never changed, and importing again skips prints already imported.
- **Temperature chart for each print** if the [Temperature History](https://github.com/nhenjes/OctoPrint-TempHistory) plugin is installed.
- **Exports CSV** with one row per print.

## Permissions

- Viewing the archive needs OctoPrint's *File list* permission.
- Adding notes and deleting prints needs the plugin's own **Edit print archive** permission, given to users and admins by default (**Settings → Access Control**).
- *Load file again* needs OctoPrint's *File select* permission.
- Importing from another plugin needs OctoPrint's *Settings* permission.

## Requirements

- OctoPrint 1.11 or newer (including 2.0), on Python 3.7 or newer
- No extra Python packages. The archive is a small SQLite database plus image files in the plugin's data folder.

## Setup

1. Install this plugin with Plugin Manager's **Get from URL**:
   `https://github.com/nhenjes/OctoPrint-PrintArchive/archive/main.zip`

   Or from the command line, using the `pip` in OctoPrint's own environment, then restart OctoPrint. On OctoPi:

   ```
   ~/oprint/bin/pip install "https://github.com/nhenjes/OctoPrint-PrintArchive/archive/main.zip"
   sudo service octoprint restart
   ```

2. Start a print. It appears in the **Prints** tab right away. If your OctoPrint has more tabs than fit in one row, OctoPrint moves the last ones into the ☰ menu at the right end of the tab bar.

Settings (**Settings → Print Archive**):

- whether to save a webcam picture when a print ends, and how long to keep pictures (default 365 days). The prints themselves are kept until you delete them.
- whether to record the spool, and the currency symbol shown before costs.
- **Import from another plugin**: shows a button for each history plugin it finds on this OctoPrint.

## Storage

The plugin writes a few times per print (when it starts and ends), not during printing. Each print takes about 1 KB in the database, plus its thumbnail (usually tens of KB) and webcam picture (usually 50–300 KB).

## How it behaves

- **OctoPrint restarts during a print:** the print is marked *interrupted*.
- **A cancel followed by a failure:** OctoPrint can report both for the same print. The plugin keeps it as *cancelled*.
- **No webcam:** no picture is saved and nothing else changes.
- **Printing right after uploading** (for example a slicer's "upload and print"): OctoPrint stops analysing the file while it prints, so the estimate is added when its analysis finishes. If the file was replaced since the print, the print keeps no estimate rather than another file's.
- **No one named as starter:** OctoPrint doesn't say who started a print sent by a slicer's "upload and print". The archive then shows who uploaded the file, labelled *Uploaded by*.
- **Printers with more than one extruder:** the spool and cost come from the first extruder only; filament estimates count all extruders.
- **Spool plugin unreachable** (for example the Spoolman server is down): the print is recorded without a spool.
- **Filament amounts** come from the slicer's estimate (times how far the print got), not from measuring the extruder. Imported prints keep the amounts the other plugin recorded.

## License

AGPLv3.
