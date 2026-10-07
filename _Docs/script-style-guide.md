# MJT Script Style Guide

Conventions for scripts in this repo (`multitenant-jamf-tools`) that use the
**jamf-cli integration layer** in `_common-framework.sh` — `jc()`,
`token_for_instance`, `ensure_dependencies`, and the device-targeting pipeline.
The older curl-based scripts that call `send_curl_request` directly are a
separate family and are not the reference here.

Reference scripts: `report-app-installs.sh`, `flush-policy-logs.sh`,
`set-prestage-os-version.sh`, `report-macos-attribution.sh`,
`report-macos-blueprint-status.sh`, `configure-macos-laps.sh`,
`report-jamfpro-configuration.sh`.

---

## File structure

Sections in order, each opened by a dashed-line banner:

```
# -------------------------------------------------------------------------
# SECTION NAME
# -------------------------------------------------------------------------
```

1. Shebang
2. Header block comment
3. Pre-source variables
4. ENVIRONMENT
5. ARGS (declarations + arg loop + post-parse validation)
6. FUNCTIONS (omit when the script has none)
7. MAIN

---

## 1. Shebang

```bash
#!/bin/bash
```

---

## 2. Header block comment

`#`-prefixed block directly after the shebang, no dashes separator before it:

- One-line description
- **Flow** — `instance(s) → step → step → output`
- **Modes** / key flags if the script has distinct operating modes
- **Privileges** — the minimum API role needed
- **Usage** — one or two concrete `./scriptname.sh` invocations

```bash
#!/bin/bash

# Report blueprint / DDM status on target Macs, on one or more instances.
# Read-only.
#
# Flow: instance(s) -> targets -> output folder -> per instance: fetch DDM
#       status -> report.
#
# Modes (menu if omitted):
#   --report   List current status
#   --set      Apply changes
#
# Privileges: Read on Computers and Computer Groups.
#
# Usage:
#   ./report-macos-blueprint-status.sh -i https://tenant.jamfcloud.com \
#       --group "All Managed"
```

---

## 3. Pre-source variables

Set before sourcing the framework — the framework reads them on load:

```bash
instance_list_type="mac"   # "mac" = exclude iOS-only instances; "ios" = include all
```

