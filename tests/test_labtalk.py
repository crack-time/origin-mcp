"""Unit tests for LabTalk converters, corner-tick checks, and all 17 historical pitfall guards."""

from __future__ import annotations

import pytest

from origin_mcp.labtalk import (
    assert_labtalk_safe,
    build_export_graph_script,
    build_import_table_script,
    build_inspect_graph_script,
    build_list_project_script,
    build_merge_graph_list,
    build_pfit2l_script,
    check_labtalk_safety,
    column_index_to_letter,
    column_letter_to_index,
    compute_physical_offset_y,
    curve_width_to_pt,
    escape_labtalk_string,
    hex_to_labtalk_color,
    hex_to_rgb,
    mm_to_page_units,
    page_units_to_mm,
    pt_to_curve_width,
    sanitize_labtalk_identifier,
    tick_mode_to_bitmask,
    validate_corner_minor_tick,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError

# ---------------------------------------------------------------------------
# Unit & Syntax Converters
# ---------------------------------------------------------------------------


def test_page_unit_mm_roundtrip() -> None:
    # 180 mm in Origin page.unit == 3 (1/600 inch)
    units = mm_to_page_units(180.0, page_unit=3)
    assert units == pytest.approx(180.0 * 600.0 / 25.4)
    assert page_units_to_mm(units, page_unit=3) == pytest.approx(180.0)
    assert page_units_to_mm(2.0, page_unit=0) == pytest.approx(50.8)
    assert page_units_to_mm(5.0, page_unit=1) == pytest.approx(50.0)
    assert page_units_to_mm(33.0, page_unit=4) == pytest.approx(33.0)
    with pytest.raises(ValueError):
        page_units_to_mm(100.0, page_unit=2)


def test_pt_curve_width_conversion() -> None:
    assert pt_to_curve_width(1.05) == 525
    assert pt_to_curve_width(1.50) == 750
    assert curve_width_to_pt(525) == pytest.approx(1.05)
    with pytest.raises(ValueError):
        pt_to_curve_width(0.0)


def test_hex_color_conversion() -> None:
    assert hex_to_rgb("#444444") == (68, 68, 68)
    assert hex_to_rgb("#1A73E8") == (26, 115, 232)
    assert hex_to_labtalk_color("#1A73E8") == "color(26,115,232)"
    with pytest.raises(ValueError):
        hex_to_rgb("#GGGGGG")


def test_tick_mode_bitmask() -> None:
    assert tick_mode_to_bitmask("none", "none") == 0
    assert tick_mode_to_bitmask("in", "in") == 5
    assert tick_mode_to_bitmask("out", "out") == 10
    assert tick_mode_to_bitmask("both", "both") == 15
    assert tick_mode_to_bitmask("out", "none") == 2


def test_column_letter_and_index_conversion() -> None:
    assert column_index_to_letter(1) == "A"
    assert column_index_to_letter(2) == "B"
    assert column_index_to_letter(26) == "Z"
    assert column_index_to_letter(27) == "AA"
    assert column_letter_to_index("A") == 1
    assert column_letter_to_index("AA") == 27


def test_physical_offset_y_across_differing_y_spans() -> None:
    # Panel A: Y [-0.5, 4.5] (span 5.0), H = 33.0 mm, dy = 5.5 mm below bottom
    y_a = compute_physical_offset_y(y_from=-0.5, y_to=4.5, height_mm=33.0, dy_mm=5.5, edge="bottom")
    assert y_a == pytest.approx(-0.5 - 5.0 * (5.5 / 33.0))

    # Panel B: Y [-0.1, 0.7] (span 0.8), H = 33.0 mm, same physical dy = 5.5 mm
    y_b = compute_physical_offset_y(y_from=-0.1, y_to=0.7, height_mm=33.0, dy_mm=5.5, edge="bottom")
    assert y_b == pytest.approx(-0.1 - 0.8 * (5.5 / 33.0))

    # Top edge header placement
    y_top = compute_physical_offset_y(y_from=-0.5, y_to=4.5, height_mm=33.0, dy_mm=3.3, edge="top")
    assert y_top == pytest.approx(4.5 + 5.0 * (3.3 / 33.0))


def test_merge_graph_list_and_escaping() -> None:
    assert build_merge_graph_list(["Graph14", "Graph15", "Graph16"]) == (
        '"Graph14"+char(10)$+"Graph15"+char(10)$+"Graph16"'
    )
    assert escape_labtalk_string('a "b"\nc') == 'a ""b""%(CRLF)c'
    assert sanitize_labtalk_identifier("hdrFe_1") == "hdrFe_1"
    with pytest.raises(OriginMCPError):
        sanitize_labtalk_identifier("1bad-name")


def test_corner_minor_tick_validator_matches_cookbook_examples() -> None:
    # Verified cookbook examples where upper/right corner lands on a minor tick:
    assert validate_corner_minor_tick(
        axis_from=-5, axis_to=5, inc=2, minor_ticks=1
    ).lands_on_minor_tick
    assert validate_corner_minor_tick(
        axis_from=-0.5, axis_to=4.5, inc=1, minor_ticks=1
    ).lands_on_minor_tick
    assert validate_corner_minor_tick(
        axis_from=-0.1, axis_to=0.7, inc=0.2, minor_ticks=1
    ).lands_on_minor_tick
    assert validate_corner_minor_tick(
        axis_from=-1, axis_to=5, inc=2, minor_ticks=1
    ).lands_on_minor_tick

    # Counter-example: [0, 4] with inc=1 lands on a MAJOR tick, not minor.
    major_res = validate_corner_minor_tick(axis_from=0, axis_to=4, inc=1, minor_ticks=1)
    assert major_res.lands_on_minor_tick is False
    assert major_res.lands_on_major_tick is True

    # Off-grid example: [-5, 4.3] with inc=2, minorTicks=1
    off_res = validate_corner_minor_tick(axis_from=-5, axis_to=4.3, inc=2, minor_ticks=1)
    assert off_res.lands_on_minor_tick is False
    assert off_res.lands_on_major_tick is False


# ---------------------------------------------------------------------------
# Explicit Regression Tests for ALL 17 Historical Pitfalls (labtalk-cookbook.md)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pitfall_label", "bad_script", "expected_rule"),
    [
        (
            "Pitfall 1: Linux POSIX path passed to impASC",
            'impASC fname:="/home/crack/data.csv" options.Sparklines:=0;',
            "LT014",
        ),
        (
            "Pitfall 2: impCSV dumps header text into row 1",
            'impCSV fname:="C:\\Temp\\Fe_DOS.csv";',
            "LT010",
        ),
        (
            "Pitfall 4: Single-column wdelrows desynchronizes X and Y",
            "wdelrows irng:=1:1;",
            "LT007",
        ),
        (
            "Pitfall 5: pe_dir output is not captured by type log",
            "pe_dir;",
            "LT006",
        ),
        (
            "Pitfall 6: merge_graph with space-separated graph names",
            'merge_graph option:=specified graphs:="Graph1 Graph2" keep:=1;',
            "LT011",
        ),
        (
            "Pitfall 7: Setting page.width and page.height directly triggers aspect lock",
            "page.width = 4252;\npage.height = 1181;",
            "LT012",
        ),
        (
            "Pitfall 8: pfit2l with numeric margin instead of keyword",
            "pfit2l margin:=2;",
            "LT009",
        ),
        (
            "Pitfall 9a: invalid axis property layer.x.tlen",
            "layer.x.tlen = 3.4;",
            "LT005",
        ),
        (
            "Pitfall 9b: invalid axis property majorTickLen / showAxes / opposite",
            "layer.y.majorTickLen = 3.4;\nlayer.x2.showAxes = 1;\nlayer.y.opposite = 1;",
            "LT005",
        ),
        (
            "Pitfall 10: assigning color(R,G,B) to an int variable",
            "int c = color(68,68,68);",
            "LT004",
        ),
        (
            "Pitfall 11: combining label -a and -n on one line",
            "label -a 0 5 -n hdrFe BCC Fe;",
            "LT003",
        ),
        (
            "Pitfall 12: unguarded label -r inside a multi-layer loop",
            "for (int li = 1; li <= 9; li++) {\n    layer -s $(li);\n    label -r legend;\n}",
            "LT008",
        ),
        (
            "Pitfall 14: combining pfit2l and label positioning in the same script",
            "pfit2l margin:=tight;\nhdrFe.x = 0.0; hdrFe.y = 5.2;",
            "LT013",
        ),
        (
            "Pitfall 15a: C-style array initializer in LabTalk",
            "int a[3] = {1, 2, 3};",
            "LT001",
        ),
        (
            "Pitfall 15b: Python format specifier inside $(...)",
            'type "val=$(x:.2f)";',
            "LT002",
        ),
    ],
)
def test_static_guard_catches_historical_pitfalls(
    pitfall_label: str,
    bad_script: str,
    expected_rule: str,
) -> None:
    issues = check_labtalk_safety(bad_script)
    rule_ids = {i.rule_id for i in issues}
    assert expected_rule in rule_ids, f"{pitfall_label} expected {expected_rule}, got {rule_ids}"

    with pytest.raises(OriginMCPError) as exc_info:
        assert_labtalk_safe(bad_script)
    assert exc_info.value.code == ErrorCode.LABTALK_SYNTAX_ERROR


