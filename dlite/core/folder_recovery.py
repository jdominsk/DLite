"""Explicit metadata inspection, preview and insert-only project recovery."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path, PurePosixPath
import sqlite3
from typing import Callable
from uuid import uuid4

from .db import project_entity_type
from .hpc_history import catalog_index, clean_path, history_rows, history_store, path_key, selected_folders
from .hpc_sites import SITES
from .run_evidence import POOL_TYPES, RUN_TYPES, object_json


def _plan(folder, evidence, index, rows):
    machine, owner = folder["machine"], folder["owner"]
    scheduler = SITES[machine]
    catalogs, roots, known, by_uid = index
    targets = evidence["targets"]
    if not targets or len(targets) > 513:
        raise ValueError("No bounded set of simulation identities was found.")
    account = [r for r in rows if r["machine"] == machine and r["owner"] == owner]
    selected = [r for r in account if str(r["folder_id"]) == folder["id"]]
    if not selected or Counter(r["job_id"] for r in selected) != Counter(folder["job_ids"]):
        raise ValueError("The launch history changed. Inspect this folder again.")
    occurrences = Counter(r["job_id"] for r in account)
    submission = PurePosixPath(path_key(machine, folder["path"]))
    elsewhere = {jid for jid, path in known if path and not PurePosixPath(path).is_relative_to(submission)}
    projects = {r["project_uid"] for r in selected if r["project_uid"]}
    if evidence.get("project_uid"):
        projects.add(evidence["project_uid"])
    additions, existing, links = [], [], []
    parent = targets[0]
    uids, paths = set(), set()
    for target in targets:
        kind, uid, path = target["kind"], target["uid"], target["path"]
        if (kind not in ("simulation", "pool") or not isinstance(uid, str) or not uid.strip()
                or uid in uids or path in paths or not clean_path(path) or path != clean_path(path)
                or not PurePosixPath(path).is_relative_to(folder["path"]) or parent["path"] != folder["path"]
                or target.get("pool_db") and (kind != "pool" or target["pool_db"] != path + "/pool.db")):
            raise ValueError("Conflicting identity or path in the folder metadata.")
        if target is not parent and (kind != "simulation" or parent["kind"] != "pool"
                                     or target.get("pool_uid") != parent["uid"] or not target.get("case_id")):
            raise ValueError("Incomplete pool membership evidence.")
        if deck := target.get("input_path"):
            if clean_path(folder["path"] + "/" + deck) != str(PurePosixPath(path) / PurePosixPath(deck).name):
                raise ValueError("The input is outside its simulation directory.")
        uids.add(uid)
        paths.add(path)
        key = path_key(machine, path)
        projects.update(roots.get(key, ()))
        matches = by_uid.get(uid, {})
        if matches:
            (project, root), (found_kind, case, pool) = next(iter(matches.items()))
            if (len(matches) != 1 or root != key or found_kind not in (POOL_TYPES if kind == "pool" else RUN_TYPES)
                    or case is not None and str(case) != target.get("case_id")
                    or kind == "simulation" and pool and pool != target.get("pool_uid")):
                raise ValueError(f"Conflicting catalog identity for {uid}.")
            projects.add(project)
            existing.append(uid)
        elif key in roots:
            raise ValueError(f"A different catalog record already uses {path}.")
        else:
            additions.append(uid)
        for job in selected:
            jid = job["job_id"]
            receipt = job["receipt_uid"] == uid and job["receipt_kind"] == kind and path == folder["path"]
            if not receipt and target.get("job_id") != jid:
                continue
            if occurrences[jid] != 1:
                raise ValueError(f"Job ID {jid} was reused. The attempt is ambiguous.")
            if (jid, key) in known or (jid, None) in known:
                continue
            if jid in elsewhere:
                raise ValueError(f"Job ID {jid} has a conflicting catalog location.")
            links.append({"target_uid": uid, "job_id": jid, "submitted_at": job["submitted_at"],
                          "machine": machine, "owner": owner, "scheduler": scheduler,
                          **{k: job[k] for k in ("cluster", "sluid", "started_at") if job.get(k)},
                          "submission_path": folder["path"],
                          "evidence": "submission" if receipt else "folder_metadata"})
    if any(r["receipt_uid"] and (r["receipt_uid"] != parent["uid"] or r["receipt_kind"] != parent["kind"])
           for r in selected):
        raise ValueError("The submission receipt and folder identify different targets.")
    if len(projects) > 1:
        raise ValueError("Conflicting projects in the catalog and folder metadata.")
    project = next(iter(projects), None)
    if project and project not in catalogs:
        raise ValueError(f"The identified project {project} is unavailable. Check its registration.")
    return {"project_uid": project, "existing": existing, "additions": additions, "links": links,
            "databases": {uid: c["database"] for uid, c in catalogs.items() if not project or uid == project}}


def inspect_folders(config_dir, ids: list[str], inspect: Callable[[str, str, list[str]], list[dict]]) -> dict:
    """Only cached IDs can reach the login host. Keep the actual plan off the wire to the UI."""
    folders = selected_folders(config_dir, ids)
    groups = defaultdict(list)
    for folder in folders:
        groups[folder["machine"], folder["owner"]].append(folder)
    results, indexes = {}, {}
    for (machine, owner), group in groups.items():
        paths = [f["path"] for f in group]
        try:
            replies = inspect(machine, owner, paths)
            if not isinstance(replies, list) or len(replies) != len(paths):
                raise ValueError("Incomplete folder inspection.")
        except (OSError, ValueError) as error:
            if len(groups) == 1:
                raise
            replies = [dict(root=path, issues=[str(error)]) for path in paths]
        for folder, reply in zip(group, replies):
            if not isinstance(reply, dict) or reply.get("root") != folder["path"]:
                raise ValueError("The inspection returned an unexpected path.")
            results[folder["id"]] = reply
        indexes[machine, owner] = catalog_index(config_dir, machine=machine, owner=owner)
    previews = []
    with history_store(config_dir, write=True) as db:
        rows = history_rows(db)
        for folder in folders:
            machine, owner = folder["machine"], folder["owner"]
            result = results[folder["id"]]
            preview = dict(id=folder["id"], machine=machine, owner=owner,
                           issues=result.get("issues", []), additions=[], existing=[], links=[])
            previews.append(preview)
            token = saved = None
            if not preview["issues"]:
                try:
                    plan = _plan(folder, result, indexes[machine, owner], rows)
                except (KeyError, TypeError, ValueError) as error:
                    preview["issues"] = [str(error)]
                else:
                    preview.update(project_uid=plan["project_uid"], existing=plan["existing"],
                                   additions=[f'{t["uid"]} ({t["kind"]}) · {t["path"]}' for t in result["targets"]
                                              if t["uid"] in plan["additions"]],
                                   links=[f'{r["job_id"]} → {r["target_uid"]}' for r in plan["links"]])
                    if not plan["links"]:
                        preview["issues"] = ["No new verified job link. Simulation status will stay unknown."]
                    if plan["databases"] and (plan["additions"] or plan["links"]):
                        preview["token"] = token = uuid4().hex
                        saved = json.dumps({"evidence": result, "plan": plan, "folder": folder})
            if not db.execute("""UPDATE folder_review SET token=?,preview=? WHERE id=? AND state=?
                                 AND machine=? AND owner=?
                                 AND owner=(SELECT owner FROM history_source WHERE machine=folder_review.machine)""",
                              (token, saved, folder["id"], folder["state"], machine, owner)).rowcount:
                raise ValueError("The folder selection changed during inspection.")
    return {"previews": previews}


def _insert(db, project, evidence, plan, folder):
    project_row = db.execute("SELECT * FROM entity WHERE type=? AND uid=?",
                             (project_entity_type(db), project)).fetchone()
    if not project_row or object_json(project_row["metadata_json"]).get("visibility") == "private":
        raise ValueError("Project registration changed.")
    # A first explicit project relation in an unscoped legacy catalog would hide its other records.
    pid = project_row["id"]
    scoped = db.execute("""SELECT NOT EXISTS(SELECT 1 FROM entity WHERE id<>?)
                           OR EXISTS(SELECT 1 FROM entity WHERE type=? AND id<>?)
                           OR EXISTS(SELECT 1 FROM relation WHERE target_entity_id=? AND relation_type='member_of')""",
                        (pid, project_row["type"], pid, pid)).fetchone()[0]
    keys = {}
    for target in evidence["targets"]:
        uid = target["uid"]
        if uid in plan["existing"]:
            keys[uid] = db.execute("SELECT id FROM entity WHERE uid=?", (uid,)).fetchone()[0]
            continue
        info = {k: target[k] for k in ("case_id", "code", "pool_uid", "pool_db") if target.get(k)}
        # Record the verified execution site even if a later packet uses machine for the device.
        info.update(project_uid=project, target_machine=folder["machine"],
                    machine=folder["machine"], owner=folder["owner"],
                    scheduler={"type": SITES[folder["machine"]]}, source="folder_recovery")
        if target.get("input_path"):
            info["input_path"] = str(PurePosixPath(evidence["root"]) / target["input_path"])
        keys[uid] = db.execute("""INSERT INTO entity(uid,type,name,path,metadata_json) VALUES(?,?,?,?,?)""",
                               (uid, target["kind"], target["name"], target["path"], json.dumps(info))).lastrowid
        parents = [pid] if scoped else []
        if target.get("pool_uid"):
            parents.append(keys[target["pool_uid"]])
        for parent in parents:
            db.execute("INSERT INTO relation(source_entity_id,relation_type,target_entity_id) VALUES(?,'member_of',?)",
                       (keys[uid], parent))
        if target.get("pool_db"):
            db.execute("INSERT INTO artifact(entity_id,kind,path) VALUES(?,'pool_database',?)",
                       (keys[uid], target["pool_db"]))
    for link in plan["links"]:
        db.execute("INSERT INTO event(entity_id,event_type,metadata_json) VALUES(?,'hpc_job_link',?)",
                   (keys[link["target_uid"]], json.dumps(link)))


def apply_folder(config_dir, folder_id: str, token: str, project: str) -> dict:
    """Confirm one cached preview. Recompute under the project write lock, without another site read."""
    folder, = selected_folders(config_dir, [folder_id])
    if not (isinstance(token, str) and token and isinstance(project, str) and project):
        raise ValueError("Choose a project and confirm an inspected folder.")
    with history_store(config_dir, write=True) as cache:
        row = cache.execute("""SELECT preview FROM folder_review WHERE id=? AND token=? AND machine=? AND owner=?
                               AND owner=(SELECT owner FROM history_source WHERE machine=folder_review.machine)""",
                            (folder_id, token, folder["machine"], folder["owner"])).fetchone()
        if not row:
            raise ValueError("This preview expired. Inspect the folder again.")
        saved = json.loads(row[0])
        database = saved["plan"]["databases"].get(project)
        if not database or saved["folder"] != folder:
            raise ValueError("The project or selection changed. Inspect the folder again.")
        uri = Path(database).as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            index = catalog_index(config_dir, machine=folder["machine"], owner=folder["owner"])
            plan = _plan(folder, saved["evidence"], index, history_rows(cache))
            if plan != saved["plan"]:
                raise ValueError("The catalog changed. Inspect the folder again.")
            _insert(db, project, saved["evidence"], plan, folder)
        cache.execute("UPDATE folder_review SET state='recovered',token=NULL,preview=NULL WHERE id=?", (folder_id,))
    added, linked = len(plan["additions"]), len(plan["links"])
    return {"recorded": added + linked, "message": f"Added {added} records and {linked} job links to {project}."}
