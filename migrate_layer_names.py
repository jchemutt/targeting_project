"""
Rename Targeting Tools raster layers to category-prefixed names, and keep
values.json / <raster>.meta.json sidecars in sync.

WHY THIS EXISTS
---------------
Renaming e.g. ghana_annual_rainfall.tif -> climate_annual_rainfall.tif is
safe for the app's actual logic (country/dataset selection is driven by
folder path, never by filename). But two things key off the exact
filename and must be kept in sync by hand, which is what this script
automates:
  1. values.json's min/max threshold lookup (used by the Suitability tool)
  2. the <raster>.meta.json curated-metadata sidecar (if one exists)

Additionally, once multiple countries share the same category-based
filename (e.g. every country's rainfall layer becomes
"climate_annual_rainfall.tif"), a values.json lookup keyed by bare
filename alone can no longer tell them apart - two different countries'
entries would collide under the same key. This script back-fills a
"path" field (relative to data/) onto every values.json entry so lookups
can be disambiguated by path, matching the fix already made in
views.py's get_directory_contents().

USAGE (run on the machine where data/ and values.json actually live)
----------------------------------------------------------------------
Step 1 - ALWAYS run this first, once, before any renaming:

    python migrate_layer_names.py backfill --data-dir "C:/path/to/data" --values-json "C:/path/to/values.json"

    This previews which values.json entries would get a "path" field
    added (found by walking data/ and matching by current, still-unique,
    country-prefixed filename). Add --apply to actually write the file.

Step 2 - review/edit a rename mapping CSV (columns: old_name,new_name -
one row per dataset you want renamed; leave out any row you don't want
touched), then preview the rename:

    python migrate_layer_names.py rename mapping.csv --data-dir "C:/path/to/data" --values-json "C:/path/to/values.json"

    This walks data/ to locate each old_name (by filename, wherever it
    is), and previews: the .tif rename, the .meta.json sidecar rename
    (if one exists), and the matching values.json entry update. Add
    --apply to actually perform it.

Both commands default to a dry run (preview only, nothing written) so
you can check the plan before committing. Nothing is renamed and no file
is written unless you pass --apply.
"""
import argparse
import csv
import json
import os


def build_file_index(data_dir):
    """Map bare filename -> absolute path, for every .tif found under data_dir."""
    index = {}
    dupes = {}
    for root, _dirs, files in os.walk(data_dir):
        for f in files:
            if f.lower().endswith(".tif"):
                abs_path = os.path.join(root, f)
                if f in index and index[f] != abs_path:
                    dupes.setdefault(f, [index[f]]).append(abs_path)
                index[f] = abs_path
    return index, dupes


def rel_path(data_dir, abs_path):
    return os.path.relpath(abs_path, data_dir).replace(os.sep, "/")


def sidecar_rename_pairs(old_name, new_name):
    """(old filename, new filename) pairs for every sidecar that's keyed off
    a raster's filename, besides the raster itself.

    Three things in this project actually read metadata/stats from a file
    named after the raster, and none of them were renamed by an earlier
    version of this script - only the curated .meta.json was:
      - <raster>.meta.json       - curated metadata (title/source/units/...)
      - <raster>.xml / <stem>.xml / <stem>_tif.xml
                                 - ArcGIS ISO-19115 descriptive metadata,
                                   read by views.py's _parse_esri_metadata()
      - <raster>.aux.xml         - GDAL's own PAM sidecar, auto-read by
                                   rasterio/GDAL when the .tif is opened,
                                   holding cached STATISTICS_MIN/MAX tags
    Leaving any of these under the OLD filename after the .tif is renamed
    orphans it: the code looks for it next to the (now renamed) raster
    under the NEW name and finds nothing, silently falling back to "no
    descriptive metadata" or recomputed-from-scratch statistics.

    Three more are carried along too even though nothing currently reads
    them for correctness - leaving them mismatched is just untidy/wasteful,
    not broken:
      - <raster>.tif.ovr   - external overview/pyramid file. GDAL
                             auto-discovers this by basename match, same
                             as .aux.xml, so a stranded old-named one means
                             GDAL silently stops using the pre-built
                             overviews for this raster (slower renders,
                             not wrong data).
      - <raster>.tfw       - world file (georeferencing). Redundant with
                             the CRS/transform already embedded in the
                             GeoTIFF; nothing in this app reads it.
      - <raster>.rft.xml   - ArcGIS raster-function-template file; nothing
                             in this app reads it either.
    """
    old_stem = os.path.splitext(old_name)[0]
    new_stem = os.path.splitext(new_name)[0]
    return [
        (old_stem + ".meta.json", new_stem + ".meta.json"),
        (old_name + ".xml", new_name + ".xml"),
        (old_stem + "_tif.xml", new_stem + "_tif.xml"),
        (old_stem + ".xml", new_stem + ".xml"),
        (old_name + ".aux.xml", new_name + ".aux.xml"),
        (old_name + ".ovr", new_name + ".ovr"),
        (old_stem + ".tfw", new_stem + ".tfw"),
        (old_stem + ".rft.xml", new_stem + ".rft.xml"),
    ]


