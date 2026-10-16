#!/usr/bin/env python3
"""
Compare what is scoped to a set of computer / mobile device groups.

Reports ONLY scope targets (not exclusions or limitations) for:
  - macOS configuration profiles   (classic-macos-config-profiles)
  - iOS configuration profiles     (classic-mobile-config-profiles)
  - macOS App Store (VPP) apps     (classic-mac-apps)
  - iOS App Store (VPP) apps       (classic-mobile-apps)

Runs against ONE Jamf Pro instance, reading everything through jamf-cli.
Groups can be smart or static. Output is an Excel workbook:

  Summary      what was compared and how many items matched
  Comparison   one row per profile / app, one column per group
  Differences  only the rows that are not scoped to every compared group
  <group>      one sheet per group listing everything targeted at it

Usage (normally called via report-group-scope.sh):
  report-group-scope.py --url URL --token-file FILE
                        [--group "Name" ...] [--platform macos|ios|both]
                        [--output-dir DIR]

Needs Python 3.10+, jamf-cli in PATH, and openpyxl.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# --------------------------------------------------------------------------------
# JAMF-CLI HELPERS
# --------------------------------------------------------------------------------

# Same startup-check suppression as report-jamfpro-configuration.py: this script
# spawns one jamf-cli process per profile / app, so the daily update and tenant
# version checks would otherwise run hundreds of times. All write to stderr.
QUIET_FLAGS = ["--no-update-check", "--no-version-check", "--no-hints", "--no-input"]

# 4 workers with a short rest keeps a steady ~4 requests/s, below Jamf Pro limits
PREFETCH_WORKERS = 4
PREFETCH_DELAY = 0.15

AUTH_ARGS: list[str] = []


def jamf_cli_json(args: list[str]) -> Any:
    """Run a jamf-cli read and return parsed JSON. Retries once, raises on failure."""
    cmd = ["jamf-cli", *args, "--output", "json", *AUTH_ARGS, *QUIET_FLAGS]
    last = ""
    for attempt in (1, 2):
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            try:
                return json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                last = f"invalid JSON: {exc}"
        else:
            last = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        time.sleep(0.5 * attempt)
    raise RuntimeError(f"{' '.join(args)}: {last[:300]}")


def as_list(data: Any) -> list[dict]:
    """jamf-cli list output is normally a bare list; tolerate a wrapping dict."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    return []


def to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_true(value: Any) -> bool:
    return value is True or str(value).strip().lower() == "true"


# --------------------------------------------------------------------------------
# GROUPS
# --------------------------------------------------------------------------------

class Group:
    """A computer or mobile device group the user wants to compare."""

    def __init__(self, platform: str, gid: int, name: str, smart: bool):
        self.platform = platform  # "macOS" or "iOS"
        self.gid = gid
        self.name = name
        self.smart = smart

    @property
    def kind(self) -> str:
        return "Smart" if self.smart else "Static"

    @property
    def header(self) -> str:
        return f"{self.name}\n({self.platform}, {self.kind})"


def load_groups(platforms: list[str]) -> list[Group]:
    groups: list[Group] = []
    if "macOS" in platforms:
        for g in as_list(jamf_cli_json(["pro", "computer-groups", "list"])):
            gid = to_int(g.get("id"))
            if gid is not None and g.get("name"):
                groups.append(Group("macOS", gid, str(g["name"]), is_true(g.get("smartGroup"))))
    if "iOS" in platforms:
        for g in as_list(jamf_cli_json(["pro", "mobile-device-groups", "list"])):
            gid = to_int(g.get("id"))
            if gid is not None and g.get("name"):
                groups.append(Group("iOS", gid, str(g["name"]), is_true(g.get("isSmartGroup"))))
    groups.sort(key=lambda g: (g.name.lower(), g.platform))
    return groups


def pick_groups_by_name(all_groups: list[Group], wanted: list[str]) -> list[Group]:
    """Resolve --group names. A name that exists on both platforms selects both."""
    chosen: list[Group] = []
    for name in wanted:
        hits = [g for g in all_groups if g.name.lower() == name.lower()]
        if not hits:
            sys.exit(f"ERROR: no group named '{name}' on this instance "
                     f"(names are matched exactly, case-insensitive).")
        chosen.extend(hits)
    return dedupe_groups(chosen)


def dedupe_groups(groups: list[Group]) -> list[Group]:
    seen: set[tuple[str, int]] = set()
    out: list[Group] = []
    for g in groups:
        key = (g.platform, g.gid)
        if key not in seen:
            seen.add(key)
            out.append(g)
    return out