def test_guarded_label_remove_and_comments_pass_static_guard() -> None:
    safe_script = """
    // Safe comment mentioning impCSV and pe_dir and int a[3] = {1,2,3};
    for (int li = 1; li <= 3; li++) {
        layer -s $(li);
        if (exist(legend)) { label -r legend; }
        layer.x.tickLength = 3.4;
        layer.x.mtickLength = 2.0;
        layer.x.ticks = 10;
        layer.plot = 1;
        set %C -c color(26,115,232);
        set %C -w 525;
    }
    wdelrows irng:=1:$(wks.ncols)[1:1];
    """
    assert check_labtalk_safety(safe_script) == []
    assert_labtalk_safe(safe_script)


def test_all_script_builders_pass_static_guard() -> None:
    scripts = [
        build_list_project_script(),
        build_inspect_graph_script("Graph1"),
        build_import_table_script(
            windows_path=r"C:\Users\crack\AppData\Local\Temp\origin-mcp-staging\a\Fe_DOS.csv",
            folder="/电输运/DOS",
            book_name="FeDOS",
            long_name="Fe_DOS",
        ),
        build_pfit2l_script("Graph1", margin="tight"),
        build_export_graph_script(
            graph_name="Graph1",
            windows_dir=r"C:\Users\crack\AppData\Local\Temp\origin-mcp-staging\out",
            filename_stem="fig1",
            fmt="png",
            width_px=1600,
            dpi=600,
        ),
    ]
    for script in scripts:
        assert check_labtalk_safety(script) == [], f"Unexpected issues for:\n{script}"
