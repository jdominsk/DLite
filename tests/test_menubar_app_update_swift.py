from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import time
import unittest


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS Foundation and Swift")
class MenuBarInstallHandshakeTest(unittest.TestCase):
    def test_ready_line_releases_parent_while_helper_keeps_pipe_open(self):
        source = Path(__file__).resolve().parents[1] / "dlite/menubar/AppUpdate.swift"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            contents = root / "Test.app/Contents"
            resources = contents / "Resources"
            resources.mkdir(parents=True)
            executable = contents / "MacOS/Test"
            executable.parent.mkdir()
            (contents / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleExecutable": "Test",
                "CFBundleIdentifier": "org.datamak.lite.test",
                "CFBundlePackageType": "APPL",
                "DatamakRole": "user",
            }))
            (resources / "app_update.py").write_text(dedent("""\
                import os, sys, time
                from pathlib import Path

                pid = int(sys.argv[sys.argv.index("--wait-pid") + 1])
                marker = Path(sys.argv[sys.argv.index("--apply") + 1])
                print('{"state":"ready","message":"ready"}', flush=True)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        marker.touch()
                        break
                    time.sleep(0.02)
            """))
            main = root / "main.swift"
            main.write_text(dedent("""\
                import Foundation
                let update = AppUpdate(bundle: .main, python: CommandLine.arguments[1],
                                       liteRoot: "/", configDirectory: nil, opensWindow: false)!
                let installer = try update.startInstall(CommandLine.arguments[2])
            """))
            subprocess.run([
                "xcrun", "swiftc", "-module-cache-path", str(root / "cache"),
                str(source), str(main), "-o", str(executable),
            ], check=True, timeout=120)

            marker = root / "parent-exited"
            subprocess.run([executable, sys.executable, marker], check=True, timeout=10)
            deadline = time.monotonic() + 3
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "Helper did not observe parent exit before closing stdout")
