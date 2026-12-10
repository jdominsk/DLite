from pathlib import Path
from typing import Sequence


def batch_archive_command(
    batch_root: Path,
    database_paths: Sequence[Path],
    hpc_dir: Path,
    scripts: Sequence[Path],
) -> list[str]:
    """Keep the remote archive layout while reading data and code separately."""
    return [
        "tar",
        "-cf",
        "-",
        "-C",
        str(hpc_dir.parent.resolve()),
        *(str(script.relative_to(hpc_dir.parent)) for script in scripts),
        "-C",
        str(batch_root.resolve()),
        *(str(database.relative_to(batch_root)) for database in database_paths),
    ]