def pick_groups_interactively(all_groups: list[Group]) -> list[Group]:
    """Search-and-select loop; groups are far too many to list in one go."""
    chosen: list[Group] = []
    print("\nChoose the groups to compare (smart or static).")
    print("Type part of a group name to search. Enter 'done' when finished.\n")
    while True:
        if chosen:
            print("Selected so far: " + ", ".join(f"{g.name} ({g.platform})" for g in chosen))
        term = input("Search (or 'done'): ").strip()
        if term.lower() == "done":
            if len(chosen) < 2:
                print("Pick at least two groups to compare.")
                continue
            return chosen
        if not term:
            continue
        matches = [g for g in all_groups if term.lower() in g.name.lower()]
        if not matches:
            print("  No matches.")
            continue
        shown = matches[:40]
        for i, g in enumerate(shown, 1):
            print(f"  {i:>3}. {g.name}  [{g.platform}, {g.kind}]")
        if len(matches) > len(shown):
            print(f"  ... {len(matches) - len(shown)} more, refine your search.")
        picks = input("Numbers to add (comma separated, blank to search again): ").strip()
        for part in re.split(r"[,\s]+", picks):
            if part.isdigit() and 1 <= int(part) <= len(shown):
                chosen.append(shown[int(part) - 1])
        chosen = dedupe_groups(chosen)


# --------------------------------------------------------------------------------
# SCOPE PARSING
# --------------------------------------------------------------------------------

def scope_group_refs(value: Any) -> list[tuple[int | None, str]]:
    """Normalise one scope group field into (id, name) pairs.

    The Classic API is inconsistent about this field. It comes back as:
      ""                                          nothing scoped
      "Group A,Group B"                           comma separated names
      {"computer_group": {"id": 7, "name": "X"}}  one group, wrapped
      {"computer_group": [{"id":..,"name":..}]}   several groups, wrapped
      [{"id": 4, "name": "X"}, ...]               bare list
    """
    refs: list[tuple[int | None, str]] = []
    if not value:
        return refs
    if isinstance(value, str):
        return [(None, n.strip()) for n in value.split(",") if n.strip()]
    if isinstance(value, list):
        for item in value:
            refs.extend(scope_group_refs(item))
        return refs
    if isinstance(value, dict):
        if "id" in value or "name" in value:
            return [(to_int(value.get("id")), str(value.get("name") or ""))]
        for inner in value.values():
            refs.extend(scope_group_refs(inner))
    return refs


class Item:
    """One configuration profile or app, with the groups it targets."""

    def __init__(self, platform: str, kind: str, iid: int, name: str):
        self.platform = platform
        self.kind = kind          # "Configuration Profile" or "VPP App"
        self.iid = iid
        self.name = name
        self.all_devices = False
        self.targets: list[tuple[int | None, str]] = []
        self.error = ""

    def hits(self, group: Group) -> bool:
        if group.platform != self.platform:
            return False
        for gid, name in self.targets:
            if gid is not None:
                if gid == group.gid:
                    return True
            elif name and name.lower() == group.name.lower():
                return True
        return False


# (platform, kind, jamf-cli noun, scope group key, all-devices key)
SOURCES = [
    ("macOS", "Configuration Profile", "classic-macos-config-profiles", "computer_groups", "all_computers"),
    ("macOS", "VPP App", "classic-mac-apps", "computer_groups", "all_computers"),
    ("iOS", "Configuration Profile", "classic-mobile-config-profiles", "mobile_device_groups", "all_mobile_devices"),
    ("iOS", "VPP App", "classic-mobile-apps", "mobile_device_groups", "all_mobile_devices"),
]


def fetch_items(platforms: list[str]) -> list[Item]:
    """List every profile / app, then read each one's scope in parallel."""
    todo: list[tuple[Item, str, str, str]] = []
    for platform, kind, noun, group_key, all_key in SOURCES:
        if platform not in platforms:
            continue
        try:
            listing = as_list(jamf_cli_json(["pro", noun, "list"]))
        except RuntimeError as exc:
            sys.exit(f"ERROR: could not list {noun}: {exc}")
        for entry in listing:
            iid = to_int(entry.get("id"))
            if iid is None:
                continue
            todo.append((Item(platform, kind, iid, str(entry.get("name") or f"(id {iid})")),
                         noun, group_key, all_key))

    total = len(todo)
    done = [0]
    lock = threading.Lock()

    def fetch(job: tuple[Item, str, str, str]) -> None:
        item, noun, group_key, all_key = job
        try:
            data = jamf_cli_json(["pro", noun, "get", str(item.iid)])
            scope = data.get("scope") if isinstance(data, dict) else None
            if not isinstance(scope, dict):
                raise RuntimeError("response has no scope block")
            item.all_devices = is_true(scope.get(all_key))
            # top level only: exclusions and limitations are nested blocks
            item.targets = scope_group_refs(scope.get(group_key))
        except RuntimeError as exc:
            item.error = str(exc)
        time.sleep(PREFETCH_DELAY)
        with lock:
            done[0] += 1
            if sys.stderr.isatty() or done[0] == total:
                print(f"\r  Reading scopes: {done[0]}/{total}", end="", file=sys.stderr, flush=True)

    with ThreadPoolExecutor(max_workers=PREFETCH_WORKERS) as pool:
        list(pool.map(fetch, todo))
    print(file=sys.stderr)
    return [job[0] for job in todo]


