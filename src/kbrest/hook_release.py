"""kbrest.hook_release — the signed hook releases, as they are (kbcore.hook_release).

For update.sh on every machine, which trusts the signature and nothing else here. Any live
credential may ask, an unused one-time code too, as for the hook scripts themselves.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from kbcore import hook_release

router = APIRouter()


def _text(body: bytes | str | None) -> Response:
    if body is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(body, media_type="text/plain; charset=utf-8")


@router.get("/api/setup/signer")
def api_setup_signer() -> Response:
    """The public key: a machine keeps the first one that it is told."""
    return _text(hook_release.signer())


@router.get("/api/setup/release")
def api_setup_release(
    days: Annotated[int, Query(ge=0, le=365)] = hook_release.WAIT_DAYS,
) -> Response:
    """The newest release that is this old, or stable; ``days=0`` is the newest of all."""
    release = hook_release.offered(days)
    return _text(release and hook_release.signed_list(release))


@router.get("/api/setup/release/{released}/{name}")
def api_setup_release_file(released: int, name: str) -> Response:
    return _text(hook_release.signed_file(released, name))
