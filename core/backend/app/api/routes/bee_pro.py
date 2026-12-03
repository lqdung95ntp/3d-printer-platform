import os
import re
import json
import base64
import datetime
import time
from pathlib import Path
import httpx
from fastapi import APIRouter, Request, Response, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from ...core.device import get_device_id

router = APIRouter(prefix="/pro", tags=["Bee Pro Proxy"])

BEE_PRO_URL = os.environ.get("BEE_PRO_URL", "http://localhost:8001").rstrip("/")
BEE_CLOUD_URL = os.environ.get("BEE_CLOUD_URL", "https://beestemsolutions.com.vn").rstrip("/")
LICENSE_SERVER_ACTIVATE_URL = f"{BEE_CLOUD_URL}/api/product/license/activate/"
SWAP_KIT_MODELS_URL = f"{BEE_CLOUD_URL}/api/beeos/external/swap-kit-models/"
_SWAP_KIT_MODELS_CACHE_MEM: list[dict] = []
_FALLBACK_SWAP_KIT_MODELS: list[dict] = [
    {
        "model_code": "A1",
        "name": "Swap Kit Bambu Lab A1",
        "device_type": "SWAP_KIT",
    },
]


def _get_swap_kit_models_cache_path() -> Path:
    return Path("data/swap_kit_models_cache.json")


def _load_cached_swap_kit_models() -> list[dict]:
    if _SWAP_KIT_MODELS_CACHE_MEM:
        return _SWAP_KIT_MODELS_CACHE_MEM
    cache_path = _get_swap_kit_models_cache_path()
    if cache_path.exists():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception:
            pass
    return []


def _save_cached_swap_kit_models(models: list[dict]) -> None:
    global _SWAP_KIT_MODELS_CACHE_MEM
    _SWAP_KIT_MODELS_CACHE_MEM = models
    try:
        cache_path = _get_swap_kit_models_cache_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(models, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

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


def _verify_rsa_token(token: str, expected_device_id: str | None = None) -> tuple[bool, dict | None, str]:
    """Verify signed RSA license token and check device binding offline."""
    try:
        parts = token.strip().split(".")
        if len(parts) != 2:
            return False, None, "Invalid token format (expected payload.signature)"

        b64_payload, b64_sig = parts
        payload_bytes = base64.urlsafe_b64decode(b64_payload.encode("ascii"))
        sig_bytes = base64.urlsafe_b64decode(b64_sig.encode("ascii"))

        public_key = serialization.load_pem_public_key(DEFAULT_PUBLIC_KEY_PEM)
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

        if expected_device_id:
            bound_device = payload.get("device_id")
            if not bound_device:
                return False, payload, "Token missing device_id binding"
            if bound_device.strip().upper() != expected_device_id.strip().upper():
                return False, payload, f"Device mismatch: License bound to {bound_device}, machine is {expected_device_id}"

        return True, payload, "Signature valid"
    except InvalidSignature:
        return False, None, "Invalid cryptographic signature"
    except Exception as e:
        return False, None, f"Verification failed: {str(e)}"

_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
}


def _clean_proxy_headers(raw_headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in raw_headers.items() if k.lower() not in _HOP_BY_HOP_HEADERS}


def _get_license_candidates() -> list[Path]:
    """Return all candidate file paths for bee_license.key."""
    paths = [
        Path("/app/data/bee_license.key"),
        Path(__file__).resolve().parents[5] / "pro" / "data" / "bee_license.key",
        Path(__file__).resolve().parents[4] / "data" / "bee_license.key",
        Path("data/bee_license.key"),
        Path("../pro/data/bee_license.key"),
        Path("pro/data/bee_license.key"),
    ]
    seen = set()
    result = []
    for p in paths:
        try:
            s = str(p.resolve()) if p.parent.exists() else str(p)
        except Exception:
            s = str(p)
        if s not in seen:
            seen.add(s)
            result.append(p)
    return result


def _find_license_key() -> str | None:
    for p in _get_license_candidates():
        try:
            if p.exists():
                text = p.read_text(encoding="utf-8").strip()
                if text:
                    return text
        except Exception:
            continue
    return None


def _save_license_key(token: str) -> None:
    for p in _get_license_candidates():
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(token.strip(), encoding="utf-8")
        except Exception:
            pass


