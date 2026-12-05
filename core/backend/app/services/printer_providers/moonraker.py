from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse, urlunparse

import httpx

from backend.app.services.bambu_mqtt import FilaSwitchState, NozzleInfo, PrintOptions
from backend.app.services.printer_providers._http_common import serialized_status_update

logger = logging.getLogger(__name__)

# Klipper's object list only changes on a config reload/restart, but the status
# poll needs it several times per cycle (fans, chamber, tool heads) and light/
# fan/chamber commands need it too. Cache it briefly instead of re-fetching it
# on every request; it is also dropped on (re)connect and whenever Klippy is
# not ready or a status poll fails.
_MOONRAKER_OBJECTS_CACHE_TTL_SECONDS = 300.0


@dataclass
class MoonrakerPrinterState:
    connected: bool = False
    state: str = "unknown"
    current_print: str | None = None
    subtask_name: str | None = None
    progress: float = 0.0
    remaining_time: int = 0
    layer_num: int = 0
    total_layers: int = 0
    temperatures: dict[str, Any] = field(default_factory=dict)
    raw_status: dict[str, Any] = field(default_factory=dict)
    raw_data: dict[str, Any] = field(default_factory=dict)
    gcode_file: str | None = None
    subtask_id: str | None = None
    hms_errors: list[Any] = field(default_factory=list)
    kprofiles: list[Any] = field(default_factory=list)
    sdcard: bool = False
    store_to_sdcard: bool = False
    timelapse: bool = False
    ipcam: bool = False
    wifi_signal: int | None = None
    wired_network: bool = False
    door_open: bool = False
    nozzles: list[Any] = field(default_factory=lambda: [NozzleInfo(), NozzleInfo()])
    nozzle_rack: list[dict[str, Any]] = field(default_factory=list)
    print_options: PrintOptions = field(default_factory=PrintOptions)
    stg_cur: int = -1
    stg: list[int] = field(default_factory=list)
    airduct_mode: int = 0
    speed_level: int = 2
    chamber_light: bool = False
    active_extruder: int = 0
    tray_now: int = 255
    ams_status_main: int = 0
    ams_status_sub: int = 0
    mc_print_sub_stage: int = 0
    ams_extruder_map: dict[str, int] = field(default_factory=dict)
    fila_switch: FilaSwitchState = field(default_factory=FilaSwitchState)
    last_ams_update: float = 0.0
    printable_objects: dict[Any, Any] = field(default_factory=dict)
    skipped_objects: list[Any] = field(default_factory=list)
    pending_skip_objects: list[Any] = field(default_factory=list)
    cooling_fan_speed: int | None = None
    big_fan1_speed: int | None = None
    big_fan2_speed: int | None = None
    heatbreak_fan_speed: int | None = None
    firmware_version: str | None = None
    developer_mode: bool | None = None


def _map_moonraker_state(raw_state: Any) -> str:
    """Map Klipper/Moonraker print states onto Printbuddy's existing status names."""
    state = str(raw_state or "").lower()
    return {
        "printing": "RUNNING",
        "paused": "PAUSE",
        "complete": "FINISH",
        "cancelled": "FAILED",
        "error": "FAILED",
        "standby": "IDLE",
        "ready": "IDLE",
    }.get(state, str(raw_state or "unknown"))


def _heater_temperature(values: dict[str, Any]) -> float:
    return float(values.get("temperature") or 0.0) if isinstance(values, dict) else 0.0


def _heater_target(values: dict[str, Any]) -> float:
    return float(values.get("target") or 0.0) if isinstance(values, dict) else 0.0


def _is_heating(values: dict[str, Any]) -> bool:
    current = _heater_temperature(values)
    target = _heater_target(values)
    return target > 0 and target - current > 1.0


def _moonraker_temperatures(status: dict[str, Any]) -> dict[str, Any]:
    """Normalize Moonraker heater objects to the temperature keys used by the UI."""
    extruder = status.get("extruder", {}) if isinstance(status, dict) else {}
    bed = status.get("heater_bed", {}) if isinstance(status, dict) else {}
    temps: dict[str, Any] = {
        "nozzle": _heater_temperature(extruder),
        "nozzle_target": _heater_target(extruder),
        "nozzle_heating": _is_heating(extruder),
        "bed": _heater_temperature(bed),
        "bed_target": _heater_target(bed),
        "bed_heating": _is_heating(bed),
    }

    for name, values in status.items():
        if isinstance(values, dict) and ("temperature" in values or "target" in values):
            temps[name] = values
    return temps


def _moonraker_fan_percent(values: Any) -> int | None:
    """Convert Moonraker fan speed values to a 0-100 percentage."""
    if not isinstance(values, dict) or "speed" not in values:
        return None
    try:
        speed = float(values.get("speed") or 0.0)
    except (TypeError, ValueError):
        return None
    percent = speed * 100 if speed <= 1.0 else speed
    return max(0, min(100, round(percent)))


def _safe_int(value: Any) -> int | None:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _list_value(values: Any, index: int, default: Any = None) -> Any:
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return default


def _normalize_creality_cfs_color(value: Any) -> str | None:
    raw = str(value or "").strip()
    if raw in {"", "-1", "none", "None"}:
        return None
    normalized = raw.lstrip("#")
    if len(normalized) == 7 and normalized.startswith("0"):
        normalized = normalized[1:]
    if len(normalized) == 6 and all(char in "0123456789abcdefABCDEF" for char in normalized):
        return f"#{normalized}"
    return raw


def _creality_cfs_material_lookup(same_material: Any) -> dict[str, str]:
    lookup: dict[str, str] = {}
    if not isinstance(same_material, list):
        return lookup
    for entry in same_material:
        if not isinstance(entry, list) or len(entry) < 4:
            continue
        material_name = str(entry[3] or "").strip()
        slots = entry[2]
        if not material_name or not isinstance(slots, list):
            continue
        for slot in slots:
            slot_name = str(slot or "").strip()
            if slot_name:
                lookup[slot_name] = material_name
    return lookup


def _normalize_creality_active_letter(value: Any) -> str | None:
    raw = str(value or "").strip().upper()
    if raw in {"", "NONE", "-1", "NULL"}:
        return None
    return raw if raw in {"A", "B", "C", "D"} else None


def _normalize_snapmaker_u1_color(value: Any) -> str | None:
    """Normalize Snapmaker U1 filament colors from RGB integers/strings.

    Public U1 Klipper code parses RFID/tag payloads into fields such as
    ``RGB_1`` and ``ARGB_COLOR``. Device-local Moonraker status payloads may
    expose either those names or frontend-style string colors; accept both.
    """
    if value is None:
        return None
    if isinstance(value, int):
        rgb = value & 0xFFFFFF
        return f"#{rgb:06X}"
    raw = str(value).strip()
    if not raw or raw.lower() in {"none", "null", "unknown", "-1"}:
        return None
    if raw.startswith("0x"):
        try:
            return f"#{int(raw, 16) & 0xFFFFFF:06X}"
        except ValueError:
            return None
    normalized = raw.lstrip("#")
    if len(normalized) == 8 and all(char in "0123456789abcdefABCDEF" for char in normalized):
        # Snapmaker U1 print_task_config reports colors as RRGGBBAA strings
        # (for example E72F1DFF). Older anticipated RFID payloads may report
        # ARGB strings; prefer RRGGBB when the trailing byte looks like alpha.
        normalized = normalized[:6] if normalized[-2:].upper() in {"00", "FF"} else normalized[-6:]
    if len(normalized) == 6 and all(char in "0123456789abcdefABCDEF" for char in normalized):
        return f"#{normalized}"
    return raw


