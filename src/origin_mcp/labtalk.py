"""Pure, deterministic LabTalk converters, pre-flight static syntax guard, and script builders.

Zero runtime side effects: 100% offline unit-testable.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from origin_mcp.protocol import ErrorCode, OriginMCPError

SENTINEL = "__OMCP__"

TickDirection = Literal["none", "in", "out", "both"]

_HEX_COLOR_RE = re.compile(r"^#?(?P<hex>[0-9A-Fa-f]{6})$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COL_LETTER_RE = re.compile(r"^[A-Za-z]+$")

# Static guard regexes targeting verified Origin 2027 LabTalk failure modes.
_C_ARRAY_INIT_RE = re.compile(
    r"\b(?:int|double|float|string)\s+[A-Za-z_]\w*\s*\[\s*\d*\s*\]\s*=\s*\{",
    re.IGNORECASE,
)
_PY_FMT_SPEC_RE = re.compile(r"\$\([^)]*:[0-9.#+\-]*[a-zA-Z%]\)")
_LABEL_A_N_COLLISION_RE = re.compile(
    r"\blabel\b[^\n;]*\s-a\b[^\n;]*\s-n\b|\blabel\b[^\n;]*\s-n\b[^\n;]*\s-a\b",
    re.IGNORECASE,
)
_INT_COLOR_ASSIGN_RE = re.compile(
    r"\b(?:int|double|long)\s+[A-Za-z_]\w*\s*=\s*color\s*\(",
    re.IGNORECASE,
)
_INVALID_AXIS_PROP_RE = re.compile(
    r"\blayer\d*\.(?:x|y|x2|y2|z)\.(?:tlen|majorTickLen|minorTickLen|showAxes|opposite)\b",
    re.IGNORECASE,
)
_PE_DIR_RE = re.compile(r"(?:^|[;\s])pe_dir\b", re.IGNORECASE)
_WDELROWS_SINGLE_COL_RE = re.compile(
    r"\bwdelrows\b[^\n;]*\birng\s*:=\s*(?:col\([^)]+\)\[\d+:\d+\]|\d+:\d+)\b",
    re.IGNORECASE,
)
_PFIT2L_NUMERIC_MARGIN_RE = re.compile(
    r"\bpfit2l\b[^\n;]*\bmargin\s*:=\s*[+-]?\d+(?:\.\d+)?\b",
    re.IGNORECASE,
)
_IMPCSV_RE = re.compile(r"(?:^|[;\s])impCSV\b", re.IGNORECASE)
_MERGE_GRAPH_SPACE_GRAPHS_RE = re.compile(
    r'\bmerge_graph\b[^\n;]*\bgraphs\s*:=\s*"[^"\n]+\s+[^"\n]+"',
    re.IGNORECASE,
)
_PAGE_WIDTH_SET_RE = re.compile(r"\bpage\.width\s*=", re.IGNORECASE)
_PAGE_HEIGHT_SET_RE = re.compile(r"\bpage\.height\s*=", re.IGNORECASE)
_PFIT2L_CMD_RE = re.compile(r"(?:^|[;\s])pfit2l\b", re.IGNORECASE)
_LABEL_POS_RE = re.compile(r"\b[A-Za-z_]\w*\.(?:x|y)\s*=|\blabel\s+-s\b", re.IGNORECASE)
_LINUX_PATH_CMD_RE = re.compile(
    r'\b(?:impASC|impCSV|expGraph|save|open)\b[^\n;]*"/(?:home|mnt|tmp|var|etc|usr)/',
    re.IGNORECASE,
)
_LOOP_OPEN_RE = re.compile(r"\b(?:for|loop|repeat)\s*\(", re.IGNORECASE)
_LABEL_REMOVE_RE = re.compile(r"\blabel\s+-r\s+([A-Za-z_]\w*)", re.IGNORECASE)
_EXIST_GUARD_RE = re.compile(r"\bexist\s*\(", re.IGNORECASE)


class LabTalkLintIssue(BaseModel):
    """Single pre-flight static syntax issue detected before running LabTalk."""

    model_config = ConfigDict(extra="forbid")

    rule_id: str
    line: int = Field(ge=1)
    message: str
    snippet: str
    fix_hint: str


class CornerTickCheckResult(BaseModel):
    """Result of checking whether an axis endpoint lands on a minor tick."""

    model_config = ConfigDict(extra="forbid")

    axis_from: float
    axis_to: float
    inc: float
    minor_ticks: int
    lands_on_minor_tick: bool
    lands_on_major_tick: bool
    minor_step: float
    steps_from_start: float
    message: str


# ---------------------------------------------------------------------------
# Unit & Syntax Converters
# ---------------------------------------------------------------------------


def page_units_to_mm(value: float, page_unit: int = 3) -> float:
    """Convert Origin ``page.width`` / ``page.height`` to millimeters.

    Origin ``page.unit`` codes:
    - 0: inch
    - 1: cm
    - 2: pixel (not physical; unsupported here)
    - 3: 1/600 inch (default in Origin 2026/2027)
    - 4: mm
    """
    if page_unit == 3:
        return value * 25.4 / 600.0
    if page_unit == 0:
        return value * 25.4
    if page_unit == 1:
        return value * 10.0
    if page_unit == 4:
        return float(value)
    raise ValueError(f"Unsupported Origin page.unit code: {page_unit}")


def mm_to_page_units(mm: float, page_unit: int = 3) -> float:
    """Convert millimeters to Origin page units (default ``page.unit == 3``, 1/600 inch)."""
    if page_unit == 3:
        return mm * 600.0 / 25.4
    if page_unit == 0:
        return mm / 25.4
    if page_unit == 1:
        return mm / 10.0
    if page_unit == 4:
        return float(mm)
    raise ValueError(f"Unsupported Origin page.unit code: {page_unit}")


def pt_to_curve_width(pt: float) -> int:
    """Convert curve width in points to Origin ``set %C -w`` units (1/500 pt)."""
    if pt <= 0:
        raise ValueError(f"Curve line width must be positive, got {pt} pt.")
    return round(pt * 500.0)


def curve_width_to_pt(width_units: int) -> float:
    """Convert Origin ``set %C -w`` units (1/500 pt) back to points."""
    return width_units / 500.0


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    """Parse ``#RRGGBB`` (or ``RRGGBB``) into an ``(R, G, B)`` tuple in 0..255."""
    match = _HEX_COLOR_RE.match(hex_color.strip())
    if match is None:
        raise ValueError(f"Invalid hex RGB color '{hex_color}'; expected '#RRGGBB'.")
    digits = match.group("hex")
    return int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)


