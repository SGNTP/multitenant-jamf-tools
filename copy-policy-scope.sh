#!/bin/bash

# --------------------------------------------------------------------------------
# Bulk scope changes for Jamf Pro policies, across multiple instances:
#   - COPY the scope (computer groups, exclusions, limitations) from one or more
#     policies to their counterpart target policies (modes 1-3 below)
#   - REMOVE named computer groups from the main scope of listed policies (mode 4)
#
# Three policy-selection modes:
#
# 1. Explicit pair:
#    --source "Policy A" --target "Policy B" [--target "Policy C"]
#    Copies scope from Policy A into every --target policy.
#
# 2. Bulk replace (--replace OLD NEW):
#    Provide one or more --source names; the target for each is derived by
#    substituting OLD for NEW in the source name. Useful for version bumps.
#
# 3. Arbitrary pairs (--pair SOURCE TARGET):
#    Repeatable. Each --pair specifies an independent source→target mapping.
#    Use when source and target names share no common substitution pattern.
#
# 4. Remove group (--remove-group NAME --policy POLICY):
#    Both options repeatable. Removes each named computer group from the main scope
#    (targets only; exclusions and limitations are untouched) of every --policy.
#    Policies that don't contain the group are reported and skipped.
#
# Two scope-application modes (modes 1-3):
#
# Default: replace the target's entire scope with the (optionally filtered) source scope.
#
# --merge-exclusions: keep the target's existing scope untouched; only add exclusion
#   groups from the source that are not already present in the target (by name).
#   Combined with --filter-group-name to skip year-versioned groups.
#   Use for Ongoing policies where the 2026 target scope should stay as-is but
#   should gain any new exclusions carried in the 2025 source.
#
# USAGE EXAMPLES:
#
#   # Ongoing — merge exclusions from 2025 into 2026, skipping 2025-named groups
#   ./copy-policy-scope.sh --replace 2025 2026 --merge-exclusions --filter-group-name 2025 \
#     --source "Jamf Auto Update - Adobe Photoshop 2025 - Ongoing" \
#     --il djmobi --all --dry-run
#
#   # Self Service — full scope replace
#   ./copy-policy-scope.sh --replace 2025 2026 \
#     --source "Jamf Auto Update - Adobe Photoshop 2025 - Self Service" \
#     --il djmobi --all --confirm
# --------------------------------------------------------------------------------

# reduce the curl tries
max_tries_override=2

# set instance list type
instance_list_type="mac"

# --------------------------------------------------------------------------------
# ENVIRONMENT CHECKS
# --------------------------------------------------------------------------------

DIR=$(dirname "$0")
source "$DIR/_common-framework.sh"

if [[ ! -d "${this_script_dir}" ]]; then
    echo "ERROR: path to repo ambiguous. Aborting."
    exit 1
fi

workdir="/Users/Shared/Jamf/CopyPolicyScope"
mkdir -p "$workdir"

# --------------------------------------------------------------------------------
# FUNCTIONS
# --------------------------------------------------------------------------------