def _snapmaker_first_value(values: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in values and values.get(key) not in (None, ""):
            return values.get(key)
    return None


def _snapmaker_clean_text(value: Any) -> str:
    raw = str(value or "").strip()
    return "" if raw.lower() in {"", "none", "null", "unknown", "-1"} else raw


def _snapmaker_list_value(config: dict[str, Any], key: str, index: int) -> Any:
    value = config.get(key) if isinstance(config, dict) else None
    if isinstance(value, list) and 0 <= index < len(value):
        return value[index]
    return None


def _snapmaker_u1_task_filament_metadata(config: dict[str, Any], index: int) -> dict[str, Any]:
    """Extract real U1 slot metadata from print_task_config arrays.

    Real U1 exports show per-slot material data in ``print_task_config`` rather
    than ``filament_parameters``. ``filament_edit`` is false for RFID/official
    Snapmaker rolls and true for manually edited/default slots. Slots with
    filament_type NONE are physically present but unset, so do not surface the
    default white color as a real spool color.
    """
    if not isinstance(config, dict):
        return {}

    material = _snapmaker_clean_text(_snapmaker_list_value(config, "filament_type", index))
    subtype = _snapmaker_clean_text(_snapmaker_list_value(config, "filament_sub_type", index))
    vendor = _snapmaker_clean_text(_snapmaker_list_value(config, "filament_vendor", index))
    exists = bool(_snapmaker_list_value(config, "filament_exist", index))
    official = bool(_snapmaker_list_value(config, "filament_official", index))
    edited = bool(_snapmaker_list_value(config, "filament_edit", index))
    sku = _safe_int(_snapmaker_list_value(config, "filament_sku", index))
    color = None
    if material:
        color = _normalize_snapmaker_u1_color(_snapmaker_list_value(config, "filament_color_rgba", index))
        if color is None:
            color = _normalize_snapmaker_u1_color(_snapmaker_list_value(config, "filament_color", index))

    source = "unset"
    if material:
        source = "manual" if edited else "rfid"

    return {
        "material": material,
        "subtype": subtype,
        "vendor": vendor,
        "color": color,
        "exists": exists,
        "official": official,
        "edited": edited,
        "sku": sku,
        "source": source,
    }


def _snapmaker_u1_filament_metadata(values: dict[str, Any]) -> dict[str, Any]:
    """Extract material/color/weight from known and anticipated U1 spool payloads."""
    if not isinstance(values, dict):
        return {}
    source = values
    for key in ("filament", "filament_info", "spool", "tray", "rfid", "tag"):
        nested = values.get(key)
        if isinstance(nested, dict):
            source = {**values, **nested}
            break

    material = _snapmaker_first_value(
        source,
        (
            "MAIN_TYPE",
            "main_type",
            "material",
            "tray_type",
            "type",
            "filament_type",
            "filament_material",
        ),
    )
    subtype = _snapmaker_first_value(source, ("SUB_TYPE", "sub_type", "subtype", "tray_sub_brands"))
    vendor = _snapmaker_first_value(source, ("VENDOR", "vendor", "MANUFACTURER", "manufacturer", "brand"))
    color = _normalize_snapmaker_u1_color(
        _snapmaker_first_value(
            source,
            ("RGB_1", "rgb_1", "ARGB_COLOR", "argb_color", "color", "tray_color", "rgba", "filament_color"),
        )
    )
    weight = _safe_float(_snapmaker_first_value(source, ("WEIGHT", "weight", "label_weight", "initial_weight")))
    remaining_weight = _safe_float(
        _snapmaker_first_value(
            source,
            (
                "remaining_weight",
                "remain_weight",
                "weight_remaining",
                "remaining_weight_g",
                "remain_weight_g",
                "remaining_g",
            ),
        )
    )
    remain = _safe_int(_snapmaker_first_value(source, ("remain", "remaining", "remain_percent", "remaining_percent")))
    if remain is None and remaining_weight is not None and weight and weight > 0:
        remain = max(0, min(100, round((remaining_weight / weight) * 100)))
    return {
        "material": str(material).strip() if material not in (None, "") else "",
        "subtype": str(subtype).strip() if subtype not in (None, "") else "",
        "vendor": str(vendor).strip() if vendor not in (None, "") else "",
        "color": color,
        "weight": weight,
        "remaining_weight": remaining_weight,
        "remain": remain,
        "raw": source,
    }


def _apply_moonraker_fans(state: MoonrakerPrinterState, status: dict[str, Any]) -> None:
    """Map reported Klipper/Moonraker fan objects onto Printbuddy fan badges.

    Moonraker object names are printer-config dependent. Keep unsupported fans as
    None so the frontend can hide missing capabilities, while preserving 0% for
    fans that exist but are currently off.
    """
    state.cooling_fan_speed = None
    state.big_fan1_speed = None
    state.big_fan2_speed = None
    state.heatbreak_fan_speed = None

    for name, values in status.items():
        percent = _moonraker_fan_percent(values)
        if percent is None:
            continue

        normalized = name.lower()
        if normalized == "fan":
            state.cooling_fan_speed = percent
        elif normalized.startswith("heater_fan "):
            fan_name = normalized.removeprefix("heater_fan ")
            if state.heatbreak_fan_speed is None or any(
                marker in fan_name for marker in ("hotend", "heatbreak", "extruder", "nozzle")
            ):
                state.heatbreak_fan_speed = percent
        elif normalized.startswith("fan_generic "):
            fan_name = normalized.removeprefix("fan_generic ")
            if any(marker in fan_name for marker in ("chamber", "cavity", "exhaust", "filter", "enclosure")):
                state.big_fan2_speed = percent
            elif any(marker in fan_name for marker in ("aux", "auxiliary", "side", "boost")):
                state.big_fan1_speed = percent


def _remaining_minutes(print_stats: dict[str, Any], progress: float) -> int:
    """Estimate remaining print time from Moonraker duration fields.

    Prefer Moonraker's slicer estimate when available. Fall back to elapsed
    duration/progress for older or sparse firmware payloads.
    """
    print_duration = float(print_stats.get("print_duration") or 0.0)
    estimated_time = _safe_float(print_stats.get("estimated_time"))
    if estimated_time and estimated_time > 0:
        return int(max(estimated_time - print_duration, 0.0) // 60)
    if progress <= 0 or print_duration <= 0:
        return 0
    total_seconds = print_duration / min(progress / 100.0, 1.0)
    remaining_seconds = max(total_seconds - print_duration, 0.0)
    return int(remaining_seconds // 60)


def _moonraker_progress_percent(virtual_sdcard: dict[str, Any], display_status: dict[str, Any]) -> float:
    """Return the best available Moonraker print progress percentage.

    Some K2 Plus firmware samples keep ``virtual_sdcard.progress`` / ``display_status.progress`` stale during short prints. When Moonraker also reports file byte position and size, prefer the furthest trustworthy value.
    """
    candidates: list[float] = []
    for progress in (virtual_sdcard.get("progress"), display_status.get("progress")):
        fractional = _safe_float(progress)
        if fractional is not None:
            candidates.append(max(0.0, min(fractional * 100.0, 100.0)))

    file_position = _safe_float(virtual_sdcard.get("file_position"))
    file_size = _safe_float(virtual_sdcard.get("file_size") or virtual_sdcard.get("total_size"))
    if file_position is not None and file_size and file_size > 0:
        candidates.append(max(0.0, min((file_position / file_size) * 100.0, 100.0)))

    return max(candidates) if candidates else 0.0


def _moonraker_url_candidates(base_url: str) -> list[str]:
    """Return Moonraker probe URLs, including :7125 fallback for Fluidd UI URLs."""
    parsed = urlparse(base_url)
    if not parsed.scheme or not parsed.hostname:
        return [base_url.rstrip("/") + "/"]

    primary = base_url.rstrip("/") + "/"
    candidates = [primary]

    # Users often paste the Fluidd/Mainsail UI URL (http://printer/) instead
    # of the Moonraker API URL. Fluidd talks to Moonraker on 7125, so try that
    # as a second candidate when the supplied URL is not already explicit 7125.
    # Some Elegoo/Fluidd images do the inverse: port 7125 is not reachable from
    # the add-on/container network, but the UI host proxies Moonraker at :80.
    # Therefore an explicit :7125 URL also gets a no-port fallback.
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    if parsed.port != 7125:
        fallback = urlunparse((parsed.scheme or "http", f"{host}:7125", "", "", "", "")).rstrip("/") + "/"
        if fallback not in candidates:
            candidates.append(fallback)
    else:
        fallback = urlunparse((parsed.scheme or "http", host, "", "", "", "")).rstrip("/") + "/"
        if fallback not in candidates:
            candidates.append(fallback)
    return candidates


def _creality_cfs_slot_name(tray_id: int) -> str | None:
    if tray_id < 0 or tray_id > 15:
        return None
    unit = tray_id // 4 + 1
    letter = "ABCD"[tray_id % 4]
    return f"T{unit}{letter}"


def _creality_cfs_active_tray_id(value: Any) -> int | None:
    raw = str(value or "").strip().upper()
    if raw in {"", "NONE", "-1"}:
        return None
    if raw in "ABCD":
        return "ABCD".index(raw)
    if raw.startswith("T") and len(raw) >= 3 and raw[1].isdigit() and raw[2] in "ABCD":
        unit = int(raw[1]) - 1
        return unit * 4 + "ABCD".index(raw[2])
    return None


def _macro_object_to_command_name(object_name: str) -> str | None:
    prefix = "gcode_macro "
    if not object_name.startswith(prefix):
        return None
    macro = object_name[len(prefix) :].strip()
    return macro or None


def _moonraker_camera_origin(base_url: str) -> str:
    """Origin used to absolutize relative Moonraker webcam paths.

    Webcam streams are almost always served by the Fluidd/Mainsail/CosmOS
    reverse-proxy on port 80 (or the UI host), not by Moonraker's API port
    7125. Relative paths like ``/webcam/?action=stream`` must therefore resolve
    against the UI host — otherwise we produce broken URLs such as
    ``http://printer:7125/webcam/?action=stream``.
    """
    parsed = urlparse(base_url)
    if not parsed.scheme or not parsed.hostname:
        return base_url.rstrip("/") + "/"

    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    # Moonraker API port → prefer default HTTP origin for relative camera paths.
    if parsed.port == 7125:
        return urlunparse((parsed.scheme or "http", host, "", "", "", "")).rstrip("/") + "/"

    netloc = parsed.netloc or host
    return urlunparse((parsed.scheme or "http", netloc, "", "", "", "")).rstrip("/") + "/"


def _absolute_moonraker_camera_url(base_url: str, value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme and parsed.netloc:
        return raw
    return urljoin(_moonraker_camera_origin(base_url), raw.lstrip("/"))


def _normalize_moonraker_webcam(base_url: str, webcam: dict[str, Any]) -> dict[str, Any] | None:
    stream_url = _absolute_moonraker_camera_url(
        base_url,
        webcam.get("stream_url")
        or webcam.get("streamUrl")
        or webcam.get("urlStream")
        or webcam.get("url_stream")
        or webcam.get("url"),
    )
    snapshot_url = _absolute_moonraker_camera_url(
        base_url,
        webcam.get("snapshot_url")
        or webcam.get("snapshotUrl")
        or webcam.get("urlSnapshot")
        or webcam.get("url_snapshot"),
    )
    if not stream_url and snapshot_url:
        stream_url = snapshot_url
    if not stream_url:
        return None
    camera_type = "snapshot" if snapshot_url and stream_url == snapshot_url else "mjpeg"
    return {
        "name": str(webcam.get("name") or webcam.get("id") or "Moonraker camera"),
        "stream_url": stream_url,
        "snapshot_url": snapshot_url,
        "camera_type": camera_type,
        "enabled": bool(webcam.get("enabled", True)),
        "raw": webcam,
    }


class MoonrakerPrinterClient:
    """Minimal Klipper/Mainsail provider backed by Moonraker.

    Mainsail is a UI; the printer control API is normally Moonraker. This first
    scaffold validates connectivity and exposes a state shape that can be mapped
    into the existing status pipeline in follow-up work. Bambu-specific commands
    intentionally return False instead of pretending to be supported.
    """

    def __init__(
        self,
        base_url: str,
        auth_token: str | None = None,
        timeout: float = 5.0,
        printer_model: str | None = None,
        on_state_change: Any | None = None,
        on_print_start: Any | None = None,
        on_print_complete: Any | None = None,
        on_bed_temp_update: Any | None = None,
        on_ams_change: Any | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("Moonraker base URL is required for Klipper/Mainsail printers")
        self.base_url = base_url.rstrip("/") + "/"
        self.base_url_candidates = _moonraker_url_candidates(base_url)
        self.auth_token = auth_token
        self.timeout = timeout
        self.printer_model = printer_model or ""
        self._gcodes_path_prefixes: list[str] | None = None
        self.state = MoonrakerPrinterState()
        self.on_state_change = on_state_change
        self.on_print_start = on_print_start
        self.on_print_complete = on_print_complete
        self.on_bed_temp_update = on_bed_temp_update
        self.on_ams_change = on_ams_change
        self._last_state: str | None = None
        self._has_status_sample = False
        self._last_bed_temp: float | None = None
        self._current_print_started_at: float | None = None
        self._last_snapmaker_tray_sig: Any | None = None
        self.slot_overrides: dict[tuple[int, int], dict[str, Any]] = {}
        self._file_printable_objects: dict[Any, Any] = {}
        # One pooled HTTP client per printer: keep-alive avoids a fresh TCP
        # connect (and DNS lookup) for each of the several requests a status
        # poll makes. httpx.Client is safe to share between threads.
        self._http: httpx.Client | None = None
        self._http_lock = threading.Lock()
        self._objects_cache: list[str] | None = None
        self._objects_cache_at = 0.0

    def set_slot_override(
        self,
        ams_id: int,
        tray_id: int,
        tray_type: str,
        tray_sub_brands: str | None = None,
        tray_color: str | None = None,
        nozzle_temp_min: int | None = None,
        nozzle_temp_max: int | None = None,
    ) -> bool:
        """Set a user-configured slot filament override."""
        # If this is a Snapmaker U1, send Gcode command to update the physical machine
        if self._is_snapmaker_u1():
            try:
                target_extruder = int(tray_id) % 4
                raw_hex = str(tray_color or "FFFFFF").lstrip("#").upper()
                color_hex = f"{raw_hex[:6]}FF" if len(raw_hex) >= 6 else f"{raw_hex.ljust(6, 'F')}FF"
                clean_hex = f"#{raw_hex[:6]}" if len(raw_hex) >= 6 else f"#{raw_hex}"
                vendor = str(tray_sub_brands or "Generic").strip()
                mat = str(tray_type or "PLA").strip()
                cmd = (
                    f'SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER={target_extruder} '
                    f'FILAMENT_TYPE="{mat}" FILAMENT_SUBTYPE="{vendor}" VENDOR="{vendor}" '
                    f'FILAMENT_COLOR_RGBA="{color_hex}" FORCE=1'
                )
                self.send_gcode(cmd)
            except Exception as e:
                logger.warning("Failed to send SET_PRINT_FILAMENT_CONFIG to Snapmaker U1: %s", e)

            # Snapmaker U1 manages filament natively on-board (2-way sync).
            # Remove any static override so subsequent changes on the printer screen sync up.
            self.slot_overrides.pop((int(ams_id), int(tray_id)), None)

            # Optimistically update the live tray in raw_data so UI responds immediately
            raw_data = getattr(self.state, "raw_data", None)
            if isinstance(raw_data, dict):
                ams_units = raw_data.get("ams")
                if isinstance(ams_units, list):
                    for unit in ams_units:
                        if isinstance(unit, dict) and unit.get("module_type") == "snapmaker_u1":
                            for tray in unit.get("tray", []):
                                if isinstance(tray, dict) and int(tray.get("id", -1)) == int(tray_id):
                                    tray["tray_type"] = mat
                                    tray["tray_sub_brands"] = vendor
                                    tray["tray_color"] = clean_hex
                                    if nozzle_temp_min is not None:
                                        tray["nozzle_temp_min"] = nozzle_temp_min
                                    if nozzle_temp_max is not None:
                                        tray["nozzle_temp_max"] = nozzle_temp_max
            return True

        self.slot_overrides[(int(ams_id), int(tray_id))] = {
            "tray_type": tray_type,
            "tray_sub_brands": tray_sub_brands,
            "tray_color": tray_color,
            "nozzle_temp_min": nozzle_temp_min,
            "nozzle_temp_max": nozzle_temp_max,
        }
        self._apply_slot_overrides()
        return True

    def reset_slot_override(self, ams_id: int, tray_id: int) -> bool:
        """Clear a user-configured slot filament override."""
        self.slot_overrides.pop((int(ams_id), int(tray_id)), None)

        # If this is a Snapmaker U1, clear on physical machine
        if self._is_snapmaker_u1():
            try:
                target_extruder = int(tray_id) % 4
                cmd = (
                    f'SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER={target_extruder} '
                    f'FILAMENT_TYPE="NONE" FILAMENT_SUBTYPE="" VENDOR="" '
                    f'FILAMENT_COLOR_RGBA="FFFFFFFF" FORCE=1'
                )
                self.send_gcode(cmd)
            except Exception as e:
                logger.warning("Failed to reset SET_PRINT_FILAMENT_CONFIG on Snapmaker U1: %s", e)

            raw_data = getattr(self.state, "raw_data", None)
            if isinstance(raw_data, dict):
                ams_units = raw_data.get("ams")
                if isinstance(ams_units, list):
                    for unit in ams_units:
                        if isinstance(unit, dict) and unit.get("module_type") == "snapmaker_u1":
                            for tray in unit.get("tray", []):
                                if isinstance(tray, dict) and int(tray.get("id", -1)) == int(tray_id):
                                    tray["tray_type"] = ""
                                    tray["tray_sub_brands"] = ""
                                    tray["tray_color"] = ""
            return True

        self._apply_slot_overrides()
        return True

    def _apply_slot_overrides(self) -> None:
        raw_data = getattr(self.state, "raw_data", None)
        if not isinstance(raw_data, dict):
            return
        ams_units = raw_data.get("ams")
        if isinstance(ams_units, list):
            for unit in ams_units:
                if not isinstance(unit, dict) or unit.get("module_type") == "snapmaker_u1":
                    continue
                if not isinstance(unit, dict):
                    continue
                unit_id = int(unit.get("id", 0))
                for tray in unit.get("tray", []):
                    if not isinstance(tray, dict):
                        continue
                    tray_id = int(tray.get("id", 0))
                    override = self.slot_overrides.get((unit_id, tray_id))
                    if override:
                        if override.get("tray_type"):
                            tray["tray_type"] = override["tray_type"]
                        if override.get("tray_sub_brands"):
                            tray["tray_sub_brands"] = override["tray_sub_brands"]
                        if override.get("tray_color"):
                            tray["tray_color"] = override["tray_color"]
                        if override.get("nozzle_temp_min") is not None:
                            tray["nozzle_temp_min"] = override["nozzle_temp_min"]
                        if override.get("nozzle_temp_max") is not None:
                            tray["nozzle_temp_max"] = override["nozzle_temp_max"]

    @property
    def get_hardware_identifiers(self) -> dict[str, Any]:
        """Fetch machine system info to extract serial numbers, model and MAC addresses."""
        try:
            info = self._get("machine/system_info")
            data = info.get("system_info") if isinstance(info.get("system_info"), dict) else info
            if not isinstance(data, dict):
                return {}
            prod = data.get("product_info") or {}
            cpu = data.get("cpu_info") or {}
            net = data.get("network") or {}
            macs: list[str] = []
            if isinstance(net, dict):
                for iface in net.values():
                    if isinstance(iface, dict) and iface.get("mac_address"):
                        macs.append(str(iface["mac_address"]).strip().lower())

            serial = prod.get("serial_number") or cpu.get("serial_number") or (macs[0] if macs else None)
            return {
                "serial_number": str(serial).strip() if serial else None,
                "product_serial": str(prod.get("serial_number")).strip() if prod.get("serial_number") else None,
                "cpu_serial": str(cpu.get("serial_number")).strip() if cpu.get("serial_number") else None,
                "mac_addresses": macs,
                "machine_type": prod.get("machine_type"),
                "device_name": prod.get("device_name"),
            }
        except Exception:
            return {}

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth_token}"} if self.auth_token else {}

    def _http_client(self) -> httpx.Client:
        with self._http_lock:
            if self._http is None:
                self._http = httpx.Client(timeout=self.timeout)
            return self._http

    def _close_http_client(self) -> None:
        with self._http_lock:
            client, self._http = self._http, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass

    def _http_get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self._http_client().get(url, **kwargs)

    def _http_post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self._http_client().post(url, **kwargs)

    def _invalidate_objects_cache(self) -> None:
        self._objects_cache = None

    def _get(self, path: str, *, base_url: str | None = None) -> dict[str, Any]:
        response = self._http_get(
            urljoin(base_url or self.base_url, path.lstrip("/")), headers=self._headers, timeout=self.timeout
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("result"), dict):
            return data["result"]
        return data if isinstance(data, dict) else {"value": data}

    def _query_objects(self, object_names: list[str]) -> dict[str, Any]:
        query = "printer/objects/query?" + "&".join(quote(name, safe="") for name in object_names)
        objects = self._get(query)
        return objects.get("status", objects) if isinstance(objects, dict) else {}

    def _is_elegoo_printer(self) -> bool:
        return "elegoo" in self.printer_model.lower()

    def _configured_gcodes_path_prefixes(self) -> list[str]:
        """Return absolute Klipper gcode storage paths for Elegoo/Moonraker aliases.

        Elegoo firmware variants commonly use either ``~/gcode_files``
        (``/home/mks/gcode_files``) or the newer Moonraker default
        ``~/printer_data/gcodes``. Query Klipper's virtual_sdcard config when
        available, then fall back to both known MKS paths so paths captured by
        old jobs or UIs still resolve.
        """
        if self._gcodes_path_prefixes is not None:
            return self._gcodes_path_prefixes

        prefixes: list[str] = []
        try:
            config = self._query_objects(["configfile"]).get("configfile", {})
            settings = config.get("settings", {}) if isinstance(config, dict) else {}
            virtual_sdcard = settings.get("virtual_sdcard", {}) if isinstance(settings, dict) else {}
            raw_path = str(virtual_sdcard.get("path") or "").strip()
            if raw_path:
                if raw_path == "~":
                    raw_path = "/home/mks"
                elif raw_path.startswith("~/"):
                    raw_path = f"/home/mks/{raw_path[2:]}"
                prefixes.append(raw_path.rstrip("/"))
        except Exception:  # noqa: BLE001 - path aliasing must not break file operations
            pass

        for fallback in ("/home/mks/gcode_files", "/home/mks/printer_data/gcodes"):
            if fallback not in prefixes:
                prefixes.append(fallback)
        self._gcodes_path_prefixes = prefixes
        return prefixes

    def _normalize_gcodes_path(self, remote_path: str) -> str:
        """Normalize user/provider paths into Moonraker's gcodes root."""
        normalized = remote_path.strip()
        if self._is_elegoo_printer():
            # Bambu-style paths can leak into generic queue/file flows. On Elegoo
            # machines, /model means the Klipper virtual_sdcard gcode directory.
            if normalized == "/model" or normalized == "model":
                return ""
            if normalized.startswith("/model/"):
                normalized = normalized[len("/model/") :]
            elif normalized.startswith("model/"):
                normalized = normalized[len("model/") :]

            for prefix in self._configured_gcodes_path_prefixes():
                if normalized == prefix:
                    return ""
                if normalized.startswith(f"{prefix}/"):
                    normalized = normalized[len(prefix) + 1 :]
                    break

        normalized = normalized.strip("/")
        if normalized.startswith("gcodes/"):
            normalized = normalized[len("gcodes/") :]
        return normalized

    def _available_objects(self) -> list[str]:
        cached = self._objects_cache
        if cached is not None and time.monotonic() - self._objects_cache_at < _MOONRAKER_OBJECTS_CACHE_TTL_SECONDS:
            return list(cached)
        objects = self._get("printer/objects/list")
        available = objects.get("objects", []) if isinstance(objects, dict) else []
        names = [name for name in available if isinstance(name, str)] if isinstance(available, list) else []
        self._objects_cache = names
        self._objects_cache_at = time.monotonic()
        return list(names)

    def _available_fan_objects(self, available: list[str] | None = None) -> list[str]:
        if available is None:
            available = self._available_objects()
        return [
            str(name)
            for name in available
            if name == "fan" or name.startswith("fan_generic ") or name.startswith("heater_fan ")
        ]

    def _query_fan_status(self, available: list[str] | None = None) -> dict[str, Any]:
        try:
            fan_objects = self._available_fan_objects(available)
            if not fan_objects:
                return {}
            return self._query_objects(fan_objects)
        except Exception:  # noqa: BLE001 - fans are optional; keep core status healthy if discovery fails
            return {}

    def _target_fan_object(self, fan: str) -> str | None:
        """Return the Klipper fan object to control for a Printbuddy fan role."""
        normalized_fan = fan.strip().lower().replace("-", "_")
        available = [name.lower() for name in self._available_fan_objects()]
        if normalized_fan in {"part", "model", "model_fan", "cooling"}:
            return "fan" if "fan" in available else None

        marker_sets = {
            "aux": ("aux", "auxiliary", "side", "boost"),
            "auxiliary": ("aux", "auxiliary", "side", "boost"),
            "auxiliary_fan": ("aux", "auxiliary", "side", "boost"),
            "chamber": ("chamber", "cavity", "exhaust", "filter", "enclosure"),
            "box": ("chamber", "cavity", "exhaust", "filter", "enclosure"),
            "box_fan": ("chamber", "cavity", "exhaust", "filter", "enclosure"),
        }
        markers = marker_sets.get(normalized_fan)
        if not markers:
            return None
        for object_name in available:
            if not object_name.startswith("fan_generic "):
                continue
            fan_name = object_name.removeprefix("fan_generic ")
            if any(marker in fan_name for marker in markers):
                return object_name
        return None

    def _available_cfs_objects(self, available: list[str] | None = None) -> list[str]:
        if available is None:
            available = self._available_objects()
        wanted = ["box", "filament_rack", "filament_switch_sensor filament_sensor"]
        return [name for name in wanted if name in available]

    def _query_cfs_status(self, available: list[str] | None = None) -> dict[str, Any]:
        try:
            cfs_objects = self._available_cfs_objects(available)
            if not cfs_objects:
                return {}
            return self._query_objects(cfs_objects)
        except Exception:  # noqa: BLE001 - CFS is optional; keep core Moonraker status healthy
            return {}

    def _available_snapmaker_u1_objects(self, available: list[str] | None = None) -> list[str]:
        """Return Snapmaker U1 specific objects plus discovered extruders/sensors.

        U1's public Klipper code exposes four extruder objects, two
        ``filament_feed`` modules, and ``temperature_sensor cavity`` for chamber
        temperature. Object discovery keeps this harmless for normal Moonraker
        printers and allows newer device-local spool metadata objects to be used
        when present.
        """
        if available is None:
            available = self._available_objects()
        available_set = set(available)
        wanted = [
            "temperature_sensor cavity",
            "filament_feed left",
            "filament_feed right",
            "filament_parameters",
            "print_task_config",
            "toolhead",
        ]
        wanted.extend(["extruder", "extruder1", "extruder2", "extruder3"])
        wanted.extend(
            name
            for name in available_set
            if any(token in name.lower() for token in ("snapmaker", "spool", "rfid", "nfc"))
        )
        return [name for name in dict.fromkeys(wanted) if name in available_set]

    def _query_snapmaker_u1_status(self, available: list[str] | None = None) -> dict[str, Any]:
        try:
            u1_objects = self._available_snapmaker_u1_objects(available)
            if not u1_objects:
                return {}
            return self._query_objects(u1_objects)
        except Exception:  # noqa: BLE001 - U1 objects are optional; do not break generic Moonraker
            return {}

    def _available_light_objects(self, available: list[str] | None = None) -> list[str]:
        if available is None:
            available = self._available_objects()
        results: list[str] = []
        for name in available:
            lowered = name.lower()
            if any(lowered.startswith(prefix) for prefix in ("led ", "neopixel ", "dotstar ", "output_pin ")):
                if any(token in lowered for token in ("cavity", "chamber", "case", "light", "led", "lamp")):
                    results.append(name)
        return results

    def _query_light_status(self, available: list[str] | None = None) -> dict[str, Any]:
        try:
            light_objects = self._available_light_objects(available)
            if not light_objects:
                return {}
            return self._query_objects(light_objects)
        except Exception:  # noqa: BLE001
            return {}

    def _apply_light_status(self, status: dict[str, Any]) -> None:
        light_keys_found = False
        for name, data in status.items():
            if not isinstance(data, dict):
                continue
            lowered = name.lower()
            if any(k in lowered for k in ("cavity", "chamber", "case", "light", "led", "lamp")):
                light_keys_found = True
                color_data = data.get("color_data")
                if isinstance(color_data, list) and color_data:
                    first = color_data[0]
                    if isinstance(first, (list, tuple)) and any(float(c or 0) > 0.05 for c in first):
                        self.state.chamber_light = True
                        return
                if "value" in data:
                    try:
                        if float(data["value"]) > 0.05:
                            self.state.chamber_light = True
                            return
                    except (ValueError, TypeError):
                        pass
        if light_keys_found:
            self.state.chamber_light = False

    def _available_macro_names(self) -> set[str]:
        objects = self._get("printer/objects/list")
        available = objects.get("objects", []) if isinstance(objects, dict) else []
        return {macro for name in available if isinstance(name, str) and (macro := _macro_object_to_command_name(name))}

    def _send_cfs_slot_macro(self, prefix: str, tray_id: int | None = None) -> bool:
        effective_tray_id = tray_id if tray_id is not None else self.state.tray_now
        slot = _creality_cfs_slot_name(int(effective_tray_id)) if effective_tray_id is not None else None
        if slot is None:
            return False
        macro = f"{prefix}{slot}"
        if macro not in self._available_macro_names():
            return False
        return self.send_gcode(macro)

    def _send_macro_if_available(self, macro: str) -> bool:
        if macro not in self._available_macro_names():
            return False
        return self.send_gcode(macro)

    def _has_creality_cfs(self) -> bool:
        if isinstance(self.state.raw_data.get("cfs"), dict):
            return True
        for ams_unit in self.state.raw_data.get("ams") or []:
            if isinstance(ams_unit, dict) and ams_unit.get("module_type") == "cfs":
                return True
        return False

    def _creality_cfs_tray_ids(self) -> set[int]:
        tray_ids: set[int] = set()
        for ams_unit in self.state.raw_data.get("ams") or []:
            if not isinstance(ams_unit, dict) or ams_unit.get("module_type") != "cfs":
                continue
            try:
                ams_id = int(ams_unit.get("id", 0))
            except (TypeError, ValueError):
                continue
            for tray in ams_unit.get("tray") or []:
                if not isinstance(tray, dict):
                    continue
                try:
                    tray_id = int(tray.get("id", 0))
                except (TypeError, ValueError):
                    continue
                tray_ids.add(ams_id * 4 + tray_id)
        return tray_ids

    def _target_cfs_tray_from_mapping(self, ams_mapping: list[int] | None) -> int | None:
        if not ams_mapping or not self._has_creality_cfs():
            return None
        cfs_tray_ids = self._creality_cfs_tray_ids()
        for mapped in ams_mapping:
            try:
                tray_id = int(mapped)
            except (TypeError, ValueError):
                continue
            if tray_id < 0:
                continue
            if not cfs_tray_ids or tray_id in cfs_tray_ids:
                return tray_id
        return None

    def _current_cfs_tray_id(self) -> int | None:
        if self.state.tray_now is not None and self.state.tray_now != 255:
            try:
                return int(self.state.tray_now)
            except (TypeError, ValueError):
                pass
        box = self.state.raw_data.get("box")
        if isinstance(box, dict):
            for unit_index, unit_name in enumerate(("T1", "T2", "T3", "T4")):
                unit = box.get(unit_name)
                if not isinstance(unit, dict) or str(unit.get("state") or "").lower() != "connect":
                    continue
                active = _creality_cfs_active_tray_id(unit.get("filament"))
                if active is not None:
                    return unit_index * 4 + active
        return None

    def _refresh_and_verify_cfs_slot(self, tray_id: int) -> bool:
        try:
            self.request_status_update()
        except Exception:
            return False
        return self._current_cfs_tray_id() == tray_id

    def _prepare_creality_cfs_slot_for_print(self, ams_mapping: list[int] | None) -> bool:
        target_tray_id = self._target_cfs_tray_from_mapping(ams_mapping)
        if target_tray_id is None:
            return True
        if _creality_cfs_slot_name(target_tray_id) is None:
            return False

        current_tray_id = self._current_cfs_tray_id()
        if current_tray_id == target_tray_id:
            return True
        if current_tray_id is not None and current_tray_id != 255:
            if not self.ams_unload_filament(current_tray_id):
                return False
            try:
                self.request_status_update()
            except Exception:
                return False
        if not self.ams_load_filament(target_tray_id):
            return False
        return self._refresh_and_verify_cfs_slot(target_tray_id)

    def _normalize_file_entries(self, entries: Any, normalized: str) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        seen_dirs: set[str] = set()
        prefix = normalized.strip("/")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            raw_path = str(entry.get("path") or entry.get("filename") or entry.get("name") or "").lstrip("/")
            if not raw_path:
                continue

            if prefix:
                if raw_path == prefix:
                    continue
                if raw_path.startswith(f"{prefix}/"):
                    relative_path = raw_path[len(prefix) + 1 :]
                    display_path = raw_path
                else:
                    continue
            else:
                relative_path = raw_path
                display_path = raw_path

            if not relative_path:
                continue

            if "/" in relative_path:
                directory_name = relative_path.split("/", 1)[0]
                directory_path = f"{prefix}/{directory_name}" if prefix else directory_name
                if directory_path in seen_dirs:
                    continue
                seen_dirs.add(directory_path)
                files.append(
                    {
                        "name": directory_name,
                        "type": "directory",
                        "size": None,
                        "modified": None,
                        "path": f"/{directory_path}",
                    }
                )
                continue

            name = relative_path
            modified_raw = entry.get("modified")
            modified = None
            if isinstance(modified_raw, int | float):
                modified = datetime.fromtimestamp(float(modified_raw), tz=timezone.utc).isoformat()
            elif modified_raw is not None:
                modified = str(modified_raw)
            file_type = "directory" if entry.get("type") == "directory" or entry.get("dirname") else "file"
            files.append(
                {
                    "name": name,
                    "type": file_type,
                    "size": entry.get("size"),
                    "modified": modified,
                    "path": f"/{display_path}",
                }
            )
        return files

    def discover_webcams(self) -> list[dict[str, Any]]:
        """Return normalized Moonraker webcam entries, if the server exposes any."""
        # Prefer a confirmed working API URL (e.g. CosmOS on :80 when the form
        # still has the default :7125) before resolving relative camera paths.
        if not self.state.connected:
            try:
                self.connect()
            except Exception:
                pass
        result = self._get("server/webcams/list")
        webcams = result.get("webcams") if isinstance(result, dict) else None
        if webcams is None and isinstance(result, dict):
            webcams = result.get("result")
        normalized: list[dict[str, Any]] = []
        for webcam in webcams if isinstance(webcams, list) else []:
            if not isinstance(webcam, dict):
                continue
            candidate = _normalize_moonraker_webcam(self.base_url, webcam)
            if candidate:
                normalized.append(candidate)
        return normalized

    def _apply_creality_cfs_box(self, status: dict[str, Any]) -> None:
        box = status.get("box") if isinstance(status, dict) else None
        if not isinstance(box, dict):
            return

        filament_rack = status.get("filament_rack") if isinstance(status, dict) else None
        sensor = status.get("filament_switch_sensor filament_sensor") if isinstance(status, dict) else None
        material_by_slot = _creality_cfs_material_lookup(box.get("same_material"))
        ams_units: list[dict[str, Any]] = []
        active_slots: list[str] = []
        self.state.tray_now = 255

        for ams_id, unit_name in enumerate(("T1", "T2", "T3", "T4")):
            unit = box.get(unit_name)
            if not isinstance(unit, dict) or str(unit.get("state") or "").lower() != "connect":
                continue

            active_letter = _normalize_creality_active_letter(unit.get("filament"))
            humidity = _safe_int(unit.get("dry_and_humidity"))
            temperature = _safe_int(unit.get("temperature"))
            trays: list[dict[str, Any]] = []

            for tray_id, letter in enumerate(("A", "B", "C", "D")):
                slot = f"{unit_name}{letter}"
                remain = _safe_int(_list_value(unit.get("remain_len"), tray_id))
                material_code = str(_list_value(unit.get("material_type"), tray_id, "") or "").strip()
                color = _normalize_creality_cfs_color(_list_value(unit.get("color_value"), tray_id))
                vendor = _list_value(unit.get("vender"), tray_id, "")
                material_name = material_by_slot.get(slot) or (material_code if material_code not in {"", "-1"} else "")
                is_active = active_letter == letter
                if is_active:
                    active_slots.append(slot)
                    self.state.tray_now = ams_id * 4 + tray_id
                trays.append(
                    {
                        "id": tray_id,
                        "slot": slot,
                        "tray_type": material_name,
                        "material_code": material_code,
                        "tray_color": color,
                        "remain": remain,
                        "active": is_active,
                        "state": 11,
                        "tray_uuid": slot,
                        "tag_uid": "",
                        "vendor": vendor,
                    }
                )

            ams_units.append(
                {
                    "id": ams_id,
                    "name": f"CFS {unit_name}",
                    "humidity": humidity,
                    "temp": temperature,
                    "state": unit.get("state"),
                    "mode": unit.get("mode"),
                    "version": unit.get("version"),
                    "sn": unit.get("sn"),
                    "tray": trays,
                }
            )

        if not ams_units:
            return

        self.state.raw_data["ams"] = ams_units
        self.state.raw_data["cfs"] = {
            "type": "creality_cfs",
            "state": box.get("state"),
            "enabled": box.get("enable"),
            "auto_refill": box.get("auto_refill"),
            "active_slots": active_slots,
            "filament_detected": sensor.get("filament_detected") if isinstance(sensor, dict) else None,
        }
        self.state.raw_data["box"] = box
        if isinstance(filament_rack, dict):
            self.state.raw_data["filament_rack"] = filament_rack
        self._apply_slot_overrides()

    def _apply_snapmaker_u1_status(self, status: dict[str, Any]) -> None:
        if not isinstance(status, dict):
            return

        cavity = status.get("temperature_sensor cavity")
        if isinstance(cavity, dict):
            self.state.temperatures["chamber"] = _heater_temperature(cavity)
            self.state.temperatures["chamber_target"] = _heater_target(cavity)
            self.state.temperatures["temperature_sensor cavity"] = cavity

        extruder_names = ["extruder", "extruder1", "extruder2", "extruder3"]
        nozzles: list[NozzleInfo] = []
        for index, name in enumerate(extruder_names):
            extruder = status.get(name)
            if not isinstance(extruder, dict):
                continue
            nozzle = NozzleInfo(nozzle_diameter=str(extruder.get("nozzle_diameter") or ""))
            nozzles.append(nozzle)
            suffix = "" if index == 0 else f"_{index + 1}"
            self.state.temperatures[f"nozzle{suffix}"] = _heater_temperature(extruder)
            self.state.temperatures[f"nozzle{suffix}_target"] = _heater_target(extruder)
            self.state.temperatures[f"nozzle{suffix}_heating"] = _is_heating(extruder)
        if nozzles:
            self.state.nozzles = nozzles

        toolhead = status.get("toolhead")
        active_extruder_name = toolhead.get("extruder") if isinstance(toolhead, dict) else None
        active_index: int | None = None
        if isinstance(active_extruder_name, str) and active_extruder_name in extruder_names:
            active_index = extruder_names.index(active_extruder_name)
        self.state.active_extruder = active_index if active_index is not None else -1

        task_config = status.get("print_task_config") if isinstance(status.get("print_task_config"), dict) else {}
        feed_slots: dict[int, dict[str, Any]] = {}
        for module_name in ("filament_feed left", "filament_feed right"):
            module = status.get(module_name)
            if not isinstance(module, dict):
                continue
            for key, values in module.items():
                if not isinstance(values, dict) or not key.startswith("extruder"):
                    continue
                raw_index = key.removeprefix("extruder")
                extruder_index = _safe_int(raw_index) if raw_index else 0
                if extruder_index is None:
                    continue
                metadata = _snapmaker_u1_filament_metadata(values)
                task_metadata = _snapmaker_u1_task_filament_metadata(task_config, extruder_index)
                detected = bool(values.get("filament_detected"))
                channel_state = str(values.get("channel_state") or "").strip().lower()
                channel_action_state = str(values.get("channel_action_state") or "").strip().lower()
                loaded_to_extruder = channel_state == "load_finish" or channel_action_state == "load_finish"
                material = task_metadata.get("material") or metadata["material"] or ("Unknown" if detected else "")
                feed_slots[extruder_index] = {
                    "id": extruder_index,
                    "slot": f"U1-E{extruder_index}",
                    "tray_type": material,
                    "tray_sub_brands": task_metadata.get("subtype") or metadata["subtype"],
                    "tray_color": task_metadata.get("color") or metadata["color"],
                    "remain": metadata["remain"],
                    "remaining_weight": metadata["remaining_weight"],
                    "weight": metadata["weight"],
                    "active": active_index is not None and extruder_index == active_index,
                    "state": 11 if detected else 9,
                    "tray_uuid": f"snapmaker-u1-e{extruder_index}",
                    "tag_uid": str(values.get("CARD_UID") or values.get("card_uid") or ""),
                    "vendor": task_metadata.get("vendor") or metadata["vendor"],
                    "filament_detected": detected,
                    "loaded_to_feeder": detected,
                    "loaded_to_extruder": loaded_to_extruder,
                    "module": module_name.removeprefix("filament_feed "),
                    "channel_state": values.get("channel_state"),
                    "channel_action_state": values.get("channel_action_state"),
                    "channel_error": values.get("channel_error"),
                    "filament_source": task_metadata.get("source") or "unknown",
                    "filament_official": task_metadata.get("official"),
                    "filament_edit": task_metadata.get("edited"),
                    "filament_sku": task_metadata.get("sku"),
                    "filament_exist": task_metadata.get("exists"),
                    "raw": values,
                }

        for name, values in status.items():
            if not isinstance(values, dict) or name in {"filament_feed left", "filament_feed right"}:
                continue
            lowered = name.lower()
            if not any(token in lowered for token in ("snapmaker", "spool", "rfid", "nfc")):
                continue
            metadata = _snapmaker_u1_filament_metadata(values)
            extruder_index = _safe_int(
                _snapmaker_first_value(values, ("extruder", "extruder_index", "tool", "tool_index", "slot", "tray"))
            )
            if extruder_index is None:
                continue
            slot = feed_slots.setdefault(
                extruder_index,
                {
                    "id": extruder_index,
                    "slot": f"U1-E{extruder_index}",
                    "active": active_index is not None and extruder_index == active_index,
                    "state": 11,
                    "tray_uuid": f"snapmaker-u1-e{extruder_index}",
                    "tag_uid": "",
                },
            )
            if metadata["material"]:
                slot["tray_type"] = metadata["material"]
            if metadata["subtype"]:
                slot["tray_sub_brands"] = metadata["subtype"]
            if metadata["color"]:
                slot["tray_color"] = metadata["color"]
            if metadata["remain"] is not None:
                slot["remain"] = metadata["remain"]
            if metadata["remaining_weight"] is not None:
                slot["remaining_weight"] = metadata["remaining_weight"]
            if metadata["weight"] is not None:
                slot["weight"] = metadata["weight"]
            if metadata["vendor"]:
                slot["vendor"] = metadata["vendor"]
            slot["raw_spool"] = values

        if feed_slots:
            trays = [feed_slots[index] for index in sorted(feed_slots)]
            active_slots = [tray["slot"] for tray in trays if tray.get("active")]
            loaded_to_extruder_slots = [tray["slot"] for tray in trays if tray.get("loaded_to_extruder")]
            loaded_to_feeder_slots = [tray["slot"] for tray in trays if tray.get("loaded_to_feeder")]
            self.state.tray_now = active_index if active_index is not None else 255
            self.state.raw_data["ams"] = [
                {
                    "id": 0,
                    "name": "Snapmaker U1 Feeders",
                    "tray": trays,
                    "module_type": "snapmaker_u1",
                }
            ]
            self.state.raw_data["snapmaker_u1"] = {
                "type": "snapmaker_u1",
                "active_extruder": active_index,
                "active_slots": active_slots,
                "loaded_to_feeder_slots": loaded_to_feeder_slots,
                "loaded_to_extruder_slots": loaded_to_extruder_slots,
                "print_task_config": task_config,
                "feed_modules": {
                    key: status.get(key)
                    for key in ("filament_feed left", "filament_feed right")
                    if isinstance(status.get(key), dict)
                },
            }
            # Emit on_ams_change if telemetry from machine changed (e.g. user edited on screen)
            current_tray_sig = [
                (t.get("id"), t.get("tray_type"), t.get("tray_color"), t.get("tray_sub_brands"))
                for t in trays
            ]
            if current_tray_sig != getattr(self, "_last_snapmaker_tray_sig", None):
                self._last_snapmaker_tray_sig = current_tray_sig
                if self.on_ams_change:
                    try:
                        self.on_ams_change(self.state.raw_data["ams"])
                    except Exception as e:
                        logger.debug("on_ams_change callback failed: %s", e)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._http_post(
            urljoin(self.base_url, path.lstrip("/")), json=payload, headers=self._headers, timeout=self.timeout
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and isinstance(data.get("result"), dict):
            return data["result"]
        return data if isinstance(data, dict) else {"value": data}

    def list_files(self, path: str = "/", *, storage: str | None = None) -> list[dict[str, Any]]:
        roots = [storage] if storage else ["gcodes", "local", "sdcard"]
        normalized = self._normalize_gcodes_path(path)
        last_error: Exception | None = None
        saw_successful_root = False
        for root_candidate in roots:
            if not root_candidate:
                continue
            root = str(root_candidate).strip().strip("/") or "gcodes"
            query = f"server/files/list?root={quote(root)}"
            if normalized:
                query += f"&path={quote(normalized)}"
            try:
                result = self._get(query)
            except Exception as exc:  # noqa: BLE001 - try alternate Moonraker roots below
                last_error = exc
                continue
            entries = result.get("result", result) if isinstance(result, dict) else result
            saw_successful_root = True
            if isinstance(entries, dict):
                entries = entries.get("files") or entries.get("children") or []
            files = self._normalize_file_entries(entries, normalized)
            if files or storage:
                return files
        if last_error and not saw_successful_root:
            raise last_error
        return []

    def upload_file(
        self, local_path: Path, remote_path: str, *, overwrite: bool = False, storage: str | None = None
    ) -> bool:  # noqa: ARG002
        root = str(storage or "gcodes").strip().strip("/") or "gcodes"
        target = self._normalize_gcodes_path(remote_path) or local_path.name
        with open(local_path, "rb") as fh:
            response = self._http_post(
                urljoin(self.base_url, "server/files/upload"),
                data={"root": root, "path": target.rsplit("/", 1)[0] if "/" in target else ""},
                files={"file": (target.rsplit("/", 1)[-1], fh, "application/octet-stream")},
                headers=self._headers,
                timeout=max(self.timeout, 60.0),
            )
        response.raise_for_status()
        return True

    def connect(self) -> None:
        self._invalidate_objects_cache()
        last_exc: Exception | None = None
        for candidate in self.base_url_candidates:
            try:
                info = self._get("server/info", base_url=candidate)
                self.base_url = candidate
                break
            except Exception as exc:  # noqa: BLE001 - retry with fallback candidate, then re-raise final cause
                last_exc = exc
        else:
            assert last_exc is not None
            raise last_exc
        self.state.connected = True
        self.state.state = _map_moonraker_state(info.get("klippy_state") or info.get("state") or "connected")
        self.state.raw_status = info
        self.state.raw_data = info
        try:
            self.request_status_update()
        except Exception:
            # ``server/info`` proved Moonraker is reachable. A transient object
            # query failure should not make the saved printer appear offline;
            # the next status poll will retry and update the details.
            self.state.connected = True
            if self.on_state_change:
                self.on_state_change(self.state)

    def disconnect(self, timeout: float = 0) -> None:  # noqa: ARG002 - kept for Bambu client compatibility
        was_connected = self.state.connected
        self.state.connected = False
        self._invalidate_objects_cache()
        self._close_http_client()
        if was_connected and self.on_state_change:
            self.on_state_change(self.state)

    def check_staleness(self) -> bool:
        try:
            self.request_status_update()
        except Exception:
            was_connected = self.state.connected
            self.state.connected = False
            if was_connected and self.on_state_change:
                self.on_state_change(self.state)
        return self.state.connected

    def _build_lifecycle_payload(self) -> dict[str, Any]:
        filename = self.state.subtask_name or self.state.current_print or self.state.gcode_file or "Unknown"
        return {
            "filename": filename,
            "subtask_name": filename,
            "progress": self.state.progress,
            "remaining_time": self.state.remaining_time * 60 if self.state.remaining_time else None,
            "status": self.state.state,
            "raw_data": self.state.raw_data,
        }

    def _emit_status_callbacks(self, previous_state: str | None) -> None:
        if self.on_state_change:
            self.on_state_change(self.state)

        bed_temp = self.state.temperatures.get("bed") if self.state.temperatures else None
        if isinstance(bed_temp, (int, float)) and bed_temp != self._last_bed_temp:
            self._last_bed_temp = float(bed_temp)
            if self.on_bed_temp_update:
                self.on_bed_temp_update(float(bed_temp))

        current_state = self.state.state
        previous_running = previous_state in {"RUNNING", "PAUSE"}
        current_running = current_state in {"RUNNING", "PAUSE"}

        # Do not fire a synthetic start on the very first poll. If Printbuddy
        # starts while a printer is already running, the restart-recovery path
        # owns that case; this edge detector is for new Moonraker transitions.
        if previous_state is not None and not previous_running and current_running:
            self._current_print_started_at = time.monotonic()
            if self.on_print_start:
                self.on_print_start(self._build_lifecycle_payload())
        elif previous_running and not current_running:
            payload = self._build_lifecycle_payload()
            if self._current_print_started_at is not None:
                payload["actual_time_seconds"] = max(1, int(time.monotonic() - self._current_print_started_at))
                self._current_print_started_at = None
            if current_state == "FAILED":
                payload["status"] = "failed"
            elif current_state == "FINISH":
                payload["status"] = "completed"
            elif current_state == "IDLE":
                payload["status"] = "completed" if self.state.progress >= 99 else "stopped"
            else:
                payload["status"] = "stopped"
            if self.on_print_complete:
                self.on_print_complete(payload)

    @serialized_status_update
    def request_status_update(self) -> bool:
        previous_state = self._last_state if self._has_status_sample else None
        try:
            available_objects = self._available_objects()
        except Exception:  # noqa: BLE001 - optional object discovery must not break core status polling
            available_objects = []
        core_query = ["webhooks", "print_stats", "virtual_sdcard", "display_status", "extruder", "heater_bed"]
        if "exclude_object" in available_objects:
            core_query.append("exclude_object")
        try:
            status = self._query_objects(core_query)
        except Exception:
            # Moonraker/Klippy may have restarted with a different config.
            self._invalidate_objects_cache()
            raise
        webhooks = status.get("webhooks") if isinstance(status, dict) else None
        if isinstance(webhooks, dict) and str(webhooks.get("state") or "ready").lower() != "ready":
            # Klippy is starting up/shutdown: its object list is incomplete.
            self._invalidate_objects_cache()
        fan_status = self._query_fan_status(available_objects)
        if fan_status:
            status.update(fan_status)
        cfs_status = self._query_cfs_status(available_objects)
        if cfs_status:
            status.update(cfs_status)
        snapmaker_u1_status = self._query_snapmaker_u1_status(available_objects)
        if snapmaker_u1_status:
            status.update(snapmaker_u1_status)
        light_status = self._query_light_status(available_objects)
        if light_status:
            status.update(light_status)
        self.state.connected = True
        self.state.raw_status = status
        self.state.raw_data = status
        self._apply_creality_cfs_box(status)

        exclude_obj = status.get("exclude_object", {})
        if isinstance(exclude_obj, dict):
            klipper_objs = exclude_obj.get("objects", [])
            if isinstance(klipper_objs, list) and klipper_objs:
                new_printable = {}
                file_objs = getattr(self, "_file_printable_objects", {})
                for i, obj in enumerate(klipper_objs):
                    if isinstance(obj, dict) and "name" in obj:
                        obj_name = obj["name"]
                        correlated_name = obj_name
                        for fv in file_objs.values():
                            if isinstance(fv, dict):
                                if fv.get("raw_name") == obj_name:
                                    correlated_name = fv.get("name") or obj_name
                                    break
                            elif str(fv) == obj_name:
                                correlated_name = str(fv)
                                break
                        new_printable[i + 1] = {
                            "name": correlated_name,
                            "raw_name": obj_name,
                            "polygon": obj.get("polygon"),
                            "center": obj.get("center"),
                        }
                    else:
                        new_printable[i + 1] = obj
                self.state.printable_objects = new_printable
            klipper_excluded = exclude_obj.get("excluded_objects", [])
            if isinstance(klipper_excluded, list):
                name_to_id = {
                    (v["raw_name"] if isinstance(v, dict) and "raw_name" in v else (v["name"] if isinstance(v, dict) else v)): k
                    for k, v in self.state.printable_objects.items()
                }
                self.state.skipped_objects = [
                    name_to_id.get(name, name) for name in klipper_excluded
                ]

            # Replay pending skip requests now that Klipper has defined objects
            if getattr(self.state, "pending_skip_objects", None):
                pending = list(self.state.pending_skip_objects)
                self.state.pending_skip_objects = []
                self.skip_objects(pending)

        print_stats = status.get("print_stats", {}) if isinstance(status, dict) else {}
        virtual_sdcard = status.get("virtual_sdcard", {}) if isinstance(status, dict) else {}
        display_status = status.get("display_status", {}) if isinstance(status, dict) else {}

        raw_state = print_stats.get("state") or self.state.state
        mapped_state = _map_moonraker_state(raw_state)
        if mapped_state == "FAILED" and getattr(self, "_override_failed_to_finish", False):
            self.state.state = "FINISH"
        else:
            if mapped_state != "FAILED":
                self._override_failed_to_finish = False
            self.state.state = mapped_state
        reported_file = print_stats.get("filename") or virtual_sdcard.get("file_path")
        if reported_file:
            self.state.gcode_file = str(reported_file)
            self.state.current_print = self.state.gcode_file
            self.state.subtask_name = self.state.gcode_file

        print_info = print_stats.get("info")
        if isinstance(print_info, dict):
            current_layer = _safe_int(print_info.get("current_layer"))
            total_layers = _safe_int(print_info.get("total_layer") or print_info.get("total_layers"))
            if current_layer is not None:
                self.state.layer_num = current_layer
            if total_layers is not None:
                self.state.total_layers = total_layers

        raw_progress = _moonraker_progress_percent(virtual_sdcard, display_status)
        if self.state.state == "FINISH":
            self.state.progress = 100.0
            self.state.remaining_time = 0
        elif self.state.state in {"IDLE", "FAILED"}:
            self.state.progress = 0.0
            self.state.remaining_time = 0
        else:
            self.state.progress = raw_progress
            self.state.remaining_time = _remaining_minutes(print_stats, self.state.progress)
        self.state.temperatures = _moonraker_temperatures(status)
        self._apply_snapmaker_u1_status(status)
        _apply_moonraker_fans(self.state, status)
        self._apply_light_status(status)
        self._emit_status_callbacks(previous_state)
        self._last_state = self.state.state
        self._has_status_sample = True
        return True

    def download_file(self, remote_path: str) -> bytes | None:
        normalized = self._normalize_gcodes_path(remote_path)
        response = self._http_get(
            urljoin(self.base_url, f"server/files/gcodes/{normalized}"),
            headers=self._headers,
            timeout=max(self.timeout, 60.0),
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content

    def download_file_to(self, remote_path: str, dest: Path, *, max_bytes: int | None = None) -> int | None:
        """Stream a G-code file from Moonraker into ``dest``.

        Returns the size written, or None when the file is not on the printer
        or is larger than ``max_bytes`` (``dest`` is removed then). Streaming
        keeps large G-code files out of memory.
        """
        normalized = self._normalize_gcodes_path(remote_path)
        url = urljoin(self.base_url, f"server/files/gcodes/{quote(normalized)}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with httpx.stream(
                "GET", url, headers=self._headers, timeout=max(self.timeout, 120.0)
            ) as response:
                if response.status_code == 404:
                    return None
                response.raise_for_status()
                declared = _safe_int(response.headers.get("content-length"))
                if max_bytes is not None and declared is not None and declared > max_bytes:
                    return None
                with dest.open("wb") as handle:
                    for chunk in response.iter_bytes(1024 * 1024):
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            handle.close()
                            dest.unlink(missing_ok=True)
                            return None
                        handle.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return written

    def delete_file(self, remote_path: str, *, storage: str | None = None) -> bool:
        root = str(storage or "gcodes").strip().strip("/") or "gcodes"
        normalized = self._normalize_gcodes_path(remote_path)
        self._post("server/files/delete_file", {"path": f"{root}/{normalized}"})
        return True

    def send_gcode(self, script: str) -> bool:
        if not script.strip():
            return False
        try:
            self._post("printer/gcode/script", {"script": script})
        except httpx.ReadTimeout:
            # K2 Plus / Creality Moonraker can execute long-running commands such
            # as G28 and still miss the short HTTP response window. Refresh status
            # once; if Moonraker is reachable afterwards, treat the command as
            # accepted rather than surfacing a false UI failure.
            self.request_status_update()
        return True

    def set_nozzle_temperature(self, target: int | float) -> bool:
        return self.send_gcode(f"M104 S{int(target)}")

    def set_bed_temperature(self, target: int | float) -> bool:
        return self.send_gcode(f"M140 S{int(target)}")

    def set_fan_speed(self, fan: str, speed: int) -> bool:
        normalized_fan = fan.strip().lower().replace("-", "_")
        clamped_speed = max(0, min(100, int(speed)))
        target_object = self._target_fan_object(normalized_fan)
        if target_object is None:
            raise ValueError(f"Fan '{fan}' is not available for this Moonraker printer")
        if target_object == "fan":
            return self.send_gcode(f"M106 S{round(clamped_speed * 255 / 100)}")
        if target_object.startswith("fan_generic "):
            klipper_fan_name = target_object.removeprefix("fan_generic ")
            return self.send_gcode(f"SET_FAN_SPEED FAN={klipper_fan_name} SPEED={clamped_speed / 100:.2f}")
        raise ValueError(f"Fan '{fan}' is not controllable through Moonraker")

    def set_chamber_light(self, on: bool) -> bool:
        """Control chamber/cavity light for Moonraker/Klipper printers."""
        if self._is_snapmaker_u1():
            cmd = "SET_LED LED=cavity_led WHITE=1.0" if on else "SET_LED LED=cavity_led WHITE=0.0"
            res = self.send_gcode(cmd)
            if res:
                self.state.chamber_light = bool(on)
            return res

        light_objects = self._available_light_objects()
        for obj in light_objects:
            lowered = obj.lower()
            if lowered.startswith("led ") or lowered.startswith("neopixel ") or lowered.startswith("dotstar "):
                led_name = obj.split(" ", 1)[1]
                val = "WHITE=1.0" if on else "WHITE=0.0"
                cmd = f"SET_LED LED={led_name} {val}"
                res = self.send_gcode(cmd)
                if res:
                    self.state.chamber_light = bool(on)
                    return True
            elif lowered.startswith("output_pin "):
                pin_name = obj.split(" ", 1)[1]
                val = 1 if on else 0
                cmd = f"SET_PIN PIN={pin_name} VALUE={val}"
                res = self.send_gcode(cmd)
                if res:
                    self.state.chamber_light = bool(on)
                    return True

        # Fallback to standard M355
        cmd = "M355 S1" if on else "M355 S0"
        res = self.send_gcode(cmd)
        if res:
            self.state.chamber_light = bool(on)
        return res

    def set_xcam_option(
        self, module_name: str, enabled: bool, print_halt: bool = True, sensitivity: str = "medium"
    ) -> bool:
        """Set an AI detection / print option for Moonraker printers."""
        if module_name == "spaghetti_detector":
            self.state.print_options.spaghetti_detector = enabled
        elif module_name == "first_layer_inspector":
            self.state.print_options.first_layer_inspector = enabled
        elif module_name == "printing_monitor":
            self.state.print_options.printing_monitor = enabled
        elif module_name == "buildplate_marker_detector":
            self.state.print_options.buildplate_marker_detector = enabled

        self.state.print_options.halt_print_sensitivity = sensitivity

        if self._is_snapmaker_u1():
            if "SET_AI_DETECTION" in self._available_macro_names():
                self.send_gcode(f"SET_AI_DETECTION ENABLE={1 if enabled else 0}")

        return True

    def home_axes(self, axes: list[str] | None = None) -> bool:
        script = ("G28 " + " ".join(a.upper() for a in axes)) if axes else "G28"
        return self.send_gcode(script)

    def extrude(self, length: float, speed: int = 300) -> bool:
        return self.send_gcode(f"M83\nG1 E{length:.2f} F{speed}\nM82")

    def _active_snapmaker_u1_extruder(self) -> int:
        if self.state.active_extruder is not None and 0 <= self.state.active_extruder < 4:
            return self.state.active_extruder
        if self.state.tray_now is not None and 0 <= self.state.tray_now < 4:
            return self.state.tray_now
        for ams in self.state.raw_data.get("ams") or []:
            if isinstance(ams, dict) and ams.get("module_type") == "snapmaker_u1":
                for tray in ams.get("tray") or []:
                    if isinstance(tray, dict) and tray.get("loaded_to_extruder"):
                        try:
                            return int(tray.get("id", 0)) % 4
                        except (TypeError, ValueError):
                            continue
        return 0

    def ams_load_filament(self, tray_id: int, extruder_id: int | None = None) -> bool:  # noqa: ARG002
        """Load/select a filament slot."""
        if self._is_snapmaker_u1():
            target_extruder = int(tray_id) % 4
            return self.send_gcode(f"AUTO_FEEDING EXTRUDER={target_extruder} LOAD=1")

        if _creality_cfs_slot_name(tray_id) is None:
            return False
        return self.send_gcode(f"M8200 P\nM8200 L I={int(tray_id)}\nM8200 O")

    def ams_unload_filament(self, tray_id: int | None = None) -> bool:
        """Unload the currently loaded filament."""
        if self._is_snapmaker_u1():
            if tray_id is not None:
                target_extruder = int(tray_id) % 4
            else:
                target_extruder = self._active_snapmaker_u1_extruder()
            return self.send_gcode(f"AUTO_FEEDING EXTRUDER={target_extruder} UNLOAD=1")

        if tray_id is not None and _creality_cfs_slot_name(int(tray_id)) is None:
            return False
        return self.send_gcode("M8200 P\nM8200 C\nM8200 R\nM8200 O")

    def ams_refresh_tray(self, ams_id: int, slot_id: int) -> tuple[bool, str]:  # noqa: ARG002
        """CFS RFID refresh is disabled after real K2 firmware crash reports."""
        return False, "CFS RFID refresh is disabled for Creality K2 printers"

    def adjust_z_offset(self, amount: float) -> bool:
        return self.send_gcode(f"SET_GCODE_OFFSET Z_ADJUST={amount} MOVE=1")

    def save_config(self) -> bool:
        return self.send_gcode("SAVE_CONFIG")

    def _is_snapmaker_u1(self) -> bool:
        lowered = self.printer_model.lower()
        if "snapmaker" in lowered or "u1" in lowered:
            return True
        for ams in self.state.raw_data.get("ams") or []:
            if isinstance(ams, dict) and ams.get("module_type") == "snapmaker_u1":
                return True
        return False

    def start_print(self, filename: str, plate_id: int = 1, **kwargs: Any) -> bool:  # noqa: ARG002
        normalized = self._normalize_gcodes_path(filename)
        if not self._prepare_creality_cfs_slot_for_print(kwargs.get("ams_mapping")):
            return False

        if self._is_snapmaker_u1():
            bed_level = "1" if kwargs.get("bed_levelling", True) else "0"
            flow_calibrate = "1" if kwargs.get("flow_cali", False) else "0"
            time_lapse_camera = "1" if kwargs.get("timelapse", False) else "0"

            ams_mapping = kwargs.get("ams_mapping")
            map_table: list[list[int]] = []
            if isinstance(ams_mapping, list) and ams_mapping:
                for tool_idx, tray_id in enumerate(ams_mapping):
                    if isinstance(tray_id, int) and tray_id >= 0:
                        map_table.append([tool_idx, tray_id])

            params: list[str] = [
                f'FILENAME="{normalized}"',
                f'BED_LEVEL="{bed_level}"',
                f'FLOW_CALIBRATE="{flow_calibrate}"',
                f'TIME_LAPSE_CAMERA="{time_lapse_camera}"',
            ]
            if map_table:
                params.append(f'MAP_TABLE="{json.dumps(map_table)}"')

            try:
                for tool_idx, tray_id in map_table:
                    self.send_gcode(f"SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER={tool_idx} MAP_EXTRUDER={tray_id}")
                if map_table:
                    used_extruders = ",".join(str(tray_id) for _, tray_id in map_table)
                    self.send_gcode(f"SET_PRINT_USED_EXTRUDERS EXTRUDERS={used_extruders}")
                self.send_gcode(
                    f"SET_PRINT_PREFERENCES BED_LEVEL={bed_level} FLOW_CALIBRATE={flow_calibrate} TIME_LAPSE_CAMERA={time_lapse_camera}"
                )
            except Exception as e:
                logger.debug("Failed to pre-set U1 extruder map / preferences: %s", e)

            try:
                meta_res = self._get(f"server/files/metadata?filename={quote(normalized)}")
                file_meta = meta_res.get("result", meta_res) if isinstance(meta_res, dict) else {}
                if isinstance(file_meta, dict):
                    if "line_width" in file_meta and file_meta["line_width"] is not None:
                        params.append(f'LINE_WIDTH="{file_meta["line_width"]}"')
                    if "layer_height" in file_meta and file_meta["layer_height"] is not None:
                        params.append(f'LAYER_HEIGHT="{file_meta["layer_height"]}"')
                    if "outer_wall_speed" in file_meta and file_meta["outer_wall_speed"] is not None:
                        params.append(f'OUTER_WALL_SPEED="{file_meta["outer_wall_speed"]}"')
                    if "nozzle_diameter_list" in file_meta and file_meta["nozzle_diameter_list"] is not None:
                        params.append(f'NOZZLE_DIAMETER_LIST="{json.dumps(file_meta["nozzle_diameter_list"])}"')
                    if "nozzle_temp" in file_meta and file_meta["nozzle_temp"] is not None:
                        params.append(f'NOZZLE_TEMP="{json.dumps(file_meta["nozzle_temp"])}"')
                    if "filament_type" in file_meta and file_meta["filament_type"]:
                        ft_val = file_meta["filament_type"]
                        ft_list = [t.strip() for t in ft_val.split(";")] if isinstance(ft_val, str) else list(ft_val)
                        ft_formatted = "[" + ", ".join(f"'{t}'" for t in ft_list) + "]"
                        params.append(f'FILAMENT_TYPE="{ft_formatted}"')
                    if "filament_flow_ratio" in file_meta and file_meta["filament_flow_ratio"] is not None:
                        params.append(f'FILAMENT_FLOW_RATIO="{json.dumps(file_meta["filament_flow_ratio"])}"')
                    if "filament_diameter" in file_meta and file_meta["filament_diameter"] is not None:
                        params.append(f'FILAMENT_DIAMETER="{json.dumps(file_meta["filament_diameter"])}"')
                    if "filament_weight" in file_meta and file_meta["filament_weight"] is not None:
                        params.append(f'FILAMENT_USED_G="{json.dumps(file_meta["filament_weight"])}"')
                    if "filament_used_mm" in file_meta and file_meta["filament_used_mm"] is not None:
                        params.append(f'FILAMENT_USED_MM="{json.dumps(file_meta["filament_used_mm"])}"')
            except Exception as e:
                logger.debug("Failed to enrich U1 start print params with metadata: %s", e)

            script = f"SDCARD_PRINT_FILE_WITH_PARAMETERS {' '.join(params)}"
            try:
                res = self.send_gcode(script)
                if res and kwargs.get("skipped_objects"):
                    self.skip_objects(kwargs["skipped_objects"])
                return res
            except Exception as exc:
                logger.error(
                    "Failed SDCARD_PRINT_FILE_WITH_PARAMETERS on U1 (%s): %s", script, exc
                )
                return False

        try:
            self._post("printer/print/start", {"filename": normalized})
            if kwargs.get("skipped_objects"):
                self.skip_objects(kwargs["skipped_objects"])
        except httpx.ReadTimeout:
            # Some Moonraker/Elegoo stacks accept the start command and begin
            # printing, but do not return headers before the short control
            # timeout expires. Verify printer state before surfacing a false
            # background-dispatch failure.
            try:
                self.request_status_update()
            except Exception:
                raise
            current = self.state.current_print or self.state.gcode_file or ""
            if self.state.state == "RUNNING" or current.endswith(normalized):
                if kwargs.get("skipped_objects"):
                    self.skip_objects(kwargs["skipped_objects"])
                return True
            raise
        return True

    def set_file_printable_objects(self, printable_objects: dict[Any, Any]) -> None:
        """Cache printable object mapping from file metadata."""
        if isinstance(printable_objects, dict):
            self._file_printable_objects = dict(printable_objects)
            for k, v in printable_objects.items():
                try:
                    self.state.printable_objects[int(k)] = v
                except (ValueError, TypeError):
                    self.state.printable_objects[k] = v

    def skip_objects(self, object_ids: list[Any]) -> bool:
        """Skip printable objects on Klipper via EXCLUDE_OBJECT NAME=... command."""
        if not object_ids:
            return True

        can_attempt = bool(self.state.printable_objects) or self.state.state in ("RUNNING", "PRINTING")
        if not can_attempt:
            for obj in object_ids:
                if obj not in self.state.pending_skip_objects:
                    self.state.pending_skip_objects.append(obj)
            logger.info("Queued %d pending skip objects for Klipper print start", len(object_ids))
            return True

        success = True
        for obj in object_ids:
            name = None

            # 1. Check cached _file_printable_objects first for exact metadata mapping
            if getattr(self, "_file_printable_objects", None):
                for k, v in self._file_printable_objects.items():
                    if str(k) == str(obj):
                        if isinstance(v, dict):
                            name = v.get("raw_name") or v.get("name")
                        else:
                            name = str(v)
                        break

            # 2. Check self.state.printable_objects by ID
            if not name and (isinstance(obj, int) or str(obj).isdigit()):
                raw = self.state.printable_objects.get(int(obj))
                if isinstance(raw, dict):
                    name = raw.get("raw_name") or raw.get("name")
                elif raw is not None:
                    name = str(raw)

            # 3. If not found directly, search across printable_objects values for a match
            if not name:
                for v in self.state.printable_objects.values():
                    k_name = v.get("name") if isinstance(v, dict) else str(v)
                    raw_k_name = v.get("raw_name") if isinstance(v, dict) else k_name
                    if str(obj) in (k_name, raw_k_name) or str(obj).lower() in (k_name.lower(), raw_k_name.lower()):
                        name = raw_k_name
                        break

            if not name:
                name = str(obj)

            cmd = f"EXCLUDE_OBJECT NAME={name}"
            try:
                res = self.send_gcode(cmd)
                if res:
                    if obj not in self.state.skipped_objects:
                        self.state.skipped_objects.append(obj)
                    if obj in self.state.pending_skip_objects:
                        self.state.pending_skip_objects.remove(obj)
                else:
                    success = False
                    if obj not in self.state.pending_skip_objects:
                        self.state.pending_skip_objects.append(obj)
            except Exception as exc:
                logger.warning("Failed to exclude object %s on Klipper: %s", name, exc)
                success = False
                if obj not in self.state.pending_skip_objects:
                    self.state.pending_skip_objects.append(obj)
        return success

    def pause_print(self) -> bool:
        """Pause the current print job via Moonraker API or G-code macro."""
        try:
            self._post("printer/print/pause", {})
            return True
        except Exception as exc:
            logger.warning("Failed to pause print on Moonraker via API: %s, falling back to G-code PAUSE", exc)
            try:
                return self.send_gcode("PAUSE")
            except Exception as e2:
                logger.error("Failed to pause print via G-code PAUSE on Moonraker: %s", e2)
                return False

    def resume_print(self) -> bool:
        """Resume a paused print job via Moonraker API or G-code macro."""
        try:
            self._post("printer/print/resume", {})
            return True
        except Exception as exc:
            logger.warning("Failed to resume print on Moonraker via API: %s, falling back to G-code RESUME", exc)
            try:
                return self.send_gcode("RESUME")
            except Exception as e2:
                logger.error("Failed to resume print via G-code RESUME on Moonraker: %s", e2)
                return False

    def stop_print(self) -> bool:
        """Cancel the current print job via Moonraker API or G-code macro."""
        try:
            self._post("printer/print/cancel", {})
            return True
        except Exception as exc:
            logger.warning("Failed to cancel print on Moonraker via API: %s, falling back to G-code CANCEL_PRINT", exc)
            try:
                return self.send_gcode("CANCEL_PRINT")
            except Exception as e2:
                logger.error("Failed to cancel print via G-code CANCEL_PRINT on Moonraker: %s", e2)
                return False

    def set_print_speed(self, mode: int) -> bool:
        """Set print speed factor on Moonraker / Klipper.

        Mode 1 = Silent (50%)
        Mode 2 = Standard (100%)
        Mode 3 = Sport (125%)
        Mode 4 = Ludicrous (166%)
        """
        speed_map = {1: 50, 2: 100, 3: 125, 4: 166}
        percentage = speed_map.get(int(mode), 100)
        return self.send_gcode(f"M220 S{percentage}")


def create_moonraker_client(printer: Any, **callbacks: Any) -> MoonrakerPrinterClient:  # noqa: ARG001
    base_url = printer.api_url or f"http://{printer.ip_address}:7125"
    return MoonrakerPrinterClient(
        base_url=base_url,
        auth_token=getattr(printer, "auth_token", None),
        printer_model=getattr(printer, "model", None),
        on_state_change=callbacks.get("on_state_change"),
        on_print_start=callbacks.get("on_print_start"),
        on_print_complete=callbacks.get("on_print_complete"),
        on_bed_temp_update=callbacks.get("on_bed_temp_update"),
        on_ams_change=callbacks.get("on_ams_change"),
    )