def hex_to_labtalk_color(hex_color: str) -> str:
    """Convert ``#RRGGBB`` into an inline LabTalk ``color(R,G,B)`` expression."""
    r, g, b = hex_to_rgb(hex_color)
    return f"color({r},{g},{b})"


def tick_mode_to_bitmask(major: TickDirection = "out", minor: TickDirection = "out") -> int:
    """Convert human-readable major/minor tick directions to Origin's ``ticks`` bitmask.

    Origin bitmask:
    - 1 = major inward, 2 = major outward (3 = major both)
    - 4 = minor inward, 8 = minor outward (12 = minor both)
    Examples: none/none -> 0, in/in -> 5, out/out -> 10, both/both -> 15.
    """
    major_map: dict[TickDirection, int] = {"none": 0, "in": 1, "out": 2, "both": 3}
    minor_map: dict[TickDirection, int] = {"none": 0, "in": 4, "out": 8, "both": 12}
    return major_map[major] + minor_map[minor]


def escape_labtalk_string(text: str) -> str:
    """Escape a string for safe embedding inside LabTalk double quotes ``"..."``."""
    return (
        text.replace("\r\n", "\n").replace("\r", "\n").replace('"', '""').replace("\n", "%(CRLF)")
    )


def sanitize_labtalk_identifier(name: str, *, field_name: str = "identifier") -> str:
    """Validate a strict LabTalk object/label identifier (alphanumeric + underscore)."""
    if not _SAFE_IDENT_RE.match(name):
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Invalid LabTalk {field_name} '{name}': must match [A-Za-z_][A-Za-z0-9_]*.",
            details={field_name: name},
        )
    return name