def parse_bee_license_key(key: str) -> tuple[bool, dict | None, str]:
    """Parse BeE Pro alphanumeric license key format (BEE-PLAN-FARMID-YYMMDD-HASH)"""
    key_clean = key.strip().upper()
    pattern = r"^BEE-([A-Z0-9_]+)-([A-Z0-9_]+)-([0-9]{6})-([A-Z0-9]+)$"
    match = re.match(pattern, key_clean)
    if not match:
        return False, None, "Invalid BeE license key format"

    plan_slug, farm_id, date_str, _hash_code = match.groups()
    plan_lower = plan_slug.lower()

    if "max" in plan_lower:
        plan = "farm_max"
        max_printers = 30
    elif "pro" in plan_lower:
        plan = "farm_pro"
        max_printers = 30
    elif "lite" in plan_lower or "farm" in plan_lower:
        plan = "farm_lite"
        max_printers = 10
    elif "hobby" in plan_lower or "studio" in plan_lower:
        plan = "hobby"
        max_printers = 5
    elif "enterprise" in plan_lower:
        plan = "enterprise"
        max_printers = 100
    else:
        plan = "hobby"
        max_printers = 5

    try:
        dt = datetime.datetime.strptime(date_str, "%y%m%d")
        issued_at = int(dt.timestamp())
        expires_at = issued_at + (365 * 86400)
    except Exception:
        issued_at = int(time.time())
        expires_at = issued_at + (365 * 86400)

    payload = {
        "customer": f"Farm {farm_id}",
        "farm_id": f"FARM_{farm_id}",
        "plan": plan,
        "max_printers": max_printers,
        "features": ["swap_pei", "smart_power", "skip_objects", "xiaozhi_voice"],
        "issued_at": issued_at,
        "expires_at": expires_at,
        "license_key": key_clean,
    }
    return True, payload, "Valid BeE license key"


class LicenseActivationRequest(BaseModel):
    license_key: str


class LicenseTrialRequest(BaseModel):
    farm_name: str | None = None


@router.get("/device-id")
async def get_core_device_id():
    """Get the persistent hardware-bound Device ID for this machine/container."""
    return {"device_id": get_device_id()}


@router.get("/status")
async def get_pro_status():
    """Proxy status check to Pro Sidecar or return fallback based on bee_license.key."""
    current_device_id = get_device_id()
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            res = await client.get(f"{BEE_PRO_URL}/pro/api/v1/status")
            if res.status_code == 200:
                data = res.json()
                if "device_id" not in data:
                    data["device_id"] = current_device_id
                return data
    except Exception:
        pass

    # Fallback to local license file if Pro Sidecar is offline
    token = _find_license_key()
    if token:
        if "." in token:
            valid, payload, err_msg = _verify_rsa_token(token, expected_device_id=current_device_id)
        else:
            valid, payload, err_msg = parse_bee_license_key(token)

        if valid and payload:
            return {
                "sidecar_version": "1.0.0 (Local Engine)",
                "device_id": current_device_id,
                "license": {
                    "is_active": True,
                    "plan": payload.get("plan", "pro"),
                    "customer": payload.get("customer", "Bee Customer"),
                    "max_printers": payload.get("max_printers", 5),
                    "expires_at": payload.get("expires_at", 0),
                    "device_id": current_device_id,
                    "features": payload.get("features", ["swap_pei", "smart_power", "skip_objects", "xiaozhi_voice"]),
                    "message": "Bee Pro License Active (Device Bound & Verified)",
                },
                "engines": {
                    "auto_swap_pei": True,
                    "smart_power": True,
                    "xiaozhi_voice": True,
                },
                "fleet": {
                    "total_printers": 0,
                    "quota": payload.get("max_printers", 5),
                },
            }
        else:
            return {
                "sidecar_version": "1.0.0 (Local Engine)",
                "device_id": current_device_id,
                "license": {
                    "is_active": False,
                    "plan": "community",
                    "customer": "Invalid License",
                    "max_printers": 1,
                    "device_id": current_device_id,
                    "message": f"License verification failed: {err_msg}",
                    "features": ["basic_monitoring"],
                },
                "engines": {
                    "auto_swap_pei": False,
                    "smart_power": False,
                    "xiaozhi_voice": False,
                },
                "fleet": {
                    "total_printers": 0,
                    "quota": 1,
                },
            }

    return {
        "sidecar_version": "Offline",
        "device_id": current_device_id,
        "license": {
            "is_active": True,
            "plan": "solo",
            "customer": "Solo Maker",
            "max_printers": 1,
            "expires_at": 0,
            "device_id": current_device_id,
            "message": "Solo Edition active (Free Lifetime for 1 printer with full Pro features).",
            "features": ["swap_pei", "smart_power", "skip_objects", "xiaozhi_voice", "basic_monitoring", "basic_queue"],
        },
        "engines": {
            "auto_swap_pei": True,
            "smart_power": True,
            "xiaozhi_voice": True,
        },
        "fleet": {
            "total_printers": 0,
            "quota": 1,
        },
    }