# --------------------------------------------------------------------------------
# COMPARISON
# --------------------------------------------------------------------------------

def describe(item: Item, groups: list[Group]) -> tuple[list[Group], str]:
    """Return (groups the item targets, result label) for one item."""
    applicable = [g for g in groups if g.platform == item.platform]
    hit = [g for g in applicable if item.hits(g)]
    if len(hit) == len(applicable) and len(applicable) > 1:
        return hit, "In all groups"
    if len(hit) == 1:
        return hit, f"Only {hit[0].name}"
    return hit, "In " + ", ".join(g.name for g in hit)


# --------------------------------------------------------------------------------
# EXCEL
# --------------------------------------------------------------------------------

HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(bold=True, color="FFFFFF")
HIT_FILL = PatternFill("solid", fgColor="C6E0B4")
NA_FONT = Font(color="A6A6A6")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def write_table(ws, headers: list[str], rows: list[list], first_row: int = 1) -> None:
    for c, h in enumerate(headers, 1):
        cell = ws.cell(row=first_row, column=c, value=h)
        cell.fill, cell.font, cell.border = HEADER_FILL, HEADER_FONT, BORDER
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
    for r, row in enumerate(rows, first_row + 1):
        for c, value in enumerate(row, 1):
            cell = ws.cell(row=r, column=c, value=value)
            cell.border = BORDER
            cell.alignment = Alignment(vertical="top")
    ws.freeze_panes = ws.cell(row=first_row + 1, column=1)
    if rows:
        ws.auto_filter.ref = (f"A{first_row}:"
                              f"{get_column_letter(len(headers))}{first_row + len(rows)}")
    for c in range(1, len(headers) + 1):
        longest = max([len(str(h).split("\n")[0]) for h in [headers[c - 1]]]
                      + [len(str(r[c - 1])) for r in rows if c - 1 < len(r)] + [8])
        ws.column_dimensions[get_column_letter(c)].width = min(longest + 3, 60)


def safe_sheet_name(name: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\]", "-", name).strip()[:31] or "Group"
    candidate, n = base, 2
    while candidate.lower() in used:
        candidate = f"{base[:28]}_{n}"
        n += 1
    used.add(candidate.lower())
    return candidate