def build_merge_graph_list(graph_names: Sequence[str]) -> str:
    """Build Origin's ``+char(10)$+``-delimited ``merge_graph`` graph list expression."""
    cleaned = [g.strip() for g in graph_names if g.strip()]
    if len(cleaned) < 2:
        raise ValueError("merge_graph requires at least 2 non-empty graph names.")
    for name in cleaned:
        if any(ch in name for ch in ('"', "\n", "\r", ";")):
            raise ValueError(f"Illegal character in graph name '{name}'.")
    return "+char(10)$+".join(f'"{name}"' for name in cleaned)


def compute_physical_offset_y(
    *,
    y_from: float,
    y_to: float,
    height_mm: float,
    dy_mm: float,
    edge: Literal["bottom", "top"] = "bottom",
) -> float:
    """Convert a physical vertical offset ``dy_mm`` outside a layer box to data-coord ``label.y``.

    For ``edge="bottom"`` (e.g., X-axis title placed ``dy_mm`` below the bottom spine):
        ``label_y = y_from - (y_to - y_from) * (dy_mm / height_mm)``
    For ``edge="top"`` (e.g., panel header placed ``dy_mm`` above the top spine):
        ``label_y = y_to + (y_to - y_from) * (dy_mm / height_mm)``
    """
    if height_mm <= 0:
        raise ValueError(f"Layer height_mm must be positive, got {height_mm}.")
    yspan = y_to - y_from
    if yspan == 0:
        raise ValueError("y_to and y_from must differ to compute data-coordinate offset.")
    delta = yspan * (dy_mm / height_mm)
    return (y_from - delta) if edge == "bottom" else (y_to + delta)


def column_index_to_letter(index: int) -> str:
    """Convert 1-based worksheet column index to Origin column letter (1->A, 2->B, 27->AA)."""
    if index < 1:
        raise ValueError(f"Column index must be >= 1, got {index}.")
    letters: list[str] = []
    n = index
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def column_letter_to_index(letter: str) -> int:
    """Convert Origin column letter (A, B, ..., AA) to 1-based integer index."""
    cleaned = letter.strip().upper()
    if not _COL_LETTER_RE.match(cleaned):
        raise ValueError(f"Invalid column letter '{letter}'.")
    acc = 0
    for ch in cleaned:
        acc = acc * 26 + (ord(ch) - ord("A") + 1)
    return acc


