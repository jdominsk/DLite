"""Offline exercise, run with python3 tests/packaging_check.py WHEELHOUSE.

Supply a directory containing a setuptools wheel satisfying pyproject.toml.
The two installs, build artifacts, home and registry are temporary.
"""
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def check_install(kind, source):
    # This process runs with the installed interpreter, outside the checkout.
    import dlite
    from dlite.menubar import folder_actions, job_tracking, status_sync
    from dlite.tools import dlite_submit, install_recorder

    package = Path(dlite.__file__).resolve().parent
    dist = metadata.distribution("datamak-lite")
    expected = source / "dlite" if kind == "editable" else dist.locate_file("dlite")
    assert package == expected.resolve() and not dist.requires
    assert dlite.__version__ == dist.version == (ROOT / "VERSION").read_text().strip()
    assert job_tracking.dlite_submit is dlite_submit
    recorder = Path(dlite_submit.__file__).read_bytes()
    assert hashlib.sha256(recorder).hexdigest() == install_recorder.RECORDER_RELEASES[-1]
    assert Path(install_recorder.__file__).read_bytes() == (source / "dlite/tools/install_recorder.py").read_bytes()
    for name in ("dqsub", "submit.sh"):
        wrapper = package / "tools" / name
        assert os.access(wrapper, os.X_OK) and wrapper.read_bytes() == (source / "dlite/tools" / name).read_bytes()
    for machine, pbs in (("aurora", True), ("perlmutter", False)):
        plan = SimpleNamespace(machine=machine, pbs=pbs)
        requests = [{"source": "database", "history": "due", "prepared": []},
                    {"source": "folders", "recover": True}]
        compile(status_sync._program(plan, requests, "check"), machine, "exec")
        compile(folder_actions.history_source(machine), machine, "exec")

    config = Path(os.environ["DLITE_HOME"])
    config.mkdir()
    runpy.run_path(str(ROOT / "tests/benchmarks/catalog.py"))["seed_catalog"](config, 12)
    outputs = []
    for command in (["dlite"], [sys.executable, "-m", "dlite.cli"]):
        def invoke(*args, expected_code=0):
            result = subprocess.run([*command, *args], text=True, capture_output=True)
            assert result.returncode == expected_code, result
            return result.stdout, result.stderr

        help_text, _ = invoke("--help")
        assert "recent-runs" in help_text
        database = Path("new.sqlite")
        initialized, _ = invoke("init", database)
        assert database.stat().st_size > 0
        projects = invoke("list-projects", "--json")
        assert projects == invoke("list-campaigns", "--json")
        assert {entry["uid"] for entry in json.loads(projects[0])} == {"alpha", "beta"}
        resolved = invoke("resolve-project", "beta", "--field", "database")
        assert resolved == invoke("resolve-campaign", "beta", "--field", "database")
        assert Path(resolved[0].strip()) == config / "shared.sqlite"
        runs, _ = invoke("recent-runs", "--machine", "perlmutter", "--group-by", "pool")
        assert json.loads(runs)["runs"][0]["total"] == 12
        error = invoke("recent-runs", "--project-uid", "missing", expected_code=1)
        assert not error[0] and error[1]
        outputs.append((help_text.split("\n\n", 1)[1], initialized, projects, resolved, runs, error))
    assert outputs[0] == outputs[1]
    print(f"{kind} OK, datamak-lite {dist.version} from {package}")


def exercise(work, wheelhouse):
    # A source copy keeps setuptools build directories out of the real worktree.
    source = work / "source"
    shutil.copytree(ROOT / "dlite", source / "dlite", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "LICENSE", "VERSION", "README.md"):
        shutil.copy(ROOT / name, source)
    for kind in ("editable", "wheel"):
        home = work / kind
        home.mkdir()
        binary = home / "venv/bin"
        env = dict(PATH=f"{binary}{os.pathsep}{os.defpath}", HOME=str(home), DLITE_HOME=str(home / "registry"),
                   PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_FIND_LINKS=wheelhouse.as_uri())

        def run(*args):
            subprocess.run(args, cwd=home, env=env, check=True)

        run(sys.executable, "-m", "venv", home / "venv")
        python = binary / "python"
        pip = [python, "-m", "pip", "--disable-pip-version-check", "--no-cache-dir", "--quiet"]
        if kind == "editable":
            run(*pip, "install", "--no-deps", "-e", source)
        else:
            run(*pip, "wheel", "--no-deps", source)
            wheel, = home.glob("datamak_lite-*.whl")
            run(*pip, "install", "--no-deps", wheel)
        run(python, "-I", "-B", Path(__file__).resolve(), "--installed", kind, source)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--installed":
        check_install(sys.argv[2], Path(sys.argv[3]))
    elif len(sys.argv) == 2 and Path(sys.argv[1]).is_dir():
        with tempfile.TemporaryDirectory() as tmp:
            exercise(Path(tmp).resolve(), Path(sys.argv[1]).resolve())
    else:
        sys.exit(__doc__)
