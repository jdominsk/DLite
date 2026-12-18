# DLite app

DLite, the Datamak Lite macOS app, brings registered projects, simulation activity, and storage records into one dashboard. Open it from the menu bar or in a standalone window.

## Open the app

From the Datamak checkout, run the following on macOS 14 or later with Python 3.10 or later and the Xcode Command Line Tools.

| To open | Run |
| --- | --- |
| Menu bar app | `./datamak_lite/menubar/launch.sh` |
| Standalone dashboard | `./datamak_lite/menubar/launch.sh --window` |
| Demo dashboard with sample data | `./datamak_lite/menubar/launch.sh --demo` |

## Projects

Open a registered project to browse its simulations, datasets, restarts, and pools. Other categories, such as figures and analyses, appear when the project has cataloged items of those types.

<img src="images/project-overview.png" width="469" alt="Project overview with counts for simulations, datasets and restarts, and pools">

Choose **Simulations** inside a project to filter its entries by status or type. Pool rows show how many simulations they contain and flag cases that need review. Expand a simulation to see its recorded files and related results.

<img src="images/project-simulation-pools.png" width="469" alt="Project simulation list with status and type filters and pool rows showing cases that need review">

## Simulations

Review recent runs across projects. Choose **Warning** to see runs that need review. Use **Projects** and **HPC** to select projects and supercomputers. Choose **Only** beside one entry or **All** to clear that filter. Use **Advanced** to filter by code or update date. Use **Mark seen** to clear completion highlights.

<img src="images/simulation-project-filter.png" width="469" alt="Simulations feed with the project filter open and one project selected">

## Storage & Archives

Browse quota, remote run, and archive records by machine. Expand **Filesystem** to see quota details or **Archives** to see archive records. On Perlmutter, **HPSS quota by project** shows the available project-level archive quotas. The app can flag runs for later archiving and export a list of eligible Perlmutter GX run directories for archive planning.

<img src="images/storage-and-archives.png" width="469" alt="Storage by machine with filesystem quota summaries and the Perlmutter archive list expanded">

See the [app guide](../../menubar/README.md) for status checks, quota refresh, and archive export. [Return to the wiki home](../../../common/wiki/Home.md).
