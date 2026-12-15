"""
Keep values.json in sync with whatever is actually in data/ right now.

This is an ongoing maintenance tool, for after the one-time rename
migration (migrate_layer_names.py) - run it whenever rasters get added,
replaced, or removed under data/, and it will:

  - ADD a new values.json entry for any .tif found on disk with no entry
    yet, with min_val/max_val computed from the raster's actual pixel
    data (nodata and NaN-as-nodata excluded).
  - UPDATE an existing entry's min_val/max_val when the file's actual
    on-disk statistics no longer match what's stored (i.e. the file was
    replaced with different data), without you having to notice or
    compute anything by hand.
  - ADOPT a path for a legacy entry that only has a bare "name" (no
    "path" field yet) when exactly one file with that name exists.
  - Report (never silently delete) any entry whose file can no longer be
    found anywhere under data/ - pass --prune if you actually want those
    removed.

Unlike migrate_layer_names.py (which only renamed files and mapped old
values.json entries onto new names), this tool reads each raster's real
pixel values to get a statistically correct min/max - no guessing, no
manual data entry.

WHY NOT JUST float("nan") THE GAPS
-----------------------------------
A band that's effectively all-NoData computes an undefined min/max.
This script deliberately does NOT write NaN into values.json for that
case (NaN survives into values.json -> into the Suitability threshold
API response -> the exact "not valid JSON" browser error already fixed
elsewhere in this project). Entries with no valid pixels are reported
and left with min_val/max_val set to null instead - exactly like a
dataset with no stats at all looks today.

PERFORMANCE
-----------
Statistics are computed block-by-block (via rasterio's native tiling,
ds.block_windows), not by loading the whole array into memory, so this
is safe to run even on a large global raster. To avoid re-scanning
unchanged rasters on every run, each managed entry also records the
source file's modification time (as "_source_mtime", a private
bookkeeping field the rest of the app ignores); a file whose mtime
hasn't changed since the last sync is skipped by default. Pass
--force-recompute to ignore that and re-verify everything regardless.

USAGE
-----
    python sync_values_json.py --data-dir data --values-json values.json
    python sync_values_json.py --data-dir data --values-json values.json --apply

Dry run (preview only) by default; add --apply to actually write
values.json. Add --prune to also remove entries whose file no longer
exists anywhere under data/ (off by default - orphaned entries are only
reported, never silently deleted).
"""
import argparse
import math
import os
import time

import numpy as np
import rasterio


def build_path_index(data_dir):
    """Map relative path (posix-style, relative to data_dir) -> absolute path."""
    index = {}
    for root, _dirs, files in os.walk(data_dir):
        for f in files:
            if f.lower().endswith(".tif"):
                abs_path = os.path.join(root, f)
                rel = os.path.relpath(abs_path, data_dir).replace(os.sep, "/")
                index[rel] = abs_path
    return index


def build_name_index(path_index):
    """Map bare filename -> list of relative paths sharing that name.

    Used only as a fallback for legacy values.json entries that predate
    the "path" field - matching by name alone is only safe when exactly
    one file on disk currently has that name.
    """
    by_name = {}
    for rel in path_index:
        name = os.path.basename(rel)
        by_name.setdefault(name, []).append(rel)
    return by_name


def compute_min_max(abs_path):
    """Exact min/max over valid (non-NoData, finite) pixels, block-by-block.

    Returns (min, max), or (None, None) if the raster has no valid pixels
    at all (never NaN - see module docstring).
    """
    with rasterio.open(abs_path) as ds:
        nodata = ds.nodata
        nodata_is_nan = nodata is not None and isinstance(nodata, float) and math.isnan(nodata)

        running_min, running_max = None, None
        for _, window in ds.block_windows(1):
            arr = ds.read(1, window=window)
            arr = arr.astype("float64", copy=False)

            mask = ~np.isfinite(arr)  # catches NaN/inf, including undeclared fill values
            if nodata is not None and not nodata_is_nan:
                mask |= (arr == nodata)

            valid = arr[~mask]
            if valid.size == 0:
                continue
            bmin = float(valid.min())
            bmax = float(valid.max())
            running_min = bmin if running_min is None else min(running_min, bmin)
            running_max = bmax if running_max is None else max(running_max, bmax)

        return running_min, running_max