usage() {
    cat <<'USAGE'
Usage:
./set_credentials.sh               - set the Keychain credentials

Instance selection:
-il FILENAME (without .txt)        - instance list filename (must exist in instance-lists/)
-i JSS_URL                         - perform action on a single instance
--all                              - perform action on ALL instances in the instance list
--user | --client-id CLIENT_ID     - use the specified client ID or username

Policy selection (Mode 1 — explicit pair):
--source POLICY_NAME               - source policy to copy scope FROM
--target POLICY_NAME               - target policy to copy scope TO (repeatable)

Policy selection (Mode 2 — bulk replace):
--replace OLD NEW                  - derive each target by replacing OLD with NEW in the source name
--source POLICY_NAME               - source policy (repeatable; target = source with OLD→NEW applied)

Policy selection (Mode 3 — arbitrary pairs):
--pair SOURCE TARGET               - explicit source→target pair (repeatable; use when names share
                                     no common substitution pattern)

Policy selection (Mode 4 — remove group from scope):
--remove-group GROUP_NAME          - computer group to remove from the main scope (repeatable)
--policy POLICY_NAME               - policy to remove it from (repeatable)

Scope options:
--merge-exclusions                 - instead of replacing the target's scope, keep it as-is and only
                                     add exclusion groups from the source that aren't already present
                                     (matched by name). Use for Ongoing policies.
--merge-scope-groups               - like --merge-exclusions but for the main scope computer_groups.
                                     Keeps the target's existing scope and adds missing groups from the
                                     source. Can be combined with --merge-exclusions.
--filter-group-name PATTERN        - remove groups whose name contains PATTERN from the source before
                                     applying. Repeatable. Use with --merge-exclusions to skip
                                     year-versioned groups (e.g. --filter-group-name 2025).

Other options:
--confirm                          - skip confirmation prompt
--dry-run                          - show what would be done without making changes
-v                                 - verbose output
USAGE
}

url_encode() {
    /usr/bin/python3 -c "import urllib.parse, sys; print(urllib.parse.quote(sys.argv[1]))" "$1"
}

get_policy_xml() {
    local policy_name="$1"
    local encoded_name
    encoded_name=$(url_encode "$policy_name")

    curl_url="$jss_url/JSSResource/policies/name/$encoded_name"
    curl_args=("--request" "GET" "--header" "Accept: application/xml")
    send_curl_request

    if [[ "$http_response" == "404" || "$curl_failed" == "true" ]]; then
        echo "   [get_policy_xml] Policy not found: '$policy_name'"
        return 1
    fi
    return 0
}

extract_scope() {
    local xml_file="$1"
    /usr/bin/xmllint --xpath "//policy/scope" "$xml_file" 2>/dev/null
}

extract_policy_id() {
    local xml_file="$1"
    /usr/bin/xmllint --xpath "//policy/general/id/text()" "$xml_file" 2>/dev/null
}

