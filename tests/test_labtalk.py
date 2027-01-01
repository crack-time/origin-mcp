"""Unit tests for LabTalk converters, corner-tick checks, and static safety rules."""

from __future__ import annotations

import pytest

from origin_mcp.labtalk import (
    PLOT_TYPE_IDS,
    assert_labtalk_safe,
    build_curve_style_lines,
    build_export_graph_script,
    build_import_table_script,
    build_inspect_graph_script,
    build_list_project_script,
    build_merge_graph_list,
    build_pfit2l_script,
    build_plot_command,
    check_labtalk_safety,
    column_index_to_letter,
    column_letter_to_index,
    compute_physical_offset_y,
    curve_width_to_pt,
    escape_labtalk_string,
    hex_to_labtalk_color,
    hex_to_rgb,
    line_style_to_code,
    mm_to_page_units,
    normalize_template_name,
    origin_color_to_hex,
    page_units_to_mm,
    plot_kind_to_id,
    pt_to_curve_width,
    sanitize_labtalk_identifier,
    sanitize_template_name,
    tick_mode_to_bitmask,
    validate_corner_minor_tick,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError


def test_labtalk_unit_and_syntax_converters() -> None:
    units = mm_to_page_units(180.0, page_unit=3)
    assert units == pytest.approx(180.0 * 600.0 / 25.4)
    assert page_units_to_mm(units, page_unit=3) == pytest.approx(180.0)
    assert page_units_to_mm(2.0, page_unit=0) == pytest.approx(50.8)
    assert page_units_to_mm(5.0, page_unit=1) == pytest.approx(50.0)
    assert page_units_to_mm(33.0, page_unit=4) == pytest.approx(33.0)
    with pytest.raises(ValueError):
        page_units_to_mm(100.0, page_unit=2)

    assert pt_to_curve_width(1.05) == 525
    assert curve_width_to_pt(525) == pytest.approx(1.05)
    with pytest.raises(ValueError):
        pt_to_curve_width(0.0)

    assert hex_to_rgb("#444444") == (68, 68, 68)
    assert hex_to_labtalk_color("#1A73E8") == "color(26,115,232)"
    with pytest.raises(ValueError):
        hex_to_rgb("#GGGGGG")
    assert origin_color_to_hex(0x010000FF) == "#FF0000"
    assert origin_color_to_hex(0x0100FF00) == "#00FF00"
    assert origin_color_to_hex(0x01FF0000) == "#0000FF"
    assert origin_color_to_hex(28075553) == "#2166AC"
    assert origin_color_to_hex(1) is None
    assert origin_color_to_hex(0x02000000) is None

    assert tick_mode_to_bitmask("none", "none") == 0
    assert tick_mode_to_bitmask("in", "in") == 5
    assert tick_mode_to_bitmask("out", "out") == 10
    assert tick_mode_to_bitmask("both", "both") == 15
    assert tick_mode_to_bitmask("out", "none") == 2

    assert column_index_to_letter(1) == "A"
    assert column_index_to_letter(27) == "AA"
    assert column_letter_to_index("AA") == 27

    assert build_merge_graph_list(["Graph14", "Graph15"]) == '"Graph14"+char(10)$+"Graph15"'
    assert escape_labtalk_string('a "b"\nc') == 'a ""b""%(CRLF)c'
    assert sanitize_labtalk_identifier("hdrFe_1") == "hdrFe_1"
    with pytest.raises(OriginMCPError):
        sanitize_labtalk_identifier("1bad-name")
    assert sanitize_template_name("origin.otpu") == "origin.otpu"
    for suffix in ("", ".otp", ".OTPU"):
        assert normalize_template_name("ScAtTeR" + suffix) == "scatter"
        assert normalize_template_name("Origin" + suffix) == "origin"
        assert normalize_template_name("BOX" + suffix) == "box"
    script = build_import_table_script(windows_path=r"C:\Temp\data.csv", book_name="Ti specimen")
    assert 'page.longname$ = "Ti specimen";' in script
    assert "options.Names.FNameToBk:=0" in script
    assert "chkname:=0" in script
    assert "$(wks.col.type)" in script
    script = build_import_table_script(
        windows_path=r"C:\Temp\data.csv", book_name="LongWorkbookName1234"
    )
    assert 'newbook name:="LongWorkbookN" sheet:=1 option:=lsname chkname:=0;' in script
    assert 'page.longname$ = "LongWorkbookName1234";' in script
    with pytest.raises(OriginMCPError):
        sanitize_template_name("origin; save")


def test_physical_offset_and_corner_minor_tick_math() -> None:
    assert compute_physical_offset_y(
        y_from=-0.5, y_to=4.5, height_mm=33.0, dy_mm=5.5, edge="bottom"
    ) == pytest.approx(-0.5 - 5.0 * (5.5 / 33.0))
    assert compute_physical_offset_y(
        y_from=-0.5, y_to=4.5, height_mm=33.0, dy_mm=3.3, edge="top"
    ) == pytest.approx(4.5 + 5.0 * (3.3 / 33.0))

    r1 = validate_corner_minor_tick(axis_from=-5, axis_to=5, inc=2, minor_ticks=1)
    assert r1.lands_on_minor_tick is True
    assert r1.steps_from_start == pytest.approx(10.0)
    assert validate_corner_minor_tick(
        axis_from=0, axis_to=4, inc=1, minor_ticks=1
    ).lands_on_major_tick
    assert not validate_corner_minor_tick(
        axis_from=-5, axis_to=4.3, inc=2, minor_ticks=1
    ).lands_on_minor_tick
    with pytest.raises(ValueError, match="strictly greater"):
        validate_corner_minor_tick(axis_from=5, axis_to=5, inc=1, minor_ticks=1)


def test_static_guard_rules_and_safe_scripts() -> None:
    cases = [
        ("LT001", "int a[3] = {1, 2, 3};"),
        ("LT002", 'type "val=$(x:.2f)";'),
        ("LT003", "label -a 0 5 -n hdrFe BCC Fe;"),
        ("LT004", "int c = color(68,68,68);"),
        ("LT005", "layer.x.tlen = 3.4;"),
        ("LT006", "pe_dir;"),
        ("LT007", "wdelrows irng:=1:$(wks.ncols) method:=del del:=3 start:=1 end:=3;"),
        ("LT008", "doc -e L {\n    label -r legend;\n}"),
        ("LT009", "pfit2l margin:=page;"),
        ("LT010", 'impCSV fname:="C:\\Temp\\Fe_DOS.csv";'),
        ("LT011", 'merge_graph option:=specified graphs:="Graph1 Graph2" keep:=1;'),
        ("LT012", "page.height = 1181;"),
        ("LT013", "pfit2l margin:=tight;\nhdrFe.x = 0.0; hdrFe.y = 5.2;"),
        ("LT014", 'impASC fname:="/home/alice/data.csv" options.Sparklines:=0;'),
        ("LT015", "hdrFe.x = 0.0; hdrFe.y = 5.0;\nlayer.height = 33.0;"),
    ]
    for expected_rule, bad_script in cases:
        rule_ids = {i.rule_id for i in check_labtalk_safety(bad_script)}
        assert expected_rule in rule_ids, (
            f"Expected {expected_rule} for {bad_script!r}, got {rule_ids}"
        )
        with pytest.raises(OriginMCPError) as exc_info:
            assert_labtalk_safe(bad_script)
        assert exc_info.value.code == ErrorCode.LABTALK_SYNTAX_ERROR

    safe_script = """
    // Safe comment mentioning impCSV and pe_dir and int a[3] = {1,2,3};
    type "do not use impCSV or pe_dir or pfit2l margin:=2";
    for (int li = 1; li <= 3; li++) {
        layer -s $(li);
        if (exist(legend, 16) == 16) { label -r legend; }
        layer.x.tickLength = 3.4;
        set %C -c color(26,115,232);
    }
    wdelrows irng:=1:$(wks.ncols) method:=del del:=2 skip:=0 start:=1 end:=2;
    """
    assert check_labtalk_safety(safe_script) == []
    assert_labtalk_safe(safe_script)


def test_all_script_builders_pass_static_guard() -> None:
    scripts = [
        build_list_project_script(),
        build_inspect_graph_script("Graph1"),
        build_import_table_script(
            windows_path=r"C:\Users\alice\AppData\Local\Temp\origin-mcp-staging\a\Fe_DOS.csv",
            folder="/电输运/DOS",
            book_name="FeDOS",
            long_name="Fe_DOS",
        ),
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


def test_lt012_page_height_unlock_and_invalidation() -> None:
    for ok_script in (
        "page.kar=0;\npage.width=756;\npage.height=756;\nlayer.y.showaxes=0;",
        "page.kar=0; page.width=756; page.height=page.width;",
        "page.kar=0;\npage.width /* width\n*/ =756;\npage.height\n=756;",
    ):
        assert_labtalk_safe(ok_script)

    assert [i.rule_id for i in check_labtalk_safety("layer.x.showAxes=0;")] == ["LT005"]

    invalidations = [
        ("page.kar=0;\npage.width=may_switch_page();\npage.height = page.width / 2;", 3),
        ("page.kar=0;\npage.width=(page.kar=1);\npage.height = page.width / 2;", 3),
        ("page.kar=0;\npage.width=$(some_function());\npage.height = page.width / 2;", 3),
        ("page.kar=0;\nwin -o Graph2 { page.kar=0; };\npage.height = page.width / 2;", 3),
        ("page.width=756;\npage.height=756; page.kar=0;", 2),
        ("page.kar=0; page.kar=1;\npage.height=756;", 2),
        ("page.kar=0; win -a Graph2;\npage.height=756;", 2),
        ("if (flag)\npage.kar /* lock\n*/ =0;\npage.height\n=756;", 4),
    ]
    for script, expected_line in invalidations:
        assert [(i.rule_id, i.line) for i in check_labtalk_safety(script)] == [
            ("LT012", expected_line)
        ]


def test_lt012_comment_quote_and_debug_line_masking() -> None:
    assert_labtalk_safe(
        'type "/* "" //"; /* page.height=1; */ page.kar /* lock */ = 0 /* ; */;\n'
        '/* page.kar=1;\n" // win -a Graph2; */ page.width=756; // page.kar=1;\n'
        "page.height=756;"
    )

    comment_forgeries = [
        "/* old setup;\npage.kar=0; page.width=756;\n*/\npage.height=756;",
        'type "/* ""; page.kar=0; page.width=756 */";\npage.height=756;',
        "page.kar=0; /* // */ page.kar=1;\npage.height=756;",
        'page.kar=0; /* " */ win -a Graph2;\npage.height=756;',
    ]
    for script in comment_forgeries:
        assert [(i.rule_id, i.line) for i in check_labtalk_safety(script)] == [
            ("LT012", script.count("\n") + 1)
        ]

    # Quote delimiters including trailing backslash, <[<...>]>, and multiline "" / %(quote)
    for prefix in (
        'path$ = "C:\\example\\";',
        'string text$ = <[<a"b\n/* ; page.kar=0;>]>;',
        "int idx = text.Find('\"');",
        'label "Line1\r\n#! "" /* ; page.kar=0; page.height=999; }} // ""\r\nLine2";',
        'label "Line1\r\n#! %(quote) /* ; page.kar=0; page.height=999; }} // %(quote)\r\nLine2";',
    ):
        assert_labtalk_safe(prefix)
        assert [
            (i.rule_id, i.line) for i in check_labtalk_safety(prefix + "\npage.height=756;")
        ] == [("LT012", prefix.count("\n") + 2)]

    # Representative #! debug-line tracking
    debug_cases = [
        ('  #!type "test"; page.kar=0;\npage.height=756;', [2]),
        ("page.kar=0;\n#!page.kar=1;\npage.height=756;", [3]),
        ("page.kar=0;\n#!win -a Graph2; page.height=756;\npage.height=756;", [2, 3]),
        ("page.kar=1;\n#!page.kar=0; page.width=756; page.height=page.width;", []),
        ("#!/*\npage.height=756; // */", [2]),
    ]
    for script, issue_lines in debug_cases:
        assert [(i.rule_id, i.line) for i in check_labtalk_safety(script)] == [
            ("LT012", line) for line in issue_lines
        ]

    # Multi-line property line reporting
    issues = check_labtalk_safety(
        'type "ready";\r\npage.height /* a\r\ncomment;\r\n*/ =756; page.height\r\n=757;'
    )
    assert [(i.rule_id, i.line) for i in issues] == [("LT012", 2), ("LT012", 4)]


def test_lt016_lt017_guards_and_inspect_cmap_gate() -> None:
    for bad in (
        "[BookA]1!col($(cc))[$(rr)] = [BookB]1!col($(cc))[$(rr)];",
        "[Src]Sheet1!col(1)[2] = [Dst]Sheet2!col(3)[4];",
        '[BookA]"Sheet 1"!col(1)[1] = [BookB]1!col(2)[1];',
    ):
        assert {i.rule_id for i in check_labtalk_safety(bad)} == {"LT016"}

    for bad in (
        "layer -e VM3;",
        "layer -e 2",
        "layer -e PlotName;",
        'layer -e "VM3";',
        "layer -e $(pi);",
        "layer -e %(__vm);",
        "layer -e %C_other;",
        "{layer -e 1;",
    ):
        assert {i.rule_id for i in check_labtalk_safety(bad)} == {"LT017"}, bad

    assert [i.rule_id for i in check_labtalk_safety("layer -e 1; layer -e 2;")] == [
        "LT017",
        "LT017",
    ]

    for ok in (
        "[BookA]1!col(1)[1] = [BookA]1!col(2)[1];",
        "[booka]1!col(1)[1] = [BookA]2!col(2)[1];",
        "range rsrc = [BookB]1!$(cc); range rdst = [BookA]1!$(cc); rdst = rsrc;",
        "[BookA]1!col(1)[1] == [BookB]1!col(1)[1];",
        "layer -e %C;",
        "layer.plot = 2; layer -e %c;",
        "{layer -e %C}",
        "layer -e;",
        "layer -s 1;",
        '// [BookA]1!col(1)[1] = [BookB]1!col(1)[1]; layer -e VM3;\ntype "layer -e VM3;";',
    ):
        assert check_labtalk_safety(ok) == [], f"Unexpected guard failure for: {ok!r}"

    inspect_script = build_inspect_graph_script("Graph1")
    assert "if (__has_cmap == 1)" in inspect_script
    assert "__pt == 105" in inspect_script and "__pt == 243" in inspect_script
    assert "__pt == 103" not in inspect_script
    assert "layer.cmap.palette$" in inspect_script
    assert "LABELMETA" in inspect_script
    assert "LABELTEXT_BEGIN" in inspect_script
    assert "type __lbt$;" in inspect_script


def test_structured_plot_kind_commands_and_bar_column_switches() -> None:
    expected_ids = {
        "line": 200,
        "scatter": 201,
        "line_symbol": 202,
        "column": 203,
        "area": 204,
        "box": 206,
        "bar": 215,
        "histogram": 219,
        "polar_bar": 230,
    }
    assert expected_ids == PLOT_TYPE_IDS
    for kind, pid in expected_ids.items():
        assert plot_kind_to_id(kind) == pid  # type: ignore[arg-type]

    assert line_style_to_code("solid") == 0
    assert line_style_to_code("dash") == 1
    assert line_style_to_code("dot") == 2
    assert line_style_to_code("dash_dot") == 3
    assert line_style_to_code("dash_dot_dot") == 4
    assert line_style_to_code("short_dash") == 5

    # Explicit X/Y binding for XY and polar_bar; single-column iy for univariate histogram/box.
    assert (
        build_plot_command(book_short_name="Data1", x_col="A", y_col="B", plot_kind="bar")
        == "plotxy iy:=[Data1]1!(A,B) plot:=215 ogl:=[%(__gn$)]1! legend:=0;"
    )
    assert (
        build_plot_command(book_short_name="Rose1", x_col="A", y_col="B", plot_kind="polar_bar")
        == "plotxy iy:=[Rose1]1!(A,B) plot:=230 ogl:=[%(__gn$)]1! legend:=0;"
    )
    assert (
        build_plot_command(book_short_name="Stats1", x_col="A", y_col="B", plot_kind="histogram")
        == "plotxy iy:=[Stats1]1!B plot:=219 ogl:=[%(__gn$)]1! legend:=0;"
    )
    assert (
        build_plot_command(book_short_name="Stats1", x_col="A", y_col="C", plot_kind="box")
        == "plotxy iy:=[Stats1]1!C plot:=206 ogl:=[%(__gn$)]1! legend:=0;"
    )

    # Verify Origin's documented bar/column styling switches (-c, -pfb, -pbc, -w, -d, -vg, -z).
    lines = build_curve_style_lines(
        plot_index=2,
        color_hex="#1A73E8",
        fill_color_hex="#4C8EDA",
        border_color_hex="#112233",
        width_pt=1.2,
        line_style="dash",
        bar_gap_pct=20.0,
        symbol_size_pt=6.0,
    )
    assert lines == [
        "layer.plot = 2;",
        "set %C -c color(26,115,232);",
        "set %C -pfb color(76,142,218);",
        "set %C -pbc color(17,34,51);",
        "set %C -w 600;",
        "set %C -d 1;",
        "set %C -vg 20;",
        "set %C -z 6;",
    ]
    assert build_curve_style_lines(plot_index=1) == []
    nonfinite = (float("nan"), float("inf"), float("-inf"))
    for value in (100.0, *nonfinite):
        with pytest.raises(ValueError, match="bar_gap_pct"):
            build_curve_style_lines(plot_index=1, bar_gap_pct=value)
    for value in (0.0, *nonfinite):
        with pytest.raises(ValueError, match="symbol_size_pt"):
            build_curve_style_lines(plot_index=1, symbol_size_pt=value)
    for value in nonfinite:
        with pytest.raises(ValueError, match=r"Curve line width.*finite"):
            build_curve_style_lines(plot_index=1, width_pt=value)