def validate_corner_minor_tick(
    *,
    axis_from: float,
    axis_to: float,
    inc: float,
    minor_ticks: int = 1,
    tol: float = 1e-6,
) -> CornerTickCheckResult:
    """Check whether ``axis_to`` lands cleanly on a minor tick (not a major tick or off-grid).

    With ``minor_ticks = m`` (e.g. ``m = 1`` for alternating major/minor), each major interval
    ``inc`` is divided into ``m + 1`` sub-intervals of size ``minor_step = inc / (m + 1)``.
    An endpoint ``axis_to`` lands on a minor tick when ``(axis_to - axis_from) / minor_step``
    is an integer that is NOT a multiple of ``m + 1``.
    """
    if inc <= 0:
        raise ValueError(f"Axis increment must be positive, got {inc}.")
    if minor_ticks < 0:
        raise ValueError(f"minor_ticks must be >= 0, got {minor_ticks}.")

    subdivisions = minor_ticks + 1
    minor_step = inc / subdivisions
    span = axis_to - axis_from
    steps = span / minor_step
    nearest = round(steps)
    on_grid = math.isclose(steps, nearest, rel_tol=0.0, abs_tol=tol)

    if minor_ticks == 0:
        on_major = on_grid
        return CornerTickCheckResult(
            axis_from=axis_from,
            axis_to=axis_to,
            inc=inc,
            minor_ticks=minor_ticks,
            lands_on_minor_tick=False,
            lands_on_major_tick=on_major,
            minor_step=minor_step,
            steps_from_start=steps,
            message="minor_ticks=0 has no minor ticks; endpoint cannot land on a minor tick.",
        )

    # Note: in Origin, major ticks start at axis_from (or 0 if aligned; here we measure
    # relative to axis_from, which matches Origin's default scale origin when from is a
    # minor-tick offset like [-0.5, 4.5] with inc=1 -> steps=10 -> wait!).
    # Wait: let's handle BOTH symmetric/zero-anchored ticks (like [-5, 5] inc=2, [-0.5, 4.5] inc=1,
    # [-0.1, 0.7] inc=0.2, [-1, 5] inc=2) cleanly!
    # In Origin, major ticks sit at multiples of `inc` anchored at 0 when 0 is within/aligned
    # (e.g. for [-0.5, 4.5] with inc=1, major ticks are 0, 1, 2, 3, 4 and minor ticks are
    # -0.5, 0.5, 1.5, 2.5, 3.5, 4.5; for [-5, 5] with inc=2, major ticks are -4, -2, 0, 2, 4
    # and minor ticks are -5, -3, -1, 1, 3, 5; for [-0.1, 0.7] with inc=0.2, major ticks are
    # 0.0, 0.2, 0.4, 0.6 and minor ticks are -0.1, 0.1, 0.3, 0.5, 0.7!).
    # Therefore `axis_to` is evaluated against the global `inc` grid (`axis_to / minor_step`).
    zero_steps = axis_to / minor_step
    zero_nearest = round(zero_steps)
    zero_on_grid = math.isclose(zero_steps, zero_nearest, rel_tol=0.0, abs_tol=tol)
    on_major = zero_on_grid and (zero_nearest % subdivisions == 0)
    on_minor = zero_on_grid and (zero_nearest % subdivisions != 0)

    if on_minor:
        msg = (
            f"Endpoint {axis_to} lands cleanly on a minor tick "
            f"(inc={inc}, minorTicks={minor_ticks}, step={minor_step:g})."
        )
    elif on_major:
        msg = (
            f"Endpoint {axis_to} lands on a major tick instead of a minor tick "
            f"(inc={inc}, minorTicks={minor_ticks})."
        )
    else:
        msg = (
            f"Endpoint {axis_to} is off the tick grid "
            f"(inc={inc}, minorTicks={minor_ticks}, minor_step={minor_step:g})."
        )

    return CornerTickCheckResult(
        axis_from=axis_from,
        axis_to=axis_to,
        inc=inc,
        minor_ticks=minor_ticks,
        lands_on_minor_tick=on_minor,
        lands_on_major_tick=on_major,
        minor_step=minor_step,
        steps_from_start=zero_steps,
        message=msg,
    )


# ---------------------------------------------------------------------------
# Pre-flight Static Syntax Guard
# ---------------------------------------------------------------------------


def _strip_line_comment(line: str) -> str:
    """Strip LabTalk ``//`` comments while ignoring ``//`` inside double-quoted strings."""
    in_quotes = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes and ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
            return line[:i]
        i += 1
    return line


