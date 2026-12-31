#!/bin/bash
set -euo pipefail

demo=false
window=false
build_only=false
role=developer
while (( $# )); do
    case "$1" in
        --demo) demo=true; window=true ;;
        --window) window=true ;;
        --build-only) build_only=true ;;
        --role)
            if (( $# < 2 )) || [[ "$2" != developer && "$2" != user ]]; then
                printf '%s\n' 'Choose developer or user with --role.' >&2
                exit 2
            fi
            role=$2
            shift
            ;;
        -h|--help)
            printf '%s\n' 'Usage: launch.sh [--role developer|user] [--window | --demo] [--build-only]'
            exit 0
            ;;
        *)
            printf 'Unknown option: %s\n' "$1" >&2
            exit 2
            ;;
    esac
    shift
done

if "$demo" && [[ "$role" == user ]]; then
    printf '%s\n' 'Demo builds use the developer role.' >&2
    exit 2
fi

if [[ $(uname -s) != Darwin ]]; then
    printf '%s\n' 'Build the DLite menu-bar app on a Mac with macOS 14 or later.' >&2
    exit 1
fi
macos_version=$(/usr/bin/sw_vers -productVersion)
if (( ${macos_version%%.*} < 14 )); then
    printf '%s\n' 'The DLite menu-bar app requires macOS 14 or later.' >&2
    exit 1
fi
if ! swift_compiler=$(/usr/bin/xcrun --find swiftc) ||
   ! macos_sdk=$(/usr/bin/xcrun --sdk macosx --show-sdk-path); then
    printf '%s\n' 'Install the Xcode Command Line Tools with xcode-select --install, then run the launcher again.' >&2
    exit 1
fi

source_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
repo=$(cd "$source_dir/../.." && pwd -P)
build_dir="$repo/tmp/datamak-menubar"
lite_root=${DLITE_ROOT:-${DATAMAK_LITE_ROOT:-$repo}}
if [[ ! -f "$lite_root/dlite/cli.py" ]]; then
    printf 'Could not find a DLite checkout at %s\n' "$lite_root" >&2
    printf '%s\n' 'Set DLITE_ROOT to the DLite checkout.' >&2
    exit 1
fi
lite_root=$(cd "$lite_root" && pwd -P)

