from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dlite.adapters.project_registry import import_project_registry
from dlite.adapters.figure_audit import discover_figure_audit_files, import_figure_audits
from dlite.adapters.folder_inventory import import_folder_inventory, read_inventory_file

from .db import init_db
from .packet import import_packet
from .project_read import CatalogSource, resolve_catalog
from .repository import LiteRepository
from .sync import PacketSyncError, PacketValidationError, sync_and_import_packet


PROFILE_SCHEMA_VERSION = 1


@dataclass
class RefreshSummary:
    source: CatalogSource
    packets: int = 0
    remote_packets: int = 0
    registries: int = 0
    folder_inventories: int = 0
    figure_audits: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    imported_roots: list[str] = field(default_factory=list)

    @property
    def database(self) -> Path:
        return self.source.database

    @property
    def ok(self) -> bool:
        return not self.errors


def refresh_project(
    profile_path: str | Path, *, dry_run: bool = False, config_dir: Path | None = None,
) -> RefreshSummary:
    source = resolve_catalog(profile_path, config_dir=config_dir, profile_only=True)
    profile = source.profile
    base_dir = source.profile_path.parent

    version = profile.get("schema_version")
    if version != PROFILE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported profile schema_version={version!r}; expected {PROFILE_SCHEMA_VERSION}")

    project_uid = source.project_uid
    project_name = str(profile.get("project_name") or project_uid)
    db_path = source.database
    summary = RefreshSummary(source=source)

    if dry_run:
        _collect_dry_run_summary(profile, base_dir, summary)
        return summary

    init_db(db_path)
    with LiteRepository(db_path) as repo:
        repo.upsert_entity(
            uid=project_uid,
            type="project",
            name=project_name,
            status="active",
            scientific_status="candidate",
            metadata={"source": "project_profile"},
        )

        for registry in _path_list(profile, "registries", base_dir):
            try:
                import_project_registry(repo, registry, project_uid=project_uid, project_name=project_name)
                summary.registries += 1
            except Exception as exc:  # noqa: BLE001 - keep refresh robust and report every failed source.
                summary.errors.append(f"Registry import failed for {registry}: {exc}")

        for inventory in _path_list(profile, "folder_inventories", base_dir):
            try:
                counts = import_folder_inventory(
                    repo,
                    read_inventory_file(inventory),
                    project_uid=project_uid,
                    discovery_source=str(inventory),
                )
                summary.folder_inventories += counts["added"]
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"Folder inventory import failed for {inventory}: {exc}")

        figure_roots = _path_list(profile, "figure_audit_roots", base_dir)
        if figure_roots:
            try:
                audit_files = discover_figure_audit_files(figure_roots)
                counts = import_figure_audits(
                    repo,
                    audit_files,
                    project_uid=project_uid,
                    project_name=project_name,
                    create_source_entities=not bool(profile.get("no_figure_source_entities", False)),
                )
                summary.figure_audits = counts["figures"]
                if counts["warnings"]:
                    summary.warnings.append(f"Figure audit warnings: {counts['warnings']}")
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"Figure audit import failed: {exc}")

        # Packets are authoritative curation receipts. Import them after broad
        # discovery adapters so sidecar metadata and parent links win over
        # shallow folder/figure-discovery placeholders.
        for packet in _discover_local_packets(profile, base_dir):
            try:
                root_uid = import_packet(repo, packet)
                summary.packets += 1
                summary.imported_roots.append(root_uid)
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"Packet import failed for {packet}: {exc}")

        for remote_packet in _string_list(profile, "remote_packets"):
            try:
                root_uid, _local_packet = sync_and_import_packet(repo, remote_packet)
                if root_uid:
                    summary.remote_packets += 1
                    summary.imported_roots.append(root_uid)
            except (PacketSyncError, PacketValidationError) as exc:
                summary.errors.append(f"Remote packet import failed for {remote_packet}: {exc}")

    return summary


def format_refresh_summary(summary: RefreshSummary, *, dry_run: bool = False) -> str:
    prefix = "Dry run" if dry_run else "Refresh"
    lines = [
        f"{prefix} database: {summary.database}",
        f"  local packets:      {summary.packets}",
        f"  remote packets:     {summary.remote_packets}",
        f"  registries:         {summary.registries}",
        f"  folder entries:     {summary.folder_inventories}",
        f"  figure audits:      {summary.figure_audits}",
    ]
    if summary.imported_roots:
        lines.append("  imported roots:")
        lines.extend(f"    - {uid}" for uid in summary.imported_roots)
    if summary.warnings:
        lines.append("Warnings:")
        lines.extend(f"  - {warning}" for warning in summary.warnings)
    if summary.errors:
        lines.append("Errors:")
        lines.extend(f"  - {error}" for error in summary.errors)
    return "\n".join(lines) + "\n"


def _collect_dry_run_summary(profile: dict[str, Any], base_dir: Path, summary: RefreshSummary) -> None:
    summary.registries = len(_path_list(profile, "registries", base_dir))
    summary.packets = len(_discover_local_packets(profile, base_dir))
    summary.remote_packets = len(_string_list(profile, "remote_packets"))
    for inventory in _path_list(profile, "folder_inventories", base_dir):
        try:
            summary.folder_inventories += len(read_inventory_file(inventory))
        except Exception as exc:  # noqa: BLE001
            summary.errors.append(f"Folder inventory read failed for {inventory}: {exc}")
    figure_roots = _path_list(profile, "figure_audit_roots", base_dir)
    summary.figure_audits = len(discover_figure_audit_files(figure_roots)) if figure_roots else 0


def _discover_local_packets(profile: dict[str, Any], base_dir: Path) -> list[Path]:
    packets: list[Path] = []
    packets.extend(_path_list(profile, "packets", base_dir))
    for root in _path_list(profile, "packet_roots", base_dir):
        if root.is_file() and root.name == "datamak_lite.json":
            packets.append(root)
        elif root.is_dir():
            packets.extend(root.rglob("datamak_lite.json"))
            packets.extend(root.rglob("datamak_lite_*.json"))
    return sorted(set(path.resolve() for path in packets))


def _path_list(profile: dict[str, Any], key: str, base_dir: Path) -> list[Path]:
    return [_resolve_path(value, base_dir) for value in _string_list(profile, key)]


def _string_list(profile: dict[str, Any], key: str) -> list[str]:
    value = profile.get(key, [])
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError(f"Profile field {key!r} must be a string or list of strings")


def _resolve_path(path: str, base_dir: Path) -> Path:
    expanded = Path(path).expanduser()
    if expanded.is_absolute():
        return expanded
    return (base_dir / expanded).resolve()
