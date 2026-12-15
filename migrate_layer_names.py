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

        old_sidecar = os.path.splitext(old_abs)[0] + ".meta.json"
        new_sidecar = os.path.splitext(new_abs)[0] + ".meta.json"
        has_sidecar = os.path.isfile(old_sidecar)
        if has_sidecar:
            print(f"    + sidecar: {os.path.basename(old_sidecar)} -> {os.path.basename(new_sidecar)}")

        entry = by_path.get(old_rel) or by_name.get(old_name)
        if entry:
            print(f"    + values.json entry updated (name + path)")
        else:
            print(f"    ! no values.json entry found for this dataset - "
                  f"thresholds will be blank for it either way")

        if args.apply:
            os.rename(old_abs, new_abs)
            if has_sidecar:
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

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
