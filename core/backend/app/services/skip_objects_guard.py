"""BeE PRO Skip Objects Guard & Pro Sidecar Proxy for Core Backend.

All Skip Objects intelligence (pre-print G-code/3MF object stripping and BeE PRO
license / fleet-quota enforcement) resides exclusively in the proprietary Bee Pro
Sidecar (compiled Cython).

Security model (100% offline at runtime, fail-closed):
  1. Both mid-print (`POST /api/v1/printers/{id}/print/skip-objects`) and
     pre-print (`skipped_objects` in queue / archive reprint / library print /
     dispatch workers) MUST authorize with Bee Pro Sidecar.
  2. For farms with 2+ printers (`total_printers > 1`), Core independently verifies
     the RSA-2048 signed BeE PRO license token returned by Pro Sidecar (signature,
     `device_id` match, `expires_at`, `"skip_objects"` feature, and
     `max_printers >= total_printers`), preventing spoofed `BEE_PRO_URL` bypasses.
  3. Pre-print file stripping streams the `.3mf`/`.gcode` file to
     `POST /pro/api/v1/skip-objects/strip-file` so the proprietary G-code stripping
     algorithm never ships inside open-source `core/`.
"""

from __future__ import annotations

import base64
import json
import logging
import tempfile
import time
from pathlib import Path
from typing import Any, Optional, Tuple

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.device import get_device_id
from backend.app.models.printer import Printer
from backend.app.services.swap_kit_guard import (
    _load_public_key_pem,
    extract_error_detail,
    get_bee_pro_url,
)

logger = logging.getLogger(__name__)


async def count_fleet_printers(db: AsyncSession) -> int:
    """Count total printers configured in this farm."""
    try:
        res = await db.execute(select(func.count(Printer.id)))
        return int(res.scalar() or 0)
    except Exception as exc:
        logger.warning("[SKIP-OBJECTS-GUARD] Failed to count fleet printers: %s", exc)
        return 1


