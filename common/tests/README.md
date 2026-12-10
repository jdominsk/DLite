Run a product's unit tests from the checkout root:

```bash
.venv/bin/python -m unittest discover -s datamak/tests -p "test_*.py" -v
.venv/bin/python -m unittest discover -s datamak_lite/tests -p "test_*.py" -v
```

Run both suites and write a combined report:

```bash
.venv/bin/python common/tests/run_tests.py
```

This writes:
- `common/tests/reports/unit_test_report_<timestamp>.txt`
- `common/tests/reports/unit_test_report_<timestamp>.json`
- `common/tests/reports/unit_test_report_latest.txt`
- `common/tests/reports/unit_test_report_latest.json`

Current coverage includes:
- database schema creation/idempotence/seeding (`datamak/database/create_gyrokinetic_db.py`)
- equilibrium population workflows from Mate/Alexei inputs (`datamak/db_update/populate_data_equil_from_Mate_KinEFIT.py`, `datamak/db_update/populate_data_equil_from_Alexei_Transp_09.py`)
- batch workflow transitions for TORUN -> BATCH + `gk_run` copy (`datamak/batch/create_batch_database.py`)
- batch remote sync orchestration with mocked SSH (`datamak/batch/check_launched_batches.py`)
- GUI workflow status transitions via Flask routes (`/update_status`, `/update_status_bulk`)
- surrogate workflow: training + estimate population (`datamak/db_surrogate/train_gamma_surrogate.py`, `datamak/db_surrogate/estimate_gamma_surrogate.py`)
