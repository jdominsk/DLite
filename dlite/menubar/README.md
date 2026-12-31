# DLite in the Mac menu bar

## Install and open DLite User

On macOS 14 or later with Python 3.10 or later and the Xcode Command Line Tools,
run this from the root of your local DLite clone. Use the
[setup guide](../../agents/setup.md) to register a project and install the agent skills.
If DLite User is already running, right-click its **D** and choose **Quit DLite**
before reinstalling, including when moving from an older checkout bundle.

```bash
./dlite/menubar/launch.sh --role user
```

The launcher installs and opens `~/Applications/Datamak Lite User.app`.
Click the **D** in the Mac menu bar and confirm your registered project appears
under **Projects**. To reopen the app later, double-click the bundle in Finder
or run `open "$HOME/Applications/Datamak Lite User.app"`.

Hover over the DLite icon for a status summary. The icon turns green when a previously recorded simulation finishes successfully. Use **Hide** to dismiss the panel and keep DLite running. Right-click the icon to find **Quit DLite**. The app reloads the local catalog every minute. Outside simulation lists, the dashboard’s refresh icon and **⌘R** reload the catalog and fetch quotas for supported machines.

After rebuilding DLite, use **Restart** beside **Hide** to quit and reopen the same app bundle.

- **Projects** lists registered projects. Open one to browse its simulations, figures, analyses, presentations, papers, and other cataloged objects. Expand a simulation to see its files and linked results. Use the open button beside an available figure or document to view it.
- **Simulations** lists runs across projects, newest first by default. Run and pool rows show the supercomputer when known. Newly finished runs are highlighted in green. Pool members share one collapsed row. When sorted by date, the pool uses the latest activity of its matching runs. Open it to see matching runs on a tinted background. Choose **Warning** to see runs that need review. Use **Projects** and **HPC** to filter by project and supercomputer. In either list, check several entries, choose **Only** for one, or choose **All** to clear that filter. **Advanced** filters by code or an inclusive range of simulation activity dates. **Mark seen** clears the completion highlights and green menu bar icon.
- **Storage** shows quota, remote run, and archive records by machine. Click **Filesystem** or **Archives** to expand the relevant records.

### Check DLite

In **Projects**, choose a registered project and expand **Project details**.
Select **Check DLite** to check the local installation, skill files,
registration, catalog and recorded observation times. **Copy report**
copies the findings and suggested actions without paths, project IDs or
account details. It sends nothing.

The check makes no remote requests. If the previous status check requested
sign-in, use **Connect** and retry that status check. The CLI
[`doctor` command](../../README.md#checking-the-desktop-setup) uses the same
local checks and can focus on one simulation.

After a Mac app update, **Check DLite** may find the CLI but report that it
lacks the newer diagnostic. You can keep using the app. Its updater leaves
the separate checkout and assistant skills in place. To bring them up to
date, give your assistant this request.

> Follow the [DLite setup guide](../../agents/setup.md#6-verify-and-hand-off).
> Update my existing DLite checkout and shared skills. Keep my local changes
> and personal instructions. Run `doctor` again and confirm the app and CLI
> can read the same project.

### Scheduler jobs in Simulations

**By project** summarizes all simulations in a pool across the selected
projects, including members hidden by filters. The pool badge shows
**Running** if any member is running with a current status. Otherwise it
shows the status shared by all members, or **Mixed** when they differ.
For example, two successful cases show **Completed** even without a linked
scheduler job. A stale running record alone cannot make a pool look active.
Expand a pool to compare its recorded status with the member counts,
including stale and dismissed cases. The matching CLI view is
`python3 -m dlite.cli recent-runs --group-by pool`. In the browser, open
**Simulations → Simulation pools** and select a pool to see its dates.

When a scheduler job is linked, its state appears separately below the
pool badge. **Job · Pending** and **+1 held** can mean that a second
allocation depends on the first one succeeding. Expand the pool to see
its jobs and matching simulations. Pools without linked simulations keep
the scheduler badge.

**By job** shows one row per allocation grouped by site, including jobs
without a project link. Expand a row for the full ID, queue, resources,
wait reason, dependencies, times and exit code when available. Follow its
target to return to the simulation or pool.

The toolbar shows the job total and counts for running (play), pending
(clock), held (pause) and ended (stop) jobs. Hover for the status name.
Click a count to filter and click it again to clear. If the counts need
more room, open the **Jobs** menu to see them. Project, HPC, job status
and history filters apply in both views. The default seven-day window
limits only ended jobs.

Use the refresh arrow beside the time range (**Check jobs**) to query
PBS or Slurm on the selected sites with the signed-in SSH account.
In **By job**, the header refresh icon and **⌘R** do the same. A check saves scheduler metadata locally, leaving simulations and
worker databases unchanged. PBS history checks reuse their queue query.
An incomplete check flags missing jobs as stale. If a login fails or active
observations are over a day old, the app shows **Unknown** with the last
known status in the details.

### Simulation list controls

Click **A–Z** to sort by name or the clock to sort by date. Click the active
button again to reverse the order. The app starts with newest first and
remembers your choice across views. A project's **Emails** category uses an
envelope icon and sorts by the message's sent time when available. Catalog
records without an original date use the date they first entered the catalog.

Expand a run to see **Last simulation activity**, **Last status check** and
**Last database modification**. Only simulation activity determines the
date order of runs and pools. It can come from a submission, start, progress
or end time. An **≈** marks an estimate based on the modification time of a
recorded output or run log. A status check or catalog edit alone cannot move
the run to the top. Missing dates display as **Unknown**. Runs with unknown
activity sort last and are excluded from date ranges.

In **By project**, **Check now**, the refresh icon and **⌘R** use the same
selection, including matching members of collapsed pools. **Refresh status**
on one expanded simulation selects that run. The selection determines which
databases DLite opens.

- For each selected project and HPC site, DLite checks all prepared jobs in
  `~/.dlite/operations.sqlite`, even when status, code or date filters hide
  every simulation. DLite also imports fresh, verified observations
  already saved there for other eligible runs in the same project.
- Selecting any member of a pool checks all uniquely linked project cases
  in that pool database, regardless of pool size. Unrelated worker databases
  stay closed. A missing database link can be checked against the exact
  pool marker and manifest at the registered root.
- DLite can query PBS or Slurm for job status. It keeps the last verified
  simulation status when the evidence is missing or ambiguous.

Routine checks never search output folders or open simulation logs. For an
older case missing job or restart evidence, expand the simulation and choose
**Recover from files**. This permits file checks only for that simulation.
The worker databases and simulation files stay read-only. If SSH sign-in is
required, use **Connect…** where available or sign in to the displayed host
in Terminal and retry.

On Polaris, Aurora and Perlmutter, **Check now** and the hourly check
perform two steps. First, the login host reconciles scheduler evidence with
submission receipts and worker records in `~/.dlite/operations.sqlite`.
Then the Mac reads the committed observations and saves verified changes
in the registered project database. Projects sharing a login share the
scheduler check. DLite skips unchanged evidence between confirmations.
**Details** reports how many jobs were discovered, how many observations were reconciled and how many were saved locally.

To preview both steps without writing either database, run this from the
checkout with the registered project UID. Choose `polaris`, `aurora` or
`perlmutter` for `--source`.

```sh
python3 -m dlite.menubar.status_sync --project-uid PROJECT_UID --source polaris preview
```

For separate operations use `reconcile` to update only the site database
or `sync` to import its observations without another scheduler query.
Use `refresh` for both. To preview recovery of one older simulation, pass
its registered project, local database and UID explicitly.

```sh
printf '%s\n' '{"database_path":"/path/to/project.sqlite","machine":"polaris","run_uids":["RUN_UID"]}' |
  python3 -m dlite.menubar.status_sync --project-uid PROJECT_UID --source selection --recover-folders preview
```

Hourly checks start one hour after launch. On Polaris, Aurora and Perlmutter,
they check registered preparations, eligible worker databases and standalone
jobs. A submission receipt can identify a job even before its ID reaches
the project catalog. DLite uses the SSH account recorded for the target.
Local catalog reloads every minute do not trigger remote checks.

### Job tracking

The first successful status or quota check on a supported site offers
**Enable** and **Later** for the signed-in account. Choose **Enable** to
install the small recorder, initialize the personal operations database and
allow recorder updates. A current recorder stays in place. Existing database
rows and custom scripts are preserved. The installer never submits a job.

**Later** dismisses the offer for that account. Open **Storage → Job
Tracking** to check a site, return to setup or stop future recorder updates.
Stopping updates leaves the installed recorder and all data intact. If an
update fails, the Storage panel offers **Retry**.

For a new batch, an assistant using the current DLite skill registers the
pool or standalone simulation and creates `./submit.sh`. Run that command
on the login host in the prepared directory when ready. See
[job preparation](../../README.md#submit-pbs-and-slurm-jobs) for CLI setup.

### Storage quotas

Click the refresh icon beside a machine in **Storage** to query its quota.
DLite uses the existing SSH configuration and shares an authenticated connection
when one is available. If sign-in is needed, choose **Connect…**, finish signing
in through Terminal, then click Refresh again. A successful check is cached
locally with its observation time and filesystem or project scope. Perlmutter
refresh also checks HPSS quota by project. The archive row shows the highest
reported HPSS percentage when several projects are available.

Use `./dlite/menubar/launch.sh --window` to see your registered projects in a standalone window, or `./dlite/menubar/launch.sh --demo` to explore a sample scheduler mismatch and storage records. Use `--build-only` to build the app without opening it. From the workspace root, reopen the dashboard with `open "tmp/datamak-menubar/Datamak Lite Dashboard.app"` or double-click it in Finder.

Swift stores its module cache under `tmp/datamak-menubar/module-cache/`.

Drag the grip at the bottom of the menu bar panel to change its height.

The app uses the [same home as the CLI](../../README.md#dlite-home-and-checkout).
Set `DLITE_HOME` for a custom registry, `DLITE_ROOT` for the checkout and
`DLITE_PYTHON` for the absolute interpreter path. Environment variables
override bundle settings. New names take precedence over legacy names within
each source. With no home override, the CLI and app discover the registry
automatically.

The app reads local metadata and flags recorded running or queued activity for review when its last observation is missing or older than 24 hours.

## Open at Login

Right-click the **D** in the installed DLite User app and select **Open at
Login**, then confirm **Enable**. A checkmark shows that macOS has enabled
the setting. The app will open when you sign in, including after restarting
the Mac. Select the menu item again to turn it off. If the menu shows
**Open at Login (Approval Required)**, use **Login Items Settings…** to review
it in System Settings.

If you previously added DLite by hand, review **System Settings → General →
Login Items & Extensions → Open at Login**. To switch to the app's own
registration, remove the manually added DLite User entry first. An older entry
may point to a bundle under a checkout's `tmp/datamak-menubar/`. If you prefer
to manage startup in System Settings, keep a single entry pointing to
`~/Applications/Datamak Lite User.app`. See the
[Apple guide to login items](https://support.apple.com/guide/mac-help/open-items-automatically-when-you-log-in-mh15189/mac).

## DLite token count

Open **Token count** and enable **Count DLite commands** to see successful
reads and writes, response bytes, estimated output tokens and mean command
time. **Today**, **Last 7 days**, **Last 30 days** and **All time** use
local calendar days. Select a bar for a daily estimate. **Refresh totals**
also collects outstanding [CLI receipts](../../README.md#optional-local-usage-report).
A zero can mean that the agent used other tools or counting was off.

**Compare with local Codex usage** is an independent setting. Both switches
start off and preserve past totals when disabled. Enabling comparison takes
the first positive reading of each thread as its baseline because a new
thread can inherit prior usage. This excludes the first interval and may
miss short threads. The app counts subsequent increases on the day observed.
Gaps can shift usage to the next day. Disabling and reenabling starts a fresh comparison.

The app reads thread identifiers and token counters from
local Codex state in read-only mode. It stores hashed identifiers, counter
baselines and daily increases under `~/Library/Application Support/DLite/Usage`.
It never opens conversations. The ratio compares estimated DLite output,
including manual commands, with observed Codex usage across all local
workspaces since the current baseline. It cannot establish exact attribution
to a project, agent turn or bill.

## Developer and User builds

The launcher defaults to **Developer** for local work. Add `--window` to
`--role user` for a standalone User dashboard. The two builds use the same local
project registry and archive flags.

The User app checks `main` on the Git `origin` of the checkout used to build it
for a newer menu-bar or recorder revision once a day while it runs. The updater
uses Git's configured credentials for private repositories. Keep the source
checkout available to the app. The updater builds an available update in a separate
directory, then prompts once for that revision. Choose **Relaunch to Update**
to install it or **Later** to leave it ready in the app menu. This updates the
installed User app. Each opted-in account gets a changed recorder on the
next successful status or quota connection. Your Git checkout and assistant
skill remain separate.

For **Relaunch to Update**, the installer appends its progress and any errors
to `.datamak-updates/install.log` beside the installed app. For a standard
User installation, open `~/Applications/.datamak-updates/install.log`.
The log records the source revisions, the wait for DLite to quit, the bundle
swap, the relaunch request and any rollback. A successful request means
macOS accepted it. Check that the D icon returns.

If an older build quits after about 30 seconds and leaves the new app
staged, the installed updater may be waiting for its own helper to exit.
Once your `main` checkout includes the fix, quit DLite User and run
`./dlite/menubar/launch.sh --role user` from that checkout once. This
installs the corrected updater directly. To distinguish builds with the
same version number, check the installed revision with
`plutil -extract DatamakSourceRevision raw "$HOME/Applications/Datamak Lite User.app/Contents/Info.plist"`.

For source updates, build DLite User from a Git clone with clean menu-bar
and job tracking source files so the launcher can record its starting
revision. The updater uses that revision to check for newer menu-bar source on
GitHub.

If you installed DLite User before the Python package rename, quit the app
and run `./dlite/menubar/launch.sh --role user` once from the updated checkout.
The older updater looks for the launcher in its previous directory. Your
registered projects and app preferences stay in place.

## Flag runs for archive

Open **Storage**, choose a machine, and select **Remote runs**. Hover over the icon beside a run to see its archive state and the supporting record.

- **Unarchived** means DLite has no linked HPSS archive record for this run.
- **To be archived** means you flagged the run for archive.
- **Archived** means a verified full archive matches the recorded source snapshot.
- **Archive needs review** can mean incomplete coverage, a missing destination, an unconfirmed status, or a source inventory that has changed or still needs verification. The tooltip explains the evidence.

The dashboard and CLI preserve the archive status you entered. For example,
keep `partial` when you archived only some files. DLite shows the location
when recorded and marks that copy for review. The labels `available`,
`complete`, `completed` and `verified` allow DLite to check for a verified
full inventory match. Other labels remain visible for review.

**Archives** counts recorded copies. **Fully archived runs** counts each
source directory with a matching verified copy once. Partial copies add
neither a fully archived run nor measured archive bytes.

Click an unarchived or review icon to flag a run, and click its flag to remove it. **Archive queue** in Storage lists your selections across machines. Flags are saved in your Mac's Application Support folder.

**Export GX queue…** writes one exact directory path per line for flagged GX runs on Perlmutter that are eligible for planning. Runs with a verified current archive, unavailable records, or unsupported paths remain outside the export. Export is available with your registered data.

To turn that file into an archive plan, stage it and `plan_gx_archive.py` from the GX Archiver skill in your Perlmutter scratch workspace. From that workspace, use the GX Python environment and the approved GX root for your selection.

```bash
"$GX_PYTHON" ./plan_gx_archive.py \
  --queue-file gx-archive-queue.txt \
  --allowed-root "$GX_ROOT" \
  --output gx-archive-plan.json
```

For a project-specific plan, use `--datamak-db` and `--project-uid` with the database and UID from that project's registry entry. Review the plan's exact paths, file sizes, and issues. The dashboard ends at export. A compatible Perlmutter transfer worker and a separately reviewed Slurm submission are needed to send the complete directories to HPSS. Before submitting, confirm producer state, source stability, and HPSS capacity. An imported verification receipt provides the evidence to mark a run archived.

## Target

The menu bar should answer two questions quickly. What changed since I last looked, and what needs my attention? Clicking an alert should take you to the affected project or storage location and show the evidence behind it.

### Projects and reconciliation

Show running simulations, queued jobs, and cases ready for a worker at the project level. A project can share a pool with another project, so use direct project membership for case counts and list a shared allocation only once in the scheduler view. Show the source and observation time for each status.

A project appears under **Completed** when all its tracked work has a successful or explicitly dismissed outcome. Expand a simulation and choose **Dismiss…** to record a reviewed failure or an attempt you are putting aside. **Reopen** clears the dismissal. The dashboard shows successful and dismissed counts separately and preserves each simulation's original status. A current running or queued job remains active. A new job ID or fresh observation of active work restores an attempt to the active list.

Pools and individual simulations share the same list. A **Pool** badge identifies a row that shows the recorded scan goal and expands to its linked simulations. **Dismiss in pool…** shows the number of eligible simulations in the current project, including those hidden by filters. The action records the same reason for those members in one update. Current activity and successful outcomes retain their existing decisions.

Choose **Check Perlmutter status** in the project's **Check status** menu
for any solver with a supported registered worker database. DLite matches
the pool, case ID and run directory or input path. The remote reader needs
Python 3.9 or newer with SQLite. The hourly check includes prepared, pending
and running cases, plus interrupted pool cases that may be retried. It skips
dismissed cases and successful runs.

A fresh worker claim without scheduler confirmation appears under **Warning**
and **Needs review** as **Worker activity · Scheduler unverified**. This flag
leaves the recorded status unchanged. Expand a simulation and open **Recent
attempts** to see up to five verified attempts. The last completed step can
be ahead of the saved checkpoint step. An attempt that starts and ends
between checks may be absent if the worker overwrites its row.

Choose **Check Slurm jobs** to match recorded IDs and working directories
against the queue. For unresolved exact IDs, DLite checks Slurm accounting
for a verified finish. **Recover from files** on an individual simulation can
also examine registered logs and check the recorded step in Slurm accounting.

Both checks save verified observations to the local catalog and refresh the project when they finish. Open **Details** and expand the saved changes to see each old and new status. Hover over a change to see the evidence. The remote checks read metadata on Perlmutter and return only status metadata.

In **Project details**, choose **Check Polaris status** to refresh registered
pools and standalone jobs. DLite can recover missing database links from
matching pool metadata and find native PBS submissions by their registered
directories. Ambiguous jobs count as unverified.

Choose **Check Aurora status** to check registered pools, PBS job IDs and
submission receipts. Worker claims still need confirmation.

### Review folders

In **Simulations**, the number beside Refresh counts possible missing
folders across Polaris, Aurora and Perlmutter. It is green when folders
need review and gray at zero. Open it to see the local list. Under
**Check history**, choose one site to check the signed-in account even
if no registered job is active. Expand **Job history** to see individual
launches, including those from known folders.

A history check updates the local history cache. It does not open
simulation folders or change project records. To examine a suggestion,
choose **Inspect selected**. Review the proposed changes and confirm
the project before adding missing records. **Ignore** dismisses a
suggestion and **Later** keeps it in the count. See the
[history and recovery guide](../../docs/design/hpc_job_history.md).

### Storage and archive review

Group storage by machine and filesystem, with account or project scope on each quota. Show measured on-disk usage, the applicable quota, and when they were checked. A project view should list known simulation directories by measured size and show whether each has a local copy or a recorded archive. Count a shared path once per filesystem and label partial size totals.

Use Datamak `archived_in` relations and the associated receipts to show the archive destination, verification date, and coverage. A historical archive may cover outputs while omitting restarts. A verified GX directory revision should point to the receipt for that specific source snapshot.

For archive and cleanup review, show the largest eligible directories together with active jobs, restart and history dependencies, and archive coverage. Reuse the existing GX archive planner and receipt importer for any explicitly requested archive. Review removal of a particular copy separately, with its exact path and the current evidence on dependent runs and archive coverage.