def cmd_backfill(args):
    with open(args.values_json, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    index, dupes = build_file_index(args.data_dir)
    if dupes:
        print("WARNING: these filenames exist in more than one folder under "
              "data/ RIGHT NOW - backfill can't tell them apart, so they are "
              "skipped (handle these two manually):")
        for name, paths in dupes.items():
            print(f"  {name}:")
            for p in paths:
                print(f"    - {rel_path(args.data_dir, p)}")

    updated, already_had, missing = 0, 0, []
    for item in data:
        name = item.get("name")
        if not name:
            continue
        if item.get("path"):
            already_had += 1
            continue
        abs_path = index.get(name)
        if abs_path:
            item["path"] = rel_path(args.data_dir, abs_path)
            updated += 1
        else:
            missing.append(name)

    print(f"\n{'Would backfill' if not args.apply else 'Backfilled'} "
          f"'path' for {updated} entries.")
    print(f"{already_had} entries already had a 'path' field (left alone).")
    if missing:
        print(f"{len(missing)} entries have no matching file on disk "
              f"(left without a path - harmless, just means that dataset's "
              f"values.json entry is currently unused/orphaned):")
        for m in missing:
            print(f"  - {m}")

    if args.apply:
        with open(args.values_json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=4)
        print(f"\nWrote {args.values_json}")
    else:
        print("\nDry run - nothing written. Re-run with --apply to save.")


def cmd_rename(args):
    with open(args.values_json, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    by_path = {item["path"]: item for item in data if item.get("path")}
    by_name = {item["name"]: item for item in data if item.get("name")}

    index, dupes = build_file_index(args.data_dir)

    with open(args.mapping_csv, newline="", encoding="utf-8") as fh:
        plan = [row for row in csv.DictReader(fh)
                if row.get("old_name", "").strip() and row.get("new_name", "").strip()]

    print(f"Loaded {len(plan)} rename(s) from {args.mapping_csv}\n")

    done, skipped = 0, 0
    for row in plan:
        old_name = row["old_name"].strip()
        new_name = row["new_name"].strip()
        if not new_name.lower().endswith(".tif"):
            new_name += ".tif"

        if old_name in dupes:
            print(f"SKIP {old_name}: ambiguous, exists in multiple folders "
                  f"({[rel_path(args.data_dir, p) for p in dupes[old_name]]}) "
                  f"- rename manually.")
            skipped += 1
            continue

        old_abs = index.get(old_name)
        if not old_abs:
            print(f"SKIP {old_name}: not found anywhere under {args.data_dir}")
            skipped += 1
            continue

        folder = os.path.dirname(old_abs)
        new_abs = os.path.join(folder, new_name)
        if os.path.exists(new_abs):
            print(f"SKIP {old_name}: destination already exists "
                  f"({rel_path(args.data_dir, new_abs)})")
            skipped += 1
            continue

        old_rel = rel_path(args.data_dir, old_abs)
        new_rel = rel_path(args.data_dir, new_abs)
        print(f"{old_rel}  ->  {new_rel}")

        sidecars_to_rename = []
        for old_fn, new_fn in sidecar_rename_pairs(old_name, new_name):
            old_sidecar = os.path.join(folder, old_fn)
            new_sidecar = os.path.join(folder, new_fn)
            if os.path.isfile(old_sidecar):
                sidecars_to_rename.append((old_sidecar, new_sidecar))
                print(f"    + sidecar: {old_fn} -> {new_fn}")

        entry = by_path.get(old_rel) or by_name.get(old_name)
        if entry:
            print(f"    + values.json entry updated (name + path)")
        else:
            print(f"    ! no values.json entry found for this dataset - "
                  f"thresholds will be blank for it either way")

        if args.apply:
            os.rename(old_abs, new_abs)
            for old_sidecar, new_sidecar in sidecars_to_rename:
                os.rename(old_sidecar, new_sidecar)
            if entry:
                entry["name"] = new_name
                entry["path"] = new_rel

        done += 1

    print(f"\n{done} planned, {skipped} skipped.")
    if args.apply:
        with open(args.values_json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=4)
        print(f"Wrote {args.values_json}")
    else:
        print("Dry run - no files renamed, nothing written. "
              "Re-run with --apply once this plan looks right.")


def build_any_file_index(data_dir):
    """Map bare filename -> list of absolute paths, for EVERY file under
    data_dir (not just .tif). Used by fix-sidecars to locate sidecars by
    their OLD (still globally-unique, pre-rename) filename, instead of by
    the new filename - which is no longer safe to search on once several
    countries intentionally share the same new bare name."""
    index = {}
    for root, _dirs, files in os.walk(data_dir):
        for f in files:
            index.setdefault(f, []).append(os.path.join(root, f))
    return index


def cmd_fix_sidecars(args):
    """Repair a machine where rasters were already renamed (by an older
    version of this script, or by hand) without their ArcGIS .xml /
    GDAL .aux.xml sidecars following along. Uses the same mapping CSV as
    the original rename - the .tif itself is NOT touched here, only
    whatever same-named sidecar files are still sitting under their old
    name.

    Locates each sidecar by its OLD filename (still globally unique
    pre-rename), not by the new one: searching by new filename breaks as
    soon as more than one country's .tif has already been renamed to that
    shared new name, because this project's whole point is that several
    countries now share the same new bare filename (e.g. every country's
    evapo-transpiration layer becomes climate_annual_evapo_transpiration.tif).
    That made the previous version of this command non-deterministic -
    whichever row happened to resolve to a single match at the moment it
    ran would succeed, while others silently never got a chance once a
    second same-named .tif appeared on disk.
    """
    any_index = build_any_file_index(args.data_dir)

    with open(args.mapping_csv, newline="", encoding="utf-8") as fh:
        plan = [row for row in csv.DictReader(fh)
                if row.get("old_name", "").strip() and row.get("new_name", "").strip()]

    fixed, ambiguous, none_found = 0, 0, 0
    for row in plan:
        old_name = row["old_name"].strip()
        new_name = row["new_name"].strip()
        if not new_name.lower().endswith(".tif"):
            new_name += ".tif"

        any_found = False
        for old_fn, new_fn in sidecar_rename_pairs(old_name, new_name):
            matches = any_index.get(old_fn, [])
            if not matches:
                continue
            if len(matches) != 1:
                print(f"SKIP {old_fn}: exists in multiple folders "
                      f"({[rel_path(args.data_dir, p) for p in matches]}) - "
                      f"resolve manually.")
                ambiguous += 1
                continue

            folder = os.path.dirname(matches[0])
            old_path = matches[0]
            new_path = os.path.join(folder, new_fn)
            if os.path.exists(new_path):
                print(f"SKIP (destination exists): {rel_path(args.data_dir, new_path)}")
                continue
            print(f"{rel_path(args.data_dir, old_path)}  ->  {rel_path(args.data_dir, new_path)}")
            any_found = True
            if args.apply:
                os.rename(old_path, new_path)

        if any_found:
            fixed += 1
        else:
            none_found += 1

    print(f"\n{fixed} dataset(s) had sidecar(s) relocated, {ambiguous} ambiguous (skipped), "
          f"{none_found} had none to move.")
    if not args.apply:
        print("Dry run - nothing moved. Re-run with --apply once this looks right.")


def main():
    # --data-dir/--values-json live on a shared parent parser (not the top
    # -level one) so they can be passed either before OR after the
    # subcommand name - argparse subparsers don't see options defined only
    # on the top-level parser if those options appear after the subcommand
    # token on the command line, which is exactly the order shown in this
    # script's own usage examples above.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", required=True,
                         help="Path to the data/ folder, e.g. C:/Users/jchemutt/Documents/projects/Targeting/targeting_project/data")
    common.add_argument("--values-json", required=True,
                         help="Path to values.json")

    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p1 = sub.add_parser("backfill", parents=[common],
                         help="Add a 'path' field to every values.json entry (run first, once).")
    p1.add_argument("--apply", action="store_true", help="Write changes (default: dry run / preview only).")
    p1.set_defaults(func=cmd_backfill)

    p2 = sub.add_parser("rename", parents=[common],
                         help="Apply a reviewed CSV mapping (columns: old_name,new_name).")
    p2.add_argument("mapping_csv")
    p2.add_argument("--apply", action="store_true", help="Rename files and write changes (default: dry run / preview only).")
    p2.set_defaults(func=cmd_rename)

    p3 = sub.add_parser("fix-sidecars", parents=[common],
                         help="Repair a machine where rasters were already renamed without "
                              "their .xml/.aux.xml sidecars following along. Takes the same "
                              "mapping CSV as 'rename'; does not touch the .tif files.")
    p3.add_argument("mapping_csv")
    p3.add_argument("--apply", action="store_true", help="Move sidecar files (default: dry run / preview only).")
    p3.set_defaults(func=cmd_fix_sidecars)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
