# Simulation pools and provenance

## Register a prepared job

For every job prepared for Polaris, Aurora or Perlmutter, register the pool
or standalone run as a direct member of its DLite project. Include the
machine and absolute remote root. For a pool, verify each worker case in
the project catalog and link it to the pool. Register the allocation once
for the pool.

The login host needs `dlite/tools/dlite_submit.py` installed as
`~/.dlite/bin/dlite_submit.py` with `prepare_target` support. On the machine
with the project catalog, run the applicable command before handoff or
submission.

```sh
python3 -m dlite.cli prepare-job --project-uid PROJECT_UID --pool-uid POOL_UID
python3 -m dlite.cli prepare-job --project-uid PROJECT_UID --run-uid RUN_UID
```

Append `--dry-run` for a local preview without writes or SSH. The full command
records `job_prepared` in the project first, then registers the target in
`prepared_jobs` in the site's `$DLITE_HOME/operations.sqlite` (default
`~/.dlite/operations.sqlite`). Confirm `"state": "registered"` before giving
the operator a submission command. If the site step fails, resolve the
reported problem and repeat the same command. It reuses the original
preparation time. Neither command submits a job or assigns a scheduler ID.

## Submit a PBS or Slurm job

Only the human operator submits jobs. The submission helper checks that the
target and submission directory match the site registration, then records
each accepted job in the site's `submissions` table.

For PBS, install `dlite/tools/dqsub` as `~/.local/bin/dqsub` and verify
`dqsub --help` on the login host. For a registered pool or standalone run
whose sidecar supplies its IDs, give the operator `dqsub batch.pbs` or
`dqsub -W depend=afterok:123.server batch.pbs` from that directory. Keep
the native `qsub` command intact. Both `dqsub` and `submit.sh` use the same
recorder. Use just one of them for a given submission.

For a new pool, stage `datamak_pool.json` with `machine`, `project_uid`,
`pool_uid` and `pool_root`. For a PBS pool with a `batch.pbs` launcher, copy
`dlite/tools/submit.sh` to the pool root and make it executable. It contains

```sh
#!/bin/sh
set -eu
cd "$(dirname "$0")"
exec python3 -B "$HOME/.dlite/bin/dlite_submit.py" -- "$@" batch.pbs
```

Use the actual batch filename on each site. During future preparations,
route Python submission functions through the same script. Preserve scheduler
arguments after `--`, including dependencies. Use the pool or run root as
the working directory. Read the job ID from stdout.

The operator can run `./submit.sh` or `./submit.sh -W depend=afterok:123.server`
from the PBS pool. For a standalone Slurm run, supply the registered IDs.

```sh
python3 -B ~/.dlite/bin/dlite_submit.py --machine perlmutter \
  --project-uid PROJECT_UID --run-uid RUN_UID -- job.sh
```

If recording fails after scheduler acceptance, keep the returned ID and use
the printed `--record-job` command with the original UTC `--submitted-at`.
Never resubmit to repair a missing record. If acceptance is unclear, check
the scheduler first.

For new pools, include a nullable `job_id TEXT` column in `runs`. Use
`dlite/core/pool_runtime.py` or store the full `PBS_JOBID` or `SLURM_JOB_ID`
alongside the case, attempt and worker in each claim transaction. The Mac dashboard
checks known submissions for registered targets during status refresh.
Report queued allocations, worker claims and observed solver progress
separately.