def values_differ(a, b, tolerance):
    if a is None or b is None:
        return a != b
    if a == 0 and b == 0:
        return False
    denom = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / denom > tolerance


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, help="Path to the data/ folder")
    parser.add_argument("--values-json", required=True, help="Path to values.json")
    parser.add_argument("--apply", action="store_true",
                         help="Write changes (default: dry run / preview only)")
    parser.add_argument("--prune", action="store_true",
                         help="Also remove values.json entries whose file no longer exists "
                              "anywhere under data/ (default: report only, never delete)")
    parser.add_argument("--force-recompute", action="store_true",
                         help="Recompute statistics for every file even if its mtime hasn't "
                              "changed since the last sync (default: skip unchanged files)")
    parser.add_argument("--tolerance", type=float, default=0.001,
                         help="Relative difference before a stored min/max is considered "
                              "stale and gets updated (default: 0.001 = 0.1%%)")
    args = parser.parse_args()

    import json
    with open(args.values_json, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    path_index = build_path_index(args.data_dir)
    name_index = build_name_index(path_index)

    by_path = {item["path"]: item for item in data if item.get("path")}
    by_legacy_name = {item["name"]: item for item in data if item.get("name") and not item.get("path")}

    counts = {"added": 0, "updated": 0, "unchanged": 0, "adopted": 0,
              "nodata_skipped": 0, "orphaned": 0, "pruned": 0, "ambiguous": 0}

    matched_entry_ids = set()  # id() of entries matched this run, for orphan detection below
    warned_ambiguous_names = set()  # avoid printing the same collision once per colliding file

    for rel_path, abs_path in sorted(path_index.items()):
        name = os.path.basename(rel_path)
        mtime = os.path.getmtime(abs_path)

        entry = by_path.get(rel_path)
        is_new_adoption = False

        if entry is None:
            # No path-keyed entry. Is this a legacy entry (name-only, no
            # "path" yet) that unambiguously refers to this exact file?
            candidates = name_index.get(name, [])
            legacy = by_legacy_name.get(name)
            if legacy is not None and len(candidates) == 1:
                entry = legacy
                is_new_adoption = True
            elif legacy is not None and len(candidates) > 1:
                if name not in warned_ambiguous_names:
                    print(f"AMBIGUOUS: '{name}' has a legacy (path-less) values.json entry, "
                          f"but {len(candidates)} files on disk share that name - run "
                          f"migrate_layer_names.py's 'backfill' first so entries are "
                          f"path-qualified before syncing. Skipping this name for now.")
                    warned_ambiguous_names.add(name)
                    counts["ambiguous"] += 1
                continue

        if entry is not None:
            matched_entry_ids.add(id(entry))

            if not args.force_recompute and entry.get("_source_mtime") == mtime and not is_new_adoption:
                counts["unchanged"] += 1
                continue

            new_min, new_max = compute_min_max(abs_path)

            if new_min is None:
                print(f"NO VALID DATA: {rel_path} has no non-NoData pixels - "
                      f"leaving its existing min_val/max_val untouched.")
                counts["nodata_skipped"] += 1
                continue

            old_min, old_max = entry.get("min_val"), entry.get("max_val")
            changed = values_differ(old_min, new_min, args.tolerance) or \
                values_differ(old_max, new_max, args.tolerance)

            if is_new_adoption:
                print(f"ADOPT path for legacy entry: {name}  ->  path={rel_path}"
                      + (f"  (stats also updated: [{old_min}, {old_max}] -> [{new_min}, {new_max}])"
                         if changed else "  (stats unchanged)"))
                counts["adopted"] += 1
            elif changed:
                print(f"UPDATE {rel_path}: [{old_min}, {old_max}] -> [{new_min}, {new_max}]")
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1

            if args.apply:
                entry["path"] = rel_path
                entry["name"] = name
                entry["min_val"] = new_min
                entry["max_val"] = new_max
                entry["_source_mtime"] = mtime

        else:
            # Genuinely new file - no entry anywhere.
            new_min, new_max = compute_min_max(abs_path)
            if new_min is None:
                print(f"NEW (no valid data, added with blank thresholds): {rel_path}")
                new_entry = {"name": name, "min_val": None, "max_val": None,
                             "path": rel_path, "_source_mtime": mtime}
            else:
                print(f"ADD {rel_path}: min_val={new_min}, max_val={new_max}")
                new_entry = {"name": name, "min_val": new_min, "max_val": new_max,
                             "path": rel_path, "_source_mtime": mtime}
            counts["added"] += 1
            if args.apply:
                data.append(new_entry)
                by_path[rel_path] = new_entry

    # Orphans: entries (path-keyed or legacy name-keyed) never matched above.
    kept = []
    for item in data:
        if id(item) in matched_entry_ids:
            kept.append(item)
            continue
        # Was this appended during this same run (new entry)? Those are
        # fresh and can't be orphans - `data` already contains them only
        # if --apply was passed, and they were added to matched via being
        # looked up through by_path on a later iteration in theory, but
        # simplest is: an entry with "path" set and not matched is orphaned;
        # same for a legacy name entry not matched.
        label = item.get("path") or item.get("name")
        on_disk = (item.get("path") in path_index) if item.get("path") else (
            len(name_index.get(item.get("name", ""), [])) > 0)
        if on_disk:
            kept.append(item)
            continue
        print(f"ORPHANED: {label} - no matching file found anywhere under {args.data_dir}"
              + (" (removing)" if args.prune else " (left in place - pass --prune to remove)"))
        counts["orphaned"] += 1
        if args.prune:
            counts["pruned"] += 1
        else:
            kept.append(item)

    print(f"\nAdded: {counts['added']}  Updated: {counts['updated']}  "
          f"Unchanged: {counts['unchanged']}  Adopted-path: {counts['adopted']}  "
          f"No-valid-data (skipped): {counts['nodata_skipped']}  "
          f"Ambiguous (skipped): {counts['ambiguous']}  "
          f"Orphaned: {counts['orphaned']}" + (f" (pruned: {counts['pruned']})" if args.prune else ""))

    if args.apply:
        with open(args.values_json, "w", encoding="utf-8") as fh:
            json.dump(kept, fh, indent=4)
        print(f"\nWrote {args.values_json} ({len(kept)} entries).")
    else:
        print("\nDry run - nothing written. Re-run with --apply to save.")


if __name__ == "__main__":
    main()
