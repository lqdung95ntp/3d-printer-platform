"""Hardware Swap PEI Kit Key RSA-2048 verification guard for Core backend.

Every Swap PEI operation (manual trigger, auto-swap on print completion, and
enabling ``auto_swap`` on a printer) must verify that the target printer has an
active, cryptographically signed Swap Kit Key bound in the Bee Pro Sidecar
peripherals registry.

Security model (100% offline at runtime, fail-closed):
  1. Core queries Pro Sidecar over the local/internal network for the printer's
     Swap Kit record (including its ``signed_token``).
  2. Core independently verifies the RSA-2048 (RSA-PSS SHA-256) signature using
     the embedded platform public key, enforcing:
       - ``type == "swap_kit"`` (domain separation from BeE PRO licenses)
       - ``device_id`` matches this machine's hardware fingerprint
       - ``printer_id`` matches the exact target printer ID (1 kit = 1 printer)
       - ``kit_key`` matches the returned kit record
  3. If Pro Sidecar is unreachable, returns ``has_kit=False``, omits
     ``signed_token``, or returns a forged/tampered token, Core denies the
     request with HTTP 403.
"""

import base64
import json
import logging
import os
from pathlib import Path
from typing import Optional, Tuple

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from fastapi import HTTPException

from backend.app.core.device import get_device_id

logger = logging.getLogger(__name__)

