"""Return local DLite checks for the project open in the Mac app."""

import argparse
import json
import os
from pathlib import Path

from dlite.core.doctor import diagnose


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-uid", required=True)
    parser.add_argument("--config-dir", type=Path)
    parser.add_argument("--sign-in-required", action="store_true")
    args = parser.parse_args()
    checkout = os.environ.get("DLITE_ROOT")
    print(json.dumps(diagnose(
        args.project_uid, config_dir=args.config_dir,
        checkout=Path(checkout) if checkout else None,
        sign_in_required=args.sign_in_required,
    )))


if __name__ == "__main__":
    main()
