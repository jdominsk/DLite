# Using DLite without debugging it

Implementation and trial plan for `dlite_change_desktop_autonomy` · 2026-12-31

A researcher should be able to ask “What happened to my run, and where
is its last checkpoint?” and get an answer with evidence, a clear limit
on what is known, or one specific action that requires their input.
Routine monitoring should continue while DLite User is running without
an open assistant conversation.

## 1. Find gaps in the shared skills on the existing desktop

Review the [setup guide](../../agents/setup.md) and walk through one
example run using the existing DLite installation. Give the example its
own temporary registry and catalog by setting `DLITE_HOME` only for the
test commands. Leave the user's settings, installed skills and research
catalogs untouched.

Find the project, report the run's status and trace its inputs and last
checkpoint. Distinguish a recorded path from a verified file. For each
step, identify the published instruction or DLite command that supports
it. Flag any step that depends on personal guidance or developer knowledge.
Use those gaps to prioritize changes to the shared skills.

This exercise covers an existing installation. First-time installation
remains unverified and does not block the work.

## 2. Make project selection reliable before enabling repairs

Use the same project UID, resolved profile and database for reads, previews,
refreshes and job preparation. Before a DLite write, check the destination
against the selected workspace and show any intentional export elsewhere.
Recheck after a project switch. If two projects match, show distinguishing
folder names and ask once. Test same-name projects, linked profiles and
moved databases. Verify the other project stays unchanged. Independent
editor and shell writes need separate controls in the assistant host.

## 3. Give the assistant tools to diagnose and recover

Use the read-only `dlite doctor` command and the Mac **Check DLite** action
backed by the same checks. Start with the active installation, visible skills,
project registration, catalog access and last verified observation.
Distinguish a missing record, stale evidence and a connection that needs
sign-in. For each finding, explain what DLite checked, what remains
unknown and the smallest next step.

Use the same evidence rules in the audit and dashboard. Check a restart
against its current worker and attempt while preserving donor history.
Use scoped previews for repairs, apply only authorized changes and
verify the result. If no supported repair exists, offer a short redacted
report for review. Leave the data intact.

## 4. Ship the DLite procedures with the product

Keep [dlite](../../skills/dlite/SKILL.md) short. Let it direct troubleshooting
to [dlite-audit](../../skills/dlite-audit/SKILL.md) and load detailed
guides only when needed. Four practices from personal guidance belong in
the shared workflow.

- Match shared catalogs to the intended project and verify membership.
- Check existing evidence before an import and verify the affected report afterward.
- Distinguish scheduler acceptance, worker claim, observed progress and saved restart.
- Review one example before importing a larger collection.

Keep personal additions separate. Exclude solver internals, physics,
machine-specific operations, user paths, account names and credentials.
During setup and updates, verify that the app, CLI and both skills support
the same workflows. Preserve local instructions and report any mismatch
in plain language.

## 5. Check recovery and updates on the same desktop

Repeat the walkthrough with two disposable projects. Switch between them
and recover from a stale record and a simulated expired connection. Use
simulated scheduler replies. Repeat the checks after the next routine
update. No separate account, reinstallation or allocation is required.

The trial passes when the researcher can complete the supported tasks
without reading code, editing JSON or SQL, or asking a developer for help.
The assistant should ask for project intent, authentication and permission
when needed. Job submission and scientific decisions remain with the user.
Count wrong-project writes, duplicate records, unsupported status claims
and lost local instructions as failures.

## Results on the existing desktop

The [single-run example](../../tests/test_desktop_workflows.py) uses the
existing interpreter and checkout with a temporary home and registry.
The assistant performs the commands in the [shared guide](../../skills/dlite/SKILL.md).
The researcher can ask the questions in the first column.

| Question | Evidence used | Result in the example |
| --- | --- | --- |
| Which project is this? | `find-projects`, then the exact UID | The second trial also exposed same-name projects and showed their folders. |
| What happened? | `find-runs` | The recorded state was `INTERRUPTED`. No scheduler was queried. |
| Where was the input? | `entity-evidence --topic files` and a local file check | The recorded input existed. |
| Can I resume at step 43? | `entity-evidence --topic restart`, `doctor --entity` and a local file check | Progress reached 43. The saved step was 37 and the named file was absent. Neither step was verified as restartable. |
| What can I correct? | [Scoped packet preview and report](../../skills/dlite/references/maintenance.md#import-into-a-registered-project) | A valid replay left the catalog unchanged. Shared and foreign edits and a catalog-wide migration were refused. |

The initial walkthrough needed a separate command for restart evidence.
The shared guide now names it and distinguishes a checkpoint path from
a verified file. The [audit guide](../../skills/dlite-audit/SKILL.md)
explains when to request sign-in and how to limit a correction.

The [two-project trial](../../tests/test_desktop_recovery.py) used the same
run ID in two catalogs. A simulated sign-in failure made no changes.
After a simulated retry, the selected project recorded a worker claim
once. Replaying the response recorded zero more observations. The other
database stayed byte-for-byte identical. A claim does not establish
progress through a particular simulation step.

The temporary Developer build passed signature verification. Its bundled
helper and the CLI agreed for the same checkout and disposable project.
The helper also reported the simulated sign-in request.

## Mac User upgrade

On 2026-12-31 the updater from published `08f87cd` used a local Git origin
and a disposable checkout on the existing Mac. Both example projects had
the same display name and run ID. Only one run had a restart donor.

The first trial against `cb6b22d` staged `1d9f779`. The published updater
watched the app and recorder paths, so it missed the subsequent change
to the core diagnostic. Adding the Mac upgrade instructions to the app
guide put both fixes in a revision visible to that updater.

In the second trial it staged `43976af`, verified the signature and
swapped the User bundles. The published planner had skipped the case
with a restart donor. The upgraded planner selected the correct worker
database for each case. No remote connection was needed.

**Check DLite** could read both projects and advised updating the older CLI.
After a fast-forward of the disposable checkout, the app and CLI diagnostics
agreed for both projects. The profile files, databases, registry and two
personal skill entries stayed byte-for-byte identical. The app retained
the configured Python, checkout and DLite home.

The test intercepted the macOS launch request after the swap. The graphical
relaunch and actual skill loading in a running assistant remain unverified.