def check_labtalk_safety(script: str) -> list[LabTalkLintIssue]:
    """Inspect a LabTalk script for known Origin 2027 syntax traps and silent-failure pitfalls."""
    issues: list[LabTalkLintIssue] = []
    lines = script.splitlines()

    brace_loop_depth = 0
    pending_loop_body = False
    has_page_width_set = False
    has_page_height_set = False
    page_height_line = 1
    pfit2l_lines: list[int] = []
    label_pos_lines: list[int] = []

    for lineno, raw_line in enumerate(lines, start=1):
        code = _strip_line_comment(raw_line).strip()
        if not code:
            continue

        if _C_ARRAY_INIT_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT001",
                    line=lineno,
                    message="C-style array initializer is invalid in LabTalk.",
                    snippet=code,
                    fix_hint="Use explicit scalar assignments or a LabTalk `dataset` instead.",
                )
            )

        if _PY_FMT_SPEC_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT002",
                    line=lineno,
                    message="Python format specifier inside $(...) is invalid in LabTalk.",
                    snippet=code,
                    fix_hint="Use plain `$(var)` or LabTalk `$(var, .2)` numeric formatting.",
                )
            )

        if _LABEL_A_N_COLLISION_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT003",
                    line=lineno,
                    message="Combining `label -a` and `-n` on one line renders literal `-n name`.",
                    snippet=code,
                    fix_hint=(
                        "Create with `label -s -n <name> <text>;` first, then set "
                        "`<name>.attach = 2; <name>.x = ...; <name>.y = ...;`."
                    ),
                )
            )

        if _INT_COLOR_ASSIGN_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT004",
                    line=lineno,
                    message=(
                        "Assigning `color(R,G,B)` to an `int`/`double` variable fails in LabTalk."
                    ),
                    snippet=code,
                    fix_hint="Pass `color(R,G,B)` directly inline: `set %C -c color(R,G,B);`.",
                )
            )

        if _INVALID_AXIS_PROP_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT005",
                    line=lineno,
                    message=(
                        "Invalid LabTalk axis property "
                        "(`tlen`, `majorTickLen`, `showAxes`, or `opposite`)."
                    ),
                    snippet=code,
                    fix_hint="Use `tickLength`, `mtickLength`, `ticks` (0/5/10), and `showLabels`.",
                )
            )

        if _PE_DIR_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT006",
                    line=lineno,
                    message="`pe_dir` writes to Script Window and is not captured by `type` logs.",
                    snippet=code,
                    fix_hint=(
                        "Enumerate via `doc -e P { pe_path ...; type ...; }` "
                        "or `origin_list_project`."
                    ),
                )
            )

        if _WDELROWS_SINGLE_COL_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT007",
                    line=lineno,
                    message="Single-column `wdelrows` desynchronizes X and Y columns.",
                    snippet=code,
                    fix_hint=(
                        "Delete across all columns (`irng:=1:$(wks.ncols)[r1:r2]`) "
                        "or use `origin_edit_worksheet`."
                    ),
                )
            )

        if _PFIT2L_NUMERIC_MARGIN_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT009",
                    line=lineno,
                    message="`pfit2l margin:=<number>` fails; `margin` requires a keyword.",
                    snippet=code,
                    fix_hint="Use `pfit2l margin:=tight;` (or `page` / `border`).",
                )
            )

        if _IMPCSV_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT010",
                    line=lineno,
                    message="`impCSV` leaves header text in row 1 instead of Long Names.",
                    snippet=code,
                    fix_hint=(
                        'Use `impASC fname:="..." options.Sparklines:=0;` or `origin_import_table`.'
                    ),
                )
            )

        if _MERGE_GRAPH_SPACE_GRAPHS_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT011",
                    line=lineno,
                    message="`merge_graph` requires newline-delimited graph names, not spaces.",
                    snippet=code,
                    fix_hint=(
                        'Join names with `+char(10)$+`, e.g. `graphs:="Graph1"+char(10)$+"Graph2"`.'
                    ),
                )
            )

        if _LINUX_PATH_CMD_RE.search(code):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT014",
                    line=lineno,
                    message="Linux POSIX path passed to Windows Origin file command.",
                    snippet=code,
                    fix_hint="Stage the file to Windows Temp and pass a `C:\\...` Windows path.",
                )
            )

        if _PAGE_WIDTH_SET_RE.search(code):
            has_page_width_set = True
        if _PAGE_HEIGHT_SET_RE.search(code):
            has_page_height_set = True
            page_height_line = lineno

        if _PFIT2L_CMD_RE.search(code):
            pfit2l_lines.append(lineno)
        if _LABEL_POS_RE.search(code):
            label_pos_lines.append(lineno)

        # Track loop blocks to detect unguarded `label -r <name>` inside loops (LT008).
        opens_loop = bool(_LOOP_OPEN_RE.search(code))
        open_braces = code.count("{")
        close_braces = code.count("}")

        in_loop_here = brace_loop_depth > 0 or pending_loop_body or opens_loop
        if in_loop_here:
            rem_match = _LABEL_REMOVE_RE.search(code)
            if rem_match and not _EXIST_GUARD_RE.search(code):
                issues.append(
                    LabTalkLintIssue(
                        rule_id="LT008",
                        line=lineno,
                        message=(
                            f"Unguarded `label -r {rem_match.group(1)}` inside a loop aborts "
                            "the entire script if any layer lacks that text object."
                        ),
                        snippet=code,
                        fix_hint=(
                            f"Guard with `if (exist({rem_match.group(1)})) "
                            f"{{ label -r {rem_match.group(1)}; }}` "
                            "or remove only on known layers."
                        ),
                    )
                )

        if opens_loop:
            if open_braces > close_braces:
                brace_loop_depth += open_braces - close_braces
                pending_loop_body = False
            elif open_braces == 0 and ";" not in code[code.find(")") :]:
                pending_loop_body = True
        elif pending_loop_body:
            if open_braces > 0:
                brace_loop_depth += open_braces - close_braces
                pending_loop_body = False
            else:
                pending_loop_body = False
        elif brace_loop_depth > 0:
            brace_loop_depth = max(0, brace_loop_depth + open_braces - close_braces)

    if has_page_width_set and has_page_height_set:
        issues.append(
            LabTalkLintIssue(
                rule_id="LT012",
                line=page_height_line,
                message=(
                    "Setting both `page.width` and `page.height` directly "
                    "triggers aspect-ratio lock corruption."
                ),
                snippet="page.width = ...; page.height = ...;",
                fix_hint=(
                    "Set layer geometries in mm (`layer.unit = 4`) and run `pfit2l margin:=tight;`."
                ),
            )
        )

    if pfit2l_lines and label_pos_lines:
        issues.append(
            LabTalkLintIssue(
                rule_id="LT013",
                line=pfit2l_lines[0],
                message=(
                    "Combining `pfit2l` and label creation/positioning in one LabTalk round-trip "
                    "causes progressive rightward label drift on multi-layer graphs."
                ),
                snippet="pfit2l ... + label positioning in same script",
                fix_hint=(
                    "Run `pfit2l margin:=tight;` in its own dedicated bridge round-trip first, "
                    "then place and verify labels in a separate round-trip "
                    "(or use `origin_place_labels`)."
                ),
            )
        )

    return issues


