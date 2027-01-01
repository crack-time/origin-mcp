"""Pure, deterministic LabTalk converters, pre-flight static syntax guard, and script builders.

Zero runtime side effects: 100% offline unit-testable.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from origin_mcp.protocol import ErrorCode, OriginMCPError

SENTINEL = "__OMCP__"
FIELD_SEP = "<|OMCP|>"  # Printable ASCII delimiter immune to `|` and Win32 control-char stripping
# Native Origin plot type IDs verified live on OriginPro 2027 (10.40) to expose `layer.cmap.*`
# (P2 + M2 follow-up: 105 heatmap, 220 image, 226 VM contour, 242 3D cmap surface, 243 XYZ contour).
# Unprobed IDs (e.g. 103, 183-185, 240, 245) are intentionally excluded from inline readback.
COLORMAP_PLOT_TYPES: frozenset[int] = frozenset({105, 220, 226, 242, 243})

TickDirection = Literal["none", "in", "out", "both"]
PlotKind = Literal[
    "line",
    "scatter",
    "line_symbol",
    "column",
    "bar",
    "area",
    "histogram",
    "box",
    "polar_bar",
]
LineStyle = Literal["solid", "dash", "dot", "dash_dot", "dash_dot_dot", "short_dash"]
AngularDirection = Literal["ccw", "cw"]

PLOT_TYPE_IDS: dict[PlotKind, int] = {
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
UNIVARIATE_PLOT_KINDS: frozenset[PlotKind] = frozenset({"histogram", "box"})
POLAR_PLOT_KINDS: frozenset[PlotKind] = frozenset({"polar_bar"})
POLAR_BAR_TEMPLATE = "PolarThetaRBar"

LINE_STYLE_CODES: dict[LineStyle, int] = {
    "solid": 0,
    "dash": 1,
    "dot": 2,
    "dash_dot": 3,
    "dash_dot_dot": 4,
    "short_dash": 5,
}

_HEX_COLOR_RE = re.compile(r"^#?(?P<hex>[0-9A-Fa-f]{6})$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_TEMPLATE_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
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
    r"\blayer\d*\.(?!y\.showAxes\b)(?:x|y|x2|y2|z)\."
    r"(?:tlen|majorTickLen|minorTickLen|showAxes|opposite|show)\b",
    re.IGNORECASE,
)
_PE_DIR_RE = re.compile(r"(?:^|[;\s])pe_dir\b", re.IGNORECASE)
_WDELROWS_CMD_RE = re.compile(r"(?:^|[;\s])wdelrows\b([^\n;]*)", re.IGNORECASE)
_WDELROWS_BAD_IRNG_RE = re.compile(
    r"\birng\s*:=\s*(?:col\([^)]+\)\[\d+:\d+\]|\d+:\d+\b|[^\s;]+\[\d+:\d+\])",
    re.IGNORECASE,
)
_WDELROWS_SKIP_ZERO_RE = re.compile(r"\bskip\s*:=\s*0\b", re.IGNORECASE)
_PFIT2L_MARGIN_RE = re.compile(
    r"\bpfit2l\b[^\n;]*\bmargin\s*:=\s*([^\s;]+)",
    re.IGNORECASE,
)
_IMPCSV_RE = re.compile(r"(?:^|[;\s])impCSV\b", re.IGNORECASE)
_MERGE_GRAPH_SPACE_GRAPHS_RE = re.compile(
    r'\bmerge_graph\b[^\n;]*\bgraphs\s*:=\s*"[^"\n]+\s+[^"\n]+"',
    re.IGNORECASE,
)
_ASSIGNMENT_OPERATOR = r"[+*/^\-]?=(?!=)"
_PAGE_HEIGHT_NAME_RE = re.compile(r"\bpage\.height\b", re.IGNORECASE)
_PAGE_HEIGHT_SET_RE = re.compile(rf"\bpage\.height\s*{_ASSIGNMENT_OPERATOR}", re.IGNORECASE)
_PAGE_SIZE_SET_RE = re.compile(
    rf"page\.(?:width|height)\s*{_ASSIGNMENT_OPERATOR}\s*(.*)", re.IGNORECASE | re.DOTALL
)
_DIMENSION_TOKEN_RE = re.compile(
    r"\s+|(?P<operand>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    r"|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*)|\+\+|--|[()+*/^&|\-]"
)
_PAGE_UNLOCK_RE = re.compile(r"page\.kar\s*=\s*0", re.IGNORECASE)
_PFIT2L_CMD_RE = re.compile(r"(?:^|[;\s])pfit2l\b", re.IGNORECASE)
_LABEL_POS_RE = re.compile(r"\b[A-Za-z_]\w*\.(?:x|y)\s*=|\blabel\s+-s\b", re.IGNORECASE)
_LAYER_SIZE_SET_RE = re.compile(r"\blayer\d*\.(?:width|height)\s*=", re.IGNORECASE)
_LINUX_PATH_CMD_RE = re.compile(
    r'\b(?:impASC|impCSV|impExcel|expGraph|expASC|save|open)\b[^\n;]*"/(?:home|mnt|tmp|var|etc|usr)/',
    re.IGNORECASE,
)
_LOOP_OPEN_RE = re.compile(r"\b(?:for|loop|repeat)\s*\(|\bdoc\s+-e\s+[A-Za-z]+", re.IGNORECASE)
_LABEL_REMOVE_RE = re.compile(r"\blabel\s+-r\s+([A-Za-z_]\w*)", re.IGNORECASE)
_EXIST_OBJ_GUARD_RE = re.compile(
    r"\bexist\s*\(\s*([A-Za-z_]\w*)\s*,\s*16\s*\)",
    re.IGNORECASE,
)
_CROSS_BOOK_CELL_ASSIGN_RE = re.compile(
    r"\[([^\[\]]+)\][^\s;=]*!\s*col\((?:[^()]|\([^()]*\))*\)\s*\[[^\]]+\]\s*=(?!=)\s*"
    r"\[([^\[\]]+)\][^\s;=]*!\s*col\((?:[^()]|\([^()]*\))*\)\s*\[[^\]]+\]",
    re.IGNORECASE,
)
_LAYER_E_NON_PCTC_RE = re.compile(
    r"(?:^|[;\s{])layer\s+-e\s+(?!%C(?:[\s;})]|$))([^\s;})]+)",
    re.IGNORECASE,
)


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
    width_units = pt * 500.0
    if pt <= 0 or not math.isfinite(width_units):
        raise ValueError(
            f"Curve line width must be positive and finite in Origin units, got {pt} pt."
        )
    return round(width_units)


def curve_width_to_pt(width_units: int) -> float:
    """Convert Origin ``set %C -w`` units (1/500 pt) back to points."""
    return width_units / 500.0


def plot_kind_to_id(plot_kind: PlotKind) -> int:
    """Return Origin's native ``plot:=`` integer ID for a structured *plot_kind*."""
    return PLOT_TYPE_IDS[plot_kind]


