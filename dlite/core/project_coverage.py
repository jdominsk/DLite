"""Read-only membership diagnostics for a selected project."""
from __future__ import annotations

from dataclasses import dataclass

from .repository import LiteRepository


@dataclass(frozen=True)
class ProjectCoverage:
    project_uid: str
    legacy_fallback: bool
    visible_members: int
    direct_members: int
    linked_external: int = 0
    unassigned: int = 0
    pool_cases_outside: int = 0
    pool_cases_unassigned: int = 0


def build_project_coverage(repo: LiteRepository, project_uid: str) -> ProjectCoverage:
    """Count distinct records one link outside the view without inferring ownership."""
    if not repo.uses_project_scoping(project_uid):
        members = repo.conn.execute("SELECT COUNT(*) - 1 FROM entity").fetchone()[0]
        return ProjectCoverage(project_uid, legacy_fallback=True, visible_members=members, direct_members=0)

    # A shared pool may point to another project. Exclude project rows and
    # count a case just once even when it belongs to multiple visible pools.
    row = repo.conn.execute(
        """
        WITH visible(id) AS (
            SELECT :root
            UNION
            SELECT source_entity_id FROM relation
            WHERE target_entity_id = :root AND relation_type = 'member_of'
        ), linked(id, via_pool) AS (
            SELECT target_entity_id, 0 FROM relation WHERE source_entity_id IN visible
            UNION ALL
            SELECT r.source_entity_id, r.relation_type = 'member_of' AND e.type IN ('pool', 'simulation_pool')
            FROM relation r JOIN entity e ON e.id = r.target_entity_id
            WHERE r.target_entity_id IN visible
        ), outside AS (
            SELECT e.id,
                   MAX(linked.via_pool) AND e.type IN ('simulation', 'simulation_segment', 'run') AS pool_case,
                   NOT EXISTS (
                       SELECT 1 FROM relation r JOIN entity p ON p.id = r.target_entity_id
                       WHERE r.source_entity_id = e.id AND r.relation_type = 'member_of'
                         AND p.type = :project_type
                   ) AS unassigned
            FROM linked JOIN entity e ON e.id = linked.id
            WHERE e.type != :project_type AND e.id NOT IN visible
            GROUP BY e.id
        )
        SELECT (SELECT COUNT(*) - 1 FROM visible) AS direct_members,
               COUNT(*) AS linked_external,
               COUNT(CASE WHEN unassigned THEN 1 END) AS unassigned,
               COUNT(CASE WHEN pool_case THEN 1 END) AS pool_cases_outside,
               COUNT(CASE WHEN pool_case AND unassigned THEN 1 END) AS pool_cases_unassigned
        FROM outside
        """,
        {"root": repo.get_entity(project_uid)["id"], "project_type": repo.project_entity_type},
    ).fetchone()
    return ProjectCoverage(project_uid, legacy_fallback=False, visible_members=row["direct_members"], **dict(row))


def format_project_coverage(coverage: ProjectCoverage) -> str:
    lines = [f"Project membership: {coverage.project_uid}", f"Direct members: {coverage.direct_members}"]
    if coverage.legacy_fallback:
        lines.append(f"Legacy single-project view includes all {coverage.visible_members} other records.")
    else:
        for label, total, unassigned in (
            ("Linked records outside the project", coverage.linked_external, coverage.unassigned),
            ("Of these, cases in visible pools", coverage.pool_cases_outside, coverage.pool_cases_unassigned),
        ):
            lines.append(f"{label}: {total} ({unassigned} unassigned, {total - unassigned} assigned elsewhere)")
    return "\n".join(lines) + "\n"