def assert_labtalk_safe(script: str) -> None:
    """Raise ``OriginMCPError(LABTALK_SYNTAX_ERROR)`` if *script* fails static safety checks."""
    issues = check_labtalk_safety(script)
    if issues:
        summary = "; ".join(f"[{issue.rule_id} L{issue.line}] {issue.message}" for issue in issues)
        raise OriginMCPError(
            ErrorCode.LABTALK_SYNTAX_ERROR,
            f"LabTalk pre-flight static guard rejected script ({len(issues)} issue(s)): {summary}",
            details={"issues": [issue.model_dump(mode="json") for issue in issues]},
            hint=(
                "Fix the reported LabTalk issues, "
                "or pass allow_unsafe=True only if intentionally overriding."
            ),
        )


# ---------------------------------------------------------------------------
# Deterministic LabTalk Script Builders
# ---------------------------------------------------------------------------


def build_list_project_script() -> str:
    """Build LabTalk script listing all graphs and workbooks with exact PE paths."""
    return (
        "doc -e P {\n"
        "    string __s$ = page.name$;\n"
        "    string __ln$ = page.longname$;\n"
        '    string __fp$ = "";\n'
        "    pe_path page:=page.name$ path:=__fp$;\n"
        f'    type "{SENTINEL}|GRAPH|%(__s$)|%(__ln$)|%(__fp$)|'
        '$(page.width)|$(page.height)|$(page.unit)|$(page.nlayers)";\n'
        "}\n"
        "doc -e W {\n"
        "    string __ws$ = page.name$;\n"
        "    string __wln$ = page.longname$;\n"
        '    string __wfp$ = "";\n'
        "    pe_path page:=page.name$ path:=__wfp$;\n"
        f'    type "{SENTINEL}|BOOK|%(__ws$)|%(__wln$)|%(__wfp$)|$(wks.maxrows)|$(wks.ncols)";\n'
        "}\n"
    )


