"""Compare DLite workloads on disposable catalogs without contacting a scheduler."""
from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from .integrity import probe_integrity
from .workloads import REPO, measure_catalog, measure_imports


def agent_lookups(metrics: dict) -> dict:
    """One context per scripted CLI call. The skill is measured separately."""
    tasks = {
        "status": (["uid_status"], ["compact_status"]),
        "directory": (["uid_directory"], ["compact_directory"]),
        "archive": (["uid_archive"], ["compact_archive"]),
        "failure": (["uid_failure"], ["compact_failure"]),
        "locate_failure": (["list", "uid_failure"], ["compact_failed_runs", "compact_failure"]),
    }

    def cost(names: list[str]) -> dict:
        return {"contexts": names, "cli_calls": len(names), "bytes": sum(metrics[k + "_bytes"] for k in names)}

    return {task: {"full": cost(full), "compact": cost(compact)} for task, (full, compact) in tasks.items()}


def run(sizes: list[int], repeat: int) -> tuple[dict, dict]:
    metrics, checks, lookups = {}, {}, {}
    with tempfile.TemporaryDirectory(prefix="dlite-bench-") as tmp:
        home = Path(tmp).resolve()
        with patch.dict(os.environ, HOME=str(home), CODEX_HOME=str(home / "codex"),
                        DATAMAK_HOME=str(home), DATAMAK_LITE_ROOT=str(REPO)):
            details = probe_integrity(home)
            checks.update({name: item["ok"] for name, item in details.items()})
            measure_imports(home, repeat, metrics, checks)
            for index, size in enumerate(sizes):
                root = home / str(size)
                root.mkdir()
                with patch.dict(os.environ, DATAMAK_HOME=str(root)):
                    readings, results, samples = measure_catalog(root, size, repeat)
                prefix = f"{size}."
                lookups[str(size)] = agent_lookups(readings)
                metrics.update({prefix + key: value for key, value in readings.items()})
                checks.update({prefix + key: value for key, value in results.items()})
                if index == 0:
                    texts = samples
    return {
        "fixture_version": 1, "sizes": sizes, "repeat": repeat,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "environment": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                        "system": platform.system(), "machine": platform.machine()},
        "metrics": metrics, "checks": checks, "integrity": details, "agent_lookups": lookups,
    }, texts


def summary(report: dict, baseline: dict | None = None) -> str:
    samples = "One measurement" if report["repeat"] == 1 else f"Median of {report['repeat']} measurements"
    lines = [f"{samples} after warm-up. Sizes count Beta cases."]
    if baseline is not None:
        if baseline["fixture_version"] != report["fixture_version"]:
            raise ValueError("Different benchmark fixtures. Compare reports with the same fixture version.")
        if baseline["environment"] != report["environment"]:
            lines.append("Environment differs from the baseline. Treat timing differences with caution.")
        if baseline["sizes"] != report["sizes"] or baseline["repeat"] != report["repeat"]:
            lines.append("Sample settings differ. Only matching metrics have deltas.")
    previous = baseline["metrics"] if baseline else {}
    for name, value in report["metrics"].items():
        old = previous.get(name)
        if name.endswith("_bytes") and not name.endswith(("list_bytes", "discovery_bytes", "known_uid_bytes")):
            # The detailed report keeps every component. Highlight changes on comparison.
            if old is None or value == old:
                continue
        delta = ""
        if old is not None:
            delta = f"{(value - old) / old:+.1%}" if old else f"{value:+} absolute"
        lines.append(f"{name:<36} {value:>11,}  {delta}".rstrip())
    if report.get("agent_lookups"):
        lines.append("CLI response bytes (calls), excluding skill                 Full       Compact")
        for size, tasks in report["agent_lookups"].items():
            for task, pair in tasks.items():
                row = f"{size}.{task}".ljust(48)
                for route in ("full", "compact"):
                    item = pair[route]
                    row += f" {item['bytes']:>10,} ({item['cli_calls']})"
                lines.append(row)
    checks = report["checks"]
    lines.append(f"Checks met: {sum(checks.values())}/{len(checks)}")
    for name, ok in checks.items():
        old = baseline["checks"].get(name) if baseline else None
        if old is not None and old != ok:
            lines.append(f"{'FIXED' if ok else 'REGRESSED'}  {name}")
        elif not ok:
            lines.append(f"GAP  {name}")
    if baseline:
        omitted = {str(n) for n in baseline["sizes"] if n not in report["sizes"]}
        for size in sorted(omitted, key=int):
            lines.append(f"UNMEASURED  {size} cases (all checks and metrics)")
        for key in ("checks", "metrics"):
            for name in sorted(baseline[key].keys() - report[key].keys()):
                if name.partition(".")[0] not in omitted:
                    lines.append(f"UNMEASURED  {name}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[100, 1000, 10000],
                        help="Beta case counts (default 100 1000 10000).")
    parser.add_argument("--repeat", type=int, default=3, help="Timed samples per workload (default 3).")
    parser.add_argument("--output", type=Path, help="Save a JSON report for later comparison.")
    parser.add_argument("--compare", type=Path, help="Show changes against an earlier JSON report.")
    parser.add_argument("--contexts", type=Path, help="Export normalized CLI text for the first size as JSON.")
    args = parser.parse_args()
    if args.repeat < 1 or min(args.sizes) < 5 or len(set(args.sizes)) != len(args.sizes):
        parser.error("Use positive repeats and distinct sizes of at least five cases.")
    paths = [p.resolve() for p in (args.output, args.contexts, args.compare) if p]
    if len(set(paths)) != len(paths):
        parser.error("Use separate paths for the baseline, report and context samples.")
    baseline = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    report, texts = run(args.sizes, args.repeat)
    print(summary(report, baseline))
    for path, content in ((args.output, report), (args.contexts, texts)):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