def line_style_to_code(style: LineStyle) -> int:
    """Return Origin's ``set %C -d`` integer code for a *LineStyle*."""
    return LINE_STYLE_CODES[style]


def build_plot_command(
    *,
    book_short_name: str,
    x_col: str,
    y_col: str,
    plot_kind: PlotKind = "line",
    layer_index: int = 1,
    graph_var: str = "__gn",
) -> str:
    """Build deterministic ``plotxy`` LabTalk command with explicit X/Y binding.

    Univariate kinds (``histogram``, ``box``) bind a single column ``iy:=[Book]1!y_col``
    (compatible with both X- and Y-designated columns in live Origin); all XY and polar
    kinds bind ``(x_col, y_col)`` explicitly so Origin never guesses the X column.
    """
    plot_id = plot_kind_to_id(plot_kind)
    if plot_kind in UNIVARIATE_PLOT_KINDS:
        return (
            f"plotxy iy:=[{book_short_name}]1!{y_col} "
            f"plot:={plot_id} ogl:=[%({graph_var}$)]{layer_index}! legend:=0;"
        )
    return (
        f"plotxy iy:=[{book_short_name}]1!({x_col},{y_col}) "
        f"plot:={plot_id} ogl:=[%({graph_var}$)]{layer_index}! legend:=0;"
    )


def build_curve_style_lines(
    *,
    plot_index: int,
    color_hex: str | None = None,
    fill_color_hex: str | None = None,
    border_color_hex: str | None = None,
    width_pt: float | None = None,
    line_style: LineStyle | None = None,
    bar_gap_pct: float | None = None,
    symbol_size_pt: float | None = None,
) -> list[str]:
    """Build LabTalk ``set %C`` styling lines for a single plotted dataset.

    Uses Origin's documented bar/column/pattern switches:
    - ``-c``: primary line/symbol/plot color
    - ``-pfb``: bar/column/pattern fill color
    - ``-pbc``: bar/column/pattern border color
    - ``-w``: line/border width in 1/500 pt
    - ``-d``: line style code (0=solid, 1=dash, 2=dot, 3=dash_dot, 4=dash_dot_dot, 5=short_dash)
    - ``-vg``: bar/column/sector gap percentage in [0, 100)
    - ``-z``: symbol size in pt
    """
    style_cmds: list[str] = []
    if color_hex is not None:
        style_cmds.append(f"set %C -c {hex_to_labtalk_color(color_hex)};")
    if fill_color_hex is not None:
        style_cmds.append(f"set %C -pfb {hex_to_labtalk_color(fill_color_hex)};")
    if border_color_hex is not None:
        style_cmds.append(f"set %C -pbc {hex_to_labtalk_color(border_color_hex)};")
    if width_pt is not None:
        style_cmds.append(f"set %C -w {pt_to_curve_width(width_pt)};")
    if line_style is not None:
        style_cmds.append(f"set %C -d {line_style_to_code(line_style)};")
    if bar_gap_pct is not None:
        if not (0.0 <= bar_gap_pct < 100.0):
            raise ValueError(f"bar_gap_pct must be in [0, 100), got {bar_gap_pct}.")
        style_cmds.append(f"set %C -vg {bar_gap_pct:.17g};")
    if symbol_size_pt is not None:
        if not math.isfinite(symbol_size_pt) or symbol_size_pt <= 0:
            raise ValueError(f"symbol_size_pt must be finite and positive, got {symbol_size_pt}.")
        style_cmds.append(f"set %C -z {symbol_size_pt:.17g};")
    if not style_cmds:
        return []
    return [f"layer.plot = {plot_index};", *style_cmds]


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


