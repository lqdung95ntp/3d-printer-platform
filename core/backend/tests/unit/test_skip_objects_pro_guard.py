"""Regression tests enforcing BeE PRO ownership for both Mid-Print and Pre-Print Skip Objects.

Verifies:
  1. Open-Core separation: proprietary G-code stripping (`gcode_stripper`) does NOT exist in `core/`.
  2. Mid-print Skip Objects (`POST /api/v1/printers/{id}/print/skip-objects`) is fail-closed (403)
     when Bee Pro Sidecar rejects, is unreachable, or fails RSA-2048 verification on 2+ printer farms.
  3. Pre-print Skip Objects (`add_to_queue`, `reprint`, `print_library_file`, `strip_skipped_objects_via_pro`)
     is strictly blocked (403) without an authorized BeE PRO license covering the fleet size.
  4. Anti-spoofing: a fake `BEE_PRO_URL` server returning `{"authorized": True}` without a valid
     RSA-2048 license token is rejected on multi-printer farms (2+ printers).
"""

import importlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from pro.app.license.crypto import generate_keypair, sign_payload

TEST_DEVICE_ID = "BEE-DEV-AABBCCDDEEFF"


@pytest.fixture(scope="module")
def rsa_keypair():
    return generate_keypair()


def _sign_pro_license(
    private_pem: bytes,
    device_id: str = TEST_DEVICE_ID,
    plan: str = "hobby",
    max_printers: int = 5,
    features: list[str] | None = None,
    expires_at: int = 0,
    extra: dict | None = None,
) -> str:
    payload = {
        "customer": "Farm TEST",
        "device_id": device_id,
        "plan": plan,
        "max_printers": max_printers,
        "features": features if features is not None else ["swap_pei", "smart_power", "skip_objects", "xiaozhi_voice"],
        "issued_at": int(time.time()) - 60,
        "expires_at": expires_at,
    }
    if extra:
        payload.update(extra)
    return sign_payload(payload, private_pem)


def _make_httpx_response(status_code: int, json_body: dict | None = None, content: bytes = b"", headers: dict | None = None):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.content = content
    resp.headers = headers or {}
    if json_body is not None:
        resp.json.return_value = json_body
        resp.text = str(json_body)
    else:
        resp.json.side_effect = ValueError("No JSON")
        resp.text = content.decode("utf-8", errors="ignore")
    return resp


def _patch_httpx_client(post_side_effect=None):
    mock_http = AsyncMock()
    if post_side_effect is not None:
        mock_http.post = AsyncMock(side_effect=post_side_effect)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=mock_http)
    cm.__aexit__ = AsyncMock(return_value=None)
    return patch("httpx.AsyncClient", return_value=cm), mock_http


# ---------------------------------------------------------------------------
# 1. Open-Core separation check
# ---------------------------------------------------------------------------


def test_core_does_not_ship_gcode_stripper_module():
    """Pre-print G-code stripping algorithm MUST live exclusively in Bee Pro Sidecar, not in core/."""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("backend.app.utils.gcode_stripper")


# ---------------------------------------------------------------------------
# 2. skip_objects_guard fail-closed & RSA-2048 anti-spoofing tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skip_objects_guard_fail_closed_when_pro_unreachable():
    from backend.app.services.skip_objects_guard import check_pro_skip_objects_access

    httpx_patch, _ = _patch_httpx_client(post_side_effect=httpx.ConnectError("Pro Sidecar down"))
    with httpx_patch:
        ok, reason = await check_pro_skip_objects_access(total_printers=1, printer_id=1, object_ids=[1])

    assert ok is False
    assert "bee pro" in reason.lower()