python_executable=${DLITE_PYTHON:-${DATAMAK_PYTHON:-python3}}
if ! python_path=$("$python_executable" -c '
import sys
if sys.version_info < (3, 10):
    raise SystemExit(1)
print(sys.executable)
'); then
    printf '%s\n' 'Choose a Python 3.10+ executable with DLITE_PYTHON.' >&2
    exit 1
fi

app_name='Datamak Lite'
bundle_id='org.datamak.lite.menubar'
if "$demo"; then
    app_name='Datamak Lite Demo'
    bundle_id='org.datamak.lite.menubar.demo'
elif "$window"; then
    app_name='Datamak Lite Dashboard'
    bundle_id='org.datamak.lite.dashboard'
fi
if [[ "$role" == user ]]; then
    app_name='Datamak Lite User'
    if "$window"; then app_name='Datamak Lite User Dashboard'; fi
    bundle_id="$bundle_id.user"
fi
# User updaters and saved launch paths use the original bundle filenames.
display_name=${app_name/Datamak Lite/DLite}
install_user=false
destination=$build_dir
if [[ "$role" == user ]] && ! "$window" && ! "$build_only"; then
    install_user=true
    destination="$HOME/Applications"
fi
mkdir -p "$destination" "$build_dir/module-cache"
destination=$(cd "$destination" && pwd -P)
app="$destination/$app_name.app"
staging_dir=$(mktemp -d "$destination/.build.XXXXXX")
trap 'rm -rf "$staging_dir"' EXIT
staging_app="$staging_dir/$app_name.app"
contents="$staging_app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources"

"$swift_compiler" -sdk "$macos_sdk" -module-cache-path "$build_dir/module-cache" \
    -swift-version 5 -O -target "$(uname -m)-apple-macosx14.0" \
    "$source_dir/DatamakMenuBar.swift" "$source_dir/Dashboard.swift" "$source_dir/AgentUsage.swift" \
    "$source_dir/ArchiveQueue.swift" "$source_dir/AppUpdate.swift" \
    "$source_dir/RemoteQuota.swift" "$source_dir/StatusSync.swift" "$source_dir/JobTracking.swift" \
    "$source_dir/FolderRecovery.swift" \
    -o "$contents/MacOS/DatamakMenuBar"
/bin/cp "$source_dir/snapshot.py" "$contents/Resources/snapshot.py"
/bin/cp "$source_dir/Datamak.icns" "$source_dir/DLiteMark.png" "$contents/Resources/"
# Keep the helpers paired with their metadata reader even when a User build
# already points to a separate checkout with an older registry interface.
/usr/bin/tar -C "$repo" --exclude='__pycache__' -cf - \
    dlite/__init__.py dlite/core dlite/adapters/__init__.py dlite/adapters/codex_usage.py dlite/schema/dlite_schema.sql \
    dlite/tools/dlite_submit.py dlite/tools/install_recorder.py \
    | /usr/bin/tar -C "$contents/Resources" -xf -
if ! "$demo"; then
    /bin/cp "$source_dir/remote_quota.py" "$source_dir/status_sync.py" "$source_dir/run_review.py" \
        "$source_dir/doctor.py" \
        "$source_dir/job_tracking.py" "$source_dir/folder_actions.py" "$source_dir/folder_inspection.py" \
        "$source_dir/status_sync_plan.py" "$source_dir/status_sync_apply.py" \
        "$source_dir/status_sync_remote.py" "$source_dir/status_sync_folders.py" \
        "$source_dir/status_sync_polaris.py" "$source_dir/status_sync_submissions.py" \
        "$source_dir/status_sync_history.py" "$source_dir/scheduler_jobs.py" \
        "$source_dir/status_sync_batch.py" "$source_dir/status_sync_slurm.py" \
        "$source_dir/status_sync_store.py" "$source_dir/status_sync_prepared.py" "$contents/Resources/"
fi

plist="$contents/Info.plist"
/usr/bin/plutil -create xml1 "$plist"
/usr/bin/plutil -insert CFBundleIdentifier -string "$bundle_id" "$plist"
/usr/bin/plutil -insert CFBundleExecutable -string DatamakMenuBar "$plist"
/usr/bin/plutil -insert CFBundlePackageType -string APPL "$plist"
/usr/bin/plutil -insert CFBundleName -string "$display_name" "$plist"
/usr/bin/plutil -insert CFBundleDisplayName -string "$display_name" "$plist"
/usr/bin/plutil -insert CFBundleIconFile -string Datamak.icns "$plist"
/usr/bin/plutil -insert CFBundleVersion -string 1 "$plist"
/usr/bin/plutil -insert CFBundleShortVersionString -string "$(cat "$repo/VERSION")" "$plist"
/usr/bin/plutil -insert LSMinimumSystemVersion -string 14.0 "$plist"
if "$window"; then
    /usr/bin/plutil -insert DatamakDashboardWindow -bool YES "$plist"
else
    /usr/bin/plutil -insert LSUIElement -bool YES "$plist"
fi
/usr/bin/plutil -insert DLiteRoot -string "$lite_root" "$plist"
/usr/bin/plutil -insert DLitePython -string "$python_path" "$plist"
/usr/bin/plutil -insert DatamakDemo -bool "$demo" "$plist"
/usr/bin/plutil -insert DatamakRole -string "$role" "$plist"
if [[ "$role" == user ]]; then
    /bin/cp "$source_dir/app_update.py" "$contents/Resources/app_update.py"
    # An uncommitted prototype has no source revision the updater can compare.
    update_paths=(dlite/menubar dlite/tools/dlite_submit.py dlite/tools/install_recorder.py
                  dlite/core/job_tracking.py dlite/core/hpc_sites.py dlite/core/doctor.py)
    if source_changes=$(/usr/bin/git -C "$repo" status --porcelain --untracked-files=all -- "${update_paths[@]}" 2>/dev/null) &&
       [[ -z "$source_changes" ]] &&
       source_revision=$(/usr/bin/git -C "$repo" log -1 --format=%H -- "${update_paths[@]}" 2>/dev/null) &&
       [[ "$source_revision" =~ ^[0-9a-f]{40}$ ]]; then
        /usr/bin/plutil -insert DatamakSourceRevision -string "$source_revision" "$plist"
        /usr/bin/plutil -insert DLiteUpdateCheckout -string "${DLITE_UPDATE_CHECKOUT:-$repo}" "$plist"
    fi
fi
config_dir=${DLITE_HOME:-${DATAMAK_HOME:-}}
if [[ -n "$config_dir" ]]; then
    if [[ "$config_dir" != /* ]]; then config_dir="$PWD/$config_dir"; fi
    /usr/bin/plutil -insert DLiteHome -string "$config_dir" "$plist"
fi

/usr/bin/codesign --force --sign - "$staging_app"
if "$install_user"; then
    "$python_path" -I -B - "$source_dir" "$staging_app" "$app" <<'PY'
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
from app_update import UpdateError, install_user_bundle

try:
    install_user_bundle(Path(sys.argv[2]), Path(sys.argv[3]))
except (OSError, ValueError, subprocess.SubprocessError, UpdateError) as error:
    sys.exit(f"Could not install DLite User: {error}")
PY
else
    /usr/bin/ditto "$staging_app" "$app"
fi
printf '%s\n' "$app"
if ! "$build_only"; then
    /usr/bin/open "$app"
fi
