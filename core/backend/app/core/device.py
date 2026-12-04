import hashlib
import logging
import os
import platform
import re
import uuid
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_CACHED_DEVICE_ID: Optional[str] = None


def _get_device_id_file_candidates() -> list[Path]:
    """Return prioritized candidate paths for the persistent device ID file."""
    candidates = [
        Path("/app/data/.bee_device_id"),
        Path("data/.bee_device_id"),
        Path("core/data/.bee_device_id"),
        Path("pro/data/.bee_device_id"),
        Path(__file__).resolve().parents[4] / "data" / ".bee_device_id",
        Path(__file__).resolve().parents[4] / "pro" / "data" / ".bee_device_id",
        Path(__file__).resolve().parents[4] / "core" / "data" / ".bee_device_id",
    ]
    seen = set()
    result = []
    for p in candidates:
        try:
            s = str(p.resolve()) if p.parent.exists() else str(p)
        except Exception:
            s = str(p)
        if s not in seen:
            seen.add(s)
            result.append(p)
    return result


def _read_linux_machine_id() -> str:
    """Read Linux machine-id from standard systemd or dbus paths."""
    for path in ("/etc/host-machine-id", "/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            p = Path(path)
            if p.exists() and p.is_file():
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    return content
        except Exception:
            continue
    return ""


def _read_linux_dmi_uuid() -> str:
    """Read system hardware UUID from /sys/class/dmi/id/product_uuid."""
    for path in ("/sys/class/dmi/id/product_uuid", "/sys/devices/virtual/dmi/id/product_uuid"):
        try:
            p = Path(path)
            if p.exists() and p.is_file():
                content = p.read_text(encoding="utf-8").strip()
                if content and content != "00000000-0000-0000-0000-000000000000":
                    return content
        except Exception:
            continue
    return ""


def _read_macos_hardware_uuid() -> str:
    """Read macOS hardware IOPlatformUUID."""
    if platform.system() != "Darwin":
        return ""
    try:
        import subprocess
        out = subprocess.check_output(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            timeout=2.0,
            text=True,
        )
        match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return ""


def _read_raspberry_pi_serial() -> str:
    """Read Raspberry Pi hardware CPU serial number from /proc/cpuinfo."""
    try:
        cpuinfo = Path("/proc/cpuinfo")
        if cpuinfo.exists() and cpuinfo.is_file():
            text = cpuinfo.read_text(encoding="utf-8")
            match = re.search(r"^Serial\s*:\s*([0-9a-fA-F]+)", text, re.MULTILINE)
            if match:
                serial = match.group(1).strip()
                if serial and serial != "0000000000000000":
                    return serial
    except Exception:
        pass
    return ""


def generate_hardware_fingerprint() -> str:
    """
    Generate a deterministic 12-hex hardware fingerprint (BEE-DEV-XXXXXXXXXXXX).
    Strictly prioritized by permanent physical silicon / board hardware identifiers
    so it survives container restarts, Docker recreations, and volume purges.
    """
    # 1. Raspberry Pi CPU serial (physical hardware silicon ID)
    pi_serial = _read_raspberry_pi_serial()
    if pi_serial:
        raw_seed = f"pi:{pi_serial}"
        hex_digest = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest().upper()
        return f"BEE-DEV-{hex_digest[:12]}"

    # 2. Host Machine ID (Linux systemd machine-id)
    host_mid = _read_linux_machine_id()
    if host_mid:
        raw_seed = f"mid:{host_mid}"
        hex_digest = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest().upper()
        return f"BEE-DEV-{hex_digest[:12]}"

    # 3. Linux DMI Product UUID (Physical PC / Server Motherboard UUID)
    dmi_uuid = _read_linux_dmi_uuid()
    if dmi_uuid:
        raw_seed = f"dmi:{dmi_uuid}"
        hex_digest = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest().upper()
        return f"BEE-DEV-{hex_digest[:12]}"

    # 4. macOS Hardware IOPlatformUUID
    mac_uuid = _read_macos_hardware_uuid()
    if mac_uuid:
        raw_seed = f"mac:{mac_uuid}"
        hex_digest = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest().upper()
        return f"BEE-DEV-{hex_digest[:12]}"

    # 5. Fallback for generic containers / VM
    elements = []
    try:
        mac = uuid.getnode()
        elements.append(f"mac:{mac:012x}")
    except Exception:
        pass
    elements.append(f"host:{platform.node()}")
    elements.append(f"os:{platform.system()}-{platform.machine()}")

    raw_seed = "|".join(elements)
    hex_digest = hashlib.sha256(raw_seed.encode("utf-8")).hexdigest().upper()
    return f"BEE-DEV-{hex_digest[:12]}"


def _get_env_device_id() -> Optional[str]:
    """Read an explicit BEE_DEVICE_ID override from environment if valid."""
    env_id = os.environ.get("BEE_DEVICE_ID", "").strip().upper()
    if env_id and re.match(r"^BEE-DEV-[A-F0-9]{12}$", env_id):
        return env_id
    return None


def _persist_device_id(device_id: str, candidates: list[Path]) -> bool:
    """Persist device_id to writable candidate paths."""
    saved = False
    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(device_id, encoding="utf-8")
            saved = True
        except Exception:
            continue
    return saved


def get_device_id() -> str:
    """
    Get or create the unique, persistent Device ID for this machine / container.
    Guaranteed to remain stable across reboots and container restarts.
    """
    global _CACHED_DEVICE_ID

    # 0. Explicit host-provided BEE_DEVICE_ID env var (shared between Core & Pro containers)
    env_device_id = _get_env_device_id()
    if env_device_id:
        if _CACHED_DEVICE_ID != env_device_id:
            _persist_device_id(env_device_id, _get_device_id_file_candidates())
            _CACHED_DEVICE_ID = env_device_id
            logger.info("Initialized BeE Platform Device ID from BEE_DEVICE_ID env: %s", env_device_id)
        return _CACHED_DEVICE_ID

    if _CACHED_DEVICE_ID:
        return _CACHED_DEVICE_ID

    candidates = _get_device_id_file_candidates()

    # 1. Try reading existing saved device ID
    for path in candidates:
        try:
            if path.exists() and path.is_file():
                content = path.read_text(encoding="utf-8").strip()
                if re.match(r"^BEE-DEV-[A-F0-9]{12}$", content, re.IGNORECASE):
                    _CACHED_DEVICE_ID = content.upper()
                    return _CACHED_DEVICE_ID
        except Exception:
            continue

    # 2. Generate new hardware-bound fingerprint
    device_id = generate_hardware_fingerprint()

    # 3. Persist to candidate files
    if not _persist_device_id(device_id, candidates):
        logger.warning("Could not persist device ID to disk. Using in-memory ID: %s", device_id)

    _CACHED_DEVICE_ID = device_id
    logger.info("Initialized BeE Platform Device ID: %s", device_id)
    return _CACHED_DEVICE_ID

