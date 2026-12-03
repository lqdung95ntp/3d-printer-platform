"""G-code and 3MF object stripping utilities.

Provides functions to strip skipped objects from G-code and 3MF files prior
to dispatching print jobs to printers (both Bambu Lab and Non-Bambu / Klipper).
Eliminates motion controller dwell / pauses and blobs caused by runtime skipping.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _clean_object_name(name: str) -> str:
    """Strip extension and trim whitespace from object name."""
    n = name.strip().strip("\"'")
    for ext in (".stl", ".step", ".stp", ".3mf", ".obj"):
        if n.lower().endswith(ext):
            n = n[:-len(ext)].strip()
            break
    return n


def _generate_name_variants(name: str) -> set[str]:
    """Generate case-insensitive and delimiter variants for an object name."""
    if not name:
        return set()
    cleaned = _clean_object_name(name)
    variants = {
        name,
        name.lower(),
        cleaned,
        cleaned.lower(),
        name.replace(" ", "_"),
        name.replace(" ", "_").lower(),
        name.replace("_", " "),
        name.replace("_", " ").lower(),
        cleaned.replace(" ", "_"),
        cleaned.replace(" ", "_").lower(),
        cleaned.replace("_", " "),
        cleaned.replace("_", " ").lower(),
    }
    return {v for v in variants if v}


def _extract_klipper_name(line: str) -> str | None:
    """Extract object NAME parameter from a Klipper G-code line, handling quotes and spaces."""
    m = re.search(r"\bNAME=(['\"]?)(.*?)\1(?:\s+[A-Z0-9_]+=|$)", line, re.IGNORECASE)
    if m:
        val = m.group(2).strip().strip("\"'")
        if val:
            return val
    m_simple = re.search(r"\bNAME=([^\s]+)", line, re.IGNORECASE)
    if m_simple:
        return m_simple.group(1).strip().strip("\"'")
    return None


def _matches_klipper_skipped(raw_name: str, skipped_names: set[str], skipped_ids: set[str]) -> bool:
    """Check if raw_name from G-code matches skipped names or IDs."""
    if not raw_name:
        return False
    clean = raw_name.strip().strip("\"'")
    clean_lower = clean.lower()
    if clean in skipped_names or clean_lower in skipped_names or clean in skipped_ids:
        return True

    variants = _generate_name_variants(clean)
    if any(v in skipped_names for v in variants):
        return True

    # Strip OrcaSlicer / PrusaSlicer instance suffix:
    # e.g., "Cube_id_0_copy_0" -> "Cube", "Part_1_id_2" -> "Part_1"
    base_name = re.sub(r"_id_\d+(?:_copy_\d+)?$", "", clean, flags=re.IGNORECASE)
    if base_name != clean:
        base_variants = _generate_name_variants(base_name)
        if any(v in skipped_names for v in base_variants):
            return True

    return False


def normalize_skipped_identifiers(
    skipped_objects: list[Any] | None,
    printable_objects: dict[Any, Any] | None = None,
) -> tuple[set[str], set[str]]:
    """Normalize skipped object IDs and names into lookup sets.

    Args:
        skipped_objects: List of object IDs (ints, str) or names to skip.
        printable_objects: Optional mapping of object IDs to names or dicts
            (e.g., ``{1: "Cap"}`` or ``{1: {"name": "Cap", "raw_name": "Cap_id_0_copy_0"}}``).

    Returns:
        A tuple of ``(skipped_ids, skipped_names)`` where all values are strings.
        Names are stored in both original case and lowercase for resilient matching.
    """
    skipped_ids: set[str] = set()
    skipped_names: set[str] = set()

    if not skipped_objects:
        return skipped_ids, skipped_names

    # Build reverse and forward maps from printable_objects if provided
    id_to_name: dict[str, str] = {}
    name_to_id: dict[str, str] = {}

    if printable_objects and isinstance(printable_objects, dict):
        for k, v in printable_objects.items():
            k_str = str(k).strip()
            name_val: str | None = None
            raw_name_val: str | None = None
            if isinstance(v, dict):
                raw_name_val = str(v.get("raw_name") or "").strip()
                name_val = str(v.get("name") or "").strip()
            elif isinstance(v, str):
                name_val = v.strip()

            target_name = raw_name_val or name_val
            if target_name:
                id_to_name[k_str] = target_name
                for var in _generate_name_variants(target_name):
                    name_to_id[var.lower()] = k_str
            if name_val and name_val != target_name:
                for var in _generate_name_variants(name_val):
                    name_to_id[var.lower()] = k_str

    for item in skipped_objects:
        if item is None:
            continue
        item_str = str(item).strip()
        if not item_str:
            continue

        if item_str.isdigit():
            skipped_ids.add(item_str)
            if item_str in id_to_name:
                name = id_to_name[item_str]
                skipped_names.update(_generate_name_variants(name))
        else:
            skipped_names.update(_generate_name_variants(item_str))
            item_lower = item_str.lower()
            if item_lower in name_to_id:
                skipped_ids.add(name_to_id[item_lower])

    return skipped_ids, skipped_names


def strip_skipped_objects_from_gcode_text(
    gcode_text: str,
    skipped_ids: set[str],
    skipped_names: set[str],
) -> tuple[str, int]:
    """Strip G-code blocks belonging to skipped objects.

    Supports:
        1. Bambu Lab / OrcaSlicer object blocks:
           ``; start printing object, unique label id: <id>`` ...
           ``; stop printing object, unique label id: <id>`` (and immediate ``M625``).
        2. Slic3r / Prusa / Orca comment blocks:
           ``; printing object <name> id:<id>`` ...
           ``; stop printing object <name> id:<id>``.
        3. Klipper exclude-object blocks:
           ``EXCLUDE_OBJECT_START NAME=<name>`` ...
           ``EXCLUDE_OBJECT_END NAME=<name>`` and ``EXCLUDE_OBJECT_DEFINE NAME=<name>``.
        4. Marlin / RepRap object markers:
           ``M486 S<id>`` ... ``M486 S-1``.

    Args:
        gcode_text: Full raw G-code text.
        skipped_ids: Set of stringified object IDs to skip.
        skipped_names: Set of object names (and lowercase names) to skip.

    Returns:
        Tuple of ``(modified_gcode_text, lines_removed_count)``.
    """
    if not skipped_ids and not skipped_names:
        return gcode_text, 0

    lines = gcode_text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    current_skip_id: str | None = None
    current_skip_name: str | None = None
    consume_next_m625 = False
    lines_removed = 0

    for line in lines:
        stripped = line.strip()

        # Handle M625 right after Bambu/Orca object stop
        if consume_next_m625:
            consume_next_m625 = False
            if stripped.upper() == "M625":
                lines_removed += 1
                continue

        # Check Klipper define markers
        if stripped.upper().startswith("EXCLUDE_OBJECT_DEFINE"):
            raw_name = _extract_klipper_name(stripped)
            if raw_name and _matches_klipper_skipped(raw_name, skipped_names, skipped_ids):
                lines_removed += 1
                continue

        # Check start markers if not currently skipping
        if not skipping:
            # 1. Bambu/Orca start: ; start printing object, unique label id: <id>
            m_bambu_start = re.search(
                r"^;\s*start printing object,\s*unique label id:\s*(\w+)",
                stripped,
                re.IGNORECASE,
            )
            if m_bambu_start:
                oid = m_bambu_start.group(1)
                if oid in skipped_ids:
                    skipping = True
                    current_skip_id = oid
                    current_skip_name = None
                    lines_removed += 1
                    continue

            # 2. Slic3r / Prusa / Orca comment start: ; printing object <name> id:<id>
            m_prusa_start = re.search(
                r"^;\s*printing object\s+(.*?)\s+id:(\w+)",
                stripped,
                re.IGNORECASE,
            )
            if m_prusa_start:
                name = m_prusa_start.group(1).strip()
                oid = m_prusa_start.group(2).strip()
                if (
                    oid in skipped_ids
                    or _matches_klipper_skipped(name, skipped_names, skipped_ids)
                ):
                    skipping = True
                    current_skip_id = oid
                    current_skip_name = name
                    lines_removed += 1
                    continue

            # 3. Klipper start: EXCLUDE_OBJECT_START NAME=<name>
            if stripped.upper().startswith("EXCLUDE_OBJECT_START"):
                raw_name = _extract_klipper_name(stripped)
                if raw_name and _matches_klipper_skipped(raw_name, skipped_names, skipped_ids):
                    skipping = True
                    current_skip_id = None
                    current_skip_name = raw_name
                    lines_removed += 1
                    continue

            # 4. Marlin M486 S<id>
            if stripped.upper().startswith("M486"):
                m_marlin = re.search(r"\bS(-?\d+)", stripped, re.IGNORECASE)
                if m_marlin:
                    s_val = m_marlin.group(1)
                    if s_val != "-1" and s_val in skipped_ids:
                        skipping = True
                        current_skip_id = s_val
                        current_skip_name = None
                        lines_removed += 1
                        continue

        if skipping:
            # Check stop markers
            # 1. Bambu/Orca stop: ; stop printing object, unique label id: <id>
            m_bambu_stop = re.search(
                r"^;\s*stop printing object,\s*unique label id:\s*(\w+)",
                stripped,
                re.IGNORECASE,
            )
            if m_bambu_stop:
                oid = m_bambu_stop.group(1)
                if current_skip_id is None or oid == current_skip_id:
                    skipping = False
                    current_skip_id = None
                    current_skip_name = None
                    consume_next_m625 = True
                    lines_removed += 1
                    continue

            # 2. Slic3r / Prusa / Orca comment stop: ; stop printing object <name> id:<id>
            m_prusa_stop = re.search(
                r"^;\s*stop printing object\s+(.*?)\s+id:(\w+)",
                stripped,
                re.IGNORECASE,
            )
            if m_prusa_stop:
                name = m_prusa_stop.group(1).strip()
                oid = m_prusa_stop.group(2).strip()
                if (
                    (current_skip_id and oid == current_skip_id)
                    or (current_skip_name and name.lower() == current_skip_name.lower())
                    or (current_skip_id is None and current_skip_name is None)
                ):
                    skipping = False
                    current_skip_id = None
                    current_skip_name = None
                    consume_next_m625 = True
                    lines_removed += 1
                    continue

            # 3. Klipper stop: EXCLUDE_OBJECT_END NAME=<name>
            if stripped.upper().startswith("EXCLUDE_OBJECT_END"):
                raw_name = _extract_klipper_name(stripped)
                if raw_name:
                    if (
                        current_skip_name is None
                        or raw_name.lower() == current_skip_name.lower()
                        or _matches_klipper_skipped(raw_name, {current_skip_name}, set())
                    ):
                        skipping = False
                        current_skip_id = None
                        current_skip_name = None
                        lines_removed += 1
                        continue

            # 4. Marlin stop: M486 S-1
            if stripped.upper().startswith("M486"):
                m_marlin = re.search(r"\bS(-?\d+)", stripped, re.IGNORECASE)
                if m_marlin and m_marlin.group(1) == "-1":
                    skipping = False
                    current_skip_id = None
                    current_skip_name = None
                    lines_removed += 1
                    continue

            # While skipping, drop current line
            lines_removed += 1
            continue

        # Drop standalone ; OBJECT_ID: <id> comments for skipped objects
        m_oid = re.search(r"^;\s*OBJECT_ID:\s*(\w+)", stripped, re.IGNORECASE)
        if m_oid and m_oid.group(1) in skipped_ids:
            lines_removed += 1
            continue

        out.append(line)

    return "".join(out), lines_removed


def strip_skipped_objects_from_file(
    file_path: Path,
    skipped_objects: list[Any] | None,
    printable_objects: dict[Any, Any] | None = None,
    plate_id: int | None = None,
) -> Path | None:
    """Pre-process a print file (3MF or G-code) to remove skipped objects.

    Creates a new temporary file with the skipped objects' G-code stripped out.
    If no objects are skipped, or no lines were stripped, returns None so the
    caller can safely proceed with the original file path.

    The caller is responsible for deleting the returned temp file once upload
    finishes (e.g., via ``tmp_path.unlink(missing_ok=True)``).

    Args:
        file_path: Path to the original file (.3mf or .gcode).
        skipped_objects: List of object IDs or names to skip.
        printable_objects: Optional metadata dict of printable objects.
        plate_id: Plate index (1-based) if file is a multi-plate 3MF.

    Returns:
        Path to the temporary stripped file, or None if no stripping occurred.
    """
    if not skipped_objects:
        return None

    if not file_path.is_file():
        logger.warning("strip_skipped_objects_from_file: file not found: %s", file_path)
        return None

    filename_lower = file_path.name.lower()
    is_3mf = filename_lower.endswith(".3mf") or filename_lower.endswith(".3mf.zip")

    # If printable_objects was not supplied, attempt direct extraction from file
    if not printable_objects:
        try:
            if is_3mf:
                from backend.app.services.archive import extract_printable_objects_from_3mf

                extracted = extract_printable_objects_from_3mf(
                    file_path.read_bytes(),
                    plate_number=plate_id,
                    include_positions=False,
                )
                if isinstance(extracted, tuple):
                    printable_objects = extracted[0]
                elif isinstance(extracted, dict):
                    printable_objects = extracted
            elif filename_lower.endswith(".gcode"):
                from backend.app.api.routes.library import extract_gcode_file_metadata

                meta = extract_gcode_file_metadata(file_path)
                printable_objects = meta.get("printable_objects")
        except Exception as exc:
            logger.debug("strip_skipped_objects_from_file: fallback metadata extraction failed: %s", exc)

    skipped_ids, skipped_names = normalize_skipped_identifiers(skipped_objects, printable_objects)
    if not skipped_ids and not skipped_names:
        return None

    try:
        if is_3mf:
            # Process 3MF zip container
            with zipfile.ZipFile(file_path, "r") as zf:
                all_gcode = [f for f in zf.namelist() if f.endswith(".gcode")]
                if not all_gcode:
                    logger.debug("strip_skipped_objects_from_file: no .gcode in 3MF: %s", file_path)
                    return None

                # Find target G-code files
                target_gcodes: list[str] = []
                if plate_id is not None:
                    plate_pattern = f"plate_{plate_id}.gcode"
                    target_gcodes = [f for f in all_gcode if f.endswith(plate_pattern)]

                if not target_gcodes:
                    target_gcodes = all_gcode

                total_lines_removed = 0
                modified_gcodes: dict[str, bytes] = {}
                modified_md5s: dict[str, bytes] = {}

                for target_gcode in target_gcodes:
                    raw_content = zf.read(target_gcode).decode("utf-8", errors="ignore")
                    new_content, lines_removed = strip_skipped_objects_from_gcode_text(
                        raw_content, skipped_ids, skipped_names
                    )
                    if lines_removed > 0:
                        total_lines_removed += lines_removed
                        new_bytes = new_content.encode("utf-8")
                        modified_gcodes[target_gcode] = new_bytes

                        # Check if MD5 file exists
                        md5_name = f"{target_gcode}.md5"
                        if md5_name in zf.namelist():
                            new_md5 = hashlib.md5(new_bytes).hexdigest().upper().encode("utf-8")
                            modified_md5s[md5_name] = new_md5

                if total_lines_removed == 0:
                    logger.info(
                        "strip_skipped_objects_from_file: no matching objects found in G-code to strip for %s",
                        file_path.name,
                    )
                    return None

                suffix = ".gcode.3mf" if filename_lower.endswith(".gcode.3mf") else ".3mf"
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp_path = Path(tmp.name)

                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf_write:
                    for item in zf.namelist():
                        info = zf.getinfo(item)
                        if item in modified_gcodes:
                            zf_write.writestr(info, modified_gcodes[item])
                        elif item in modified_md5s:
                            zf_write.writestr(info, modified_md5s[item])
                        else:
                            zf_write.writestr(info, zf.read(item))

                logger.info(
                    "strip_skipped_objects_from_file: stripped %d lines from 3MF %s (skipped IDs: %s, names: %s)",
                    total_lines_removed,
                    file_path.name,
                    skipped_ids,
                    skipped_names,
                )
                return tmp_path

        elif filename_lower.endswith(".gcode"):
            # Plain G-code file
            raw_content = file_path.read_text(encoding="utf-8", errors="ignore")
            new_content, lines_removed = strip_skipped_objects_from_gcode_text(
                raw_content, skipped_ids, skipped_names
            )

            if lines_removed == 0:
                logger.info(
                    "strip_skipped_objects_from_file: no matching objects found in G-code to strip for %s",
                    file_path.name,
                )
                return None

            with tempfile.NamedTemporaryFile(delete=False, suffix=".gcode", mode="w", encoding="utf-8") as tmp:
                tmp.write(new_content)
                tmp_path = Path(tmp.name)

            logger.info(
                "strip_skipped_objects_from_file: stripped %d lines from G-code %s (skipped IDs: %s, names: %s)",
                lines_removed,
                file_path.name,
                skipped_ids,
                skipped_names,
            )
            return tmp_path

        return None

    except Exception as exc:
        logger.warning(
            "strip_skipped_objects_from_file failed for %s, falling back to original: %s",
            file_path,
            exc,
            exc_info=True,
        )
        if "tmp_path" in locals() and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        return None