def build_workbook(instance: str, groups: list[Group], items: list[Item]) -> Workbook:
    wb = Workbook()
    used: set[str] = {"summary", "comparison", "differences"}

    # rows for items that target at least one compared group
    matrix: list[tuple[Item, list[Group], str]] = []
    for item in items:
        if item.error:
            continue
        hit, label = describe(item, groups)
        if hit:
            matrix.append((item, hit, label))
    matrix.sort(key=lambda m: (m[0].platform, m[0].kind, m[0].name.lower()))
    failed = [i for i in items if i.error]

    # ---- Summary
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "Group scope comparison"
    ws["A1"].font = Font(bold=True, size=14)
    info = [
        ("Instance", instance),
        ("Generated", datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Scope shown", "Scope targets only (exclusions and limitations are not included)"),
        ("Items checked", str(len(items))),
        ("Items that could not be read", str(len(failed))),
    ]
    for r, (k, v) in enumerate(info, 3):
        ws.cell(row=r, column=1, value=k).font = Font(bold=True)
        ws.cell(row=r, column=2, value=v)
    start = 3 + len(info) + 1
    counts = []
    for g in groups:
        n_prof = sum(1 for i, hit, _ in matrix if g in hit and i.kind == "Configuration Profile")
        n_app = sum(1 for i, hit, _ in matrix if g in hit and i.kind == "VPP App")
        counts.append([g.name, g.platform, g.kind, n_prof, n_app])
    write_table(ws, ["Group", "Platform", "Type", "Configuration Profiles", "VPP Apps"],
                counts, first_row=start)
    ws.freeze_panes = None
    ws.auto_filter.ref = None
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 60
    if failed:
        r = start + len(counts) + 2
        ws.cell(row=r, column=1, value="Could not read scope for:").font = Font(bold=True, color="C00000")
        for k, i in enumerate(failed, 1):
            ws.cell(row=r + k, column=1, value=f"{i.platform} {i.kind}: {i.name} (id {i.iid})")
            ws.cell(row=r + k, column=2, value=i.error[:200])

    # ---- Comparison and Differences
    headers = ["Platform", "Type", "Name", "ID"] + [g.header for g in groups] \
              + ["Scoped to all devices", "Result"]
    fixed = 4

    def matrix_row(item: Item, hit: list[Group], label: str) -> list:
        row: list = [item.platform, item.kind, item.name, item.iid]
        for g in groups:
            if g.platform != item.platform:
                row.append("-")
            else:
                row.append("Targeted" if g in hit else "")
        row += ["Yes" if item.all_devices else "", label]
        return row

    def style_matrix(sheet) -> None:
        sheet.row_dimensions[1].height = 45
        for r in range(2, sheet.max_row + 1):
            for c, g in enumerate(groups, fixed + 1):
                cell = sheet.cell(row=r, column=c)
                cell.alignment = Alignment(horizontal="center", vertical="top")
                if cell.value == "Targeted":
                    cell.fill = HIT_FILL
                elif cell.value == "-":
                    cell.font = NA_FONT
        for c in range(fixed + 1, fixed + len(groups) + 1):
            sheet.column_dimensions[get_column_letter(c)].width = 24

    ws = wb.create_sheet("Comparison")
    write_table(ws, headers, [matrix_row(*m) for m in matrix])
    style_matrix(ws)

    ws = wb.create_sheet("Differences")
    diff = [m for m in matrix if m[2] != "In all groups"]
    write_table(ws, headers, [matrix_row(*m) for m in diff])
    style_matrix(ws)

    # ---- one sheet per group
    names = [g.name.lower() for g in groups]
    for g in groups:
        # same name on both platforms needs the platform to tell the sheets apart
        title = f"{g.name} ({g.platform})" if names.count(g.name.lower()) > 1 else g.name
        ws = wb.create_sheet(safe_sheet_name(title, used))
        rows = [[i.kind, i.name, i.iid] for i, hit, _ in matrix if g in hit]
        write_table(ws, ["Type", "Name", "ID"], rows)

    return wb


# --------------------------------------------------------------------------------
# MAIN
# --------------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Compare group scope for config profiles and VPP apps.")
    ap.add_argument("--url", help="Jamf Pro URL (used with --token-file)")
    ap.add_argument("--token-file", help="jamf-cli token file for --url")
    ap.add_argument("--profile", help="jamf-cli profile name (alternative to --url)")
    ap.add_argument("--group", action="append", default=[],
                    help="group name to compare (repeat for each group). A name that exists "
                         "as both a computer and a mobile device group selects both; use --platform "
                         "to avoid that. Omit to pick interactively.")
    ap.add_argument("--platform", choices=["macos", "ios", "both"], default="both")
    ap.add_argument("--output-dir", default="/tmp")
    args = ap.parse_args()

    if args.url and args.token_file:
        AUTH_ARGS[:] = ["--url", args.url, "--token-file", args.token_file]
        instance = args.url
    elif args.profile:
        AUTH_ARGS[:] = ["--profile", args.profile]
        instance = args.profile
    else:
        instance = "(default jamf-cli profile)"

    platforms = {"macos": ["macOS"], "ios": ["iOS"], "both": ["macOS", "iOS"]}[args.platform]

    print(f"Reading groups from {instance} ...", file=sys.stderr)
    try:
        all_groups = load_groups(platforms)
    except RuntimeError as exc:
        sys.exit(f"ERROR: could not read groups: {exc}")
    if not all_groups:
        sys.exit("ERROR: no groups found.")

    if args.group:
        groups = pick_groups_by_name(all_groups, args.group)
    elif sys.stdin.isatty():
        groups = pick_groups_interactively(all_groups)
    else:
        sys.exit("ERROR: no --group given and not running interactively.")
    if len(groups) < 2:
        sys.exit("ERROR: pick at least two groups to compare.")

    print("Comparing: " + ", ".join(f"{g.name} ({g.platform}, {g.kind})" for g in groups),
          file=sys.stderr)
    items = fetch_items(sorted({g.platform for g in groups}))
    wb = build_workbook(instance, groups, items)

    host = urlparse(instance).hostname or re.sub(r"\W+", "-", instance)
    out_dir = Path(args.output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"group-scope-{host}-{datetime.now():%Y%m%d-%H%M%S}.xlsx"
    wb.save(out)

    failed = sum(1 for i in items if i.error)
    print(f"\nCompared {len(groups)} groups across {len(items)} profiles/apps.")
    if failed:
        print(f"WARNING: scope could not be read for {failed} item(s); see the Summary sheet.")
    print(f"Saved: {out}")


if __name__ == "__main__":
    main()