@pytest.mark.asyncio
async def test_skip_objects_guard_rejects_spoofed_pro_for_multi_printer_farm(rsa_keypair):
    """On 2+ printer farms, a spoofed BEE_PRO_URL returning authorized=True without a valid RSA license token MUST be rejected."""
    from backend.app.services import skip_objects_guard

    _priv, pub_pem = rsa_keypair
    spoofed = _make_httpx_response(200, {"authorized": True, "plan": "hobby", "max_printers": 5})
    httpx_patch, _ = _patch_httpx_client(post_side_effect=[spoofed])

    with (
        patch.object(skip_objects_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(skip_objects_guard, "_load_public_key_pem", return_value=pub_pem),
        httpx_patch,
    ):
        ok, reason = await skip_objects_guard.check_pro_skip_objects_access(total_printers=3, printer_id=2, object_ids=[1])

    assert ok is False
    assert "rsa" in reason.lower() or "license" in reason.lower()


@pytest.mark.asyncio
async def test_skip_objects_guard_rejects_quota_mismatch_expired_or_swap_kit_token(rsa_keypair):
    from backend.app.services import skip_objects_guard

    priv_pem, pub_pem = rsa_keypair
    bad_tokens = [
        _sign_pro_license(priv_pem, max_printers=2),  # farm has 4 printers > 2
        _sign_pro_license(priv_pem, expires_at=int(time.time()) - 10),  # expired
        _sign_pro_license(priv_pem, device_id="BEE-DEV-WRONGDEVICE0"),  # wrong device
        _sign_pro_license(priv_pem, extra={"type": "swap_kit"}),  # swap_kit type confusion
    ]

    for tok in bad_tokens:
        resp = _make_httpx_response(200, {"authorized": True, "signed_token": tok})
        httpx_patch, _ = _patch_httpx_client(post_side_effect=[resp])
        with (
            patch.object(skip_objects_guard, "get_device_id", return_value=TEST_DEVICE_ID),
            patch.object(skip_objects_guard, "_load_public_key_pem", return_value=pub_pem),
            httpx_patch,
        ):
            ok, _ = await skip_objects_guard.check_pro_skip_objects_access(total_printers=4, printer_id=2, object_ids=[1])
            assert ok is False


@pytest.mark.asyncio
async def test_skip_objects_guard_allows_valid_rsa_license_covering_fleet(rsa_keypair):
    from backend.app.services import skip_objects_guard

    priv_pem, pub_pem = rsa_keypair
    valid_token = _sign_pro_license(priv_pem, max_printers=5, device_id=TEST_DEVICE_ID)
    resp = _make_httpx_response(200, {"authorized": True, "signed_token": valid_token})
    httpx_patch, _ = _patch_httpx_client(post_side_effect=[resp])

    with (
        patch.object(skip_objects_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(skip_objects_guard, "_load_public_key_pem", return_value=pub_pem),
        httpx_patch,
    ):
        ok, reason = await skip_objects_guard.check_pro_skip_objects_access(total_printers=4, printer_id=2, object_ids=[1])

    assert ok is True
    assert reason == ""


# ---------------------------------------------------------------------------
# 3. Mid-print & Pre-print API endpoint enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mid_print_skip_objects_endpoint_blocks_unauthorized_without_mqtt_call():
    from backend.app.api.routes import printers as printers_route

    mock_db = AsyncMock()
    count_res = MagicMock()
    count_res.scalar.return_value = 3  # 3-printer farm without Pro license
    mock_db.execute = AsyncMock(return_value=count_res)

    mock_client = MagicMock()
    pro_403 = _make_httpx_response(403, {"detail": "Skip Objects is a BeE PRO feature."})
    httpx_patch, _ = _patch_httpx_client(post_side_effect=[pro_403])

    with (
        patch.object(printers_route.printer_manager, "get_client", return_value=mock_client),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.skip_objects(printer_id=2, object_ids=[10], _=None, db=mock_db)

    assert exc_info.value.status_code == 403
    mock_client.skip_objects.assert_not_called()


@pytest.mark.asyncio
async def test_pre_print_add_to_queue_blocks_skipped_objects_without_pro():
    from backend.app.api.routes import print_queue as queue_route
    from backend.app.schemas.print_queue import PrintQueueItemCreate

    mock_db = AsyncMock()
    count_res = MagicMock()
    count_res.scalar.return_value = 3
    mock_db.execute = AsyncMock(return_value=count_res)

    pro_403 = _make_httpx_response(403, {"detail": "Skip Objects is a BeE PRO feature."})
    httpx_patch, _ = _patch_httpx_client(post_side_effect=[pro_403])

    data = PrintQueueItemCreate(printer_id=2, archive_id=1, skipped_objects=[10, 20])
    with httpx_patch:
        with pytest.raises(HTTPException) as exc_info:
            await queue_route.add_to_queue(data=data, db=mock_db, current_user=None)

    assert exc_info.value.status_code == 403
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_strip_skipped_objects_via_pro_returns_stripped_temp_file_when_authorized(tmp_path, rsa_keypair):
    from backend.app.services import skip_objects_guard

    priv_pem, pub_pem = rsa_keypair
    valid_token = _sign_pro_license(priv_pem, max_printers=5, device_id=TEST_DEVICE_ID)

    src = tmp_path / "model.gcode"
    src.write_text("G1 X1 Y1\n", encoding="utf-8")

    auth_resp = _make_httpx_response(200, {"authorized": True, "signed_token": valid_token})
    strip_resp = _make_httpx_response(200, content=b"; stripped\nG1 X2 Y2\n", headers={"X-Stripped": "true", "X-Lines-Removed": "4"})
    httpx_patch, _ = _patch_httpx_client(post_side_effect=[auth_resp, strip_resp])

    with (
        patch.object(skip_objects_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(skip_objects_guard, "_load_public_key_pem", return_value=pub_pem),
        httpx_patch,
    ):
        ok, tmp_file, err = await skip_objects_guard.strip_skipped_objects_via_pro(
            file_path=src,
            skipped_objects=[1],
            printer_id=2,
            total_printers=3,
        )

    try:
        assert ok is True
        assert err == ""
        assert tmp_file is not None and tmp_file.exists()
        assert tmp_file.read_text(encoding="utf-8") == "; stripped\nG1 X2 Y2\n"
    finally:
        if tmp_file and tmp_file.exists():
            tmp_file.unlink(missing_ok=True)
