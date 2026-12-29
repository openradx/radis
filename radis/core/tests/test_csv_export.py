"""Unit tests for the shared CSV export helpers."""

import csv
import io

import pytest

from radis.core.utils.csv_export import escape_formula, format_cell


@pytest.mark.parametrize(
    "value",
    [
        '=HYPERLINK("http://evil")',
        "+1234",
        "-1234",
        "@cmd",
        "\tvalue",
        "\rvalue",
        # Some spreadsheet importers trim leading whitespace before deciding
        # whether a cell is a formula, so whitespace-cloaked markers must be
        # escaped as well.
        ' =HYPERLINK("http://evil")',
        "  +1",
    ],
)
def test_escape_formula_prefixes_dangerous_values(value):
    assert escape_formula(value) == "'" + value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "plain text",
        "1234",
        " leading space but harmless",
        "no = at start",
        "1.2.840.113619.2.55",
        "A-1",
        "2024-01-01",
        "CT; Thorax",
        "CT;",
        "a;b-c",
        "a, -b",
        "first line\nsecond line",
    ],
)
def test_escape_formula_leaves_benign_values_untouched(value):
    assert escape_formula(value) == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("a;=1+1", "a;'=1+1"),
        ("a;+1", "a;'+1"),
        ("a;-1", "a;'-1"),
        ("a;@SUM(1)", "a;'@SUM(1)"),
        ("a; =1+1", "a;' =1+1"),
        ('a;"=1+1"', 'a;\'"=1+1"'),
        ('a; "=1+1"', 'a;\' "=1+1"'),
        ("a;;=1+1;b;-1", "a;;'=1+1;b;'-1"),
        ("a\t=1+1", "a\t'=1+1"),
        ("a\n=1+1", "a\n'=1+1"),
        ("a\r=1+1", "a\r'=1+1"),
        ("a\r\n=1+1", "a\r\n'=1+1"),
        ("=1;=1", "'=1;'=1"),
        ("\t=1+1", "'\t'=1+1"),
        ("\n=1+1", "'\n'=1+1"),
        (" \r=1+1", "' \r'=1+1"),
    ],
)
def test_escape_formula_escapes_markers_after_separator(value, expected):
    assert escape_formula(value) == expected


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
@pytest.mark.parametrize("separator", [";", "\t", "\n", "\r", "\r\n"])
@pytest.mark.parametrize("formula", ["=1+1", " =1+1", '"=1+1"', '""=1+1', "=1+1,5", "-1", ";+1"])
def test_no_reader_finds_a_formula(delimiter, separator, formula):
    cell = format_cell(f"text{separator}{formula}")
    file = io.StringIO(newline="")
    csv.writer(file).writerows([["id", cell, cell, "text"], [cell, "5", cell]])
    file.seek(0)

    cells = [cell for row in csv.reader(file, delimiter=delimiter) for cell in row]

    assert not [cell for cell in cells if cell.lstrip().startswith(("=", "+", "-", "@"))]


def test_format_cell_handles_none_bool_and_escaping():
    assert format_cell(None) == ""
    assert format_cell(True) == "yes"
    assert format_cell(False) == "no"
    assert format_cell(" =1+1") == "' =1+1"
    assert format_cell(42) == "42"