# Remove computer_group / mobile_device_group entries whose <name> contains any
# of the patterns passed as arguments. Reads scope XML from $1, prints filtered XML.
filter_scope_xml() {
    local scope_xml="$1"
    shift
    local patterns=("$@")
    if [[ ${#patterns[@]} -eq 0 ]]; then
        printf '%s' "$scope_xml"
        return
    fi

    /usr/bin/python3 - "$scope_xml" "${patterns[@]}" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET

scope_xml = sys.argv[1]
patterns = sys.argv[2:]

root = ET.fromstring(scope_xml)

group_paths = [
    "computer_groups/computer_group",
    "exclusions/computer_groups/computer_group",
    "exclusions/mobile_device_groups/mobile_device_group",
    "limitations/computer_groups/computer_group",
    "limitations/mobile_device_groups/mobile_device_group",
    "mobile_device_groups/mobile_device_group",
]

for path in group_paths:
    parts = path.rsplit("/", 1)
    parent_path = parts[0] if len(parts) > 1 else "."
    tag = parts[-1]
    parent = root.find(parent_path)
    if parent is None:
        continue
    to_remove = [g for g in parent.findall(tag)
                 if any(p in (g.findtext("name") or "") for p in patterns)]
    for g in to_remove:
        parent.remove(g)

ET.indent(root, space="    ")
print(ET.tostring(root, encoding="unicode"))
PYEOF
}

# Merge main scope computer_groups from source_scope into target_scope.
# Groups already present in target (by name) are skipped.
# Prints the merged target scope XML.
merge_scope_groups_xml() {
    local source_scope="$1"
    local target_scope="$2"

    /usr/bin/python3 - "$source_scope" "$target_scope" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET

source_root = ET.fromstring(sys.argv[1])
target_root = ET.fromstring(sys.argv[2])

scope_group_tags = [
    ("computer_groups", "computer_group"),
    ("mobile_device_groups", "mobile_device_group"),
]

for parent_path, tag in scope_group_tags:
    source_parent = source_root.find(parent_path)
    if source_parent is None:
        continue
    source_groups = source_parent.findall(tag)
    if not source_groups:
        continue

    target_parent = target_root.find(parent_path)
    if target_parent is None:
        parts = parent_path.split("/")
        current = target_root
        for part in parts:
            child = current.find(part)
            if child is None:
                child = ET.SubElement(current, part)
            current = child
        target_parent = current

    existing_names = {g.findtext("name") for g in target_parent.findall(tag)}

    added = []
    for group in source_groups:
        name = group.findtext("name") or ""
        if name and name not in existing_names:
            target_parent.append(group)
            existing_names.add(name)
            added.append(name)

    if added:
        print(f"      Adding scope {tag}s: {', '.join(added)}", file=sys.stderr)

ET.indent(target_root, space="    ")
print(ET.tostring(target_root, encoding="unicode"))
PYEOF
}

# Merge exclusion groups from source_scope into target_scope.
# Groups already present in target (by name) are skipped.
# Prints the merged target scope XML.
merge_exclusions_xml() {
    local source_scope="$1"
    local target_scope="$2"

    /usr/bin/python3 - "$source_scope" "$target_scope" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET

source_root = ET.fromstring(sys.argv[1])
target_root = ET.fromstring(sys.argv[2])

# Group types that live under <exclusions>
exclusion_group_tags = [
    ("exclusions/computer_groups", "computer_group"),
    ("exclusions/mobile_device_groups", "mobile_device_group"),
]

for parent_path, tag in exclusion_group_tags:
    source_parent = source_root.find(parent_path)
    if source_parent is None:
        continue
    source_groups = source_parent.findall(tag)
    if not source_groups:
        continue

    # Ensure the target has this parent element, creating it if absent
    target_parent = target_root.find(parent_path)
    if target_parent is None:
        # Create any missing intermediate elements
        parts = parent_path.split("/")
        current = target_root
        for part in parts:
            child = current.find(part)
            if child is None:
                child = ET.SubElement(current, part)
            current = child
        target_parent = current

    # Collect names already in target
    existing_names = {g.findtext("name") for g in target_parent.findall(tag)}

    added = []
    for group in source_groups:
        name = group.findtext("name") or ""
        if name and name not in existing_names:
            target_parent.append(group)
            existing_names.add(name)
            added.append(name)

    if added:
        print(f"      Adding {tag}s: {', '.join(added)}", file=sys.stderr)

ET.indent(target_root, space="    ")
print(ET.tostring(target_root, encoding="unicode"))
PYEOF
}

# PUT a scope XML fragment to the policy with the given ID.
put_policy_scope() {
    local policy_id="$1"
    local scope_xml="$2"
    local put_xml_file="$workdir/put_payload_$$.xml"

    printf '<?xml version="1.0" encoding="UTF-8"?><policy>%s</policy>' "$scope_xml" > "$put_xml_file"

    curl_url="$jss_url/JSSResource/policies/id/$policy_id"
    curl_args=(
        "--request" "PUT"
        "--header" "Content-Type: application/xml"
        "--data-binary" "@$put_xml_file"
    )
    unset curl_failed
    send_curl_request
    rm -f "$put_xml_file"

    if [[ "$curl_failed" == "true" || "$http_response" == "4"* || "$http_response" == "5"* ]]; then
        echo "   ERROR: PUT failed (HTTP $http_response) for policy ID $policy_id."
        return 1
    fi

    echo "   SUCCESS: Scope updated (HTTP $http_response)."
    return 0
}

# Remove the computer group named $2 from the main scope computer_groups in scope XML $1.
# Prints the modified scope XML on stdout and the number of groups removed on stderr.
remove_group_xml() {
    local scope_xml="$1"
    local group_name="$2"

    /usr/bin/python3 - "$scope_xml" "$group_name" <<'PYEOF'
import sys
import xml.etree.ElementTree as ET

root = ET.fromstring(sys.argv[1])
group_name = sys.argv[2]

parent = root.find("computer_groups")
removed = 0
if parent is not None:
    for g in parent.findall("computer_group"):
        if g.findtext("name") == group_name:
            parent.remove(g)
            removed += 1

print(removed, file=sys.stderr)
ET.indent(root, space="    ")
print(ET.tostring(root, encoding="unicode"))
PYEOF
}

copy_scope_to_target() {
    local source_name="$1"
    local target_name="$2"

    echo "   Source : '$source_name'"
    echo "   Target : '$target_name'"

    # --- Get source policy ---
    unset curl_failed
    get_policy_xml "$source_name" || return 1
    local source_xml_file="$workdir/source_policy_$$.xml"
    cp "$curl_output_file" "$source_xml_file"

    local source_scope
    source_scope=$(extract_scope "$source_xml_file")
    if [[ -z "$source_scope" ]]; then
        echo "   ERROR: Could not extract scope from source policy."
        rm -f "$source_xml_file"
        return 1
    fi
    echo "   Scope extracted from source policy."

    if [[ ${#filter_group_patterns[@]} -gt 0 ]]; then
        source_scope=$(filter_scope_xml "$source_scope" "${filter_group_patterns[@]}")
        echo "   Filtered groups matching: ${filter_group_patterns[*]}"
    fi

    # --- Get target policy ---
    unset curl_failed
    get_policy_xml "$target_name" || { rm -f "$source_xml_file"; return 1; }
    local target_xml_file="$workdir/target_policy_$$.xml"
    cp "$curl_output_file" "$target_xml_file"

    local target_id
    target_id=$(extract_policy_id "$target_xml_file")
    if [[ -z "$target_id" ]]; then
        echo "   ERROR: Could not determine ID of target policy."
        rm -f "$source_xml_file" "$target_xml_file"
        return 1
    fi
    echo "   Target policy ID: $target_id"

    # --- Build the final scope to apply ---
    local final_scope
    if [[ "$merge_exclusions" -eq 1 || "$merge_scope_groups" -eq 1 ]]; then
        local target_scope
        target_scope=$(extract_scope "$target_xml_file")
        local mode_desc=""
        [[ "$merge_scope_groups" -eq 1 ]] && mode_desc+="scope groups"
        [[ "$merge_exclusions" -eq 1 && "$merge_scope_groups" -eq 1 ]] && mode_desc+=" + "
        [[ "$merge_exclusions" -eq 1 ]] && mode_desc+="exclusions"
        echo "   Mode: merge ${mode_desc} into existing target scope"
        final_scope="$target_scope"
        if [[ "$merge_scope_groups" -eq 1 ]]; then
            final_scope=$(merge_scope_groups_xml "$source_scope" "$final_scope")
        fi
        if [[ "$merge_exclusions" -eq 1 ]]; then
            final_scope=$(merge_exclusions_xml "$source_scope" "$final_scope")
        fi
    else
        echo "   Mode: replace target scope"
        final_scope="$source_scope"
    fi

    if [[ "$dry_run" -eq 1 ]]; then
        echo "   [DRY RUN] Would PUT scope to policy ID $target_id. Scope that would be applied:"
        echo "   ---"
        echo "$final_scope" | sed 's/^/   /'
        echo "   ---"
        rm -f "$source_xml_file" "$target_xml_file"
        return 0
    fi

    put_policy_scope "$target_id" "$final_scope" || {
        rm -f "$source_xml_file" "$target_xml_file"
        return 1
    }

    rm -f "$source_xml_file" "$target_xml_file"
    return 0
}

remove_groups_from_policy() {
    local policy_name="$1"

    echo "   Policy : '$policy_name'"

    unset curl_failed
    get_policy_xml "$policy_name" || return 1
    local policy_xml_file="$workdir/policy_$$.xml"
    cp "$curl_output_file" "$policy_xml_file"

    local policy_id
    policy_id=$(extract_policy_id "$policy_xml_file")
    local scope
    scope=$(extract_scope "$policy_xml_file")
    rm -f "$policy_xml_file"
    if [[ -z "$policy_id" || -z "$scope" ]]; then
        echo "   ERROR: Could not read ID/scope of policy."
        return 1
    fi

    local group removed_count total_removed=0
    for group in "${remove_groups[@]}"; do
        scope=$(remove_group_xml "$scope" "$group" 2>"$workdir/removed_$$.txt")
        removed_count=$(<"$workdir/removed_$$.txt")
        rm -f "$workdir/removed_$$.txt"
        if [[ "$removed_count" -gt 0 ]]; then
            echo "   Group in scope: '$group'"
            ((total_removed+=removed_count))
        else
            echo "   Group not in scope (skipped): '$group'"
        fi
    done

    if [[ "$total_removed" -eq 0 ]]; then
        return 0
    fi

    if [[ "$dry_run" -eq 1 ]]; then
        echo "   [DRY RUN] Would remove $total_removed group(s) from policy ID $policy_id."
        return 0
    fi

    put_policy_scope "$policy_id" "$scope"
}

# --------------------------------------------------------------------------------
# MAIN
# --------------------------------------------------------------------------------

source_policies=()
target_policies=()
explicit_pairs=()
remove_groups=()
remove_policies=()
replace_old=""
replace_new=""
filter_group_patterns=()
merge_exclusions=0
merge_scope_groups=0
dry_run=0
auto_confirm=0

while [[ "$#" -gt 0 ]]; do
    key="$1"
    case $key in
        -il|--instance-list)
            shift
            chosen_instance_list_file="$1"
            ;;
        -i|--instance)
            shift
            chosen_instance="$1"
            ;;
        -a|-ai|--all|--all-instances)
            all_instances=1
            ;;
        --id|--client-id|--user|--username)
            shift
            chosen_id="$1"
            ;;
        --source)
            shift
            source_policies+=("$1")
            ;;
        --target)
            shift
            target_policies+=("$1")
            ;;
        --replace)
            shift
            replace_old="$1"
            shift
            replace_new="$1"
            ;;
        --pair)
            shift
            explicit_pairs+=("$1")
            shift
            explicit_pairs+=("$1")
            ;;
        --remove-group)
            shift
            remove_groups+=("$1")
            ;;
        --policy)
            shift
            remove_policies+=("$1")
            ;;
        --filter-group-name)
            shift
            filter_group_patterns+=("$1")
            ;;
        --merge-exclusions)
            merge_exclusions=1
            ;;
        --merge-scope-groups)
            merge_scope_groups=1
            ;;
        --confirm)
            auto_confirm=1
            ;;
        --dry-run)
            dry_run=1
            ;;
        -x|--nointeraction)
            no_interaction=1
            ;;
        -v|--verbose)
            verbose=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
    esac
    shift
