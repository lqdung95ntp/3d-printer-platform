"""Regression tests enforcing RSA-2048 Hardware Swap PEI Kit Key binding across Core backend.

Every Swap PEI control path (manual API trigger, automatic post-print swap, and
enabling ``auto_swap`` via printer CRUD) MUST fail-closed whenever the target
printer does not have a cryptographically verified RSA-2048 Swap Kit Key bound
to THIS device_id and THIS printer_id.

Specifically, Core must NEVER:
  - accept an unsigned or forged response from a spoofed ``BEE_PRO_URL``
  - accept a Swap Kit token signed for a different ``device_id`` or ``printer_id``
  - accept a BeE PRO license token disguised as a Swap Kit token
  - fall back to direct ``client.send_gcode(...)`` when Pro Sidecar rejects or is unreachable
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

from pro.app.license.crypto import generate_keypair, sign_payload

TEST_DEVICE_ID = "BEE-DEV-112233445566"


@pytest.fixture(scope="module")
def rsa_keypair():
    return generate_keypair()


def _sign_swap_kit(
    private_pem: bytes,
    kit_key: str = "BEE-KIT-A1-OK1234",
    device_id: str = TEST_DEVICE_ID,
    printer_id: int = 2,
    model: str = "A1",
    token_type: str | None = "swap_kit",
) -> str:
    payload = {
        "version": 1,
        "kit_key": kit_key,
        "model": model,
        "device_id": device_id,
        "printer_id": printer_id,
        "issued_at": 1764730000,
    }
    if token_type is not None:
        payload["type"] = token_type
    return sign_payload(payload, private_pem)


def _make_printer(
    printer_id: int = 2,
    name: str = "A1-4",
    model: str = "A1",
    auto_swap: bool = True,
    swap_pei_gcode: str = "G91\nG1 Z10 F1200\nG28",
):
    return SimpleNamespace(
        id=printer_id,
        name=name,
        model=model,
        serial_number="039299641000061",
        ip_address="192.168.1.30",
        access_code="12345678",
        auto_swap=auto_swap,
        swap_pei_gcode=swap_pei_gcode,
        is_active=True,
    )


def _make_mock_db(printer):
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = printer

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=mock_result)
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    return mock_db


def _make_mock_session(printer):
    mock_db = _make_mock_db(printer)

    @asynccontextmanager
    async def _session():
        yield mock_db

    return _session


def _make_mock_client(state: str = "IDLE", connected: bool = True):
    client = MagicMock()
    client.is_swapping_pei = False
    client._swap_pei_cooldown = False
    client._swap_pei_started = False
    client._swap_pei_timestamp = 0.0
    client.state = SimpleNamespace(
        connected=connected,
        state=state,
        temperatures={"nozzle": 40.0, "bed": 30.0},
        gcode_file="plate_1.gcode",
        current_print="plate_1.gcode",
        subtask_id="12345",
    )
    client.send_gcode = MagicMock(return_value=True)
    client.stop_print = MagicMock(return_value=True)
    return client


def _make_httpx_response(status_code: int, json_body: dict | None = None, text: str = ""):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if json_body is not None:
        resp.json.return_value = json_body
        resp.text = text or str(json_body)
    else:
        resp.json.side_effect = ValueError("No JSON")
        resp.text = text
    return resp


def _patch_httpx_client(get_side_effect=None, post_side_effect=None):
    mock_http = AsyncMock()
    if get_side_effect is not None:
        mock_http.get = AsyncMock(side_effect=get_side_effect)
    if post_side_effect is not None:
        mock_http.post = AsyncMock(side_effect=post_side_effect)

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=mock_http)
    cm.__aexit__ = AsyncMock(return_value=None)
    return patch("httpx.AsyncClient", return_value=cm), mock_http


# ---------------------------------------------------------------------------
# 1. swap_kit_guard RSA-2048 verification & anti-spoofing unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_swap_kit_guard_blocks_when_unbound():
    from backend.app.services.swap_kit_guard import (
        check_printer_swap_kit_active,
        require_printer_swap_kit_active,
    )

    resp = _make_httpx_response(200, {"has_kit": False, "kit": None})
    httpx_patch, _ = _patch_httpx_client(get_side_effect=[resp, resp])

    with httpx_patch:
        ok, reason = await check_printer_swap_kit_active(2)
        assert ok is False
        assert "not activated" in reason.lower()

        with pytest.raises(HTTPException) as exc_info:
            await require_printer_swap_kit_active(2)
        assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_swap_kit_guard_fail_closed_when_pro_unreachable():
    from backend.app.services.swap_kit_guard import (
        check_printer_swap_kit_active,
        require_printer_swap_kit_active,
    )

    httpx_patch, _ = _patch_httpx_client(
        get_side_effect=httpx.ConnectError("Connection refused")
    )

    with httpx_patch:
        ok, reason = await check_printer_swap_kit_active(2)
        assert ok is False
        assert "unavailable" in reason.lower()

        with pytest.raises(HTTPException) as exc_info:
            await require_printer_swap_kit_active(2)
        assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_swap_kit_guard_allows_when_rsa_token_valid(rsa_keypair):
    from backend.app.services import swap_kit_guard

    priv_pem, pub_pem = rsa_keypair
    token = _sign_swap_kit(priv_pem, kit_key="BEE-KIT-A1-ABC123", device_id=TEST_DEVICE_ID, printer_id=2)
    resp = _make_httpx_response(
        200,
        {
            "has_kit": True,
            "kit": {
                "kit_key": "BEE-KIT-A1-ABC123",
                "target_printer_id": 2,
                "status": "active",
                "signed_token": token,
            },
        },
    )
    httpx_patch, _ = _patch_httpx_client(get_side_effect=[resp])

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
        httpx_patch,
    ):
        ok, reason = await swap_kit_guard.check_printer_swap_kit_active(2)
        assert ok is True
        assert reason == ""


@pytest.mark.asyncio
async def test_swap_kit_guard_rejects_spoofed_pro_missing_signed_token(rsa_keypair):
    """A spoofed BEE_PRO_URL returning has_kit=True without an RSA signed_token MUST be rejected with 403."""
    from backend.app.services import swap_kit_guard

    _priv, pub_pem = rsa_keypair
    spoofed_resp = _make_httpx_response(
        200,
        {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-FAKE01", "status": "active"}},
    )
    httpx_patch, _ = _patch_httpx_client(get_side_effect=[spoofed_resp])

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await swap_kit_guard.require_printer_swap_kit_active(2)
        assert exc_info.value.status_code == 403
        assert "signature" in str(exc_info.value.detail).lower()


@pytest.mark.asyncio
async def test_swap_kit_guard_rejects_wrong_rsa_key_signature(rsa_keypair):
    """A token signed with an attacker's private key MUST be rejected with 403."""
    from backend.app.services import swap_kit_guard

    _priv_real, pub_real = rsa_keypair
    priv_attacker, _pub_attacker = generate_keypair()
    forged_token = _sign_swap_kit(priv_attacker, kit_key="BEE-KIT-A1-FORGED", device_id=TEST_DEVICE_ID, printer_id=2)

    resp = _make_httpx_response(
        200,
        {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-FORGED", "signed_token": forged_token}},
    )
    httpx_patch, _ = _patch_httpx_client(get_side_effect=[resp])

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_real),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await swap_kit_guard.require_printer_swap_kit_active(2)
        assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_swap_kit_guard_rejects_token_for_other_device_or_printer_or_type(rsa_keypair):
    """Core MUST reject valid RSA tokens bound to another device_id, another printer_id, or wrong type."""
    from backend.app.services import swap_kit_guard

    priv_pem, pub_pem = rsa_keypair
    bad_tokens = [
        _sign_swap_kit(priv_pem, device_id="BEE-DEV-OTHERDEVICE1", printer_id=2),
        _sign_swap_kit(priv_pem, device_id=TEST_DEVICE_ID, printer_id=99),
        _sign_swap_kit(priv_pem, device_id=TEST_DEVICE_ID, printer_id=2, token_type=None),
    ]

    for bad_token in bad_tokens:
        resp = _make_httpx_response(
            200,
            {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-OK1234", "signed_token": bad_token}},
        )
        httpx_patch, _ = _patch_httpx_client(get_side_effect=[resp])
        with (
            patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
            patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
            httpx_patch,
        ):
            ok, _reason = await swap_kit_guard.check_printer_swap_kit_active(2)
            assert ok is False


# ---------------------------------------------------------------------------
# 2. Manual Swap PEI endpoint (POST /api/v1/printers/{id}/swap-pei)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_swap_pei_blocks_unbound_printer_without_gcode_fallback():
    """Even if printer.auto_swap=True and swap_pei_gcode is set in DB, unbound printer MUST be rejected with 403 and NEVER send G-code."""
    from backend.app.api.routes import printers as printers_route

    printer = _make_printer(printer_id=2, auto_swap=True)
    mock_db = _make_mock_db(printer)
    client = _make_mock_client(state="IDLE")

    unbound_resp = _make_httpx_response(200, {"has_kit": False, "kit": None})
    httpx_patch, mock_http = _patch_httpx_client(get_side_effect=[unbound_resp])

    with (
        patch.object(printers_route.printer_manager, "get_client", return_value=client),
        patch.object(printers_route.printer_manager, "set_awaiting_plate_clear"),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.trigger_swap_pei(printer_id=2, db=mock_db, _=None)

    assert exc_info.value.status_code == 403
    client.send_gcode.assert_not_called()
    client.stop_print.assert_not_called()
    assert client.is_swapping_pei is False
    mock_http.post.assert_not_called()


@pytest.mark.asyncio
async def test_manual_swap_pei_blocks_when_pro_unreachable_without_fallback():
    """When Pro Sidecar is offline, manual Swap PEI MUST fail-closed (403) without sending direct G-code."""
    from backend.app.api.routes import printers as printers_route

    printer = _make_printer(printer_id=2, auto_swap=True)
    mock_db = _make_mock_db(printer)
    client = _make_mock_client(state="IDLE")

    httpx_patch, _ = _patch_httpx_client(
        get_side_effect=httpx.ConnectError("Pro Sidecar down")
    )

    with (
        patch.object(printers_route.printer_manager, "get_client", return_value=client),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.trigger_swap_pei(printer_id=2, db=mock_db, _=None)

    assert exc_info.value.status_code == 403
    client.send_gcode.assert_not_called()
    assert client.is_swapping_pei is False


@pytest.mark.asyncio
@pytest.mark.parametrize("pro_status", [400, 403])
async def test_manual_swap_pei_does_not_fallback_when_pro_rejects_4xx(pro_status, rsa_keypair):
    """If Pro Sidecar explicitly rejects POST /swap-pei with 400 or 403, Core MUST propagate the error and NEVER fall back to client.send_gcode."""
    from backend.app.api.routes import printers as printers_route
    from backend.app.services import swap_kit_guard

    priv_pem, pub_pem = rsa_keypair
    token = _sign_swap_kit(priv_pem, kit_key="BEE-KIT-A1-OK1234", device_id=TEST_DEVICE_ID, printer_id=2)

    printer = _make_printer(printer_id=2, auto_swap=True)
    mock_db = _make_mock_db(printer)
    client = _make_mock_client(state="IDLE")

    kit_ok = _make_httpx_response(
        200,
        {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-OK1234", "signed_token": token}},
    )
    pro_reject = _make_httpx_response(pro_status, {"detail": "Rejected by Pro Sidecar"})
    httpx_patch, _ = _patch_httpx_client(
        get_side_effect=[kit_ok],
        post_side_effect=[pro_reject],
    )

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
        patch.object(printers_route.printer_manager, "get_client", return_value=client),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.trigger_swap_pei(printer_id=2, db=mock_db, _=None)

    assert exc_info.value.status_code == pro_status
    assert "Rejected by Pro Sidecar" in str(exc_info.value.detail)
    client.send_gcode.assert_not_called()
    assert client.is_swapping_pei is False


@pytest.mark.asyncio
async def test_manual_swap_pei_succeeds_when_rsa_kit_active_and_pro_dispatches(rsa_keypair):
    """When RSA-signed Kit Key is active and Pro Sidecar returns 200, manual Swap PEI succeeds via Pro."""
    from backend.app.api.routes import printers as printers_route
    from backend.app.services import swap_kit_guard

    priv_pem, pub_pem = rsa_keypair
    token = _sign_swap_kit(priv_pem, kit_key="BEE-KIT-A1-OK1234", device_id=TEST_DEVICE_ID, printer_id=2)

    printer = _make_printer(printer_id=2, auto_swap=True)
    mock_db = _make_mock_db(printer)
    client = _make_mock_client(state="IDLE")

    kit_ok = _make_httpx_response(
        200,
        {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-OK1234", "signed_token": token}},
    )
    pro_ok = _make_httpx_response(200, {"success": True, "message": "Swap PEI executed successfully on printer 2"})
    httpx_patch, _ = _patch_httpx_client(
        get_side_effect=[kit_ok],
        post_side_effect=[pro_ok],
    )

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
        patch.object(printers_route.printer_manager, "get_client", return_value=client),
        httpx_patch,
    ):
        result = await printers_route.trigger_swap_pei(printer_id=2, db=mock_db, _=None)

    assert result["success"] is True
    client.send_gcode.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Auto Swap PEI handler (_handle_auto_swap_pei in main.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_swap_pei_blocks_unbound_printer_before_cooldown_or_gcode():
    """_handle_auto_swap_pei MUST abort immediately if Kit Key is not bound — no cooldown, no is_swapping_pei flag, no G-code."""
    from backend.app import main as main_module

    printer = _make_printer(printer_id=2, auto_swap=True)
    client = _make_mock_client(state="IDLE")

    unbound_resp = _make_httpx_response(200, {"has_kit": False, "kit": None})
    httpx_patch, mock_http = _patch_httpx_client(get_side_effect=[unbound_resp])

    with (
        patch.object(main_module, "async_session", _make_mock_session(printer)),
        patch.object(main_module.printer_manager, "get_client", return_value=client),
        patch("asyncio.sleep", AsyncMock()),
        httpx_patch,
    ):
        await main_module._handle_auto_swap_pei(printer_id=2, status="completed")

    client.send_gcode.assert_not_called()
    client.stop_print.assert_not_called()
    assert client.is_swapping_pei is False
    mock_http.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("pro_status", [400, 403])
async def test_auto_swap_pei_does_not_fallback_when_pro_rejects_4xx(pro_status, rsa_keypair):
    """If Pro Sidecar rejects POST /swap-pei with 400/403 after cooldown, _handle_auto_swap_pei MUST NOT fall back to direct send_gcode."""
    from backend.app import main as main_module
    from backend.app.services import swap_kit_guard

    priv_pem, pub_pem = rsa_keypair
    token = _sign_swap_kit(priv_pem, kit_key="BEE-KIT-A1-OK1234", device_id=TEST_DEVICE_ID, printer_id=2)

    printer = _make_printer(printer_id=2, auto_swap=True)
    client = _make_mock_client(state="IDLE")

    kit_ok = _make_httpx_response(
        200,
        {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-OK1234", "signed_token": token}},
    )
    pro_reject = _make_httpx_response(pro_status, {"detail": "Kit deactivated"})
    httpx_patch, _ = _patch_httpx_client(
        get_side_effect=[kit_ok],
        post_side_effect=[pro_reject],
    )

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
        patch.object(main_module, "async_session", _make_mock_session(printer)),
        patch.object(main_module.printer_manager, "get_client", return_value=client),
        patch.object(main_module.printer_manager, "get_status", return_value=None),
        patch.object(main_module.printer_manager, "set_awaiting_plate_clear"),
        patch("asyncio.sleep", AsyncMock()),
        httpx_patch,
    ):
        await main_module._handle_auto_swap_pei(printer_id=2, status="completed")

    client.send_gcode.assert_not_called()
    assert client.is_swapping_pei is False
    assert client._swap_pei_cooldown is False


# ---------------------------------------------------------------------------
# 4. Printer CRUD (PATCH /api/v1/printers/{id} & POST /api/v1/printers)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_printer_blocks_enabling_auto_swap_without_kit():
    """PATCH /printers/{id} with auto_swap=True MUST return 403 when no Kit Key is bound."""
    from backend.app.api.routes import printers as printers_route
    from backend.app.schemas.printer import PrinterUpdate

    printer = _make_printer(printer_id=2, auto_swap=False)
    mock_db = _make_mock_db(printer)

    unbound_resp = _make_httpx_response(200, {"has_kit": False, "kit": None})
    httpx_patch, _ = _patch_httpx_client(get_side_effect=[unbound_resp])

    with httpx_patch:
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.update_printer(
                printer_id=2,
                printer_data=PrinterUpdate(auto_swap=True),
                _=None,
                db=mock_db,
            )

    assert exc_info.value.status_code == 403
    assert printer.auto_swap is False
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_update_printer_allows_disabling_auto_swap_and_renaming_without_kit():
    """Disabling auto_swap or editing unrelated fields (name/IP) MUST still succeed without a Kit Key."""
    from backend.app.api.routes import printers as printers_route
    from backend.app.schemas.printer import PrinterUpdate

    printer = _make_printer(printer_id=2, auto_swap=True)
    mock_db = _make_mock_db(printer)

    updated = await printers_route.update_printer(
        printer_id=2,
        printer_data=PrinterUpdate(auto_swap=False, name="A1-4 Renamed"),
        _=None,
        db=mock_db,
    )
    assert updated.auto_swap is False
    assert updated.name == "A1-4 Renamed"
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_printer_blocks_auto_swap_true():
    """POST /printers with auto_swap=True MUST return 403 because a new printer has no bound Kit Key."""
    from backend.app.api.routes import printers as printers_route
    from backend.app.schemas.printer import PrinterCreate

    mock_db = AsyncMock()
    dup_result = MagicMock()
    dup_result.scalar_one_or_none.return_value = None
    mock_db.execute = AsyncMock(return_value=dup_result)

    payload = PrinterCreate(
        name="A1 New",
        serial_number="039299641000099",
        ip_address="192.168.1.99",
        access_code="12345678",
        model="A1",
        auto_swap=True,
    )

    with patch.object(
        printers_route.printer_manager,
        "test_connection",
        AsyncMock(return_value={"success": True}),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.create_printer(
                printer_data=payload,
                _=None,
                db=mock_db,
            )

    assert exc_info.value.status_code == 403
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_manual_swap_pei_never_falls_back_to_core_gcode_even_on_pro_5xx(rsa_keypair):
    """Open-Core separation: even with a valid RSA Kit Key, Core NEVER dispatches Swap PEI G-code directly when Pro fails (returns 503)."""
    from backend.app.api.routes import printers as printers_route
    from backend.app.services import swap_kit_guard

    priv_pem, pub_pem = rsa_keypair
    token = _sign_swap_kit(priv_pem, kit_key="BEE-KIT-A1-OK1234", device_id=TEST_DEVICE_ID, printer_id=2)

    printer = _make_printer(printer_id=2, auto_swap=True)
    mock_db = _make_mock_db(printer)
    client = _make_mock_client(state="IDLE")

    kit_ok = _make_httpx_response(
        200,
        {"has_kit": True, "kit": {"kit_key": "BEE-KIT-A1-OK1234", "signed_token": token}},
    )
    pro_500 = _make_httpx_response(500, {"detail": "Internal error"})
    httpx_patch, _ = _patch_httpx_client(
        get_side_effect=[kit_ok],
        post_side_effect=[pro_500],
    )

    with (
        patch.object(swap_kit_guard, "get_device_id", return_value=TEST_DEVICE_ID),
        patch.object(swap_kit_guard, "_load_public_key_pem", return_value=pub_pem),
        patch.object(printers_route.printer_manager, "get_client", return_value=client),
        httpx_patch,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await printers_route.trigger_swap_pei(printer_id=2, db=mock_db, _=None)

    assert exc_info.value.status_code == 503
    client.send_gcode.assert_not_called()
    assert client.is_swapping_pei is False
