"""
/api/status, /api/status/maintenance, /api/nodes, /api/node/{name}: the nodes of the build backend (Kubernetes)
"""

from os.path import expanduser
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from ...responses import PaginationParams

from ...auth import CurrentUser, authenticated, require_admin
from ...db import get_db
from ....aptly.api import get_aptly_connection
from ....model.build import Build
from ....model.metadata import maintenance_active
from ....molior.backend import Backend
from ....molior.configuration import Configuration
from ....version import MOLIOR_VERSION

router = APIRouter(tags=["status"])


@router.get("/api/status")
async def get_status(db: Session = Depends(get_db)):
    maintenance_mode = maintenance_active(db)
    maintenance_message = ""

    q = text("SELECT value FROM metadata WHERE name = :key")
    for row in db.execute(q, {"key": "maintenance_message"}):
        maintenance_message = row[0]
        break

    sshkey = ""
    try:
        with open(expanduser("~/.ssh/id_rsa.pub")) as f:
            sshkey = f.read()
    except Exception:
        pass

    aptly = get_aptly_connection()
    aptly_version = await aptly.version()

    cfg = Configuration()
    apt_url = cfg.aptly.get("apt_url_public") or cfg.aptly.get("apt_url")
    gpgurl = f"{apt_url}/{cfg.aptly.get('key')}"

    return {
        "version_molior_server": MOLIOR_VERSION,
        "version_aptly": aptly_version,
        "maintenance_message": maintenance_message,
        "maintenance_mode": maintenance_mode,
        "sshkey": sshkey,
        "gpgurl": gpgurl,
    }


class MaintenanceBody(BaseModel):
    maintenance_mode: Optional[str] = ""
    maintenance_message: Optional[str] = ""


@router.post("/api/status/maintenance")
def set_maintenance(
    body: MaintenanceBody,
    _: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    status = {}
    if body.maintenance_mode != "":
        new_mode = "false" if body.maintenance_mode == "true" else "true"
        db.execute(
            text("UPDATE metadata SET value = :v WHERE name = :k"),
            {"k": "maintenance_mode", "v": new_mode},
        )
        db.commit()
        status["maintenance_mode"] = new_mode == "true"

    if body.maintenance_message != "":
        db.execute(
            text("UPDATE metadata SET value = :v WHERE name = :k"),
            {"k": "maintenance_message", "v": body.maintenance_message},
        )
        db.commit()
        status["maintenance_message"] = body.maintenance_message

    return status


def _nodes(db):
    """The nodes of the build backend (Kubernetes) with the builds of their build pods."""
    nodes = Backend().get_backend().get_nodes_info()
    ids = [p["build_id"] for n in nodes for p in n.get("pods", []) if p.get("build_id")]
    builds = {b.id: b for b in db.query(Build).filter(Build.id.in_(ids))} if ids else {}
    for node in nodes:
        for pod in node.get("pods", []):
            build = builds.get(pod.get("build_id"))
            pod["sourcename"] = build.sourcename if build else None
            pod["version"] = build.version if build else None
            pod["architecture"] = build.architecture if build else None
            pod["buildstate"] = build.buildstate if build else None
    return nodes


@router.get("/api/nodes")
def get_nodes(
    q: Optional[str] = Query(default=None),
    pagination: PaginationParams = Depends(),
    _: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    results = [n for n in _nodes(db) if not q or q.lower() in n["name"].lower()]
    total = len(results)
    page = pagination.page
    size = pagination.page_size
    paged = results[size * (page - 1): size * page]
    return {"total_result_count": total, "results": paged}


@router.get("/api/node/{name}")
def get_node(name: str, _: CurrentUser = Depends(authenticated), db: Session = Depends(get_db)):
    for node in _nodes(db):
        if node["id"] == name:
            return node
    raise HTTPException(status_code=404, detail="Node not found")