done
echo

# --- Validate args and build the pairs array ---
# pairs is a flat array: source0, target0, source1, target1, ...
declare -a pairs=()

if [[ ${#remove_groups[@]} -gt 0 || ${#remove_policies[@]} -gt 0 ]]; then
    if [[ ${#remove_groups[@]} -eq 0 || ${#remove_policies[@]} -eq 0 ]]; then
        echo "ERROR: Remove mode needs both --remove-group and --policy."
        usage; exit 1
    fi
    if [[ ${#source_policies[@]} -gt 0 || ${#target_policies[@]} -gt 0 || ${#explicit_pairs[@]} -gt 0 || -n "$replace_old" ]]; then
        echo "ERROR: --remove-group/--policy cannot be combined with --source, --target, --pair, or --replace."
        usage; exit 1
    fi
elif [[ ${#explicit_pairs[@]} -gt 0 ]]; then
    if [[ ${#source_policies[@]} -gt 0 || ${#target_policies[@]} -gt 0 || -n "$replace_old" ]]; then
        echo "ERROR: --pair cannot be combined with --source, --target, or --replace."
        usage; exit 1
    fi
    pairs=("${explicit_pairs[@]}")
elif [[ -n "$replace_old" ]]; then
    if [[ ${#source_policies[@]} -eq 0 ]]; then
        echo "ERROR: --replace requires at least one --source."
        usage; exit 1
    fi
    if [[ ${#target_policies[@]} -gt 0 ]]; then
        echo "ERROR: --target cannot be combined with --replace (targets are derived automatically)."
        usage; exit 1
    fi
    for src in "${source_policies[@]}"; do
        tgt="${src//$replace_old/$replace_new}"
        pairs+=("$src" "$tgt")
    done
else
    if [[ ${#source_policies[@]} -ne 1 ]]; then
        echo "ERROR: Provide exactly one --source (or use --replace for bulk mode, or --pair for arbitrary pairs)."
        usage; exit 1
    fi
    if [[ ${#target_policies[@]} -eq 0 ]]; then
        echo "ERROR: At least one --target is required (or use --replace for bulk mode, or --pair for arbitrary pairs)."
        usage; exit 1
    fi
    for tgt in "${target_policies[@]}"; do
        pairs+=("${source_policies[0]}" "$tgt")
    done
fi

# --- Summary ---
if [[ ${#remove_groups[@]} -gt 0 ]]; then
    echo "Mode: remove group(s) from main scope"
    echo "Groups to remove:"
    printf '  %s\n' "${remove_groups[@]}"
    echo "Policies:"
    printf '  %s\n' "${remove_policies[@]}"
else
    echo "Pairs to process:"
    i=0
    while [[ $i -lt ${#pairs[@]} ]]; do
        echo "  ${pairs[$i]}  →  ${pairs[$((i+1))]}"
        ((i+=2))
    done
fi
if [[ ${#remove_groups[@]} -gt 0 ]]; then
    :
elif [[ "$merge_scope_groups" -eq 1 && "$merge_exclusions" -eq 1 ]]; then
    echo "Mode: merge scope groups + exclusions (target scope preserved; missing groups added from source)"
elif [[ "$merge_scope_groups" -eq 1 ]]; then
    echo "Mode: merge scope groups (target scope preserved; missing scope groups added from source)"
elif [[ "$merge_exclusions" -eq 1 ]]; then
    echo "Mode: merge exclusions (target scope preserved; missing exclusions added from source)"
else
    echo "Mode: replace scope"
fi
if [[ ${#filter_group_patterns[@]} -gt 0 ]]; then
    echo "Filtering out source groups matching: ${filter_group_patterns[*]}"
fi
echo

if [[ "$dry_run" -eq 1 ]]; then
    echo "DRY RUN MODE — no changes will be made."
    echo
fi

if [[ "$auto_confirm" -ne 1 && "$dry_run" -ne 1 ]]; then
    read -r -p "Proceed with changing scope across all selected instances? [y/N] " confirm
    if [[ "$confirm" != "y" && "$confirm" != "Y" ]]; then
        echo "Aborted."
        exit 0
    fi
    echo
fi

# --- Instance loop ---
choose_destination_instances

for instance in "${instance_choice_array[@]}"; do
    jss_instance="$instance"
    jss_url="$jss_instance"
    echo "=========================================="
    echo "Instance: $jss_instance"
    echo "=========================================="

    if [[ "$chosen_id" ]]; then
        set_credentials "$jss_instance" "$chosen_id"
    else
        set_credentials "$jss_instance"
    fi

    if [[ ${#remove_groups[@]} -gt 0 ]]; then
        for policy in "${remove_policies[@]}"; do
            echo
            remove_groups_from_policy "$policy"
        done
    else
        i=0
        while [[ $i -lt ${#pairs[@]} ]]; do
            echo
            copy_scope_to_target "${pairs[$i]}" "${pairs[$((i+1))]}"
            ((i+=2))
        done
    fi
    echo
done

echo "Finished."
echo