# Embedded RSA-2048 Public Key matching BeE STEM Solutions License Server
DEFAULT_PUBLIC_KEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAzP4YmVGH1ZCfSBuWQIUd
CFKoQq/mk/Q9i+q8IiXhDrqA5OaQ14YF8w5NrNR1vt6tkxa1cxW3NPa1I5EsPkkR
ppnay2VxyHaiR76CmyHKDQkZ6DsOWs4WD6A5kSLL8n2f9Z0PIUxi4T8Izn1037IU
8rpSEZNwj8XGOnY1VGrz8ArggOavHe6dxHlJvgb7sp+v4iTBCeYvexmJCPDlfVU3
gaKLj8f1M4Fe55ZGcZGadPThjBumG88iLyNTYQLb0jBCBMk9BUgIJJHsIaVexrAH
6PVjwqPGATJM3eQjLFyFtIyRN5Pc2Ghn5eggXGzRKFF6fNsichBSd/bY3ELBd4tB
SQIDAQAB
-----END PUBLIC KEY-----
"""


def get_bee_pro_url() -> str:
    """Return the configured Bee Pro Sidecar base URL."""
    return os.environ.get("BEE_PRO_URL", "http://localhost:8001").rstrip("/")


def _load_public_key_pem() -> bytes:
    """Load custom RSA public key if explicitly configured, else return embedded key."""
    custom_path = os.environ.get("BEE_PUBLIC_KEY_FILE")
    if custom_path:
        try:
            p = Path(custom_path)
            if p.exists() and p.is_file():
                return p.read_bytes()
        except Exception as exc:
            logger.warning("[SWAP-KIT-GUARD] Failed to read BEE_PUBLIC_KEY_FILE %s: %s", custom_path, exc)
    return DEFAULT_PUBLIC_KEY_PEM


def verify_swap_kit_token(
    token: str,
    expected_device_id: str,
    expected_printer_id: int,
    expected_kit_key: Optional[str] = None,
    public_key_pem: Optional[bytes] = None,
) -> Tuple[bool, Optional[dict], str]:
    """Verify an RSA-2048 signed Swap Kit token 100% offline."""
    if not token or not isinstance(token, str):
        return False, None, "Missing RSA signed Swap Kit token"

    try:
        parts = token.strip().split(".")
        if len(parts) != 2:
            return False, None, "Invalid token format (expected payload.signature)"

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
            return False, None, "Invalid Swap Kit token payload"

        if payload.get("type") != "swap_kit":
            return False, payload, "Invalid token type (expected 'swap_kit')"

        bound_device = str(payload.get("device_id") or "").strip()
        if not bound_device:
            return False, payload, "Swap Kit token missing device_id binding"
        if bound_device.upper() != expected_device_id.strip().upper():
            return (
                False,
                payload,
                f"Device mismatch: Swap Kit bound to {bound_device}, current device is {expected_device_id}",
            )

        token_kit_key = str(payload.get("kit_key") or "").strip().upper()
        if not token_kit_key:
            return False, payload, "Swap Kit token missing kit_key"
        if expected_kit_key and token_kit_key != expected_kit_key.strip().upper():
            return (
                False,
                payload,
                f"Kit key mismatch (token: {token_kit_key}, expected: {expected_kit_key.strip().upper()})",
            )

        raw_pid = payload.get("printer_id")
        try:
            token_pid = int(str(raw_pid).strip())
        except (TypeError, ValueError):
            return False, payload, f"Invalid printer_id in Swap Kit token: {raw_pid!r}"

        if token_pid != int(expected_printer_id):
            return (
                False,
                payload,
                f"Printer ID mismatch (bound: #{token_pid}, target: #{expected_printer_id})",
            )

        return True, payload, "Swap Kit RSA signature valid"
    except InvalidSignature:
        return False, None, "Invalid RSA cryptographic signature"
    except Exception as exc:
        return False, None, f"Swap Kit token verification failed: {exc}"


def extract_error_detail(res: httpx.Response, fallback: str) -> str:
    """Extract a readable error detail string from a Pro Sidecar HTTP response."""
    try:
        data = res.json()
        if isinstance(data, dict):
            detail = data.get("detail") or data.get("message")
            if isinstance(detail, str) and detail.strip():
                return detail.strip()
    except Exception:
        pass
    text = (res.text or "").strip()
    return text or fallback


async def check_printer_swap_kit_active(
    printer_id: int,
    timeout: float = 5.0,
) -> tuple[bool, str]:
    """Query Bee Pro Sidecar and cryptographically verify the Swap PEI Kit Key for ``printer_id``.

    Returns ``(True, "")`` only when Pro Sidecar returns ``has_kit=True`` AND
    the kit carries a valid RSA-2048 ``signed_token`` bound to this machine's
    ``device_id`` and ``printer_id``. Otherwise returns ``(False, reason)``.
    """
    bee_pro_url = get_bee_pro_url()
    url = f"{bee_pro_url}/pro/api/v1/peripherals/kits/{printer_id}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as http_client:
            res = await http_client.get(url)
    except Exception as exc:
        logger.warning(
            "[SWAP-KIT-GUARD] Unable to reach Bee Pro Sidecar to verify Swap Kit for printer %s: %s",
            printer_id,
            exc,
        )
        return (
            False,
            "Unable to verify Swap PEI Kit Key because Bee Pro Sidecar is unavailable.",
        )

    if res.status_code != 200:
        detail = extract_error_detail(
            res,
            f"Swap PEI Kit Key verification failed (HTTP {res.status_code}).",
        )
        logger.warning(
            "[SWAP-KIT-GUARD] Pro Sidecar returned HTTP %s verifying Swap Kit for printer %s: %s",
            res.status_code,
            printer_id,
            detail,
        )
        return False, detail

    try:
        payload = res.json()
    except Exception:
        logger.warning(
            "[SWAP-KIT-GUARD] Invalid JSON from Pro Sidecar while verifying Swap Kit for printer %s",
            printer_id,
        )
        return False, "Invalid Swap PEI Kit Key verification response from Bee Pro Sidecar."

    if not isinstance(payload, dict) or payload.get("has_kit") is not True:
        return (
            False,
            f"Swap PEI Kit Key is not activated for printer #{printer_id}. "
            "Please activate your Kit Key in Settings -> Swap PEI.",
        )

    kit = payload.get("kit")
    if not isinstance(kit, dict):
        return (
            False,
            f"Invalid Swap PEI Kit record for printer #{printer_id}.",
        )

    signed_token = str(kit.get("signed_token") or "").strip()
    kit_key = str(kit.get("kit_key") or "").strip().upper() or None
    sig_ok, _sig_payload, sig_reason = verify_swap_kit_token(
        token=signed_token,
        expected_device_id=get_device_id(),
        expected_printer_id=printer_id,
        expected_kit_key=kit_key,
    )
    if not sig_ok:
        logger.warning(
            "[SWAP-KIT-GUARD] Cryptographic RSA verification failed for printer %s: %s",
            printer_id,
            sig_reason,
        )
        return (
            False,
            f"Swap PEI Kit Key signature is invalid for printer #{printer_id} ({sig_reason}). "
            "Please reactivate your Kit Key in Settings -> Swap PEI.",
        )

    return True, ""


async def require_printer_swap_kit_active(
    printer_id: int,
    timeout: float = 5.0,
) -> None:
    """Raise HTTP 403 if ``printer_id`` does not have a valid RSA-signed Swap PEI Kit Key."""
    has_kit, reason = await check_printer_swap_kit_active(printer_id, timeout=timeout)
    if not has_kit:
        raise HTTPException(status_code=403, detail=reason)
