# Datamak Wiki

Datamak supports two workflows for simulation research. Start with **Datamak Lite** to track the provenance of runs, datasets, analyses, and figures. Use **full Datamak** to manage a database-backed gyrokinetic workflow from equilibrium ingestion and input generation through batch execution, result syncing, and surrogate modeling.

## Get started with Datamak Lite

- [Set up Datamak Lite](../../datamak_lite/agents/setup.md) to connect an existing project or try the local demo with an AI assistant.
- [See how Lite organizes research](../../datamak_lite/docs/lite_overview.md) to understand how it connects simulations, restarts, analyses, and figures.
- [Explore the Datamak Lite architecture](../../datamak_lite/docs/ARCHITECTURE.md).
- [Run the local demo or browse the CLI commands](../../README.md#datamak-lite-commands) to inspect an example project in a report or the browser.

## Datamak Lite App

Use the [macOS app](../../datamak_lite/docs/wiki/Datamak-Lite-App.md) to browse projects, monitor simulations, and review storage and archive records from the menu bar or a standalone dashboard. The guide walks through these views with screenshots and shows how to launch the demo.

## Track a research project

Record metadata in a `datamak_lite.json` sidecar alongside a run, pool, analysis, or figure. The project profile tells `refresh-project` where to find sidecars and other metadata sources. Lite imports that metadata into a project SQLite database for querying and reporting. The simulation outputs stay at their recorded locations.

- [Maintain project metadata](../../datamak_lite/agents/maintenance_protocol.md) when work runs, restarts, or produces new artifacts.
- [Record figure provenance](../../datamak_lite/docs/figure_metadata_policy.md) so a plot can be traced to its data and analysis.
- [Onboard a simulation code](../../datamak_lite/docs/new_code_onboarding.md) by recording an existing run and checking the resulting project view.
- [Look up the sidecar format](../../datamak_lite/design/sidecar_packet_v1.md) when writing a packet or implementing an adapter.

## Use full Datamak

- [Install dependencies and start the GUI](../../README.md#prerequisites).
- [Work with batch databases and remote jobs](../../datamak/batch/README.md).
- [Train or use surrogate models](../../datamak/db_surrogate/README.md).
- [Understand the database and workflow architecture](../../datamak/docs/ARCHITECTURE.md).

## Cite Datamak

Use the [software citation in the repository README](../../README.md#citation).