def build_inspect_graph_script(graph_name: str) -> str:
    """Build LabTalk script for deep readback of a graph's layers, datasets, and text labels."""
    g_esc = escape_labtalk_string(graph_name)
    return (
        f'win -a "{g_esc}";\n'
        "string __gn$ = page.name$;\n"
        "string __gln$ = page.longname$;\n"
        'string __gfp$ = "";\n'
        "pe_path page:=page.name$ path:=__gfp$;\n"
        f'type "{SENTINEL}|PAGE|%(__gn$)|%(__gln$)|%(__gfp$)|'
        '$(page.width)|$(page.height)|$(page.unit)|$(page.nlayers)";\n'
        "int __nl = page.nlayers;\n"
        "for (int __li = 1; __li <= __nl; __li++) {\n"
        "    layer -s $(__li);\n"
        "    int __prev_unit = layer.unit;\n"
        "    layer.unit = 4;\n"
        f'    type "{SENTINEL}|LAYER|$(__li)|$(layer.left)|$(layer.top)|'
        "$(layer.width)|$(layer.height)|$(layer.fixed)|$(layer.x.from)|$(layer.x.to)|"
        "$(layer.y.from)|$(layer.y.to)|$(layer.x.inc)|$(layer.y.inc)|"
        "$(layer.x.minorTicks)|$(layer.y.minorTicks)|$(layer.x.ticks)|$(layer.y.ticks)|"
        "$(layer.x.tickLength)|$(layer.x.mtickLength)|$(layer.y.tickLength)|$(layer.y.mtickLength)|"
        '$(layer.x.showLabels)|$(layer.y.showLabels)|$(layer.x.label.pt)|$(layer.y.label.pt)";\n'
        "    layer.unit = __prev_unit;\n"
        "    int __np = layer.count;\n"
        "    for (int __pi = 1; __pi <= __np; __pi++) {\n"
        "        layer.plot = __pi;\n"
        '        string __yname$ = "%C";\n'
        '        string __xname$ = "%(xof(%C))";\n'
        "        int __npts = count(%C, 1);\n"
        "        int __mid = int((__npts + 1) / 2);\n"
        "        if (__mid < 1) __mid = 1;\n"
        f'        type "{SENTINEL}|PLOT|$(__li)|$(__pi)|%(__xname$)|%(__yname$)|$(__npts)|'
        "$(xof(%C)[1])|$(%C[1])|$(xof(%C)[__mid])|$(%C[__mid])|"
        '$(xof(%C)[__npts])|$(%C[__npts])";\n'
        "    }\n"
        "    doc -e LB {\n"
        "        string __lbn$ = %B;\n"
        f'        type "{SENTINEL}|LABEL|$(__li)|%(__lbn$)|$(%(%B).x)|$(%(%B).y)|'
        '$(%(%B).fsize)|$(%(%B).rotate)|$(%(%B).attach)";\n'
        "    }\n"
        "}\n"
    )


