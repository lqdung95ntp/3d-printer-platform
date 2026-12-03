"""Unit tests for G-code and 3MF object stripper."""

import hashlib
import tempfile
import zipfile
from pathlib import Path

import pytest
from backend.app.utils.gcode_stripper import (
    normalize_skipped_identifiers,
    strip_skipped_objects_from_file,
    strip_skipped_objects_from_gcode_text,
)


def test_normalize_skipped_identifiers():
    printable = {
        1: {"name": "Cube_A"},
        2: "Cylinder_B",
        "3": {"name": "Nut_Plug"},
    }
    skipped = [1, "Cylinder_B", "4"]

    ids, names = normalize_skipped_identifiers(skipped, printable)
    assert "1" in ids
    assert "4" in ids
    assert "Cube_A" in names
    assert "cube_a" in names
    assert "Cylinder_B" in names
    assert "cylinder_b" in names
    assert "2" in ids  # resolved from Cylinder_B


def test_strip_bambu_object_blocks():
    gcode = """
; LAYER_CHANGE
G1 Z0.2
; OBJECT_ID: 10
; start printing object, unique label id: 10
M624 AAA
G1 X10 Y10 E1.0
; stop printing object, unique label id: 10
M625
; OBJECT_ID: 20
; start printing object, unique label id: 20
M624 BBB
G1 X20 Y20 E1.0
; stop printing object, unique label id: 20
M625
; OBJECT_ID: 30
; start printing object, unique label id: 30
M624 CCC
G1 X30 Y30 E1.0
; stop printing object, unique label id: 30
M625
"""
    new_gcode, removed = strip_skipped_objects_from_gcode_text(gcode, {"20"}, set())
    assert removed > 0
    assert "id: 10" in new_gcode
    assert "id: 20" not in new_gcode
    assert "M624 BBB" not in new_gcode
    assert "id: 30" in new_gcode
    # Ensure no orphaned M625
    assert new_gcode.count("M625") == 2
    assert new_gcode.count("M624") == 2


def test_strip_klipper_object_blocks():
    gcode = """
EXCLUDE_OBJECT_DEFINE NAME=ObjA CENTER=10,10 POLYGON=[...]
EXCLUDE_OBJECT_DEFINE NAME=ObjB CENTER=20,20 POLYGON=[...]
G1 X0 Y0
EXCLUDE_OBJECT_START NAME=ObjA
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME=ObjA
EXCLUDE_OBJECT_START NAME=ObjB
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME=ObjB
"""
    new_gcode, removed = strip_skipped_objects_from_gcode_text(gcode, set(), {"ObjB", "objb"})
    assert removed > 0
    assert "NAME=ObjA" in new_gcode
    assert "NAME=ObjB" not in new_gcode
    assert "EXCLUDE_OBJECT_START NAME=ObjB" not in new_gcode
    assert "EXCLUDE_OBJECT_DEFINE NAME=ObjB" not in new_gcode


def test_strip_prusa_comment_blocks():
    gcode = """
; printing object Cap id:5
G1 X5 Y5 E1.0
; stop printing object Cap id:5
; printing object Base id:6
G1 X6 Y6 E1.0
; stop printing object Base id:6
"""
    new_gcode, removed = strip_skipped_objects_from_gcode_text(gcode, {"5"}, {"cap"})
    assert removed > 0
    assert "id:5" not in new_gcode
    assert "id:6" in new_gcode


def test_strip_marlin_blocks():
    gcode = """
M486 S1
G1 X1 Y1 E1.0
M486 S-1
M486 S2
G1 X2 Y2 E1.0
M486 S-1
"""
    new_gcode, removed = strip_skipped_objects_from_gcode_text(gcode, {"1"}, set())
    assert removed > 0
    assert "M486 S1" not in new_gcode
    assert "G1 X1 Y1" not in new_gcode
    assert "M486 S2" in new_gcode


def test_strip_skipped_objects_from_file_3mf(tmp_path: Path):
    # Create a dummy 3MF file
    test_3mf = tmp_path / "test.3mf"
    inner_gcode = """
; start printing object, unique label id: 100
M624 AAA
G1 X1 Y1 E1.0
; stop printing object, unique label id: 100
M625
; start printing object, unique label id: 200
M624 BBB
G1 X2 Y2 E1.0
; stop printing object, unique label id: 200
M625
"""
    gcode_bytes = inner_gcode.encode("utf-8")
    md5_hash = hashlib.md5(gcode_bytes).hexdigest().upper().encode("utf-8")

    with zipfile.ZipFile(test_3mf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode_bytes)
        zf.writestr("Metadata/plate_1.gcode.md5", md5_hash)
        zf.writestr("3D/dummy.model", b"<model></model>")

    stripped_path = strip_skipped_objects_from_file(
        file_path=test_3mf,
        skipped_objects=[100],
        plate_id=1,
    )

    assert stripped_path is not None
    assert stripped_path.exists()

    try:
        with zipfile.ZipFile(stripped_path, "r") as zf:
            new_gcode = zf.read("Metadata/plate_1.gcode").decode("utf-8")
            assert "unique label id: 100" not in new_gcode
            assert "unique label id: 200" in new_gcode

            # Verify MD5 was updated
            new_md5 = zf.read("Metadata/plate_1.gcode.md5").decode("utf-8")
            expected_md5 = hashlib.md5(new_gcode.encode("utf-8")).hexdigest().upper()
            assert new_md5 == expected_md5
    finally:
        stripped_path.unlink(missing_ok=True)


def test_strip_skipped_objects_from_file_plain_gcode(tmp_path: Path):
    test_gcode = tmp_path / "test.gcode"
    test_gcode.write_text(
        """
EXCLUDE_OBJECT_START NAME=Part1
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME=Part1
EXCLUDE_OBJECT_START NAME=Part2
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME=Part2
""",
        encoding="utf-8",
    )

    stripped_path = strip_skipped_objects_from_file(
        file_path=test_gcode,
        skipped_objects=["Part1"],
    )

    assert stripped_path is not None
    assert stripped_path.exists()

    try:
        content = stripped_path.read_text(encoding="utf-8")
        assert "NAME=Part1" not in content
        assert "NAME=Part2" in content
    finally:
        stripped_path.unlink(missing_ok=True)


def test_strip_skipped_objects_no_match(tmp_path: Path):
    test_gcode = tmp_path / "test.gcode"
    test_gcode.write_text("G1 X10 Y10\n", encoding="utf-8")

    stripped_path = strip_skipped_objects_from_file(
        file_path=test_gcode,
        skipped_objects=["UnknownPart"],
    )
    assert stripped_path is None


def test_strip_skipped_objects_multi_plate(tmp_path: Path):
    test_3mf = tmp_path / "multi_plate.3mf"
    plate1_gcode = "; start printing object, unique label id: 10\nM624 A\nG1 X1 Y1\n; stop printing object, unique label id: 10\nM625\n"
    plate2_gcode = "; start printing object, unique label id: 20\nM624 B\nG1 X2 Y2\n; stop printing object, unique label id: 20\nM625\n"

    with zipfile.ZipFile(test_3mf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", plate1_gcode)
        zf.writestr("Metadata/plate_2.gcode", plate2_gcode)

    # Strip on plate 2 specifically
    stripped_path = strip_skipped_objects_from_file(
        file_path=test_3mf,
        skipped_objects=[20],
        plate_id=2,
    )
    assert stripped_path is not None
    try:
        with zipfile.ZipFile(stripped_path) as zf:
            p2 = zf.read("Metadata/plate_2.gcode").decode("utf-8")
            assert "id: 20" not in p2
            p1 = zf.read("Metadata/plate_1.gcode").decode("utf-8")
            assert "id: 10" in p1
    finally:
        stripped_path.unlink(missing_ok=True)


def test_strip_skipped_objects_by_name_via_printable_metadata(tmp_path: Path):
    test_gcode = tmp_path / "test_klipper.gcode"
    test_gcode.write_text(
        """
EXCLUDE_OBJECT_DEFINE NAME=Screw_Cap CENTER=10,10 POLYGON=[...]
EXCLUDE_OBJECT_START NAME=Screw_Cap
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME=Screw_Cap
EXCLUDE_OBJECT_DEFINE NAME=Base_Plate CENTER=20,20 POLYGON=[...]
EXCLUDE_OBJECT_START NAME=Base_Plate
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME=Base_Plate
""",
        encoding="utf-8",
    )

    # User passes integer ID 1, which maps to "Screw_Cap" in printable_objects dict
    printable_metadata = {
        1: {"name": "Screw_Cap"},
        2: {"name": "Base_Plate"},
    }

    stripped_path = strip_skipped_objects_from_file(
        file_path=test_gcode,
        skipped_objects=[1],
        printable_objects=printable_metadata,
    )
    assert stripped_path is not None
    try:
        content = stripped_path.read_text(encoding="utf-8")
        assert "Screw_Cap" not in content
        assert "Base_Plate" in content
    finally:
        stripped_path.unlink(missing_ok=True)


def test_strip_klipper_quoted_and_spaces():
    gcode = """
EXCLUDE_OBJECT_DEFINE NAME="Screw Cap" CENTER=10,10 POLYGON=[...]
EXCLUDE_OBJECT_DEFINE NAME="Base Plate" CENTER=20,20 POLYGON=[...]
G1 X0 Y0
EXCLUDE_OBJECT_START NAME="Screw Cap"
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME="Screw Cap"
EXCLUDE_OBJECT_START NAME="Base Plate"
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME="Base Plate"
"""
    new_gcode, removed = strip_skipped_objects_from_gcode_text(gcode, set(), {"Screw Cap"})
    assert removed > 0
    assert "Screw Cap" not in new_gcode
    assert "Base Plate" in new_gcode


def test_strip_klipper_orcaslicer_instance_suffixes():
    gcode = """
EXCLUDE_OBJECT_DEFINE NAME=Gear_id_0_copy_0 CENTER=10,10 POLYGON=[...]
EXCLUDE_OBJECT_DEFINE NAME=Pin_id_1_copy_0 CENTER=20,20 POLYGON=[...]
G1 X0 Y0
EXCLUDE_OBJECT_START NAME=Gear_id_0_copy_0
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME=Gear_id_0_copy_0
EXCLUDE_OBJECT_START NAME=Pin_id_1_copy_0
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME=Pin_id_1_copy_0
"""
    # User skips "Gear" (base name from 3MF metadata)
    new_gcode, removed = strip_skipped_objects_from_gcode_text(gcode, set(), {"Gear"})
    assert removed > 0
    assert "Gear" not in new_gcode
    assert "Pin_id_1_copy_0" in new_gcode


def test_strip_skipped_objects_fallback_extract_gcode(tmp_path: Path):
    test_gcode = tmp_path / "test_fallback.gcode"
    test_gcode.write_text(
        """
EXCLUDE_OBJECT_DEFINE NAME=Knob CENTER=15,15 POLYGON=[[10,10],[20,10],[20,20],[10,20]]
EXCLUDE_OBJECT_DEFINE NAME=Handle CENTER=30,30 POLYGON=[[25,25],[35,25],[35,35],[25,35]]
G1 X0 Y0
EXCLUDE_OBJECT_START NAME=Knob
G1 X15 Y15 E1.0
EXCLUDE_OBJECT_END NAME=Knob
EXCLUDE_OBJECT_START NAME=Handle
G1 X30 Y30 E1.0
EXCLUDE_OBJECT_END NAME=Handle
""",
        encoding="utf-8",
    )

    # No printable_objects passed; ID 1 is skipped
    stripped_path = strip_skipped_objects_from_file(
        file_path=test_gcode,
        skipped_objects=[1],
        printable_objects=None,
    )
    assert stripped_path is not None
    try:
        content = stripped_path.read_text(encoding="utf-8")
        assert "Knob" not in content
        assert "Handle" in content
    finally:
        stripped_path.unlink(missing_ok=True)


def test_strip_klipper_does_not_cross_match_adjacent_instances(tmp_path: Path):
    test_gcode = tmp_path / "test_orcaslicer.gcode"
    test_gcode.write_text(
        """
EXCLUDE_OBJECT_DEFINE NAME=Gear_id_0_copy_0 CENTER=10,10 POLYGON=[...]
EXCLUDE_OBJECT_DEFINE NAME=Pin_id_1_copy_0 CENTER=20,20 POLYGON=[...]
EXCLUDE_OBJECT_DEFINE NAME=Shaft_id_2_copy_0 CENTER=30,30 POLYGON=[...]
G1 X0 Y0
EXCLUDE_OBJECT_START NAME=Gear_id_0_copy_0
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME=Gear_id_0_copy_0
EXCLUDE_OBJECT_START NAME=Pin_id_1_copy_0
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME=Pin_id_1_copy_0
EXCLUDE_OBJECT_START NAME=Shaft_id_2_copy_0
G1 X30 Y30 E1.0
EXCLUDE_OBJECT_END NAME=Shaft_id_2_copy_0
""",
        encoding="utf-8",
    )

    printable_meta = {
        1: {"name": "Gear", "raw_name": "Gear_id_0_copy_0"},
        2: {"name": "Pin", "raw_name": "Pin_id_1_copy_0"},
        3: {"name": "Shaft", "raw_name": "Shaft_id_2_copy_0"},
    }

    # Skip Object 1 only (Gear). Pin_id_1_copy_0 (which contains "id_1") must NOT be stripped!
    stripped_path = strip_skipped_objects_from_file(
        file_path=test_gcode,
        skipped_objects=[1],
        printable_objects=printable_meta,
    )
    assert stripped_path is not None
    try:
        content = stripped_path.read_text(encoding="utf-8")
        assert "Gear_id_0_copy_0" not in content
        assert "Pin_id_1_copy_0" in content
        assert "Shaft_id_2_copy_0" in content
    finally:
        stripped_path.unlink(missing_ok=True)


def test_strip_klipper_multiple_copies_of_same_object(tmp_path: Path):
    test_gcode = tmp_path / "test_copies.gcode"
    test_gcode.write_text(
        """
EXCLUDE_OBJECT_DEFINE NAME=Benchy_id_0_copy_0 CENTER=10,10 POLYGON=[...]
EXCLUDE_OBJECT_DEFINE NAME=Benchy_id_1_copy_0 CENTER=20,20 POLYGON=[...]
G1 X0 Y0
EXCLUDE_OBJECT_START NAME=Benchy_id_0_copy_0
G1 X10 Y10 E1.0
EXCLUDE_OBJECT_END NAME=Benchy_id_0_copy_0
EXCLUDE_OBJECT_START NAME=Benchy_id_1_copy_0
G1 X20 Y20 E1.0
EXCLUDE_OBJECT_END NAME=Benchy_id_1_copy_0
""",
        encoding="utf-8",
    )

    printable_meta = {
        1: {"name": "Benchy", "raw_name": "Benchy_id_0_copy_0"},
        2: {"name": "Benchy", "raw_name": "Benchy_id_1_copy_0"},
    }

    # Skip copy 1 only. Copy 2 must NOT be stripped!
    stripped_path = strip_skipped_objects_from_file(
        file_path=test_gcode,
        skipped_objects=[1],
        printable_objects=printable_meta,
    )
    assert stripped_path is not None
    try:
        content = stripped_path.read_text(encoding="utf-8")
        assert "Benchy_id_0_copy_0" not in content
        assert "Benchy_id_1_copy_0" in content
    finally:
        stripped_path.unlink(missing_ok=True)


def test_archive_printable_objects_resolution_no_file_metadata_attribute():
    """Verify that an archive object without file_metadata attribute does not crash."""
    class MockPrintArchive:
        extra_data = {"printable_objects": {1: "Part_A", 2: "Part_B"}}

    archive = MockPrintArchive()
    printable_objs = None
    if archive and getattr(archive, "file_metadata", None) and isinstance(archive.file_metadata, dict):
        printable_objs = archive.file_metadata.get("printable_objects")
    elif archive and getattr(archive, "extra_data", None) and isinstance(archive.extra_data, dict):
        printable_objs = archive.extra_data.get("printable_objects")

    assert printable_objs == {1: "Part_A", 2: "Part_B"}


