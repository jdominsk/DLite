# DLite and research agents

**Audit of 19 December 2026** · DLite 0.2 · local Codex CLI 0.178.0-alpha.5

This historical audit predates the agent workflow changes. See the
[upgrade log](../TASKS.md#upgrade-intake-log) for what has since changed.

## Recommendation

Keep the DLite-first rule. Give the agent one reliable, project-scoped way to ask a question. Have the research workflow record what it actually did. Pilot a small local MCP server once the same queries work well through the CLI.

**The first fix belongs in project selection.** The documented lookup produced different entity totals for 8 of 18 profiles. The installed skill and project listing consumed about 3,200 tokens before the status answer. In a temporary import experiment, one transaction cut 100-case import time from 75 ms to 2.4 ms and addressed the source of a rollback problem.

Jump to [workspace selection](#workspace-selection), [catalog and write risks](#where-a-compliant-agent-can-go-wrong), [performance measurements](#performance-measurements), [integration design](#how-to-connect-the-agent) or [implementation order](#order-of-work-and-success-criteria).

| Decision | Recommendation | Why |
|---|---|---|
| Long-lived instructions | Keep the DLite-first rule and name the `dlite` skill explicitly. | The rule tells the agent when to look. Move branch, figure, literature and repair procedures into focused references. |
| Ordinary status inquiry | One local read by exact project UID. | Show the records in scope, evidence age, omissions and which live checks were performed. |
| Mandatory provenance | Emit a small receipt from the operation that knows the facts. | A pool preparer knows the planned cases. A worker knows the attempt. A plotting script knows the inputs. |
| Model Context Protocol (MCP) | Pilot a read-only server communicating over local standard input and output (stdio) for a small set of registered projects. | It makes typed tools discoverable and reusable. The agent still decides when to use them. |
| Extra hooks | Defer. Consider a project hint at session start only if agents still select the wrong project. | Nine registrations cannot be resolved from their root directory alone. Repeated reminders cannot supply missing identity. |

## Workspace selection

The 19 registrations resolved to 17 database paths and 14 workspace roots.
Ten registrations matched uniquely, five were under two matching roots and
four under four. Use the exact project UID when the workspace is ambiguous.

## Where a compliant agent can go wrong

### 1. The database path loses the requested project

The [distributed skill](../skills/dlite/SKILL.md), installed skill and [setup example](../agents/setup.md) resolve a database path. Only the JSON profile carries the project UID into [project status](../dlite/core/project_status.py). A bare database counts everything and [selects the alphabetically first project](../dlite/core/project_status.py) for the heading. [List and report](../dlite/cli.py) discard the UID even when given a profile.

I compared the current results for 18 non-private profiles. **Eight had different entity totals, four had different simulation totals and two inherited another project's heading.** This also affects databases with only one registered project when explicit membership excludes other rows.

| Same SQLite file | All entities | Simulation, segment and run rows |
|---|---:|---:|
| Bare database | 1,505 | 141 |
| First profile | 28 | 15 |
| Second profile | 30 | 20 |
| Third profile | 912 | 74 |

**Workaround at the time of the audit.** When `uid` holds a known project UID and you have verified that the profile and database exist, run these commands from the DLite checkout with the configured Python.

```sh
profile=$(python3 -m dlite.cli resolve-project "$uid" --field profile) &&
  python3 -m dlite.cli project-status "$profile"
```

This is a catalog summary. Its operational counts span all entity types. For simulations, use the selected project's Simulations view and distinguish raw status from a dismissed warning. Avoid an unrestricted `list` for a single-project question. Confirm membership before treating a report as project evidence.

**Fix.** Carry one exact UID through resolution, database opening, membership checks and response construction. Require the profile and registry to agree and the project row to exist. Use [direct membership and the existing legacy fallback](../dlite/core/repository.py). Label database-wide views explicitly. Treat any cross-project dependency as a boundary and check access before expanding it. Keep private projects out of routine discovery. The current [registry formatter](../dlite/core/user_config.py) prints names and paths for all entries.

### 2. Scoping exposes a catalog coverage problem

Across 16 non-private databases there were 4,095 distinct entity rows, counting each database once. The union of registered project views contained 3,375. The difference of **720 rows in six databases** included 112 run-like rows and 299 figures. Of the 112, **84 were members of a visible pool** but absent from every registered project view. In total, 376 of the 720 were one relation away from a visible record.

There can be valid reasons to keep supporting or historical objects outside a project. Mixed-project pools make automatic inheritance unsafe. A read-only coverage report should distinguish direct members, referenced objects outside scope, and unresolved cases. When preparing a pool, compare the exact expected case UID set with the direct project set and the pool set. Show missing, extra and ambiguous UIDs. Do not attach legacy cases by directory or pool name.

### 3. A recorded status can look more current than it is

Of 1,835 visible simulation, segment and run rows, **DLite identified 16 as active and flagged all 16 as stale**. Thirteen lacked a recognized observation time and three had observations older than 24 hours. Six had an ID recognized by the job-ID helper. Local plan construction identified 11 Perlmutter folder candidates and three Polaris PBS candidates among the 16. Two Polaris rows did not qualify for an exact PBS check. These numbers describe local records only. No scheduler or worker was queried.

The [snapshot evidence helpers](../dlite/menubar/snapshot.py) already distinguish observation time from catalog edits. Preserve that distinction in every agent response. A complete answer separates catalog state, current worker attempt, scheduler state and saved progress beyond the restart point. If sources disagree, return each observation with its time and the reason for uncertainty. [Remote pool collection](../dlite/menubar/status_sync_remote.py) currently drops unconfirmed active claims from eligible updates. Retain a separate explanation for diagnosis.

The [entity report](../dlite/core/report.py) omits structured metadata and describes an import-time file flag in the present tense. A saved path alone cannot establish availability. Expose recorded, planned, verified, excluded and unchecked evidence distinctly. Reuse the [archive checks](../dlite/menubar/snapshot.py) for inventory matching and restart exclusions. All 53 visible run archive projections with evidence returned `review` in this sample. Archive integrity remains unverified by this audit.

### 4. A failed import can leave committed changes

I reproduced the following with synthetic data and reopened the database after rollback.

| Probe | Observed behavior | Required change before automating writes |
|---|---|---|
| Update a failed run using a schema-2 packet with an explicitly external, absent target | Structural validation passed. Import failed. The saved row had changed from `failed` and `suspect` to `unknown` and `candidate`. The path and scheduler metadata were gone. | Check references and conflicts against the destination inside one transaction, then commit the whole packet once. |
| Create a generic pool packet referring to a saved history UID | A successful import replaced the history file's catalog record with a generic dataset record, clearing its path, saved step and reference status. The packet provided zero simulation cases. | Distinguish existing references from new entities. Use the supported external-target relation for known UIDs. Preserve existing sidecars and verify cases separately. |
| Request status for a missing path or run `sync-packet --dry-run` against a missing database | Both commands returned success and created a database. | Use an existing-file read-only repository. Keep initialization and migration explicit. Return a missing-catalog error for a read. |

The [validator](../dlite/core/validate.py) checks packet structure. The [importer](../dlite/core/packet.py) applies defaults and writes entities before checking external references. [Repository upserts](../dlite/core/repository.py) replace whole fields and commit inside helpers. A transaction around the current helpers alone cannot roll back those commits. [Pool creation](../dlite/adapters/pool_packet.py) also rewrites the output file. See [read initialization](../dlite/core/repository.py) and [sync order](../dlite/cli.py).

Successful stale replay remains possible after fixing transactions. Define who owns each field. Preserve scheduler observations, review decisions and scientific status unless the authorized operation explicitly changes them. Preview unexpected replacements. Treat an identical replay as unchanged, including activity time. Keep an event identifier for retries. [Status application](../dlite/menubar/status_sync_apply.py) already demonstrates rechecking membership and row versions under a write lock.

Avoid automatic project refresh or sync from a hook. [Refresh](../dlite/core/project_profile.py) can replay multiple sources and contact remote hosts. The CLI can also update the registry. [Packet sync](../dlite/core/sync.py) transfers before validation. A relative path can then resolve against the local cache via [packet path resolution](../dlite/core/packet.py). Retain the remote origin or reject unresolved relative paths. Restrict any future transfer tool to known small metadata objects with a size bound before copying.

### 5. Restart and figure lineage depend on which interface you use

* [Maintenance](../agents/maintenance_protocol.md) uses `restart_from`. [Workflow guidance](../agents/workflow.md) and the [web lineage renderer](../dlite/gui/app.py) use `restarts_from`. I counted 64 and 27 respective edges from visible records, plus 24 `uses_restart` edges. Some link two runs and others point to a file or dataset. Interpret the edge with both endpoint types. Preserve the original label and separately describe parent simulation, original checkpoint, transformation and file actually loaded.
* Of 451 visible figures, 44 lacked a direct `plots` link. The [figure example](figure_metadata_policy.md) supplies source UIDs but omits the [project argument](../dlite/cli.py), which defaults to `campaign_default`. The [legacy importer](../dlite/adapters/figure_audit.py) derives a UID from [the filename stem](../dlite/adapters/figure_audit.py) and uses [first matching paths](../dlite/adapters/figure_audit.py) across the database. Same-named plots can collide. Give the plot writer a stable UID, project and explicit sources. Reject ambiguous path matches.
### 6. A requested stop is insufficient evidence of a restart

The [PBS monitor](../dlite/tools/datamak_pbs_walltime_monitor.py) requests an application stop. The [pool library](../dlite/core/pool_runtime.py) reports restart retention from that request alone, including on a nonzero exit. Among 96 visible rows labeled interrupted, 29 had a top-level `checkpoint_path` field with a value. Files or other evidence may exist elsewhere. This count cannot establish restartability.

The claim operation uses an immediate transaction. [Finish and recovery](../dlite/core/pool_runtime.py) have weaker guarantees. A finish updates by run ID alone, and recovery selects every running row without checking liveness. Keep the existing status vocabulary. Have the worker record an attempt ID, owner, exit, requested stop and confirmed checkpoint path, step and time separately. Ensure a late finish cannot overwrite a new attempt and require evidence the prior owner stopped before reclaiming. Keep this within allocation-local launchers. Only tests called these helpers in the inspected tree. Deployed launchers were outside the audit.

## Performance measurements

### The main avoidable cost is context

The [project target](../TASKS.md#datamak-lite-agent-integration) is about 1,000 DLite-added input tokens for a routine status check. The full installed skill already exceeds it when selected. [Codex loads the skill body on selection](https://developers.openai.com/codex/skills/). The full cost therefore depends on the task and what the agent has already read.

| Text exposed to the agent | Approximate tokens | Sample |
|---|---:|---|
| Distributed skill / installed skill | 1,090 / 1,562 | Entire file, including front matter |
| Maintenance guide | 2,181 | Only needed for maintenance |
| Current project listing | 1,659 | 19 registrations, including paths |
| Prototype name and UID directory | 276 | 18 non-private entries, no paths |
| Profile status alone | 177 median, 113–1,086 | 18 profiles |
| Unrestricted entity list | 9,036 median, 67,659 maximum | One per profile using the current unscoped behavior |
| Installed skill + listing + database resolution + status | 3,437 median | Discovery sequence, before any entity list |
| Installed skill + profile resolution + scoped status | 1,772 median | UID known, no registry listing |
| Prototype scoped answer alone | 190 median, 141–393 | Same 18 profiles, simulation-only counts plus evidence coverage |

The compact answer was **slightly longer than the median existing status output**. Most of the savings come from routing and selecting context. The prototype included project UID, scope, entity counts by type, separate simulation operational and scientific counts, attention counts, active and stale counts, observation coverage and explicit unchecked live sources. A 69-token rule and one 52-token example tool definition brought the median to **311 tokens** before host framing. This is a design estimate. Additional tools, examples and host instructions consume more.

The rule used for sizing was deliberately short. Existing HPC, authorization and project-association rules would remain in force.

> Use DLite first for simulation provenance, status, restart and history files, diagnostics and figure sources. Resolve exact project UID. Ask on ambiguity. Read only on status requests. Separate catalog, pool, scheduler and progress evidence. Keep scientific status independent. For authorized changes use the relevant workflow instructions, verify direct membership, and report any missing receipt.

I also compared one matching record per eligible project. A targeted archive response with the recorded path, state and reason took a median 157 tokens, versus 887 for a full entity report across three projects. A failure overview with identity, recorded status, job, observation time and up to two log references took 114 versus 461 across eight projects. These are starting points for investigation. They omit unrelated report content and do not establish a failure cause.

### Local time

| Local operation | Measured wall time | Implication |
|---|---:|---|
| Fresh Python process, no work | 39 ms | Startup matters for small commands. |
| List projects / resolve one | 85 / 91 ms | Resolve the exact UID inside the query. |
| Profile status, fresh process | 103 / 119 ms | Two examples with 398 and 74 simulation rows respectively. The second shared a larger DB. |
| In-process status including resolution and opening | 2.2 / 15.4 ms | Same examples. Shared-database work depends on overall size. |
| In-process prototype summary | 5.6 ms median, 0.7–18.9 ms | One pass across 18 profiles, including simulation counts and evidence age. |
| Import 100 cases and 100 membership links | 74.7 ms → 2.4 ms | 201 commits → 1, including the project row. Repeat import took 65.4 → 2.3 ms. |
| Dashboard snapshot, paired experiment | 129.3 ms → 123.8 ms | 3,518 → 221 SELECTs, with equal output. About 4% faster in this sample. |

SQLite is fast enough for local questions at the observed scale. The [CLI imports](../dlite/cli.py) include the web app, literature and demo even for a resolver. Lazy imports are a small opportunity. One useful operation per request saves process starts and model interactions. The measurements do not justify a new database service.

**Dashboard.** The local snapshot was 4.87 MB as JSON, including 1,835 run records. Of 3,518 reads, 1,835 fetched individual artifact lists and 1,481 fetched outgoing relations. The paired experiment grouped those reads in memory. Saving 5.5 ms per refresh is a low priority. Keep the dashboard payload away from the model. If UI latency grows, load [file and relationship details](../dlite/menubar/snapshot.py) on expansion and measure Swift decoding and rendering separately.

**Polling.** The [app timers](../dlite/menubar/DatamakMenuBar.swift) refresh the local view every minute and check supported active projects hourly while running. The [active filter](../dlite/menubar/Dashboard.swift) selects projects and sources. The [pool planner](../dlite/menubar/status_sync_plan.py) can then include finished cases. Applying the Swift selection logic to the local snapshot yielded 58 eligible pool candidates, including 20 completed and 16 pending. This is a plan estimate. No requests were sent. Limit automatic checks to active, reopened or explicitly unresolved cases, leaving full reconciliation available. Preserve evidence times separately from the last meaningful state change. Do not add a second model-driven poller.

**What changed since yesterday?** The [status writer](../dlite/menubar/status_sync_apply.py) updates the latest observation and edit time even when the status stays the same. Only one of 16 databases had rows in the existing [event table](../dlite/schema/dlite_schema.sql). An edit timestamp cannot reconstruct earlier states. For reliable change summaries, record an event once per actual transition with source, attempt and observation time in the same transaction. Keep the latest check time for freshness. Until then, label an edit-based list as recently updated.

**Other growth risks.** [Project refresh](../dlite/core/project_profile.py) recursively walks roots twice and replays existing packets. Favor the changed packet for a known update. [Literature registration](../dlite/core/literature.py) scans existing papers, then [reads the entire catalog again](../dlite/core/literature.py), loading two sets of related rows per paper. Repeated new registrations grow quadratically. Return the affected UID directly for bulk import. These are code observations without workload timings.

## How to connect the agent

### Give CLI and MCP the same small set of operations

Start with the existing [read-only snapshot repository](../dlite/menubar/snapshot.py), [registered-project checks](../dlite/menubar/status_sync_plan.py) and [observation helpers](../dlite/menubar/snapshot.py). Move shared operations into core, classify their effects in policy, and expose the same results through CLI, app and optional MCP adapters. Keep Codex-specific reminders and configuration outside core.

| Proposed operation | Default response |
|---|---|
| `find_projects(query)` | Up to five authorized UID/name matches and whether selection is ambiguous. No default fallback or path dump. |
| `project_summary(project_uid)` | One local summary with population, status counts, evidence times, stale count, scope warnings and live-check flags. |
| `find_runs(project_uid, pool_uid?, state?, cursor?)` | Total and up to ten rows. Return current attempt, job and observation time where recorded. |
| `entity_evidence(project_uid, entity_uid, topic)` | Bounded evidence for files, restart, archive, failure or lineage. Include source, time, gaps and a continuation cursor. |

For example, if a user asks whether a case is advancing, a first reply from the tool could be the following synthetic record.

```json
{
  "project_uid": "project_example",
  "entity_uid": "case_017",
  "catalog": {"status": "running", "observed_at": null},
  "pool": {"checked": false},
  "scheduler": {"checked": false},
  "progress": {"restart_step": 500, "latest_saved_step": null},
  "gaps": ["observation_time", "current_attempt", "saved_progress"]
}
```

The agent can then say that DLite last recorded the case as running and that its current progress is unknown. For an authorized live inquiry, call a separate read-only operation that follows the exact attempt to the scheduler and saved step. [The menu-bar check and refresh paths](../dlite/menubar/status_sync.py) already separate checking from saving. Avoid the [web fallback](../dlite/gui/app.py), which can choose a job by name or overlapping path after an ID miss.

**MCP pilot.** Use a local stdio server with an explicit project allowlist, bounded output and only the read tools above. The server should check authorization and scope itself. Do not expose SQL, arbitrary paths, general shell or web routes, profile refresh, transfer, job submission or recovery. Treat notes and logs as data. An MCP result still enters the agent context even when the server is local. Codex supports tool allowlists, per-tool output limits and optional cached startup. Measure cold and warm use separately. [Codex MCP configuration](https://developers.openai.com/codex/mcp/)

**Optional project hints.** A trusted project `SessionStart` handler could return just the verified project UID or an ambiguity flag. Keep it silent elsewhere. A completion reminder could report an outstanding receipt only when a known operation explicitly declared one. Avoid parsing shell text, reading transcripts or forcing repeated `Stop` continuations. An MCP hook depends on a ready connection and skips normal tool approval. Background hooks can finish out of order or be canceled. Leave required writes in the workflow. [Codex hook execution and lifecycle](https://developers.openai.com/codex/hooks/#execution-and-lifecycle) and [background limitations](https://developers.openai.com/codex/hooks/#limitations)

### Record evidence once, where it originates

| At this operation | Capture the facts available there |
|---|---|
| Prepare a pool | Confirm the registered project, expected case UIDs, canonical input references and pool membership. Surface unresolved association before dispatch. |
| Submit or claim | Record the exact scheduler ID, pool, worker and attempt at the source. |
| Stop or finish | Record the exit result, actual saved restart path, step and time, or state that verification is missing. |
| Save a plot or analysis | Emit the sidecar beside the output with source UIDs, data and script references, parameters and figure UID. |
| Make a consequential choice | Capture the explicit factual rationale, authority and evidence once if recording is authorized. Keep proposal, adoption and scientific validation distinct. |

The smallest implementation is a compact sidecar or existing pool event followed by a scoped import receipt. If the catalog is unavailable, preserve the receipt for retry and report the gap. Use a local check of expected versus recorded IDs. There is no need for a model, remote service or extra launch condition on each worker.

## Order of work and success criteria

1. **Repair the read path.** Make the skill use profile status now. Add one typed summary that rejects missing or mismatched identities, checks the database read-only and works in shared catalogs. Add an exception report for membership gaps. Check the same case in CLI, web and Mac views.
2. **Repair imports before adding automatic writes.** Reproduce the missing-target and existing-history examples above as tests. A failed import must leave the old row intact. A duplicate receipt should have one effect. A replay should retain newer scheduler and review evidence. An existing file or UID should never be silently repurposed.
3. **Shorten the entry skill and measure again.** Compare the current skill, compact CLI and equivalent MCP tools on routine status, archive lookup, failed-run investigation and an ambiguous shared workspace. Use the same data, model and reasoning setting. Include a deliberately stale record and a private project outside the allowed set.
4. **Adopt MCP only if it improves actual use.** Count correct first project selections, missed DLite lookups, false claims of live progress, tool retries, elapsed time, calls and cached/uncached tokens. Require correct project, evidence and uncertainty, no unauthorized actions, and aim for the 1,000-token routine target. If the compact CLI gives equivalent results and effort, keep it.
5. **Evaluate a hook only against a demonstrated gap.** Compare missed receipts against expected events from the producer, with and without the reminder. Count duplicates, irrelevant reminders and added latency. A catalog alone provides no denominator for work that was never recorded.

## Measurement notes

The audit used the machine registry first. Profile settings and routing covered all 19 registrations. Catalog measurements excluded the private project and used read-only SQLite snapshots across the remaining 16 database files. Counts are per profile unless described as a union by database and entity ID. The 3,377 profile rows included two repeated memberships. No scientific conclusions, remote checks, job actions or production writes were performed.

Local timings used Python 3.14.3. Fresh-process medians used five calls after one warm-up. The status subprocess substituted DLite's read-only opener. The dashboard comparison alternated five warm runs per version with a fixed timestamp and compared complete results. It excluded Swift rendering. Import medians used three fresh temporary databases after warm-up, comparing the current helpers with a temporary wrapper deferring their commits to one outer transaction. The measurements describe this Mac and workload.

Token counts are local text estimates using a byte-pair counter and the installed `o200k_base` vocabulary checked against the [published encoding definition](https://github.com/openai/tiktoken/blob/main/tiktoken_ext/openai_public.py). Sizes are before host truncation or caching. The compact responses were produced in memory. No live model comparison, MCP deployment, client hook tracing or agent compliance rate was measured. These measurements preceded implementation of the proposed fixes.