def build_import_table_script(
    *,
    windows_path: str,
    folder: str | None = None,
    book_name: str = "Data",
    long_name: str | None = None,
    sparklines: bool = False,
) -> str:
    """Build clean ``impASC`` import script that captures real ``page.name$`` and samples rows."""
    lines: list[str] = []
    if folder:
        lines.append(f'pe_cd "{escape_labtalk_string(folder)}";')
    safe_book = escape_labtalk_string(book_name)
    win_esc = escape_labtalk_string(windows_path)
    spark = 1 if sparklines else 0
    lines.append(f'newbook name:="{safe_book}" sheet:=1;')
    lines.append(f'impASC fname:="{win_esc}" options.Sparklines:={spark};')
    lines.append("string __bn$ = page.name$;")
    if long_name:
        lines.append(f'page.longname$ = "{escape_labtalk_string(long_name)}";')
    lines.append('string __fp$ = "";')
    lines.append("pe_path page:=page.name$ path:=__fp$;")
    lines.append("int __nrows = wks.maxrows;")
    lines.append("int __ncols = wks.ncols;")
    lines.append("int __mid = int((__nrows + 1) / 2);")
    lines.append("if (__mid < 1) __mid = 1;")
    lines.append(
        f'type "{SENTINEL}|IMPORT|%(__bn$)|%(page.longname$)|%(__fp$)|$(__nrows)|$(__ncols)";'
    )
    lines.append("for (int __ci = 1; __ci <= __ncols; __ci++) {")
    lines.append(
        f'    type "{SENTINEL}|COL|$(__ci)|%(col($(__ci))[L]$)|'
        '%(col($(__ci))[U]$)|%(col($(__ci))[C]$)";'
    )
    lines.append("}")
    lines.append("if (__nrows >= 1 && __ncols >= 2) {")
    lines.append(f'    type "{SENTINEL}|SAMPLE|first|1|$(col(1)[1])|$(col(2)[1])";')
    lines.append(f'    type "{SENTINEL}|SAMPLE|mid|$(__mid)|$(col(1)[__mid])|$(col(2)[__mid])";')
    lines.append(
        f'    type "{SENTINEL}|SAMPLE|last|$(__nrows)|$(col(1)[__nrows])|$(col(2)[__nrows])";'
    )
    lines.append("}")
    return "\n".join(lines) + "\n"


def build_pfit2l_script(
    graph_name: str, *, margin: Literal["tight", "page", "border"] = "tight"
) -> str:
    """Build Stage-1 ``pfit2l`` script meant to run in its own isolated bridge round-trip."""
    g_esc = escape_labtalk_string(graph_name)
    return (
        f'win -a "{g_esc}";\n'
        f"pfit2l margin:={margin};\n"
        f'type "{SENTINEL}|PFIT2L|%(page.name$)|$(page.width)|$(page.height)|$(page.unit)";\n'
    )


def build_export_graph_script(
    *,
    graph_name: str,
    windows_dir: str,
    filename_stem: str,
    fmt: Literal["png", "pdf"] = "png",
    width_px: int | None = None,
    dpi: int | None = None,
) -> str:
    """Build silent, overwrite-safe ``expGraph`` export script."""
    g_esc = escape_labtalk_string(graph_name)
    dir_clean = windows_dir.rstrip("\\") if len(windows_dir) > 3 else windows_dir
    dir_esc = escape_labtalk_string(dir_clean)
    stem_esc = escape_labtalk_string(filename_stem)

    parts = [
        f"expgraph -sw type:={fmt}",
        f'filename:="{stem_esc}"',
        "overwrite:=replace",
        f'path:="{dir_esc}"',
    ]
    if fmt == "png":
        if width_px is not None and width_px > 0:
            parts.append(f"tr1.Unit:=2 tr1.Width:={width_px}")
        if dpi is not None and dpi > 0:
            parts.append(f"tr2.png.dotsperinch:={dpi}")

    cmd = " ".join(parts) + ";"
    return (
        f'win -a "{g_esc}";\n'
        f"{cmd}\n"
        f'type "{SENTINEL}|EXPORT|%(page.name$)|$(page.width)|$(page.height)|$(page.unit)";\n'
    )