def origin_color_to_hex(color_raw: int) -> str | None:
    """Decode Origin ``get %C -c`` RGB integer (``0x01BBGGRR``) to ``#RRGGBB``.

    Verified live on OriginPro 2027 (10.40): custom ``color(R,G,B)`` values return
    ``0x01000000 | (B << 16) | (G << 8) | R``. Legacy indexed colors (< ``0x01000000``)
    return ``None`` so callers never emit a guessed hex value.
    """
    if 0x01000000 <= color_raw <= 0x01FFFFFF:
        r = color_raw & 0xFF
        g = (color_raw >> 8) & 0xFF
        b = (color_raw >> 16) & 0xFF
        return f"#{r:02X}{g:02X}{b:02X}"
    return None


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
    """Validate a strict LabTalk object/label/book identifier (alphanumeric + underscore)."""
    if not _SAFE_IDENT_RE.match(name):
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Invalid LabTalk {field_name} '{name}': must match [A-Za-z_][A-Za-z0-9_]*.",
            details={field_name: name},
        )
    return name


def sanitize_template_name(name: str) -> str:
    """Validate an Origin graph template name (rejecting spaces, quotes, semicolons, newlines)."""
    if not _SAFE_TEMPLATE_RE.match(name):
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Invalid Origin template name '{name}': must match [A-Za-z0-9_.-]+.",
            details={"template": name},
        )
    return name