@router.post("/license/activate")
async def activate_pro_license(req: LicenseActivationRequest):
    """Activate license key via Pro Sidecar or online License Server with strict device binding."""
    current_device_id = get_device_id()

    # 1. Try sending to Pro Sidecar if online
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            res = await client.post(
                f"{BEE_PRO_URL}/pro/api/v1/license/activate",
                json={"license_key": req.license_key},
            )
            if res.status_code in (200, 400, 403):
                return JSONResponse(status_code=res.status_code, content=res.json())
    except Exception:
        pass

    # 2. Local fallback if Pro Sidecar is offline
    token_clean = req.license_key.strip()
    if "." in token_clean:
        # Cryptographically signed RSA token -> verify offline directly
        valid, payload, err = _verify_rsa_token(token_clean, expected_device_id=current_device_id)
        if not valid or not payload:
            raise HTTPException(status_code=400, detail=f"License token invalid: {err}")
        _save_license_key(token_clean)
        return {
            "success": True,
            "message": f"Successfully activated license for device {current_device_id}",
            "device_id": current_device_id,
            "plan": payload.get("plan", "pro"),
        }

    # 3. Raw license key BEE-... -> Exchange with License Server to bind device
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.post(
                LICENSE_SERVER_ACTIVATE_URL,
                json={"license_key": token_clean, "device_id": current_device_id},
            )
            data = res.json()
            if res.status_code == 200 and data.get("success"):
                signed_token = data.get("license_token")
                if signed_token:
                    _save_license_key(signed_token)
                return {
                    "success": True,
                    "message": f"Successfully activated license for device {current_device_id}",
                    "device_id": current_device_id,
                    "plan": data.get("plan", "pro"),
                }
            elif res.status_code in (400, 403, 404):
                raise HTTPException(status_code=res.status_code, detail=data.get("message", "License activation failed"))
    except HTTPException:
        raise
    except Exception:
        pass

    # 4. Final offline fallback for legacy keys
    valid, payload, msg = parse_bee_license_key(token_clean)
    if not valid or not payload:
        raise HTTPException(status_code=400, detail=f"Invalid license key: {msg}")

    _save_license_key(token_clean)
    return {
        "success": True,
        "message": f"Temporarily activated license for {payload['customer']} (Please connect to the internet to complete device binding)",
    }


