# Simulation pools and provenance

## Read a live pool

Start with `find-runs --project-uid UID --pool-uid POOL` and page through the
requested cases. For one simulation use
`entity-evidence --project-uid UID --entity RUN --topic restart`.
Report the observation time and any gaps before checking other sources.

Match case, segment, worker, attempt and job. A scheduler acceptance
confirms submission. A worker claim can still be waiting for resources.
Report progress only from a new step or time beyond the loaded restart
for this attempt. Distinguish the completed step from the last saved step
and checkpoint path. Check the `files` and `lineage` topics for the input
and donor. Preserve the donor's history separately from the current run.

For a pooled run, check that its direct `member_of` pool link, `pool_uid`
and worker database agree. Preserve `parent_pool_uid` as restart lineage,
even if the donor belongs to another project. The status planner skips
conflicting pool assignments and cases with only a donor reference.

An ended job with a running claim may be stale. Check the matching exit
event and checkpoint before proposing recovery. Leave claims, catalogs
and jobs unchanged during a status check.

## Register a prepared job

As part of preparing a new batch job on Polaris, Aurora or Perlmutter,
register the target yourself before handoff. Use the exact registered
project, machine and absolute remote directory. A standalone run or pool
must be a direct project member. Verify every case in the catalog and
link it to its pool. Register the allocation once for the pool.

After staging the batch file, run one applicable command from the catalog
checkout with the configured Python. Replace the example filename with
the actual batch filename in the root directory.

```sh
python3 -m dlite.cli prepare-job --project-uid PROJECT_UID --pool-uid POOL_UID --batch-script batch.pbs
python3 -m dlite.cli prepare-job --project-uid PROJECT_UID --run-uid RUN_UID --batch-script job.slurm
```

The command writes one project event, registers the target in the site's
`prepared_jobs` table, and stages an executable `submit.sh` in the same
SSH session. Verify the returned `state` is `registered` and `submit_script`
is in the intended directory. If the connection fails, repeat the same
command after reconnecting. A retry preserves the original registration.
Use `--dry-run` for an explicitly requested local preview. Omit
`--batch-script` for interactive preparations or to register an existing
launcher without changing it. Never overwrite a different submission script.

If the recorder needs setup, offer the one-time **Enable** action in DLite
under **Storage → Job Tracking**. For a CLI-only user, check the signed-in
account with `python3 -m dlite.cli job-tracking --machine SITE`. With their
approval to install and keep the recorder updated, repeat with
`--enable-for OWNER` using the returned account. Retry preparation. Leave
an unconfirmed registration pending and explain what is missing.

## Submit a PBS or Slurm job

Only the human operator submits jobs. For a newly prepared batch, give the
operator the remote directory and **`./submit.sh`**. The wrapper preserves
scheduler options and dependencies. It checks the registration and directory,
then records the accepted ID in the site's `submissions` table in
`$DLITE_HOME/operations.sqlite` (default `~/.dlite/operations.sqlite`).
Preparation never submits a job. Leave native `qsub` and `sbatch` unchanged.

Keep `datamak_pool.json` with `machine`, `project_uid`, `pool_uid` and
`pool_root` on new pools. For existing PBS launches with these identifiers,
`dqsub` or an existing verified DLite wrapper can still be used after
registration. Preserve the actual batch filename and arguments. Use only
one submission method per launch. Route Python submission functions through
the same recorder, preserving the working directory and accepted ID.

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

## Prepare workers for individual handoffs

For new checkpointable SQLite pools, stage the current
[shared runtime](../../../dlite/core/pool_runtime.py) with a launcher that
supports individual handoffs. When reusing an older launcher, check for a
separate stop path per claim. The packet and marker commands only write
metadata. A running launcher retains the protocol it started with.

1. Under the allocation lock call `initialize_workers(conn)` once before
   starting workers. Give each claim its own unused absolute stop path in
   a shared runtime directory. Call `claim_next_run` with `worker_id`,
   `job_id`, `stop_path` and `deadline` (Unix seconds at the start of the
   checkpoint margin). Pass this path to that solver's clean-stop protocol.
2. While workers run, call `dispatch_handoffs(conn, job_id=job_id, active=paths)`
   every few seconds under the manager's claim lock. Use a separate reader
   connection and a current mapping of worker numbers to stop paths.
   Handle transient I/O errors and retry. Keep the allocation-wide stop
   active. At the margin, stop claiming, create `STOP_CLAIMING` in the
   stop paths' parent directory and request checkpoints from every active
   solver. Check the global stop before each launch or retry.
3. Verify the solver's stop receipt and saved checkpoint in the current
   segment. Call `finish_run` with the run ID, worker ID, exit code,
   `stop_path`, `stopped` (confirmed clean stop), `checkpoint` (absolute
   verified path) and `walltime_stop_requested` for an allocation stop.
   After a clean handoff claim again on the same worker with a new path.
   Keep failures visible. Only the next allocation releases held cases.
4. Expose the current worker number, case ID, job ID and reserved successor
   in pool status. For a copied standalone runtime, a pool-local command can
   call `request_handoff(conn, worker_id, expected_case, root=pool_root,
   expected_job=job_id)` against the live worker database.

With DLite available on the login host, request a switch only when the
operator asks. For example, to switch worker 3 after confirming its case
and scheduler ID, run

```sh
python3 -m dlite.cli pool-handoff /path/to/pool.db 3 --case CASE_ID --job-id JOB_ID
```

Use the live pool database on the shared filesystem. The two optional
guards require exact matches. The command queues a request. Verify the
old restart path and the new claim separately. Check saved time or steps
before reporting solver progress.
