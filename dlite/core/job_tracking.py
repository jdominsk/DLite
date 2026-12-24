"""Local job tracking preferences scoped to an authenticated HPC account."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from dlite.tools.dlite_submit import HOSTS, site_id
from dlite.tools.install_recorder import RECORDER_RELEASES
from .user_config import user_index_path


@dataclass(frozen=True)
class TrackingAccount:
    machine: str
    host: str
    owner: str

    def __post_init__(self):
        if (not isinstance(self.machine, str) or self.machine not in HOSTS
                or site_id(self.host) != self.machine or self.host.strip() != self.host
                or not isinstance(self.owner, str)
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", self.owner)
                or ("@" in self.host and self.host.split("@")[0] != self.owner)):
            raise ValueError("Check the HPC site and signed-in account again.")

    def _path(self, config_dir):
        return user_index_path(config_dir).parent / "job-tracking" / f"{self.machine}-{self.owner}.json"

    def response(self, state: str, message: str) -> dict:
        return {**asdict(self), "state": state, "message": message}

    def status(self, config_dir=None) -> dict:
        """A newer app can update an opted-in recorder. Older apps never downgrade it."""
        try:
            preference = json.loads(self._path(config_dir).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self.response("offer", "Enable job tracking for this account?")
        if (not isinstance(preference, dict) or preference.get("machine") != self.machine
                or preference.get("owner") != self.owner or type(preference.get("enabled")) is not bool):
            raise ValueError("Check the local job tracking preference for this account.")
        if not preference["enabled"]:
            return self.response("later", "Job tracking setup deferred.")
        if preference.get("release") in RECORDER_RELEASES[:-1]:
            return self.response("update", "A job recorder update is available.")
        return self.response("enabled", "Job tracking enabled.")

    def remember(self, config_dir, *, enabled: bool):
        path = self._path(config_dir)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = dict(machine=self.machine, owner=self.owner, enabled=enabled)
        if enabled:
            data["release"] = RECORDER_RELEASES[-1]
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as output:
            json.dump(data, output)
        os.replace(output.name, path)


def tracking_info(machine: str, host: str, owner: str, config_dir=None) -> dict | None:
    """Account discovery is optional and must never break a status or quota read."""
    try:
        return TrackingAccount(machine, host, owner).status(config_dir)
    except (OSError, ValueError):
        return None
