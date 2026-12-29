"""
/api2/integrations/github: the GitHub App molior clones private repositories with (molior/molior/github_app.py).

Every user can read its name and where to install it: the owner of a repository gives molior access to it on GitHub, which
decides who may do that. Only administrators create and remove it. The private key is never returned.
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ...auth import CurrentUser, authenticated, require_admin
from ....molior import github_app

router = APIRouter(prefix="/api2", tags=["integrations"])


def _app_info(app):
    if not app:
        return {"configured": False}
    return {
        "configured": True,
        "name": app["name"],
        "url": app["html_url"],
        "install_url": f"{app['html_url']}/installations/new",
    }


@router.get("/integrations/github")
def get_github_app(_: CurrentUser = Depends(authenticated)):
    try:
        return _app_info(github_app.load_app())
    except github_app.GithubAppError as exc:
        # not an HTTP error: the page offers to remove the App
        return {"configured": False, "error": str(exc)}


class RegisterBody(BaseModel):
    organization: Optional[str] = None


@router.post("/integrations/github/register")
def register_github_app(body: RegisterBody, _: CurrentUser = Depends(require_admin)):
    """Starts the registration: the browser posts the returned manifest to the returned URL."""
    try:
        return github_app.start_registration((body.organization or "").strip() or None)
    except github_app.GithubAppError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class CompleteBody(BaseModel):
    code: str
    state: str


@router.post("/integrations/github/complete")
async def complete_github_app(body: CompleteBody, _: CurrentUser = Depends(require_admin)):
    """Ends the registration with the code and state GitHub sent the browser back with."""
    try:
        return _app_info(await github_app.finish_registration(body.code, body.state))
    except github_app.GithubAppError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/integrations/github")
def delete_github_app(_: CurrentUser = Depends(require_admin)):
    github_app.delete_app()
    return "GitHub App removed"
