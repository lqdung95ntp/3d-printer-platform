"""API routes for Obico AI failure detection."""

import logging

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.permissions import Permission
from backend.app.models.user import User
from backend.app.services.obico_detection import obico_detection_service, pop_frame
from backend.app.services.octoeverywhere_detection import octoeverywhere_detection_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/obico", tags=["obico"])


class TestConnectionRequest(BaseModel):
    url: str


class TestOctoEverywhereRequest(BaseModel):
    api_key: str


@router.get("/status")
async def get_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_READ),
):
    """Scheduler status, per-printer classification, and recent detection history."""
    oe_settings = await octoeverywhere_detection_service._load_settings()
    obico_settings = await obico_detection_service._load_settings()

    from backend.app.core.database import async_session
    from backend.app.models.settings import Settings
    from sqlalchemy import select

    provider = "obico"
    async with async_session() as db:
        res = await db.scalar(select(Settings.value).where(Settings.key == "ai_detection_provider"))
        if res:
            provider = res

    if provider == "octoeverywhere":
        status = octoeverywhere_detection_service.get_status()
        return {
            **status,
            "provider": "octoeverywhere",
            "enabled": oe_settings["enabled"],
            "confidence": oe_settings["confidence"],
            "action": oe_settings["action"],
            "poll_interval": oe_settings["poll_interval"],
            "api_key_configured": bool(oe_settings["api_key"]),
        }

    status = obico_detection_service.get_status(obico_settings["sensitivity"])
    return {
        **status,
        "provider": "obico",
        "enabled": obico_settings["enabled"],
        "ml_url": obico_settings["ml_url"],
        "sensitivity": obico_settings["sensitivity"],
        "action": obico_settings["action"],
        "poll_interval": obico_settings["poll_interval"],
        "external_url_configured": bool(obico_settings["external_url"]),
    }


@router.get("/printer-status")
async def get_printer_status(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
):
    """Live AI failure detection state for printer cards."""
    from backend.app.core.database import async_session
    from backend.app.models.settings import Settings
    from sqlalchemy import select

    provider = "obico"
    async with async_session() as db:
        res = await db.scalar(select(Settings.value).where(Settings.key == "ai_detection_provider"))
        if res:
            provider = res

    if provider == "octoeverywhere":
        settings = await octoeverywhere_detection_service._load_settings()
        status = octoeverywhere_detection_service.get_status()
        return {
            "provider": "octoeverywhere",
            "enabled": settings["enabled"],
            "monitored_printers": settings.get("enabled_printers"),
            "per_printer": status.get("per_printer", {}),
            "last_error": status.get("last_error"),
        }

    settings = await obico_detection_service._load_settings()
    status = obico_detection_service.get_status(settings["sensitivity"])
    return {
        "provider": "obico",
        "enabled": settings["enabled"],
        "monitored_printers": settings.get("enabled_printers"),
        "per_printer": status.get("per_printer", {}),
        "last_error": status.get("last_error"),
    }


@router.post("/test-connection")
async def test_connection(
    req: TestConnectionRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Ping the Obico ML API `/hc/` health endpoint. Returns ok + raw body."""
    if not req.url:
        return {"ok": False, "status_code": None, "body": None, "error": "URL is empty"}
    return await obico_detection_service.test_connection(req.url)


@router.post("/octoeverywhere/test-key")
async def test_octoeverywhere_key(
    req: TestOctoEverywhereRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.SETTINGS_UPDATE),
):
    """Test validity of OctoEverywhere Gadget API key."""
    if not req.api_key:
        return {"ok": False, "error": "API key is empty"}
    return await octoeverywhere_detection_service.test_key(req.api_key)


@router.get("/cached-frame/{nonce}")
async def cached_frame(nonce: str):
    """Serve a pre-captured JPEG to the Obico ML API.

    The detection loop captures a snapshot locally (where we control the timeout),
    stashes the bytes under a one-shot random nonce, then hands this URL to Obico's
    ML API. Obico's hardcoded 5s read timeout never races our snapshot pipeline.

    Unauthenticated: the unguessable 32-byte nonce is single-use and expires in
    seconds, so exposing this path doesn't widen the camera access surface.
    """
    data = await pop_frame(nonce)
    if data is None:
        raise HTTPException(status_code=404, detail="Frame not found or expired")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )
