import pytest
from unittest.mock import MagicMock

from backend.app.api.routes.printers import _printer_natural_sort_key, _printer_sort_key


def _make_printer(id: int, name: str, model: str | None = None, provider: str = "bambu"):
    p = MagicMock()
    p.id = id
    p.name = name
    p.model = model
    p.provider = provider
    return p


def test_printer_natural_sort_key():
    assert _printer_natural_sort_key("A1-10") == ["a", 1, "-", 10, ""]
    assert _printer_natural_sort_key("A1-2") == ["a", 1, "-", 2, ""]
    assert _printer_natural_sort_key(None) == []


def test_printer_sort_order_bambu_first():
    p_klipper = _make_printer(1, "Ender-1", model="Ender 3", provider="klipper")
    p_bambu = _make_printer(2, "A1-1", model="A1", provider="bambu")

    printers = [p_klipper, p_bambu]
    printers.sort(key=_printer_sort_key)

    assert [p.name for p in printers] == ["A1-1", "Ender-1"]


def test_printer_sort_order_model_and_name_natural():
    # User's case: X2D, A1-4, A1-3, U1, A1-2, A1-1, A1-5
    printers = [
        _make_printer(1, "X2D", model="X2D", provider="bambu"),
        _make_printer(2, "A1-4", model="A1", provider="bambu"),
        _make_printer(3, "A1-3", model="A1", provider="bambu"),
        _make_printer(4, "U1", model="Snapmaker U1", provider="klipper"),
        _make_printer(5, "A1-2", model="A1", provider="bambu"),
        _make_printer(6, "A1-1", model="A1", provider="bambu"),
        _make_printer(7, "A1-5", model="A1", provider="bambu"),
        _make_printer(8, "P1S-2", model="P1S", provider="bambu"),
        _make_printer(9, "P1S-1", model="P1S", provider="bambu"),
        _make_printer(10, "A1 mini-1", model="A1 mini", provider="bambu"),
        _make_printer(11, "CC-1", model="Centauri Carbon", provider="elegoo_sdcp"),
        _make_printer(12, "Voron-1", model="Voron 2.4", provider="klipper"),
    ]

    printers.sort(key=_printer_sort_key)

    assert [p.name for p in printers] == [
        "A1-1",
        "A1-2",
        "A1-3",
        "A1-4",
        "A1-5",
        "A1 mini-1",
        "P1S-1",
        "P1S-2",
        "X2D",
        "CC-1",
        "U1",
        "Voron-1",
    ]


def test_printer_sort_order_missing_model():
    printers = [
        _make_printer(1, "Bambu B", model=None, provider="bambu"),
        _make_printer(2, "A1-1", model="A1", provider="bambu"),
        _make_printer(3, "Klipper B", model=None, provider="klipper"),
        _make_printer(4, "Klipper A", model="Voron", provider="klipper"),
    ]

    printers.sort(key=_printer_sort_key)

    assert [p.name for p in printers] == [
        "A1-1",
        "Bambu B",
        "Klipper A",
        "Klipper B",
    ]

