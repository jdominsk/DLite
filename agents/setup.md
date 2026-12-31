# Set up DLite with an AI assistant

This guide is for Codex, Claude Code, and other assistants helping a new user
adopt DLite. Set up the local CLI and skills in the requested scope. Offer
persistent instructions and, for a Mac app installation, Open at Login. Apply
and verify the choices the user authorizes.

## 1. Find the local installation and research workspace

If the user gives a DLite repository URL, clone `main` from that URL into a
local `DLite` checkout using the
[repository quick start](../README.md#install-dlite-datamak-lite).
Read this checkout's `AGENTS.md`, [Lite overview](../docs/lite_overview.md), and
[maintenance protocol](maintenance_protocol.md). Identify the DLite source
checkout and the user's research workspace.

Inspect the active skill roots and instructions before installing anything.
Reuse active `dlite` and `dlite-audit` skills, including symlinks to
user-maintained repositories. Preserve local guidance and keep retired
skills disabled.

For an existing installation, use `DLITE_ROOT` and `DLITE_PYTHON` first,
then their legacy equivalents `DATAMAK_LITE_ROOT` and `DATAMAK_PYTHON`.
For unspecified settings, consult `~/.config/dlite/lite.json` or, if absent,
`~/.config/datamak/lite.json`. These are preferences for the assistant.
Check the configured checkout and interpreter before use.

Choose Python 3.10 or later and run this from the checkout:

```bash
python3 -m dlite.cli --help
```

Use the actual interpreter path in the installed skills. The local CLI and
read-only GUI use the Python standard library. Local setup requires neither
HPC access nor scheduler tests. Install additional dependencies only for
features the user requests. Run commands from the checkout without changing
shell startup files.

## 2. Connect an existing project, or start a small local one

Check the machine-level index before searching research directories:

```bash
python3 -m dlite.cli list-projects
python3 -m dlite.cli project-status --project-uid PROJECT_UID
```

The index lives in the [DLite home](../README.md#dlite-home-and-checkout).
New installations use `~/.dlite/projects.json`. Leave `DLITE_HOME` unset
to discover existing registries automatically. If several projects
match, resolve the relevant one before importing anything. Preserve existing
profiles, databases, sidecars, and identifiers.
Use the exact UID or a profile path for project reads. A bare database
path includes every project in that file.

For an unregistered workspace, look for profiles under `.DLite` and
`.datamak_lite` before creating one. Reuse an existing profile when it
matches the project. If several profiles are present, identify the desired
profile before refreshing it.

If the user requested a new project, save its profile as
`.DLite/project_profile.json` within the workspace. If the user chooses
a different metadata directory, such as `.datamak_lite`, save the profile
there and pass that directory name to `--project-dir`. Give the profile a
project-specific UID and name:

```json
{
  "schema_version": 1,
  "project_uid": "campaign_example",
  "project_name": "Example research project",
  "database": "project.sqlite",
  "packet_roots": []
}
```

Paths in a profile are relative to its directory. Add only known metadata
sources; do not copy the example profile's demonstration remote paths. Then:

```bash
python3 -m dlite.cli refresh-project /absolute/path/to/workspace --project-dir .DLite
```

This initializes the project database beside the profile from the example and
registers both paths in the user index. An exact profile path also works.
Reuse the existing profile for later refreshes. For existing projects, inspect
the configured sources before refreshing, especially remote sources. Avoid
broad filesystem scans or raw simulation-data imports as an installation step.

## 3. Connect the shared skills

For a DLite setup, connect [dlite](../skills/dlite/SKILL.md) for routine
work and [dlite-audit](../skills/dlite-audit/SKILL.md) for troubleshooting.
Respect narrower requests. Use one active location per skill.

| Assistant | Project skill root | Personal skill root |
| --- | --- | --- |
| Codex | `.agents/skills` | `~/.agents/skills` |
| Claude Code | `.claude/skills` | `~/.claude/skills` |

Use the user's configured root first, including an existing Codex
installation under `$CODEX_HOME/skills`. For project scope, use the research
workspace. For another assistant, check its supported convention.

1. For each new skill, create `NAME/SKILL.md` in the active root. Use its
   checkout entry's name and description in the front matter. Point the
   body to the shared instructions as shown below. Substitute the verified
   lookup settings and actual skill name. Keep local additions separate.

   > Read `CHECKOUT/skills/NAME/SKILL.md` first. Resolve its links from the
   > checkout files that contain them. Use `PYTHON -m dlite.cli` from
   > `CHECKOUT`. Run any requested audit there. Load only relevant guides.

2. For existing skills, retain the original links, settings, local text
   and references. Reuse equivalent instructions. When an update is
   authorized, merge only missing guidance and preserve local overrides.
   Flag conflicting versions or broken links before changing them.
3. Verify that both entries reach the intended checkout. Keep the audit
   script there with its DLite modules. Discover projects through the index
   and preserve the registry default. If the assistant lacks skills, offer
   the two checkout references in its supported instructions instead.

For users preparing HPC jobs, verify the checkout supports
`prepare-job --batch-script` as described in [job registration](../skills/dlite/references/pools.md).

## 4. Configure persistent instructions

The skill supplies the workflow. Persistent instructions help the assistant
consult it before falling back to file searches. Use these two rules for
personalization or project instructions.

> Use the `dlite` skill to query DLite first for simulation provenance, status, produced files, restart/history availability, case lists, and diagnostic inputs when a project database, registry, sidecar, or pool database exists.

> When DLite metadata is missing or stale, inspect the necessary files, record what you verified in the relevant sidecar or project database, and report remaining uncertainty. Preserve existing identifiers and update only unambiguous mappings within the authorized task.

1. Resolve the target on the machine where the assistant runs. For Codex
   Personalization, identify the selected machine and its `CODEX_HOME` (normally
   `~/.codex`). The personal file is `AGENTS.md` there. A nonempty
   `AGENTS.override.md` in that directory takes precedence. If it shadows the
   personal file, report the effective path and resolve which file the user
   wants to edit before proceeding. For project scope, check the instruction
   files that apply in the selected workspace. For Claude Code, use the
   applicable project `CLAUDE.md` or personal `~/.claude/CLAUDE.md`.
2. If the user has yet to choose a scope, show both rules and the destination
   and offer personal, project-only, or skip. Apply a choice already authorized
   without asking again. Append only missing rules, keep equivalent wording and
   existing preferences, and flag conflicting instructions before editing. If
   permissions prevent the edit, give the user the text and exact destination.
   For Codex, point to **Settings → Personalization** on the selected machine.
3. Read the effective file back and check that both rules appear once. When
   possible, verify that Codex loads both in a fresh session on that machine.
   For personal scope, use a working directory outside the original project so
   project instructions cannot account for the result. Report a file read-back
   and a fresh-session check as distinct results.

These rules guide tool selection. Existing permissions still govern job
launches, research data changes, and provenance imports.

## 5. Install the Mac menu-bar app

If the user requested the Mac app, build it on their Mac from the DLite
checkout. In a remote VS Code session, use a local Mac terminal for this step.
The app needs macOS 14 or later, Python 3.10 or later, and the Xcode Command
Line Tools. Check for the tools with `xcode-select -p`. If they are missing,
run `xcode-select --install` and complete the macOS installation prompt.
If DLite User is already running, quit it before reinstalling.

```bash
./dlite/menubar/launch.sh --role user
```

The launcher uses `python3` by default. If you selected another interpreter
for the CLI, set `DLITE_PYTHON` to its absolute path when running the launcher.
If the CLI uses a custom `DLITE_HOME`, pass the same value at build time so
the app opens the same registry.

The launcher installs and opens `~/Applications/Datamak Lite User.app`. Click
the **D** in the Mac menu bar and confirm the expected project appears under
**Projects**. If the installation has no registered projects, confirm that the
app opens and shows the empty project list.

When HPC tracking is relevant, explain that DLite offers **Enable** on
the first successful status or quota connection for each supported
account. Users can also start from **Storage → Job Tracking**. The
[CLI setup](../README.md#command-line-setup-and-preparation) offers the
same installation for users without the app. Local app setup alone does
not authorize installing anything on a login host.

If the user has authorized Open at Login, use the app's menu-bar control to
enable it. Follow the [menu-bar guide](../dlite/menubar/README.md#open-at-login) to
review any manually added DLite entry before registering the installed app.
Verify that macOS reports the setting enabled for the installed bundle. If the
setting needs user approval or the assistant lacks access to the local GUI,
report the exact step that remains. If the user has yet to choose, offer it and
explain that the app opens when they sign in, including after a Mac restart.

## 6. Verify and hand off

Run these small local checks during setup and after a requested update.
The Mac updater leaves the assistant's checkout and skill files alone.

If **Check DLite** finds the CLI but says it lacks the newer diagnostic,
the app can still check the project. For a requested source update, locate
the checkout used by the app and confirm the assistant uses the same one.
Check the current branch, its upstream and local changes. On a clean checkout
with the intended upstream, use `git pull --ff-only` and recheck the skills
as described in section 3. If edits, a different branch or diverging history
prevent the update, preserve that work and explain the specific issue.
Leave project registrations, catalogs and personal instructions in place.

1. Run `python3 -m dlite.cli doctor` using the selected interpreter. For a
   registered project, add `--project-uid PROJECT_UID`, resolve its database,
   and inspect one existing entity report if available. When the Mac app
   is installed, compare **Check DLite** and its project list with the CLI.
   An empty project is ready for its first records. Leave it empty.
2. Verify the assistant discovers both requested entries and can open the shared
   guides. File detection alone cannot verify loading. Check the audit
   helper with `python3 -B skills/dlite-audit/scripts/audit.py --help`.
   Confirm local instructions and links survived any update.
3. Report any difference in available actions, skills or project selection
   and the smallest next step, such as reloading the assistant's skill list.
   No live connection, job or research data change is needed.

Tell the user the checkout, interpreter, skill locations, project profile and
database. Include an outcome for each relevant setup choice.

- **Persistent instructions** — state the chosen scope and effective file.
  Report added, already present, declined, pending, or blocked. Say whether
  verification covered the file, instruction loading in a fresh session, or
  both.
- **Mac app** — give the installed path and state whether the menu bar and
  expected project list were confirmed. Report the failing step if setup stopped.
- **Open at Login** — report enabled, already enabled, declined, pending, or
  blocked. Give the app path for an enabled entry. State whether an automatic
  launch at sign-in was actually observed. An enabled setting is sufficient to
  hand off the configuration check.

Mark steps outside the selected setup as inapplicable. For a pending or blocked
step, give the user the action that would complete it.

On `main`, the assistant records provenance by writing or updating a sidecar
and importing it into the project catalog. Try this with an existing research
artifact after setup:

> Use `$dlite` to record the verified provenance for this figure and show me
> its catalog entry.

## Validate installer changes

On a Mac test account, run the full setup with an empty Codex profile. Verify
that both rules load in a fresh Codex session outside the research project,
and that the DLite User app opens with the expected project list and one login
entry. Repeat setup with a custom Codex home and preexisting instructions to
check that unrelated text is preserved, an active override is identified, and
both settings are safe to configure again. Also check a project-only setup with
Open at Login declined.

Quit DLite and restart the Mac. After signing in, confirm that DLite User
appears on its own and opens the expected project list. Repeat the sign-in
check after updating the app. With Open at Login turned off, verify that an
update still leaves it off.

## Assistant documentation

- [Codex skills](https://developers.openai.com/codex/skills)
- [Codex instructions](https://developers.openai.com/codex/guides/agents-md)
- [Codex Personalization](https://learn.chatgpt.com/docs/reference/settings#personalization)
- [Claude Code skills](https://code.claude.com/docs/en/skills)
- [Claude Code memory](https://code.claude.com/docs/en/memory)