@router.post("/license/trial")
async def request_pro_trial(req: LicenseTrialRequest | None = None):
    """Request 7-day free trial via Pro Sidecar or directly with License Server."""
    current_device_id = get_device_id()
    farm_name = req.farm_name if req else ""

    # 1. Forward to Pro Sidecar if available
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.post(
                f"{BEE_PRO_URL}/pro/api/v1/license/trial",
                json={"farm_name": farm_name},
            )
            return JSONResponse(status_code=res.status_code, content=res.json())
    except Exception:
        pass

    # 2. Local fallback direct to License Server
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            res = await client.post(
                "https://beestemsolutions.com.vn/api/product/license/trial/",
                json={"device_id": current_device_id, "farm_name": farm_name},
            )
            data = res.json()
            if res.status_code in (200, 201) and data.get("success"):
                signed_token = data.get("license_token")
                if signed_token:
                    _save_license_key(signed_token)
                return JSONResponse(status_code=200, content=data)
            elif res.status_code in (400, 403, 404):
                return JSONResponse(status_code=res.status_code, content=data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to connect to license server: {str(e)}")

    raise HTTPException(status_code=500, detail="Cannot activate trial at this time.")


# =============================================================================
# Payment & VietQR Proxy Routes (Bypasses Browser CSP / CORS)
# =============================================================================

@router.get("/payments/config")
async def get_payment_config():
    """Proxy payment config from BeE STEM Solutions with local fallback."""
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            res = await client.get("https://beestemsolutions.com.vn/api/product/payment-config/")
            if res.status_code == 200:
                return res.json()
    except Exception:
        pass
    return {
        "bank_code": "MB",
        "account_no": "0355444983",
        "account_name": "LE QUANG DUNG",
    }


@router.get("/payments/check-order")
async def proxy_check_order(code: str = "", farm_id: str = "", device_id: str = ""):
    """Proxy check-order polling request to BeE STEM Solutions with device binding."""
    current_device_id = device_id.strip() if device_id else get_device_id()
    try:
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            res = await client.get(
                "https://beestemsolutions.com.vn/api/product/payments/check-order/",
                params={"code": code, "farm_id": farm_id, "device_id": current_device_id},
            )
            data = res.json()
            if res.status_code == 200 and data.get("paid"):
                token_to_save = data.get("license_token") or data.get("license_key")
                if token_to_save:
                    _save_license_key(token_to_save)
            return JSONResponse(status_code=res.status_code, content=data)
    except Exception as e:
        return JSONResponse(status_code=502, content={"paid": False, "error": str(e)})


@router.get("/payments/qr-code")
async def proxy_vietqr_image(
    bank_code: str = "MB",
    account_no: str = "0355444983",
    account_name: str = "LE QUANG DUNG",
    amount: int = 0,
    memo: str = "",
):
    """Proxy VietQR image generation to bypass browser Content Security Policy."""
    import urllib.parse

    encoded_memo = urllib.parse.quote(memo)
    encoded_name = urllib.parse.quote(account_name)
    url = f"https://img.vietqr.io/image/{bank_code}-{account_no}-compact2.png?amount={amount}&addInfo={encoded_memo}&accountName={encoded_name}"
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            res = await client.get(url)
            if res.status_code == 200:
                content_type = res.headers.get("content-type", "image/png")
                return Response(content=res.content, media_type=content_type)
    except Exception:
        pass
    raise HTTPException(status_code=502, detail="Failed to fetch VietQR image")


@router.get("/peripherals/kits/models")
async def get_swap_kit_models():
    """Fetch Swap Kit model_code catalog (device_type=SWAP_KIT) from BeE STEM Solutions with local cache fallback."""
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            res = await client.get(
                SWAP_KIT_MODELS_URL,
                params={"device_type": "SWAP_KIT"},
            )
            if res.status_code == 200:
                payload = res.json()
                models = payload.get("models") if isinstance(payload, dict) else None
                if isinstance(models, list):
                    normalized = [
                        {
                            "id": item.get("id"),
                            "model_code": str(item.get("model_code", "")).strip().upper(),
                            "name": str(item.get("name") or item.get("model_code") or "").strip(),
                            "device_type": item.get("device_type") or "SWAP_KIT",
                            "version": item.get("version") or "",
                            "description": item.get("description") or "",
                        }
                        for item in models
                        if isinstance(item, dict) and str(item.get("model_code", "")).strip()
                    ]
                    if normalized:
                        _save_cached_swap_kit_models(normalized)
                    return {
                        "device_type": "SWAP_KIT",
                        "count": len(normalized),
                        "models": normalized,
                        "source": "cloud",
                    }
    except Exception:
        pass

    cached = _load_cached_swap_kit_models()
    if cached:
        return {
            "device_type": "SWAP_KIT",
            "count": len(cached),
            "models": cached,
            "source": "cache",
        }

    return {
        "device_type": "SWAP_KIT",
        "count": len(_FALLBACK_SWAP_KIT_MODELS),
        "models": _FALLBACK_SWAP_KIT_MODELS,
        "source": "fallback",
    }


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_to_pro(request: Request, path: str):
    """Proxy all other /api/v1/pro/* calls to the Pro Sidecar."""
    url = f"{BEE_PRO_URL}/pro/api/v1/{path}"
    headers = dict(request.headers)
    headers.pop("host", None)
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.request(
                method=request.method,
                url=url,
                headers=headers,
                params=request.query_params,
                content=body,
            )
            return Response(
                content=res.content,
                status_code=res.status_code,
                headers=_clean_proxy_headers(res.headers),
                media_type=res.headers.get("content-type"),
            )
    except Exception as e:
        return JSONResponse(
            status_code=503,
            content={"detail": f"Bee Pro Sidecar service unavailable: {str(e)}"},
        )


# =============================================================================
# Xiaozhi AI Voice Gateway Proxy Router (/api/v1/xiaozhi/*)
# =============================================================================

xiaozhi_router = APIRouter(prefix="/xiaozhi", tags=["Xiaozhi Voice Proxy"])


@xiaozhi_router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_to_xiaozhi(request: Request, path: str):
    """Proxy all /api/v1/xiaozhi/* calls directly to the Pro Sidecar Voice Gateway."""
    url = f"{BEE_PRO_URL}/api/v1/xiaozhi/{path}"
    headers = dict(request.headers)
    headers.pop("host", None)
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.request(
                method=request.method,
                url=url,
                headers=headers,
                params=request.query_params,
                content=body,
            )
            return Response(
                content=res.content,
                status_code=res.status_code,
                headers=_clean_proxy_headers(res.headers),
                media_type=res.headers.get("content-type"),
            )
    except Exception as e:
        return JSONResponse(
            status_code=503,
            content={"detail": f"Xiaozhi Voice Gateway service unavailable: {str(e)}"},
        )
