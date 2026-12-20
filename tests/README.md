# DLite unit tests

From the checkout root, run the tests in `tests` and write
text and JSON reports.

```bash
python3 tests/run_tests.py
```

To run a single test file without writing reports, use a filename pattern.

```bash
python3 tests/run_tests.py --pattern test_menubar_snapshot.py --no-report
```

Use `--start-dir` to change the test directory or `--report-dir` to choose
where to save reports. By default the runner writes these files in
`tests/reports/`.

- `unit_test_report_<timestamp>.txt`
- `unit_test_report_<timestamp>.json`
- `unit_test_report_latest.txt`
- `unit_test_report_latest.json`

## Phase 0 benchmarks

Run the [local benchmarks](benchmarks/README.md) separately to compare the
current checkout with the synthetic Phase 0 baseline.

```bash
python3 -m tests.benchmarks --compare tests/benchmarks/phase0.json
```