def verify_pro_license_rsa_token(
    token: str,
    expected_device_id: str,
    total_printers: int,
    required_feature: str = "skip_objects",
    public_key_pem: Optional[bytes] = None,
) -> Tuple[bool, str]:
    """Verify an RSA-2048 BeE PRO license token offline for multi-printer farms."""
    if not token or not isinstance(token, str):
        return False, "Missing RSA-2048 BeE PRO license token"

    try:
        parts = token.strip().split(".")
        if len(parts) != 2:
            return False, "Invalid RSA license token format"

        b64_payload, b64_sig = parts
        payload_bytes = base64.urlsafe_b64decode(b64_payload.encode("ascii"))
        sig_bytes = base64.urlsafe_b64decode(b64_sig.encode("ascii"))

        pem_to_use = public_key_pem if public_key_pem else _load_public_key_pem()
        public_key = serialization.load_pem_public_key(pem_to_use)
        public_key.verify(
            sig_bytes,
            payload_bytes,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH,
            ),
            hashes.SHA256(),
        )

        payload = json.loads(payload_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            return False, "Invalid license payload"

        # Reject swap_kit tokens reused as software licenses
        if payload.get("type") == "swap_kit":
            return False, "Swap Kit token cannot be used as a BeE PRO software license"

        plan = str(payload.get("plan") or "").lower().strip()
        if plan in ("", "community", "expired"):
            return False, f"License plan '{plan}' is not active for BeE PRO"

        bound_device = str(payload.get("device_id") or "").strip()
        if not bound_device or bound_device.upper() != expected_device_id.strip().upper():
            return False, f"License device mismatch (bound: {bound_device}, current: {expected_device_id})"

        expires_at = int(payload.get("expires_at") or 0)
        if expires_at > 0 and time.time() > expires_at:
            return False, "BeE PRO license has expired"

        features = payload.get("features") or []
        if required_feature not in features:
            return False, f"BeE PRO license does not include '{required_feature}'"

        max_printers = int(payload.get("max_printers") or 0)
        if max_printers > 0 and total_printers > max_printers:
            return (
                False,
                f"BeE PRO license covers up to {max_printers} printers, but this farm has {total_printers} printers",
            )

        return True, "Valid BeE PRO RSA license"
    except InvalidSignature:
        return False, "Invalid RSA cryptographic signature on BeE PRO license"
    except Exception as exc:
        return False, f"BeE PRO license verification failed: {exc}"


async def check_pro_skip_objects_access(
    total_printers: int,
    printer_id: Optional[int] = None,
    object_ids: Optional[list[Any]] = None,
    mode: str = "mid_print",
    timeout: float = 5.0,
) -> Tuple[bool, str]:
    """Authorize Skip Objects (mid-print or pre-print) via Bee Pro Sidecar.

    Fail-closed: returns ``(False, reason)`` if Pro Sidecar rejects, is unreachable,
    or if a multi-printer farm (>1 printer) does not present a valid RSA-2048 signed
    BeE PRO license token matching this device and printer count.
    """
    bee_pro_url = get_bee_pro_url()
    url = f"{bee_pro_url}/pro/api/v1/skip-objects/authorize"
    payload = {
        "printer_id": printer_id,
        "object_ids": list(object_ids or []),
        "total_printers": int(total_printers),
        "mode": mode,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as http_client:
            res = await http_client.post(url, json=payload)
    except Exception as exc:
        logger.warning(
            "[SKIP-OBJECTS-GUARD] Bee Pro Sidecar unavailable while authorizing %s skip-objects: %s",
            mode,
            exc,
        )
        return (
            False,
            "Skip Objects is a BeE PRO feature and requires Bee Pro Sidecar to be running.",
        )

    if res.status_code != 200:
        detail = extract_error_detail(
            res,
            f"Skip Objects requires an active BeE PRO license (HTTP {res.status_code}).",
        )
        return False, detail

    try:
        data = res.json()
    except Exception:
        return False, "Invalid authorization response from Bee Pro Sidecar."

    if not isinstance(data, dict) or data.get("authorized") is not True:
        return False, "Skip Objects authorization denied by Bee Pro Sidecar."

    # For multi-printer farms (>1 printer), independently verify the RSA-2048 license token
    # in Core so that spoofing BEE_PRO_URL cannot bypass BeE PRO licensing.
    if total_printers > 1:
        signed_token = str(data.get("signed_token") or "").strip()
        sig_ok, sig_reason = verify_pro_license_rsa_token(
            token=signed_token,
            expected_device_id=get_device_id(),
            total_printers=total_printers,
            required_feature="skip_objects",
        )
        if not sig_ok:
            logger.warning(
                "[SKIP-OBJECTS-GUARD] RSA license check failed for %d-printer farm: %s",
                total_printers,
                sig_reason,
            )
            return (
                False,
                f"Skip Objects requires a valid BeE PRO license for {total_printers} printers ({sig_reason}).",
            )

    return True, ""


async def require_pro_skip_objects_access(
    db: AsyncSession,
    printer_id: Optional[int] = None,
    object_ids: Optional[list[Any]] = None,
    mode: str = "mid_print",
    timeout: float = 5.0,
) -> None:
    """Raise HTTP 403 if the current farm is not licensed for BeE PRO Skip Objects."""
    total_printers = await count_fleet_printers(db)
    ok, reason = await check_pro_skip_objects_access(
        total_printers=total_printers,
        printer_id=printer_id,
        object_ids=object_ids,
        mode=mode,
        timeout=timeout,
    )
    if not ok:
        raise HTTPException(status_code=403, detail=reason)


async def strip_skipped_objects_via_pro(
    file_path: Path,
    skipped_objects: Optional[list[Any]],
    printable_objects: Optional[dict[Any, Any]] = None,
    plate_id: Optional[int] = None,
    printer_id: Optional[int] = None,
    total_printers: int = 1,
    timeout: float = 60.0,
) -> Tuple[bool, Optional[Path], str]:
    """Send a .3mf/.gcode file to Bee Pro Sidecar for pre-print skipped-object stripping.

    Returns ``(authorized, stripped_temp_path, error_message)``:
      - ``(True, Path(...), "")``: Authorized and stripped temp file written (caller must unlink).
      - ``(True, None, "")``: Authorized, no matching object blocks found in file.
      - ``(False, None, reason)``: Denied by Pro license/quota or Pro Sidecar unavailable (fail-closed).
    """
    if not skipped_objects:
        return True, None, ""

    if not file_path.is_file():
        logger.warning("[SKIP-OBJECTS] File not found for pre-strip: %s", file_path)
        return False, None, "Print file not found"

    # First ensure license & RSA verification passes (guards against spoofed BEE_PRO_URL)
    auth_ok, auth_reason = await check_pro_skip_objects_access(
        total_printers=total_printers,
        printer_id=printer_id,
        object_ids=skipped_objects,
        mode="pre_print",
    )
    if not auth_ok:
        return False, None, auth_reason

    bee_pro_url = get_bee_pro_url()
    url = f"{bee_pro_url}/pro/api/v1/skip-objects/strip-file"

    form_data: dict[str, str] = {
        "skipped_objects": json.dumps(skipped_objects),
        "total_printers": str(int(total_printers)),
    }
    if printable_objects:
        form_data["printable_objects"] = json.dumps(printable_objects)
    if plate_id is not None:
        form_data["plate_id"] = str(int(plate_id))
    if printer_id is not None:
        form_data["printer_id"] = str(int(printer_id))

    try:
        raw_bytes = file_path.read_bytes()
        async with httpx.AsyncClient(timeout=timeout) as http_client:
            res = await http_client.post(
                url,
                data=form_data,
                files={"file": (file_path.name, raw_bytes, "application/octet-stream")},
            )
    except Exception as exc:
        logger.warning("[SKIP-OBJECTS] Bee Pro Sidecar unreachable during pre-strip: %s", exc)
        return (
            False,
            None,
            "Bee Pro Sidecar is required to pre-strip skipped objects.",
        )

    if res.status_code == 204:
        return True, None, ""

    if res.status_code != 200:
        detail = extract_error_detail(
            res,
            f"Bee Pro Sidecar rejected pre-print Skip Objects (HTTP {res.status_code}).",
        )
        return False, None, detail

    filename_lower = file_path.name.lower()
    if filename_lower.endswith(".gcode.3mf"):
        suffix = ".gcode.3mf"
    elif filename_lower.endswith(".3mf") or filename_lower.endswith(".3mf.zip"):
        suffix = ".3mf"
    else:
        suffix = ".gcode"

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(res.content)
        tmp_path = Path(tmp.name)

    return True, tmp_path, ""
