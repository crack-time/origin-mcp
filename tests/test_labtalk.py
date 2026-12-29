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
    sanitize_template_name,
    tick_mode_to_bitmask,
    validate_corner_minor_tick,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError

# ---------------------------------------------------------------------------
# Unit & Syntax Converters
# ---------------------------------------------------------------------------


def test_page_unit_mm_roundtrip() -> None:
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
    y_a = compute_physical_offset_y(y_from=-0.5, y_to=4.5, height_mm=33.0, dy_mm=5.5, edge="bottom")
    assert y_a == pytest.approx(-0.5 - 5.0 * (5.5 / 33.0))

    y_b = compute_physical_offset_y(y_from=-0.1, y_to=0.7, height_mm=33.0, dy_mm=5.5, edge="bottom")
    assert y_b == pytest.approx(-0.1 - 0.8 * (5.5 / 33.0))

    y_top = compute_physical_offset_y(y_from=-0.5, y_to=4.5, height_mm=33.0, dy_mm=3.3, edge="top")
    assert y_top == pytest.approx(4.5 + 5.0 * (3.3 / 33.0))


def test_merge_graph_list_escaping_and_template_validation() -> None:
    assert build_merge_graph_list(["Graph14", "Graph15", "Graph16"]) == (
        '"Graph14"+char(10)$+"Graph15"+char(10)$+"Graph16"'
    )
    assert escape_labtalk_string('a "b"\nc') == 'a ""b""%(CRLF)c'
    assert sanitize_labtalk_identifier("hdrFe_1") == "hdrFe_1"
    with pytest.raises(OriginMCPError):
        sanitize_labtalk_identifier("1bad-name")

    assert sanitize_template_name("origin.otpu") == "origin.otpu"
    with pytest.raises(OriginMCPError):
        sanitize_template_name("origin; save")


def test_corner_minor_tick_validator_and_bounds() -> None:
    """L1 regression: rejects axis_to <= axis_from and reports consistent steps_from_start."""
    r1 = validate_corner_minor_tick(axis_from=-5, axis_to=5, inc=2, minor_ticks=1)
    assert r1.lands_on_minor_tick is True
    assert r1.steps_from_start == pytest.approx(10.0)

    assert validate_corner_minor_tick(
        axis_from=-0.5, axis_to=4.5, inc=1, minor_ticks=1
    ).lands_on_minor_tick
    assert validate_corner_minor_tick(
        axis_from=-0.1, axis_to=0.7, inc=0.2, minor_ticks=1
    ).lands_on_minor_tick
    assert validate_corner_minor_tick(
        axis_from=-1, axis_to=5, inc=2, minor_ticks=1
    ).lands_on_minor_tick

    major_res = validate_corner_minor_tick(axis_from=0, axis_to=4, inc=1, minor_ticks=1)
    assert major_res.lands_on_minor_tick is False
    assert major_res.lands_on_major_tick is True

    off_res = validate_corner_minor_tick(axis_from=-5, axis_to=4.3, inc=2, minor_ticks=1)
    assert off_res.lands_on_minor_tick is False
    assert off_res.lands_on_major_tick is False

    with pytest.raises(ValueError, match="strictly greater"):
        validate_corner_minor_tick(axis_from=5, axis_to=5, inc=1, minor_ticks=1)
    with pytest.raises(ValueError, match="strictly greater"):
        validate_corner_minor_tick(axis_from=5, axis_to=-5, inc=1, minor_ticks=1)


