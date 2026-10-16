#!/bin/bash

# --------------------------------------------------------------------------------
# MJT wrapper for report-group-scope.py
# Compares which configuration profiles and VPP apps are scoped (as targets) to
# two or more computer / mobile device groups, smart or static, on ONE instance,
# and writes the result to an Excel workbook.
# Handles instance selection and Keychain auth, then invokes the Python script
# with --url and --token-file so it bypasses jamf-cli's profile picker.
# --------------------------------------------------------------------------------

instance_list_type="mac"

# --------------------------------------------------------------------------------
# ENVIRONMENT
# --------------------------------------------------------------------------------

DIR=$(/usr/bin/dirname "$0")
source "$DIR/_common-framework.sh"

if [[ ! -d "${this_script_dir}" ]]; then
    echo "ERROR: path to repo ambiguous. Aborting."
    exit 1
fi

python_script="$DIR/report-group-scope.py"
if [[ ! -f "$python_script" ]]; then
    echo "ERROR: report-group-scope.py not found alongside this script."
    exit 1
fi

# --------------------------------------------------------------------------------
# ARGS
# --------------------------------------------------------------------------------

forward_args=()
output_dir=""
platform=""
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        -il|--instance-list) shift; chosen_instance_list_file="$1" ;;
        -i|--instance)       shift; chosen_instance="$1" ;;
        --id|--client-id)    shift; chosen_id="$1" ;;
        -x|--nointeraction)  no_interaction=1 ;;
        -o|--output-dir)     shift; output_dir="$1" ;;
        --platform)          shift; platform="$1" ;;
        -g|--group)          shift; forward_args+=(--group "$1") ;;
        -h|--help)
            echo "Usage: $0 [-il INSTANCE_LIST] [-i INSTANCE_URL] [--platform macos|ios|both] [-g GROUP ...]"
            echo ""
            echo "Compares configuration profile and VPP app scope targets across groups."
            echo "Runs against one instance. Groups can be smart or static."
            echo ""
            echo "  -il | --instance-list FILENAME   instance list (without .txt)"
            echo "  -i  | --instance URL             instance to report on"
            echo "  --id | --client-id CLIENT_ID     use specified client ID"
            echo "  --platform macos|ios|both        which platform(s) to compare (prompts if omitted)"
            echo "  -g  | --group NAME               group to compare, repeat for each (prompts if omitted)"
            echo "  -o  | --output-dir DIR           output folder (prompts /tmp or ~/Desktop if omitted)"
            echo "  -x  | --nointeraction            never prompt (needs -i, --platform and two -g)"
            exit 0
            ;;
        *) echo "ERROR: unknown option: $1"; exit 1 ;;
    esac
    shift
done

# --------------------------------------------------------------------------------
# MAIN
# --------------------------------------------------------------------------------

# the Python script needs 3.10+ with openpyxl
ensure_dependencies jamf-cli python3.10 openpyxl || exit 1
# the Python script finds jamf-cli on PATH
export PATH="$(/usr/bin/dirname "$jamf_cli_path"):$PATH"

choose_destination_instances

if [[ ${#instance_choice_array[@]} -ne 1 ]]; then
    echo "ERROR: this report runs against one instance at a time."
    exit 1
fi
jss_instance="${instance_choice_array[0]}"

if [[ -z "$platform" ]]; then
    platform="both"
    if [[ -t 0 && "${no_interaction:-0}" -ne 1 ]] \
        && choose_from_menu 3 "Which platform(s) to compare:" "macOS" "iOS" "macOS and iOS"; then
        case "$menu_choice" in
            1) platform="macos" ;;
            2) platform="ios" ;;
            *) platform="both" ;;
        esac
    fi
fi

choose_output_dir || exit 1

trap remove_jamfcli_token EXIT

echo ""
echo "Running report-group-scope on $jss_instance ..."

if ! token_for_instance "$jss_instance"; then
    echo "ERROR: could not obtain token for $jss_instance"
    exit 1
fi

"$mjt_python" "$python_script" \
    --url "$jss_instance" \
    --token-file "$token_file_for_jamfcli" \
    --platform "$platform" \
    --output-dir "$output_dir" \
    "${forward_args[@]}"

echo ""
echo "Finished."
echo ""