def normalize_template_name(name: str) -> str:
    """Case-insensitive template identity, independent of Origin template extension."""
    return sanitize_template_name(name).lower().removesuffix(".otpu").removesuffix(".otp")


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
    In Origin, major ticks sit at multiples of ``inc`` anchored at 0 when 0 is aligned, so
    ``axis_to`` is evaluated against the global ``inc`` grid (``axis_to / minor_step``),
    while ``steps_from_start`` consistently reports ``(axis_to - axis_from) / minor_step``.
    """
    if axis_to <= axis_from:
        raise ValueError(
            f"axis_to ({axis_to}) must be strictly greater than axis_from ({axis_from})."
        )
    if inc <= 0:
        raise ValueError(f"Axis increment must be positive, got {inc}.")
    if minor_ticks < 0:
        raise ValueError(f"minor_ticks must be >= 0, got {minor_ticks}.")

    subdivisions = minor_ticks + 1
    minor_step = inc / subdivisions
    span = axis_to - axis_from
    steps_from_start = span / minor_step

    if minor_ticks == 0:
        nearest = round(steps_from_start)
        on_major = math.isclose(steps_from_start, nearest, rel_tol=0.0, abs_tol=tol)
        return CornerTickCheckResult(
            axis_from=axis_from,
            axis_to=axis_to,
            inc=inc,
            minor_ticks=minor_ticks,
            lands_on_minor_tick=False,
            lands_on_major_tick=on_major,
            minor_step=minor_step,
            steps_from_start=steps_from_start,
            message="minor_ticks=0 has no minor ticks; endpoint cannot land on a minor tick.",
        )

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
        steps_from_start=steps_from_start,
        message=msg,
    )


# ---------------------------------------------------------------------------
# Pre-flight Static Syntax Guard
# ---------------------------------------------------------------------------


class _LexState(NamedTuple):
    in_block: bool = False
    quote_end: str = ""


class _LabTalkLine(NamedTuple):
    source: str
    masked: str
    state: _LexState
    debug: bool


def _scan_labtalk_line(line: str, state: _LexState) -> _LabTalkLine:
    """Produce source and masked code for the path that executes this line."""
    in_block, quote_end = state
    debug = False
    source: list[str] = []
    masked: list[str] = []
    i = 0
    while i < len(line):
        if in_block:
            end = line.find("*/", i)
            if end < 0:
                break
            in_block = False
            i = end + 2
            continue

        ch = line[i]
        pair = line[i : i + 2]
        if quote_end:
            # A doubled quote stays inside the string. A backslash can end a quoted path.
            if quote_end == '"' and pair == '""':
                source.append(pair)
                i += 2
            elif line.startswith(quote_end, i):
                source.append(quote_end)
                masked.append('"')
                i += len(quote_end)
                quote_end = ""
            else:
                source.append(ch)
                i += 1
            continue

        if pair == "//":
            break
        if pair == "/*":
            source.append(" ")
            masked.append(" ")
            in_block = True
            i += 2
            continue
        if ch == "#" and not any(part.strip() for part in source):
            if pair != "#!":
                break
            debug = True
            source.append(pair)
            i += 2
            continue
        if line.startswith("<[<", i):
            source.append("<[<")
            masked.append('"')
            quote_end = ">]>"
            i += 3
            continue
        if ch == "'" and "".join(masked).rstrip().endswith(("(", ",", "=")):
            # String function arguments can use single quotes, as in str.Find('"').
            end = line.find("'", i + 1)
            if end >= 0:
                source.append(line[i : end + 1])
                masked.append('""')
                i = end + 1
                continue
        if ch == '"':
            quote_end = '"'
        masked.append(ch)
        source.append(ch)
        i += 1
    return _LabTalkLine(
        "".join(source).strip(), "".join(masked).strip(), _LexState(in_block, quote_end), debug
    )


def _is_dimension_expression(expression: str) -> bool:
    """Allow numeric operands, property reads, and arithmetic with no calls or writes."""
    depth = 0
    needs_operand = True
    offset = 0
    while offset < len(expression):
        match = _DIMENSION_TOKEN_RE.match(expression, offset)
        if match is None:
            return False
        offset = match.end()
        token = match[0]
        if token.isspace():
            continue
        if needs_operand:
            if match.lastgroup == "operand":
                needs_operand = False
            elif token == "(":
                depth += 1
            elif token not in {"+", "-"}:
                return False
        elif token == ")" and depth:
            depth -= 1
        elif token in {"+", "-", "*", "/", "^", "&", "|"}:
            needs_operand = True
        else:
            return False
    return depth == 0 and not needs_operand


class _PageContext(NamedTuple):
    lex_state: _LexState = _LexState()
    brace_depth: int = 0
    paren_depth: int = 0
    pending: str = ""
    pending_line: int = 0


def _advance_page_context(
    context: _PageContext,
    page_unlocked: bool,
    line: _LabTalkLine,
    lineno: int,
    unsafe_lines: set[int],
) -> tuple[_PageContext, bool]:
    """Validate complete statements and carry any unfinished text to the next line."""
    _, brace_depth, paren_depth, pending, pending_line = context
    if pending:
        fragments = (pending + "\n" + line.masked).split(";")
        lineno = pending_line
    else:
        fragments = line.masked.split(";")
    pending = fragments.pop()

    for fragment in fragments:
        statement = fragment.strip()
        if statement:
            if brace_depth == paren_depth == 0 and _PAGE_UNLOCK_RE.fullmatch(statement):
                page_unlocked = True
            elif page_unlocked:
                # Other commands may change the lock or switch the active page.
                size_set = _PAGE_SIZE_SET_RE.fullmatch(statement)
                page_unlocked = size_set is not None and _is_dimension_expression(size_set[1])
        if not page_unlocked:
            unsafe_lines.update(
                lineno + fragment.count("\n", 0, match.start())
                for match in _PAGE_HEIGHT_SET_RE.finditer(fragment)
            )
        brace_depth = max(0, brace_depth + statement.count("{") - statement.count("}"))
        paren_depth = max(0, paren_depth + statement.count("(") - statement.count(")"))
        lineno += fragment.count("\n")
    if not pending.strip():
        pending = ""
        lineno = 0
    return _PageContext(line.state, brace_depth, paren_depth, pending, lineno), page_unlocked


def _unsafe_page_height_lines(
    raw_lines: Sequence[str], lines: Sequence[_LabTalkLine]
) -> tuple[set[int], bool]:
    """Require a proven unlock on every debug path that reaches a height write."""
    height_lines = {
        lineno for lineno, raw in enumerate(raw_lines, 1) if _PAGE_HEIGHT_NAME_RE.search(raw)
    }
    if not height_lines:
        return set(), False

    unsafe_lines: set[int] = set()
    contexts = {_PageContext(): False}
    omitted = _LabTalkLine("", "", _LexState(), False)
    main_state = _LexState()
    for lineno, (raw, main_line) in enumerate(zip(raw_lines, lines, strict=True), 1):
        scanned = {main_state: main_line}
        main_state = main_line.state
        next_contexts: dict[_PageContext, bool] = {}
        for context, page_unlocked in contexts.items():
            line = scanned.get(context.lex_state)
            if line is None:
                line = scanned[context.lex_state] = _scan_labtalk_line(raw, context.lex_state)
            # Debug mode can change at runtime, including through calls or substitutions.
            for branch in (line, omitted) if line.debug else (line,):
                after, unlocked = _advance_page_context(
                    context, page_unlocked, branch, lineno, unsafe_lines
                )
                # Paths with the same parser context can share only their guaranteed unlock.
                next_contexts[after] = next_contexts.get(after, True) and unlocked

        # Unfinished statements can otherwise grow exponentially with optional fragments.
        # If they do, conservatively flag every possible height site in the source.
        if len(next_contexts) > 64:
            return height_lines, True
        contexts = next_contexts

    for context, page_unlocked in contexts.items():
        if context.pending:
            end = _LabTalkLine("", ";", context.lex_state, False)
            _advance_page_context(context, page_unlocked, end, len(lines) + 1, unsafe_lines)
    return unsafe_lines, False


def check_labtalk_safety(script: str) -> list[LabTalkLintIssue]:
    """Inspect a LabTalk script for known Origin 2027 syntax traps and silent-failure pitfalls."""
    issues: list[LabTalkLintIssue] = []
    raw_lines = script.splitlines()
    lines: list[_LabTalkLine] = []
    state = _LexState()
    for raw_line in raw_lines:
        line = _scan_labtalk_line(raw_line, state)
        lines.append(line)
        state = line.state
    unsafe_height_lines, too_many_paths = _unsafe_page_height_lines(raw_lines, lines)

    brace_depth = 0
    loop_depths: list[int] = []
    pending_loop_body = False
    # Track guarded `if (exist(name, 16))` scopes across single-line and multi-line blocks:
    # list of (target_brace_depth, guarded_name_lower)
    exist_guard_blocks: list[tuple[int, str]] = []
    pending_exist_guard: str | None = None

    pfit2l_lines: list[int] = []
    label_pos_lines: list[int] = []
    layer_size_lines: list[int] = []

    for lineno, (code, masked, _, debug) in enumerate(lines, start=1):
        if not code and lineno not in unsafe_height_lines:
            continue

        if _C_ARRAY_INIT_RE.search(masked):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT001",
                    line=lineno,
                    message="C-style array initializer is invalid in LabTalk.",
                    snippet=code,
                    fix_hint="Use explicit scalar assignments or a LabTalk `dataset` instead.",
                )
            )

        # LabTalk evaluates `$(...)` inside double quotes too, so scan unmasked `code`.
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

        if _LABEL_A_N_COLLISION_RE.search(masked):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT003",
                    line=lineno,
                    message="Combining `label -a` and `-n` on one line renders literal `-n name`.",
                    snippet=code,
                    fix_hint=(
                        'Create with `label -s -n <name> _; <name>.text$ = "...";` first, then '
                        "set `<name>.attach = 2; <name>.x = ...; <name>.y = ...;`."
                    ),
                )
            )

        if _INT_COLOR_ASSIGN_RE.search(masked):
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

        if _INVALID_AXIS_PROP_RE.search(masked):
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT005",
                    line=lineno,
                    message=(
                        "Invalid LabTalk axis property "
                        "(`tlen`, `majorTickLen`, `showAxes` outside Y, `opposite`, or `.show`)."
                    ),
                    snippet=code,
                    fix_hint="Use `tickLength`, `mtickLength`, `ticks` (0/5/10), and `showLabels`.",
                )
            )

        if _PE_DIR_RE.search(masked):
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

        wdel_match = _WDELROWS_CMD_RE.search(masked)
        if wdel_match is not None:
            wdel_args = wdel_match.group(1)
            if _WDELROWS_BAD_IRNG_RE.search(wdel_args) or not _WDELROWS_SKIP_ZERO_RE.search(
                wdel_args
            ):
                issues.append(
                    LabTalkLintIssue(
                        rule_id="LT007",
                        line=lineno,
                        message=(
                            "Unsafe `wdelrows` (single-column/bracketed range or missing "
                            "`skip:=0`, which defaults to alternating row deletion)."
                        ),
                        snippet=code,
                        fix_hint=(
                            "Use `wdelrows irng:=1:$(wks.ncols) method:=del del:=<count> "
                            "skip:=0 start:=<r1> end:=<r2>;` or `origin_edit_worksheet`."
                        ),
                    )
                )

        pfit_m = _PFIT2L_MARGIN_RE.search(masked)
        if pfit_m is not None:
            margin_val = pfit_m.group(1).strip().lower()
            if margin_val not in {"tight", "border"}:
                issues.append(
                    LabTalkLintIssue(
                        rule_id="LT009",
                        line=lineno,
                        message=(
                            f"`pfit2l margin:={pfit_m.group(1)}` is invalid; Origin only accepts "
                            "`tight` or `border`."
                        ),
                        snippet=code,
                        fix_hint="Use `pfit2l margin:=tight;` or `pfit2l margin:=border;`.",
                    )
                )

        if _IMPCSV_RE.search(masked):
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

        if lineno in unsafe_height_lines:
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT012",
                    line=lineno,
                    message=(
                        "Unable to verify the page unlock across debug lines."
                        if too_many_paths
                        else "Setting `page.height` with the aspect ratio locked "
                        "silently alters `page.width`."
                    ),
                    snippet=code
                    if _PAGE_HEIGHT_NAME_RE.search(code)
                    else raw_lines[lineno - 1].strip(),
                    fix_hint=(
                        "Keep debug statements complete on each line."
                        if too_many_paths
                        else "Run `page.kar=0;` before setting width and height, or "
                        "run `pfit2l margin:=tight;`."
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

        if not masked:
            continue

        for xbook_m in _CROSS_BOOK_CELL_ASSIGN_RE.finditer(masked):
            lhs_book = xbook_m.group(1).strip()
            rhs_book = xbook_m.group(2).strip()
            if lhs_book.lower() != rhs_book.lower():
                issues.append(
                    LabTalkLintIssue(
                        rule_id="LT016",
                        line=lineno,
                        message=(
                            f"Cross-book indexed cell assignment (`[{lhs_book}]` = "
                            f"`[{rhs_book}]`) silently no-ops in Origin 2027."
                        ),
                        snippet=code,
                        fix_hint=(
                            "Assign via range column vectors "
                            "(`range rsrc = [BookB]1!$(cc); range rdst = [BookA]1!$(cc); "
                            "rdst = rsrc;`) or use `origin_edit_worksheet`."
                        ),
                    )
                )

        # Origin accepts the -e argument on the following line. Only append
        # that first argument, since the next line has its own lint pass.
        layer_e_code = masked
        if (
            not debug
            and lineno < len(lines)
            and not lines[lineno].debug
            and re.search(r"(?:^|[;\s{])layer\s+-e\s*$", masked, re.IGNORECASE)
            and (argument := re.match(r"\s*([^\s;})]+)", lines[lineno].masked))
        ):
            layer_e_code += f" {argument[1]}"
        for layer_e_m in _LAYER_E_NON_PCTC_RE.finditer(layer_e_code):
            bad_target = layer_e_m.group(1)
            issues.append(
                LabTalkLintIssue(
                    rule_id="LT017",
                    line=lineno,
                    message=(
                        f"`layer -e {bad_target}` silently no-ops in Origin 2027; "
                        "`layer -e` only operates on `%C`."
                    ),
                    snippet=code,
                    fix_hint=(
                        "Use `layer.plot = <index>; layer -e %C;` "
                        "(note: `layer -e %C` erases the active plot from the layer; "
                        "to update VM heatmap values, edit the backing workbook in place)."
                    ),
                )
            )

        if _PFIT2L_CMD_RE.search(masked):
            pfit2l_lines.append(lineno)
        if _LABEL_POS_RE.search(masked):
            label_pos_lines.append(lineno)
        if _LAYER_SIZE_SET_RE.search(masked):
            layer_size_lines.append(lineno)

        # Check exist(<name>, 16) guards on this line (single-line or opening a block).
        exist_matches = [m.group(1).lower() for m in _EXIST_OBJ_GUARD_RE.finditer(masked)]
        active_guards = {name for _, name in exist_guard_blocks}
        active_guards.update(exist_matches)
        if pending_exist_guard is not None:
            active_guards.add(pending_exist_guard)

        opens_loop = bool(_LOOP_OPEN_RE.search(masked))
        in_loop_here = bool(loop_depths) or pending_loop_body or opens_loop

        if in_loop_here:
            for rem_match in _LABEL_REMOVE_RE.finditer(masked):
                target_name = rem_match.group(1)
                if target_name.lower() not in active_guards:
                    issues.append(
                        LabTalkLintIssue(
                            rule_id="LT008",
                            line=lineno,
                            message=(
                                f"Unguarded `label -r {target_name}` inside a loop aborts "
                                "the entire script if any layer lacks that text object."
                            ),
                            snippet=code,
                            fix_hint=(
                                f"Guard with `if (exist({target_name}, 16) == 16) "
                                f"{{ label -r {target_name}; }}`."
                            ),
                        )
                    )

        # Update brace depth, loop stack, and exist-guard block stack.
        open_braces = masked.count("{")
        close_braces = masked.count("}")

        if opens_loop:
            if open_braces > close_braces:
                loop_depths.append(brace_depth)
                pending_loop_body = False
            elif open_braces == 0 and close_braces == 0:
                pending_loop_body = True
        elif pending_loop_body:
            if open_braces > close_braces:
                loop_depths.append(brace_depth)
            pending_loop_body = False

        if exist_matches:
            guard_name = exist_matches[-1]
            if open_braces > close_braces:
                exist_guard_blocks.append((brace_depth, guard_name))
                pending_exist_guard = None
            elif open_braces == 0 and close_braces == 0:
                pending_exist_guard = guard_name
        elif pending_exist_guard is not None:
            if open_braces > close_braces:
                exist_guard_blocks.append((brace_depth, pending_exist_guard))
            pending_exist_guard = None

        brace_depth = max(0, brace_depth + open_braces - close_braces)
        loop_depths = [d for d in loop_depths if d < brace_depth]
        exist_guard_blocks = [(d, n) for d, n in exist_guard_blocks if d < brace_depth]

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

    # Pitfall 13: attached labels positioned BEFORE resizing layer.width / layer.height jump.
    if label_pos_lines and layer_size_lines and min(label_pos_lines) < max(layer_size_lines):
        issues.append(
            LabTalkLintIssue(
                rule_id="LT015",
                line=min(label_pos_lines),
                message=(
                    "Attached labels are positioned before `layer.width`/`layer.height` resize, "
                    "which causes `attach = 2` labels to jump."
                ),
                snippet="label positioning before layer.width / layer.height",
                fix_hint="Set all `layer.width`/`layer.height` dimensions before placing labels.",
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


def build_activate_window_lines(window_name: str, *, var_name: str = "__omcp_win") -> list[str]:
    """Emit safe LabTalk lines activating *window_name* without literal-quoted ``win -a``."""
    esc = escape_labtalk_string(window_name)
    return [
        f'string {var_name}$ = "{esc}";',
        f"win -a %({var_name}$);",
    ]


def build_ensure_folder_lines(folder: str) -> list[str]:
    """Emit safe LabTalk lines navigating to (and creating if absent) a Project Explorer folder.

    Works on both named ``.opju`` projects and blank ``UNTITLED`` projects, handling paths
    with or without a leading project-root segment (e.g. ``/OriginMCP_E2E`` or
    ``/UNTITLED/OriginMCP_E2E``).
    """
    segments = [seg.strip() for seg in folder.replace("\\", "/").split("/") if seg.strip()]
    lines: list[str] = ["pe_cd /;"]
    if not segments:
        return lines
    lines.append('string __omcp_root$ = "";')
    lines.append("pe_path path:=__omcp_root$;")
    for idx, seg in enumerate(segments):
        esc = escape_labtalk_string(seg)
        if idx == 0:
            # If caller prefixed the active project root (e.g. "/UNTITLED/Sub"), skip creating it.
            lines.append(
                f'if (__omcp_root.CompareNoCase("/{esc}/") != 0) '
                f'{{ pe_mkdir folder:="{esc}" chk:=1 cd:=1; }}'
            )
        else:
            lines.append(f'pe_mkdir folder:="{esc}" chk:=1 cd:=1;')
    return lines


def build_list_project_script(
    kind: Literal["GRAPH", "BOOK"] = "GRAPH",
    *,
    offset: int = 0,
    limit: int = 12,
) -> str:
    """Bound captured records; %Z has a finite capacity. End marker detects truncation."""
    if kind not in ("GRAPH", "BOOK") or offset < 0 or limit <= 0:
        raise ValueError("Invalid project-list page")
    fs = FIELD_SEP
    iterator = "P" if kind == "GRAPH" else "W"
    fields = (
        "$(page.width)" + fs + "$(page.height)" + fs + "$(page.unit)" + fs + "$(page.nlayers)"
        if kind == "GRAPH"
        else "$(wks.maxrows)" + fs + "$(wks.ncols)"
    )
    return (
        f"int __omcp_offset = {offset}; int __omcp_limit = {limit};\n"
        "int __omcp_seen = 0;\n"
        f"doc -e {iterator} {{\n"
        "    __omcp_seen++;\n"
        "    if (__omcp_seen > __omcp_offset && __omcp_seen <= __omcp_offset + __omcp_limit) {\n"
        "        string __s$ = page.name$;\n"
        "        string __ln$ = page.longname$;\n"
        '        string __fp$ = "";\n'
        "        pe_path page:=page.name$ path:=__fp$;\n"
        f'        type "{SENTINEL}{fs}{kind}{fs}%(__s$){fs}%(__ln$){fs}%(__fp$){fs}{fields}";\n'
        "    }\n"
        "}\n"
        f'type "{SENTINEL}{fs}LIST_END{fs}{kind}{fs}$(__omcp_seen)";\n'
    )


def build_inspect_graph_script(graph_name: str, *, label_nonce: str = "") -> str:
    """Build LabTalk script for deep readback of a graph's layers, datasets, and text labels."""
    fs = FIELD_SEP
    frame = f"{SENTINEL}{label_nonce}{fs}"
    act = "\n".join(build_activate_window_lines(graph_name))
    cmap_cond = " || ".join(f"__pt == {pt}" for pt in sorted(COLORMAP_PLOT_TYPES))
    return (
        f"{act}\n"
        "string __gn$ = page.name$;\n"
        "string __gln$ = page.longname$;\n"
        'string __gfp$ = "";\n'
        "pe_path page:=page.name$ path:=__gfp$;\n"
        f'type "{SENTINEL}{fs}PAGE{fs}%(__gn$){fs}%(__gln$){fs}%(__gfp$){fs}'
        f'$(page.width){fs}$(page.height){fs}$(page.unit){fs}$(page.nlayers)";\n'
        "int __nl = page.nlayers;\n"
        "for (int __li = 1; __li <= __nl; __li++) {\n"
        "    layer -s $(__li);\n"
        "    int __prev_unit = layer.unit;\n"
        "    layer.unit = 4;\n"
        "    if (layer.is3D) {\n"
        f'        type "{SENTINEL}{fs}LAYER3D{fs}$(__li){fs}$(layer.left){fs}$(layer.top){fs}'
        f"$(layer.width){fs}$(layer.height){fs}$(layer.fixed){fs}$(layer.x.from){fs}"
        f"$(layer.x.to){fs}$(layer.y.from){fs}$(layer.y.to){fs}$(layer.x.inc){fs}"
        f"$(layer.y.inc){fs}$(layer.x.minorTicks){fs}$(layer.y.minorTicks){fs}"
        f"$(layer.x.ticks){fs}$(layer.y.ticks){fs}$(layer.z.from){fs}$(layer.z.to){fs}"
        f'$(layer.z.inc){fs}$(layer.is3DGL)";\n'
        "    } else {\n"
        f'    type "{SENTINEL}{fs}LAYER{fs}$(__li){fs}$(layer.left){fs}$(layer.top){fs}'
        f"$(layer.width){fs}$(layer.height){fs}$(layer.fixed){fs}$(layer.x.from){fs}"
        f"$(layer.x.to){fs}$(layer.y.from){fs}$(layer.y.to){fs}$(layer.x.inc){fs}"
        f"$(layer.y.inc){fs}$(layer.x.minorTicks){fs}$(layer.y.minorTicks){fs}"
        f"$(layer.x.ticks){fs}$(layer.y.ticks){fs}$(layer.x.tickLength){fs}"
        f"$(layer.x.mtickLength){fs}$(layer.y.tickLength){fs}$(layer.y.mtickLength){fs}"
        f"$(layer.x.showLabels){fs}$(layer.y.showLabels){fs}$(layer.x.label.pt){fs}"
        f'$(layer.y.label.pt)";\n'
        "    }\n"
        "    layer.unit = __prev_unit;\n"
        "    int __np = 0;\n"
        "    doc -e DY { __np++; }\n"
        "    int __has_cmap = 0;\n"
        "    for (int __pi = 1; __pi <= __np; __pi++) {\n"
        "        range __dp = $(__pi);\n"
        "        int __pt; get __dp -pt __pt;\n"
        f"        if ({cmap_cond}) {{ __has_cmap = 1; }}\n"
        "        range -w __src = $(__pi);\n"
        f'        type "{SENTINEL}{fs}PLOTREF{fs}$(__li){fs}$(__pi){fs}$(__pt){fs}%(__src)";\n'
        "    }\n"
        "    if (__has_cmap == 1) {\n"
        "        string __cpal$ = layer.cmap.palette$;\n"
        f'        type "{SENTINEL}{fs}CMAP{fs}$(__li){fs}%(__cpal$){fs}$(layer.cmap.zmin){fs}'
        f'$(layer.cmap.zmax){fs}$(layer.cmap.numMajorLevels){fs}$(layer.cmap.numMinorLevels)";\n'
        "    }\n"
        "    if (!layer.is3D) {\n"
        "    doc -e G {\n"
        "        if (%B.type == 0 || %B.type == 2 || %B.type == 3) {\n"
        '            string __lbn$ = "%B";\n'
        "            string __lbt$ = %B.text$;\n"
        f'            type "{SENTINEL}{fs}LABEL{fs}$(__li){fs}%(__lbn$){fs}$(%B.x){fs}$(%B.y){fs}'
        f'$(%B.fsize){fs}$(%B.rotate){fs}$(%B.attach)";\n'
        f'            type "{SENTINEL}{fs}LABELMETA{fs}$(__li){fs}%(__lbn$){fs}$(%B.left){fs}'
        f'$(%B.top){fs}$(%B.width){fs}$(%B.height){fs}$(%B.font){fs}$(%B.background)";\n'
        f'            type "{frame}LABELTEXT_BEGIN{fs}$(__li){fs}%(__lbn$)";\n'
        "            type __lbt$;\n"
        f'            type "{frame}LABELTEXT_END{fs}$(__li){fs}%(__lbn$)";\n'
        "        }\n"
        "    }\n"
        "    }\n"
        "}\n"
        f'type "{SENTINEL}{fs}INSPECT_END";\n'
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
    fs = FIELD_SEP
    lines: list[str] = []
    if folder:
        lines.extend(build_ensure_folder_lines(folder))
    safe_book = escape_labtalk_string(book_name)
    win_esc = escape_labtalk_string(windows_path)
    spark = 1 if sparklines else 0
    # Set a unique short name for valid ASCII identifiers. Never reuse an
    # existing workbook on a name collision; Origin enumerates it instead.
    if _SAFE_IDENT_RE.fullmatch(book_name):
        short_base = escape_labtalk_string(book_name[:13])
        lines.append(f'newbook name:="{short_base}" sheet:=1 option:=lsname chkname:=0;')
    else:
        lines.append(f'newbook name:="{safe_book}" sheet:=1 chkname:=0;')
    lines.append(
        f'impASC fname:="{win_esc}" options.Sparklines:={spark} '
        "options.Names.AutoNames:=0 options.Names.FNameToBk:=0;"
    )
    if long_name is not None or len(book_name) > 13 or not _SAFE_IDENT_RE.fullmatch(book_name):
        requested_long_name = long_name if long_name is not None else book_name
        lines.append(f'page.longname$ = "{escape_labtalk_string(requested_long_name)}";')
    lines.append("string __bn$ = page.name$;")
    lines.append("string __sn$ = layer.name$;")
    lines.append("int __si = page.active;")
    lines.append("int __sc = page.nlayers;")
    lines.append('string __fp$ = "";')
    lines.append("pe_path page:=page.name$ path:=__fp$;")
    lines.append("int __nrows = wks.maxrows;")
    lines.append("int __ncols = wks.ncols;")
    lines.append("int __mid = int((__nrows + 1) / 2);")
    lines.append("if (__mid < 1) __mid = 1;")
    lines.append(
        f'type "{SENTINEL}{fs}IMPORT{fs}%(__bn$){fs}%(page.longname$){fs}%(__fp$){fs}'
        f'$(__nrows){fs}$(__ncols){fs}%(__sn$){fs}$(__si){fs}$(__sc)";'
    )
    lines.append("for (int __ci = 1; __ci <= __ncols; __ci++) {")
    lines.append("    wks.col = __ci;")
    lines.append("    string __cl$ = wks.col.lname$;")
    lines.append("    string __cu$ = wks.col.unit$;")
    lines.append("    string __cc$ = wks.col.comment$;")
    lines.append(
        f'    type "{SENTINEL}{fs}COL{fs}$(__ci){fs}%(__cl$){fs}%(__cu$){fs}'
        f'%(__cc$){fs}$(wks.col.type)";'
    )
    lines.append("}")
    lines.append("if (__nrows >= 1 && __ncols >= 2) {")
    lines.append(f'    type "{SENTINEL}{fs}SAMPLE{fs}first{fs}1{fs}$(col(1)[1]){fs}$(col(2)[1])";')
    lines.append(
        f'    type "{SENTINEL}{fs}SAMPLE{fs}mid{fs}$(__mid){fs}'
        f'$(col(1)[__mid]){fs}$(col(2)[__mid])";'
    )
    lines.append(
        f'    type "{SENTINEL}{fs}SAMPLE{fs}last{fs}$(__nrows){fs}'
        f'$(col(1)[__nrows]){fs}$(col(2)[__nrows])";'
    )
    lines.append("}")
    return "\n".join(lines) + "\n"


def build_pfit2l_script(
    graph_name: str,
    *,
    margin: Literal["tight", "border"] = "tight",
) -> str:
    """Build Stage-1 ``pfit2l`` script meant to run in its own isolated bridge round-trip."""
    fs = FIELD_SEP
    act = "\n".join(build_activate_window_lines(graph_name))
    return (
        f"{act}\n"
        f"pfit2l margin:={margin};\n"
        f'type "{SENTINEL}{fs}PFIT2L{fs}%(page.name$){fs}$(page.width){fs}'
        f'$(page.height){fs}$(page.unit)";\n'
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
    fs = FIELD_SEP
    act = "\n".join(build_activate_window_lines(graph_name))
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
        f"{act}\n"
        f"{cmd}\n"
        'type "";\n'
        f'type "{SENTINEL}{fs}EXPORT{fs}%(page.name$){fs}$(page.width){fs}'
        f'$(page.height){fs}$(page.unit)";\n'
    )