# ---------------------------------------------------------------------------
# Explicit Regression Tests for ALL 17 Historical Pitfalls + M1/C6/H5/H6
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pitfall_label", "bad_script", "expected_rule"),
    [
        (
            "Pitfall 1a: Linux POSIX path passed to impASC",
            'impASC fname:="/home/alice/data.csv" options.Sparklines:=0;',
            "LT014",
        ),
        (
            "Pitfall 1b: Linux POSIX path passed to expASC / impExcel",
            'expASC path:="/tmp/out.csv";',
            "LT014",
        ),
        (
            "Pitfall 2: impCSV dumps header text into row 1",
            'impCSV fname:="C:\\Temp\\Fe_DOS.csv";',
            "LT010",
        ),
        (
            "Pitfall 4a: Single-column wdelrows desynchronizes X and Y",
            "wdelrows irng:=1:1;",
            "LT007",
        ),
        (
            "Pitfall 4b (C6): wdelrows with bracket range or missing skip:=0",
            "wdelrows irng:=1:$(wks.ncols)[1:2];",
            "LT007",
        ),
        (
            "Pitfall 4c (C6): wdelrows missing skip:=0 defaults to alternating deletion",
            "wdelrows irng:=1:$(wks.ncols) method:=del del:=3 start:=1 end:=3;",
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
            "Pitfall 7: Setting page.height triggers aspect-ratio lock",
            "page.height = 1181;",
            "LT012",
        ),
        (
            "Pitfall 8a: pfit2l with numeric margin instead of keyword",
            "pfit2l margin:=2;",
            "LT009",
        ),
        (
            "Pitfall 8b (H6): pfit2l with invalid margin:=page",
            "pfit2l margin:=page;",
            "LT009",
        ),
        (
            "Pitfall 9a: invalid axis property layer.x.tlen",
            "layer.x.tlen = 3.4;",
            "LT005",
        ),
        (
            "Pitfall 9b (H2): non-existent layer.x2.show / majorTickLen / opposite",
            "layer.x2.show = 1;\nlayer.y.majorTickLen = 3.4;\nlayer.y.opposite = 1;",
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
            "Pitfall 12a: unguarded label -r inside a for loop",
            "for (int li = 1; li <= 9; li++) {\n    layer -s $(li);\n    label -r legend;\n}",
            "LT008",
        ),
        (
            "Pitfall 12b (H5): 1-arg exist(legend) without , 16 type code in loop",
            "for (int li = 1; li <= 3; li++) {\n    if (exist(legend)) { label -r legend; }\n}",
            "LT008",
        ),
        (
            "Pitfall 12c (M1): unguarded label -r inside doc -e loop",
            "doc -e L {\n    label -r legend;\n}",
            "LT008",
        ),
        (
            "Pitfall 13 (M1): positioning label before layer.height resize",
            "hdrFe.x = 0.0; hdrFe.y = 5.0;\nlayer.height = 33.0;",
            "LT015",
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


def test_quoted_string_masking_and_multiline_exist_16_pass_guard() -> None:
    """M1 + H5 regression: quoted words don't false-trigger; multi-line exist(x, 16) passes."""
    safe_script = """
    // Safe comment mentioning impCSV and pe_dir and int a[3] = {1,2,3};
    type "do not use impCSV or pe_dir or pfit2l margin:=2";
    note1.text$ = "run pfit2l later";
    for (int li = 1; li <= 3; li++) {
        layer -s $(li);
        if (exist(legend, 16) == 16) {
            label -r legend;
        }
        layer.x.tickLength = 3.4;
        layer.x.mtickLength = 2.0;
        layer.x.ticks = 10;
        layer.plot = 1;
        set %C -c color(26,115,232);
        set %C -w 525;
    }
    wdelrows irng:=1:$(wks.ncols) method:=del del:=2 skip:=0 start:=1 end:=2;
    """
    assert check_labtalk_safety(safe_script) == []
    assert_labtalk_safe(safe_script)


def test_all_script_builders_pass_static_guard_and_avoid_broken_syntax() -> None:
    inspect_script = build_inspect_graph_script("Graph1")
    # C5, C7, C8, N3, N4, live Origin 2027 verified syntax directly.
    assert "doc -e LB" not in inspect_script
    assert "doc -e G" in inspect_script
    assert "%B.type == 0 || %B.type == 2 || %B.type == 3" in inspect_script
    assert "$(%(%B)." not in inspect_script
    assert "%(xof(%C))" not in inspect_script
    assert "%A = xof(%C);" in inspect_script
    assert "range __ry = %C;" in inspect_script
    assert "__ry.GetSize()" in inspect_script
    assert "doc -e DY { __np++; }" in inspect_script
    assert "layer.count" not in inspect_script
    assert 'win -a "' not in inspect_script
    assert "char(31)" not in inspect_script
    assert "<|OMCP|>" in inspect_script

    import_script = build_import_table_script(
        windows_path=r"C:\Users\alice\AppData\Local\Temp\origin-mcp-staging\a\Fe_DOS.csv",
        folder="/电输运/DOS",
        book_name="FeDOS",
        long_name="Fe_DOS",
    )
    assert "%(col($(__ci))" not in import_script
    assert "string __cl$ = wks.col.lname$;" in import_script
    assert 'pe_mkdir folder:="电输运" chk:=1 cd:=1;' in import_script

    scripts = [
        build_list_project_script(),
        inspect_script,
        import_script,
        build_pfit2l_script("Graph1", margin="tight"),
        build_export_graph_script(
            graph_name="Graph1",
            windows_dir=r"C:\Users\alice\AppData\Local\Temp\origin-mcp-staging\out",
            filename_stem="fig1",
            fmt="png",
            width_px=1600,
            dpi=600,
        ),
    ]
    for script in scripts:
        assert check_labtalk_safety(script) == [], f"Unexpected issues for:\n{script}"


def test_unlocked_page_size_and_polar_axis() -> None:
    assert_labtalk_safe("page.kar=0;\npage.width=756;\npage.height=756;\nlayer.y.showaxes=0;")
    assert_labtalk_safe("PAGE.KAR = 0; page.width=756; page.height=756;")
    assert_labtalk_safe("layer.y.showAxes=1;")
    assert [i.rule_id for i in check_labtalk_safety("layer.x.showAxes=0;")] == ["LT005"]


def test_unlocked_dimensions_can_use_property_reads_and_arithmetic() -> None:
    assert_labtalk_safe("page.kar=0; page.width=756; page.height=page.width;")
    assert_labtalk_safe(
        "page.kar=0;\r\npage.width = 7.56e2;\r\npage.height = (page.width /* scale */\r\n"
        " + offset) * .5 - -2;\r\npage.height += 1;"
    )


@pytest.mark.parametrize(
    "statement",
    [
        "page.width=may_switch_page();",
        "page.width=(page.kar=1);",
        "page.width=page.width+offset++;",
        "page.width=$(some_function());",
        "if (flag) win -a Graph2;",
        "win -o Graph2 { page.kar=0; };",
    ],
)
def test_ambiguous_statements_invalidate_an_established_unlock(statement: str) -> None:
    issues = check_labtalk_safety(f"page.kar=0;\n{statement}\npage.height = page.width / 2;")
    assert [(issue.rule_id, issue.line) for issue in issues] == [("LT012", 3)]


@pytest.mark.parametrize(
    "prefix",
    [
        "page.width=756;",
        "page.kar=0; page.kar=1;",
        "page.kar=0; win -a Graph2;",
        'type "page.kar=0;";',
        "// page.kar=0;",
        "if (flag) page.kar=0;",
    ],
)
def test_height_requires_explicit_unlock(prefix: str) -> None:
    issues = check_labtalk_safety(prefix + "\npage.height=756; page.kar=0;")
    assert [(i.rule_id, i.line) for i in issues] == [("LT012", 2)]


@pytest.mark.parametrize(
    "script",
    [
        "page.kar=0; win -o Graph2 { page.height=756; };",
        "if(flag)\npage.kar=0;\npage.height=756;",
    ],
)
def test_height_unlock_must_be_unconditional_and_in_same_context(script: str) -> None:
    assert [issue.rule_id for issue in check_labtalk_safety(script)] == ["LT012"]


@pytest.mark.parametrize(
    "prefix",
    [
        "/* old setup; page.kar=0; page.width=756 */",
        "/* old setup;\npage.kar=0; page.width=756;\n*/",
        "/*;page.kar=0;*/ page.width=756;",
        'type "/* ""; page.kar=0; page.width=756 */";',
        "page.kar=0; /* // */ page.kar=1;",
        'page.kar=0; /* " */ win -a Graph2;',
        "page.kar=0; // /*\npage.kar=1; // */",
        "page.kar=0 /* ; */ + 1;",
        "page.kar=0; page.width=756 /* ; */ page.kar=1;",
        "if(flag) /* ; */\npage.kar=0;",
    ],
)
def test_comments_cannot_forge_page_unlock(prefix: str) -> None:
    issues = check_labtalk_safety(prefix + "\npage.height=756;")
    assert [(i.rule_id, i.line) for i in issues] == [("LT012", prefix.count("\n") + 2)]


def test_page_unlock_with_comments_and_quoted_delimiters() -> None:
    assert_labtalk_safe(
        'type "/* "" //"; /* page.height=1; */ page.kar /* lock */ = 0 /* ; */;\n'
        '/* page.kar=1;\n" // win -a Graph2; */ page.width=756; // page.kar=1;\n'
        "page.height=756;"
    )


@pytest.mark.parametrize(
    ("script", "issue_lines"),
    [
        ('  #!type "test"; page.kar=0;\npage.height=756;', [2]),
        ('#!type "test"; page.height=756;', [1]),
        ("page.kar=0;\n#!page.kar=1;\npage.height=756;", [3]),
        ("page.kar=0;\n#!win -a Graph2; page.height=756;\npage.height=756;", [2, 3]),
        ('if (flag)\n#!type "test";\npage.kar=0;\npage.height=756;', [4]),
        ('#!if (flag)\n#!type "test";\npage.kar=0;\npage.height=756;', [4]),
        ('page.height\n#!type "test";\n=756;', [1]),
        ("page.height\n#! =756;", [1]),
        ("# ignored; page.kar=0; /*\npage.height=756;", [2]),
        ("page.kar=1;\n#!page.kar=0; page.width=756; page.height=page.width;", []),
        ("#!page.kar=0; page.height=page.width;\npage.height=756;", [2]),
        ("#!/*\npage.height=756; // */", [2]),
        ("page.kar=0;\r\n#!/*\r\n#!page.kar=1;\r\n#!*/ page.kar=0;\r\npage.height\r\n=756;", [5]),
        ("page.kar=0;\n#!page.kar=0;\n#!page.height=page.width;\npage.height=756;", []),
        ("page.kar=0;\n#!page.width=756; page.height=756;\npage.height=756;", []),
        ("# ignored; page.height=756;\npage.kar=0;\npage.height=756;", []),
    ],
)
def test_debug_line_page_lock_tracking(script: str, issue_lines: list[int]) -> None:
    assert [(issue.rule_id, issue.line) for issue in check_labtalk_safety(script)] == [
        ("LT012", line) for line in issue_lines
    ]


def test_debug_path_limit_keeps_physical_height_location() -> None:
    script = "page.width=756\n" + "".join(f"#!+{i}\n" for i in range(8))
    script += ";\npage.height /* split\n*/ =756;"
    issues = check_labtalk_safety(script)
    assert [(issue.rule_id, issue.line) for issue in issues] == [("LT012", 11)]
    assert "across debug lines" in issues[0].message


def test_multiline_page_height_reports_the_property_line() -> None:
    issues = check_labtalk_safety(
        'type "ready";\r\npage.height /* a\r\ncomment;\r\n*/ =756; page.height\r\n=757;'
    )
    assert [(issue.rule_id, issue.line, issue.snippet) for issue in issues] == [
        ("LT012", 2, "page.height"),
        ("LT012", 4, "=756; page.height"),
    ]


def test_multiline_page_size_tracking() -> None:
    assert_labtalk_safe("page.kar=0;\npage.width /* width\n*/ =756;\npage.height\n=756;")
    issues = check_labtalk_safety("if (flag)\npage.kar /* lock\n*/ =0;\npage.height\n=756;")
    assert [(issue.rule_id, issue.line) for issue in issues] == [("LT012", 4)]


@pytest.mark.parametrize("escaped_quote", ['""', "%(quote)"])
def test_multiline_quotes_mask_comments_and_statements(escaped_quote: str) -> None:
    label = (
        'label "Wildcard examples\r\n'
        f"#! {escaped_quote} /* ; page.kar=0; page.height=999; }} // {escaped_quote}\r\n"
        'for a directory";'
    )
    assert_labtalk_safe(label)
    issues = check_labtalk_safety(label + "\r\npage.height /* spans\r\nlines */ =756;")
    assert [(issue.rule_id, issue.line, issue.snippet) for issue in issues] == [
        ("LT012", 4, "page.height")
    ]


def test_path_can_end_with_a_backslash_before_the_closing_quote() -> None:
    issues = check_labtalk_safety('path$ = "C:\\example\\";\npage.height=756;')
    assert [(issue.rule_id, issue.line) for issue in issues] == [("LT012", 2)]


@pytest.mark.parametrize(
    "prefix",
    ['string text$ = <[<a"b\n/* ; page.kar=0;>]>;', "int idx = text.Find('\"');"],
)
def test_other_documented_string_delimiters_do_not_hide_page_writes(prefix: str) -> None:
    assert_labtalk_safe(prefix)
    issues = check_labtalk_safety(prefix + "\npage.height=756;")
    assert [(issue.rule_id, issue.line) for issue in issues] == [("LT012", prefix.count("\n") + 2)]
