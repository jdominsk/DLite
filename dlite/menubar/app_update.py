"""Stage and apply source updates for the DLite User app."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time


SOURCE = Path("dlite/menubar")
# Keep in sync with the User bundle revision in launch.sh.
UPDATE_PATHS = (str(SOURCE), "dlite/tools/dlite_submit.py", "dlite/tools/install_recorder.py",
                "dlite/core/job_tracking.py", "dlite/core/hpc_sites.py", "dlite/core/doctor.py")
REVISION = "DatamakSourceRevision"
UPDATE_CHECKOUT = "DLiteUpdateCheckout"
GIT = "/usr/bin/git"


class UpdateError(Exception):
    pass


def result(state, message, **details):
    return {"state": state, "message": message, **details}


def revision_is_valid(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def bundle_info(bundle):
    with (bundle / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if not isinstance(info, dict):
        raise UpdateError("The app bundle has invalid metadata.")
    return info


def user_bundle(info, window):
    flavor = "dashboard" if window else "menubar"
    return (
        info.get("DatamakRole") == "user"
        and not info.get("DatamakDemo", False)
        and info.get("CFBundleIdentifier") == f"org.datamak.lite.{flavor}.user"
    )


def command(*arguments, timeout, env=None):
    completed = subprocess.run(
        arguments, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", timeout=timeout, check=False,
    )
    if completed.returncode:
        lines = completed.stdout.strip().splitlines()
        diagnostic = lines[-1][:240] if lines else f"{Path(arguments[0]).name} failed."
        raise UpdateError(diagnostic)
    return completed.stdout.strip()


def update_folder(app):
    return app.parent / ".datamak-updates"


def log_install(app, message):
    # Keep diagnostics outside both bundles, even after the parent and its pipe are gone.
    try:
        with (update_folder(app) / "install.log").open("a", encoding="utf-8") as stream:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print(f"{stamp} [{os.getpid()}] {app.name} {message}", file=stream)
    except (OSError, UnicodeError):
        pass  # A logging failure must not interrupt installation or rollback.


def staged_path(app, current):
    return update_folder(app) / current / app.name


@contextmanager
def update_lock(app):
    folder = update_folder(app)
    folder.mkdir(exist_ok=True, mode=0o700)
    with (folder / f"{app.name}.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def validate_stage(candidate, expected_revision, window):
    info = bundle_info(candidate)
    if not user_bundle(info, window) or info.get(REVISION) != expected_revision:
        raise UpdateError("The staged bundle does not match the expected User app and revision.")
    command("/usr/bin/codesign", "--verify", "--strict", str(candidate), timeout=15)


def swap_bundles(left, right):
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    # Darwin renamex_np exchanges the directories atomically (RENAME_SWAP).
    if rename(os.fsencode(left), os.fsencode(right), 0x00000002):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def install_user_bundle(candidate, app):
    if not user_bundle(bundle_info(candidate), window=False):
        raise UpdateError("The built bundle does not match DLite User.")
    command("/usr/bin/codesign", "--verify", "--strict", str(candidate), timeout=15)
    with update_lock(app):
        running = command(
            "/usr/bin/osascript", "-l", "JavaScript", "-e",
            'ObjC.import("AppKit"); '
            '$.NSRunningApplication.runningApplicationsWithBundleIdentifier("org.datamak.lite.menubar.user").count',
            timeout=15,
        )
        if running != "0":
            raise UpdateError("Quit DLite User from its menu bar icon, then run the installer again.")
        if app.is_symlink() or (app.exists() and not user_bundle(bundle_info(app), window=False)):
            raise UpdateError(f"DLite User cannot replace the item already at {app}.")
        if app.exists():
            swap_bundles(app, candidate)
        else:
            candidate.rename(app)


def build_environment(args, installed, env):
    # The checked-out launcher may still read only the legacy names.
    build = env.copy()
    build["DLITE_UPDATE_CHECKOUT"] = installed[UPDATE_CHECKOUT]
    build["DLITE_ROOT"] = build["DATAMAK_LITE_ROOT"] = args.lite_root
    build["DLITE_PYTHON"] = build["DATAMAK_PYTHON"] = args.python
    home = (
        env.get("DLITE_HOME") or env.get("DATAMAK_HOME")
        or installed.get("DLiteHome") or installed.get("DatamakHome")
    )
    if home:
        build["DLITE_HOME"] = build["DATAMAK_HOME"] = home
    return build


def stage_source(args, app, installed, source, newest, env):
    current = installed[REVISION]
    staged = staged_path(app, current)
    with update_lock(app):
        if bundle_info(app).get(REVISION) != current:
            raise UpdateError("The installed app changed. Open it again and check for updates.")
        staged.parent.mkdir(exist_ok=True, mode=0o700)
        if staged.exists() and bundle_info(staged).get(REVISION) == newest:
            validate_stage(staged, newest, args.window)
            return staged

        command(GIT, "-C", str(source), "checkout", "--quiet", "--detach", newest, timeout=120, env=env)
        env = build_environment(args, installed, env)
        flags = ["--role", "user", "--build-only"]
        if args.window:
            flags.append("--window")
        command("/bin/bash", str(source / SOURCE / "launch.sh"), *flags, timeout=300, env=env)
        name = "Datamak Lite User Dashboard.app" if args.window else "Datamak Lite User.app"
        candidate = source / "tmp/datamak-menubar" / name
        validate_stage(candidate, newest, args.window)
        if staged.exists():
            swap_bundles(staged, candidate)
        else:
            candidate.rename(staged)
    return staged


def check(args, app, installed):
    current = installed.get(REVISION)
    if not revision_is_valid(current) or args.revision != current:
        return result("local", "This local build has no published source revision to update from.")
    checkout = installed.get(UPDATE_CHECKOUT)
    if not isinstance(checkout, str) or not Path(checkout).is_dir():
        return result("local", "Rebuild DLite User from its Git checkout to enable updates.")

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    remote = command(GIT, "-C", checkout, "remote", "get-url", "origin", timeout=15, env=env)
    with tempfile.TemporaryDirectory(prefix=".dlite-source-", dir=app.parent) as directory:
        source = Path(directory) / "source"
        command(
            GIT, "-C", checkout, "clone", "--quiet", "--no-checkout", "--single-branch", "--branch", "main",
            "--filter=blob:none", "--", remote, str(source), timeout=120, env=env,
        )
        git = (GIT, "-C", str(source))
        newest = command(*git, "log", "-1", "--format=%H", "HEAD", "--", *UPDATE_PATHS, timeout=15, env=env)
        if not newest:
            return result("unpublished", "The source repository has no DLite app revision on main.")
        if newest == current:
            return result("current", "DLite is up to date.", revision=current)
        try:
            ancestor = command(*git, "merge-base", current, newest, timeout=15, env=env)
        except UpdateError:
            ancestor = None
        if ancestor != current:
            return result("unavailable", "The source repository has no newer app revision descending from this build.")
        staged = stage_source(args, app, installed, source, newest, env)
    return result(
        "staged", "A DLite update is ready. Relaunch to install it.",
        revision=newest, staged_app=str(staged),
    )


def process_exists(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def wait_for_exit(pid):
    deadline = time.monotonic() + 30
    while process_exists(pid):
        if time.monotonic() >= deadline:
            raise UpdateError("The running DLite app did not close for the update.")
        time.sleep(0.2)


def replace_and_relaunch(app, staged, current):
    try:
        if bundle_info(app).get(REVISION) != current:
            raise UpdateError("The installed app changed during relaunch.")
        log_install(app, "App exited. Swapping bundles.")
        swap_bundles(app, staged)
        try:
            command("/usr/bin/open", "-n", str(app), timeout=15)
        except (OSError, subprocess.SubprocessError, UpdateError) as error:
            log_install(app, f"Relaunch failed ({error}). Rolling back.")
            swap_bundles(app, staged)
            raise
    except (OSError, ValueError, subprocess.SubprocessError, UpdateError):
        try:
            command("/usr/bin/open", str(app), timeout=15)
            log_install(app, "Fallback launch requested.")
        except (OSError, subprocess.SubprocessError, UpdateError) as error:
            log_install(app, f"Fallback launch failed ({error}).")
        raise
    shutil.rmtree(staged, ignore_errors=True)


def apply(args, app, installed):
    current = installed.get(REVISION)
    if (
        not revision_is_valid(current) or args.revision != current
        or args.wait_pid is None or args.wait_pid < 2 or args.wait_pid == os.getpid()
    ):
        raise UpdateError("The installed revision or relaunch request is invalid.")
    staged = staged_path(app, current)
    if args.apply != staged:
        raise UpdateError("The pending update was prepared for a different installed version.")
    with update_lock(app):
        newest = bundle_info(staged).get(REVISION)
        if not revision_is_valid(newest) or newest == current:
            raise UpdateError("The staged revision is invalid.")
        validate_stage(staged, newest, args.window)
        log_install(app, f"Ready {current} -> {newest}. Waiting for PID {args.wait_pid} to exit.")
        print(json.dumps(result("ready", "DLite is ready to relaunch.")), flush=True)
        try:
            wait_for_exit(args.wait_pid)
            replace_and_relaunch(app, staged, current)
        except (OSError, ValueError, subprocess.SubprocessError, UpdateError) as error:
            log_install(app, f"Install failed ({error}).")
            return result("install_failed", str(error))
        log_install(app, f"Installed {newest}. Relaunch requested.")
    return result("installed", "DLite updated.", revision=newest)


def run(args):
    app = args.app.resolve(strict=True)
    installed = bundle_info(app)
    if not user_bundle(installed, args.window):
        return result("disabled", "Automatic updates are available in the DLite User app.")
    if args.apply is None:
        return check(args, app, installed)
    return apply(args, app, installed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--lite-root", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--window", action="store_true")
    parser.add_argument("--apply", type=Path)
    parser.add_argument("--wait-pid", type=int)
    args = parser.parse_args()
    try:
        outcome = run(args)
    except (OSError, ValueError, subprocess.SubprocessError, UpdateError) as error:
        if args.apply is not None:
            log_install(args.app, f"Could not prepare install ({error}).")
        outcome = result("unavailable", f"DLite update failed: {error}")
    # After ready the parent closes its pipe. Only the installer log remains.
    if outcome["state"] not in {"installed", "install_failed"}:
        print(json.dumps(outcome))


if __name__ == "__main__":
    main()