Set `max_tries_override=2` only in scripts that also make direct curl calls
(see [Direct curl calls](#direct-curl-calls)). Pure jamfcli scripts omit it.

---

## 4. ENVIRONMENT section

```bash
# -------------------------------------------------------------------------
# ENVIRONMENT
# -------------------------------------------------------------------------

DIR=$(/usr/bin/dirname "$0")
source "$DIR/_common-framework.sh"

if [[ ! -d "${this_script_dir}" ]]; then
    echo "ERROR: path to repo ambiguous. Aborting."
    exit 1
fi
```

Always use `/usr/bin/dirname` (fully-qualified). Check for a companion `.py`
file here if the script depends on one:

```bash
python_script="$DIR/report-jamfpro-configuration.py"
if [[ ! -f "$python_script" ]]; then
    echo "ERROR: report-jamfpro-configuration.py not found alongside this script."
    exit 1
fi
```

---

## 5. ARGS section

### Declarations

Declare all variables at the top of ARGS with their defaults:

```bash
# -------------------------------------------------------------------------
# ARGS
# -------------------------------------------------------------------------

mode=""
dry_run=0
output_dir=""
target_mode=""
target_values=()
group_name=""
```

### Argument loop

```bash
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        -il|--instance-list)  shift; chosen_instance_list_file="$1" ;;
        -i|--instance)        shift; chosen_instance="$1" ;;
        -a|--all-instances)   all_instances=1 ;;
        --id|--client-id)         shift; chosen_id="$1" ;;
        -x|--nointeraction)       no_interaction=1 ;;
        -v|--verbose)             verbose=1 ;;
        -j|--jamf-cli)            shift; jamf_cli_path="$1" ;;
        -o|--output-dir)          shift; output_dir="$1" ;;
        -y|--yes)                 assume_yes=1 ;;
        -n|--dry-run)             dry_run=1 ;;
        --serial|--name|--name-match|--group|--all-devices)
            parse_target_arg "$@" || exit 1
            shift "$target_args_used"
            continue
            ;;
        -h|--help)
            # ... see Help below ...
            exit 0
            ;;
        *)
            echo "ERROR: unknown option: $1 (see --help)"
            exit 1
            ;;
    esac
    shift
done
```

**Standard flags — include all of these in every jamfcli script:**

| Flag | Sets | Notes |
|---|---|---|
| `-il \| --instance-list` | `chosen_instance_list_file` | Without `.txt` |
| `-i \| --instance` | `chosen_instance="$1"` | Use `chosen_instances+=("$1")` if the script accepts multiple |
| `-a \| --all-instances` | `all_instances=1` | Add `\| --all` alias for scripts invoked from scripts/launchers |
| `--id \| --client-id` | `chosen_id` | |
| `-x \| --nointeraction` | `no_interaction=1` | |
| `-v \| --verbose` | `verbose=1` | |
| `-j \| --jamf-cli` | `jamf_cli_path` | |
| `-o \| --output-dir` | `output_dir` | |
| `-h \| --help` | — | |

Add `-y|--yes` and `-n|--dry-run` for scripts that write to Jamf Pro.

### Post-parse validation

Validate immediately after the loop — mutually exclusive flags, required
combinations, non-interactive requirements:

```bash
if [[ $scope_flags -gt 1 ]]; then
    echo "ERROR: use only one of --policy-id / --policy-name / --policy-keyword."
    exit 1
fi

interactive=1
[[ "${no_interaction:-0}" -eq 1 || ! -t 0 ]] && interactive=0
if [[ $interactive -eq 0 ]]; then
    require_device_target || exit 1
fi
```

### Help text

Inline `echo` statements in the `-h|--help` case — no separate `usage()`
function. Script-specific flags first, then target/platform helpers, then MJT
flags at the end:

```bash
        -h|--help)
            echo "Usage: $0 [MJT flags] [--macos|--ios] [target flags] [--report|--set]"
            echo ""
            echo "Mode (menu if omitted):"
            echo "  --report                 Read-only"
            echo "  --set                    Apply changes"
            echo "  -n  | --dry-run          Preview; write nothing"
            echo "  -y  | --yes              Skip confirmation prompts"
            echo ""
            print_platform_usage          # for platform-aware scripts
            echo ""
            print_target_usage            # for scripts with device targeting
            echo ""
            echo "Output:"
            echo "  -o  | --output-dir DIR   /tmp or ~/Desktop if omitted"
            echo ""
            echo "MJT flags:"
            echo "  -il | --instance-list FILENAME"
            echo "  -i  | --instance URL"
            echo "  -a  | --all-instances"
            echo "  --id | --client-id CLIENT_ID"
            echo "  -x  | --nointeraction"
            echo "  -v  | --verbose"
            echo "  -j  | --jamf-cli PATH"
            exit 0
            ;;
```

`print_platform_usage` and `print_target_usage` are framework functions that
emit the standard platform and target flag descriptions. Omit whichever doesn't
apply.

---

## 6. FUNCTIONS section

All helper functions before MAIN:

```bash
# -------------------------------------------------------------------------
# FUNCTIONS
# -------------------------------------------------------------------------

fetch_things() {
    local id="$1"
    jc pro things get --id "$id" --output json 2>/dev/null
}
```

Use `choose_from_menu` (framework) for interactive menus — do not roll your own
`read -r -p` menu loops:

```bash
choose_mode() {
    [[ -n "$mode" ]] && return 0
    choose_from_menu 1 "What do you want to do?" \
        "Report  - read-only" \
        "Set     - apply changes" || exit 1
    case "$menu_choice" in
        1) mode="report" ;;
        2) mode="set" ;;
    esac
}
```

---

## 7. MAIN section

Long scripts split MAIN into multiple named sub-sections (e.g. INSTANCE
SELECTION, PLATFORM / TARGETS, OUTPUT), each with its own dashed-line banner.
The ordering is always: dependencies → workdir/trap → instance selection →
per-instance work → output.

### Dependency checks

First thing in MAIN, before any filesystem work or instance selection:

```bash
ensure_dependencies jamf-cli jq "openpyxl?" || exit 1
```

- Bare name (`jamf-cli`, `jq`, `python3.10`) — required; script exits if absent.
- `?` suffix (`"openpyxl?"`) — optional; install is offered but the script
  continues without it (typically falling back from `.xlsx` to `.csv`).

Recognised names with built-in resolution: `jamf-cli`, `jq`, `autopkg`,
`python3.X`, any PyPI package name.

### Temp directory and EXIT trap

Create the temp directory immediately after dependency checks and register the
EXIT trap at the same time:

```bash
workdir=$(/usr/bin/mktemp -d "${output_location}/scriptname.XXXXXX")
trap 'remove_jamfcli_token; /bin/rm -rf "$workdir"' EXIT
```

`output_location` is `/tmp/mjt` (set by the framework). Use
`"${output_location:-/tmp}"` if you want a defensive fallback.

The trap **must** include `remove_jamfcli_token` for any script that calls
`token_for_instance` or `choose_single_instance`. For scripts with no workdir:

```bash
trap remove_jamfcli_token EXIT
```

### Instance selection and authentication

#### Pattern A — single instance

Use when the script must know which instance it is on before interacting with
the user (device targeting, guided multi-step workflows):

```bash
# after ensure_dependencies, workdir, and trap are set up:
announce_instances
choose_single_instance || exit 1
# jss_instance, jss_url, and the token file are now set; use jc() freely
```

`choose_single_instance` wraps `choose_destination_instances` + `token_for_instance`.

#### Pattern B — multi-instance loop

Use when the same independent operation runs on each instance in turn:

```bash
# after ensure_dependencies and trap are set up:
announce_instances
choose_destination_instances
choose_output_dir || exit 1

for instance in "${instance_choice_array[@]}"; do
    jss_instance="$instance"
    echo
    echo "Processing $jss_instance..."

    if ! token_for_instance; then
        echo "   [$jss_instance] could not obtain a token. Skipping." >&2
        continue
    fi

    # jc() calls here ...

    remove_jamfcli_token
done
```

Call `remove_jamfcli_token` at the end of each per-instance block — not just in
the EXIT trap. Use `continue` on per-instance failure, not `exit`.

### The `jc()` wrapper

```
jc SUBCOMMAND [args]  →  "$jamf_cli_path" SUBCOMMAND --url "$jss_url" --token-file "$token_file_for_jamfcli"
```

`jss_url` and `token_file_for_jamfcli` are set by `token_for_instance` /
`choose_single_instance`. Do not set them by hand.

```bash
jc pro computer-prestages list -o json 2>/dev/null
jc pro local-admin-password settings get --output json
jc pro classic-policies list --output json
```

Use `"$jq_bin"` (set by `ensure_dependencies jq`) rather than a hardcoded path
when piping `jc` output through `jq`.

### Direct curl calls

Some operations are not yet in jamfcli (e.g. Classic API DELETE endpoints).
After `token_for_instance` has run, `$token` and `$jss_url` are available for
bare curl calls:

```bash
status=$(/usr/bin/curl -s -o /dev/null -w "%{http_code}" -X DELETE \
    -H "Authorization: Bearer $token" \
    "${jss_url%/}/JSSResource/logflush/policy/id/${pid}/interval/${interval}")
```

Do **not** call `set_credentials` again or reset `jss_url` — both are already
set correctly. Set `max_tries_override=2` before the framework source line when
the script uses curl.

### Confirmation prompts

Use `confirm()` (framework function) for any destructive action. It
automatically answers Y when `assume_yes=1` (set by `-y|--yes` or `-x`):

```bash
confirm "Apply changes to $jss_instance?" || { echo "Skipping."; continue; }
```

When non-interactive mode should skip the confirmation entirely (not just
auto-answer it), guard with `$interactive`:

```bash
if [[ $interactive -eq 1 ]]; then
    confirm "Apply these changes?" || { echo "Cancelled."; exit 0; }
fi
```

The distinction: `confirm` with `assume_yes` keeps the code path but bypasses
the prompt. The `$interactive` guard skips the entire block when stdin is not a
terminal (e.g. piped or scripted invocation).

### Output file naming

```bash
timestamp=$(/bin/date '+%Y%m%d-%H%M%S')
output_csv="${output_dir}/scriptname_$(url_host "$jss_instance")_${timestamp}.csv"
output_xlsx="${output_dir}/scriptname_$(url_host "$jss_instance")_${timestamp}.xlsx"
```

For platform-aware reports include `$(platform_slug)`:

```bash
csv_file="${output_dir}/report-app-installs_$(platform_slug)_$(url_host "$jss_instance")_${timestamp}.csv"
```

For scripts that produce reports with links or formatted cells, try Excel and
fall back to CSV:

```bash
final_output=$(csv_to_xlsx "$output_csv" "$output_xlsx" "Sheet Title" <hyperlink_col_or_0>)
echo "Saved to: $final_output"
```

`csv_to_xlsx` returns the `.xlsx` path on success or the `.csv` path if
`openpyxl` is absent, and deletes the `.csv` on success. Scripts that output
plain data (e.g. `report-app-installs.sh`) write `.csv` directly without
attempting xlsx conversion.

Use `choose_output_dir || exit 1` to ask the user for `/tmp` or `~/Desktop`
when `-o` was not passed. Call it before the instance loop.

---

## Device targeting

Use the framework's targeting pipeline — not `generate_computer_list`,
`get_computers_in_group`, or `get_mobile_devices_in_group`:

```bash
# In the arg loop
--serial|--name|--name-match|--group|--all-devices)
    parse_target_arg "$@" || exit 1
    shift "$target_args_used"
    continue
    ;;

# In the help block
print_target_usage

# In MAIN, after instance selection
if [[ -z "$target_mode" ]]; then
    choose_device_targets || exit 1
fi
resolve_target_serials    # populates $resolved_serials
```

Bulk fetch (faster than per-device calls on large fleets):

```bash
fetch_inventory_list GENERAL HARDWARE APPLICATIONS > "$raw_file"
normalise_device_list < "$raw_file" > "$records_file"
```

Per-device fetch:

```bash
raw=$(fetch_device_by_serial "$serial" GENERAL HARDWARE APPLICATIONS)
norm=$(printf '%s' "$raw" | normalise_device_json)
```

`normalise_device_json` output shape:
`serial`, `device_id`, `name`, `username`, `last_seen`, `last_seen_display`,
`days_since`, `os_version`, `model`, `apps[]` (`{name, id, version}`).

### Platform selection

Scripts covering both macOS and iOS add `--macos`/`--ios` in the arg loop and
call `choose_device_platform` in MAIN:

```bash
# arg loop
--macos|--mac|--ios|--ipados|--mobile) parse_platform_arg "$1" ;;

# MAIN, before instance selection
choose_device_platform || exit 1
```

macOS-only scripts set `device_platform="computer"` in ARGS and omit the flag
and menu.

---

## Shell standards

### Fully-qualified binary paths

```
/usr/bin/dirname   /usr/bin/mktemp   /bin/rm      /bin/date
/usr/bin/python3   /usr/bin/tr       /usr/bin/sed  /usr/bin/awk
/usr/bin/wc        /bin/cat          /usr/bin/grep /usr/bin/seq
/bin/sleep         /bin/mkdir        /usr/bin/curl
```

Use `"$jq_bin"` (set by `ensure_dependencies jq`) instead of the hardcoded
`/usr/bin/jq` path.

### Conditionals, naming, logging, quoting

- Conditionals: `[[ ]]` not `[ ]`
- Variables and functions: `snake_case`
- Log output inside functions: `echo "   [function_name] message"` (three
  spaces, name in brackets)
- Top-level error messages: `echo "ERROR: ..."` (no prefix)
- Quote all variable expansions: `"$jss_instance"`, `"${output_dir}"`,
  `"${instance_choice_array[@]}"`

---

## Inline Python

Pass data via environment variables:

```bash
J_FILTER="$term" /usr/bin/python3 -c '
import os, sys
term = os.environ.get("J_FILTER", "").lower()
'
```

Multi-line: heredoc `<<'PY'`. Complex logic: write a file to the workdir and
invoke it via `"$mjt_python"`:

```bash
/bin/cat > "${workdir}/process.py" << 'PYEOF'
# ...
PYEOF
"$mjt_python" "${workdir}/process.py" "$arg1"
```

`$mjt_python` is set by `ensure_dependencies python3.X`. Use it when a specific
version or package is needed. Use `/usr/bin/python3` for simple inline scripts
with no special requirements.

---

## Companion `.py` scripts

The shell wrapper's role:

1. Instance selection and Keychain auth (MJT framework)
2. `ensure_dependencies jamf-cli python3.10 openpyxl || exit 1`
3. Put `jamf-cli` on `$PATH` if the Python script calls it directly:
   `export PATH="$(/usr/bin/dirname "$jamf_cli_path"):$PATH"`
4. Pass `--url "$jss_instance"` and `--token-file "$token_file_for_jamfcli"` to
   the Python script (bypasses jamfcli's profile picker).
5. Call `remove_jamfcli_token` between instances.

---

## Common mistakes

| Wrong | Right |
|---|---|
| `DIR=$(dirname "$0")` | `DIR=$(/usr/bin/dirname "$0")` |
| `python3` / `jq` / `curl` (bare) | `/usr/bin/python3`, `"$jq_bin"`, `/usr/bin/curl` |
| `rm -rf "$workdir"` | `/bin/rm -rf "$workdir"` |
| `exit` on per-instance failure in a loop | `continue` |
| Calling `jc` before `token_for_instance` | `token_for_instance` or `choose_single_instance` first |
| `mktemp -d /tmp/scriptname.XXXXXX` | `mktemp -d "${output_location}/scriptname.XXXXXX"` |
| No EXIT trap | `trap 'remove_jamfcli_token; /bin/rm -rf "$workdir"' EXIT` |
| Setting `jss_url` by hand | Set by `token_for_instance` — do not override |
| `set_credentials` + `jss_url=` before each call | `token_for_instance` once per instance, `jc()` for all calls |
| `generate_computer_list` / `get_computers_in_group` | `parse_target_arg` → `resolve_target_serials` → `fetch_inventory_list` |
| Ad-hoc `read -r -p "Are you sure"` prompt | `confirm "message"` (framework function; respects `assume_yes`) |
| `resolve_jamf_cli || exit 1` alone | `ensure_dependencies jamf-cli jq "openpyxl?" || exit 1` (checks all deps together) |
| `usage()` function | Inline `echo` in `-h\|--help` case |
| Manual `if/elif` to echo chosen instances | `announce_instances` |
