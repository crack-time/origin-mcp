"""FastMCP stdio server exposing exactly 12 strongly typed Origin scientific-plotting tools."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolRequest, CallToolResult, ServerResult, TextContent
from pydantic import BaseModel

from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.tools import implementations as impl
from origin_mcp.tools.models import (
    ColumnMetadataSpec,
    DerivedColumnSpec,
    ExportFormat,
    LabelSpec,
    LayerComposeSpec,
    LayerStyleSpec,
    MergeDirection,
    PageResizeSpec,
    PfitMargin,
    RowRangeSpec,
    TailPolicy,
    WriteColumnSpec,
)

TModel = TypeVar("TModel", bound=BaseModel)

TOOL_NAMES: tuple[str, ...] = (
    "origin_status",
    "origin_list_project",
    "origin_inspect_graph",
    "origin_import_table",
    "origin_edit_worksheet",
    "origin_compose_figure",
    "origin_style_layers",
    "origin_place_labels",
    "origin_merge_graphs",
    "origin_render_preview",
    "origin_export_figure",
    "origin_run_labtalk",
)


def _execute_tool(fn: Callable[[], TModel]) -> dict[str, Any]:
    """Run a tool implementation and return a clean JSON-serializable envelope."""
    try:
        model = fn()
        return {"ok": True, "data": model.model_dump(mode="json")}
    except OriginMCPError as exc:
        return {"ok": False, "error": exc.to_dict()}
    except Exception as exc:
        fallback = OriginMCPError(
            ErrorCode.INTERNAL_ERROR,
            f"Unhandled tool error ({type(exc).__name__}): {exc}",
        )
        return {"ok": False, "error": fallback.to_dict()}


def create_server(
    *,
    client: OriginBridgeClient | None = None,
    handshake_path: Path | None = None,
) -> FastMCP:
    """Create a FastMCP server instance wired to *client* with exactly 12 Origin tools."""
    bridge_client = (
        client if client is not None else OriginBridgeClient(handshake_path=handshake_path)
    )
    mcp = FastMCP("origin-mcp")

    @mcp.tool()
    def origin_status(
        target: str | None = None,
        select: bool = False,
        clear_selection: bool = False,
        timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        """Inspect all live Origin instances or select a session default."""
        return _execute_tool(
            lambda: impl.origin_status(
                bridge_client,
                target=target,
                select=select,
                clear_selection=clear_selection,
                timeout_s=timeout_s,
            )
        )

    @mcp.tool()
    def origin_list_project(target: str | None = None) -> dict[str, Any]:
        """List all graphs and workbooks with exact PE folder paths and physical mm dimensions."""
        return _execute_tool(lambda: impl.origin_list_project(bridge_client, target=target))

    @mcp.tool()
    def origin_inspect_graph(
        graph_name: str,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Inspect a graph's layers (mm geometry, axes/ticks), plotted datasets, and text labels."""
        return _execute_tool(
            lambda: impl.origin_inspect_graph(
                bridge_client,
                graph_name=graph_name,
                target=target,
            )
        )

    @mcp.tool()
    def origin_import_table(
        source_path: str,
        folder: str | None = None,
        book_name: str = "Data",
        long_name: str | None = None,
        sparklines: bool = False,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Stage a table to Windows Temp, import via impASC, verify rows/samples, and clean up."""
        return _execute_tool(
            lambda: impl.origin_import_table(
                bridge_client,
                source_path=source_path,
                folder=folder,
                book_name=book_name,
                long_name=long_name,
                sparklines=sparklines,
                target=target,
            )
        )

    @mcp.tool()
    def origin_edit_worksheet(
        book_name: str,
        sheet_index: int | None = None,
        sheet_name: str | None = None,
        derived_columns: list[DerivedColumnSpec] | None = None,
        column_metadata: list[ColumnMetadataSpec] | None = None,
        delete_rows: list[RowRangeSpec] | None = None,
        write_columns: list[WriteColumnSpec] | None = None,
        start_row: int = 1,
        tail_policy: TailPolicy = "clear_target_cols",
        target: str | None = None,
    ) -> dict[str, Any]:
        """Edit an existing worksheet in-place (preserves graph curve refs).

        Supports bulk column writes via ``write_columns`` (with ``start_row`` and
        ``tail_policy``), targeting by 1-based ``sheet_index`` or exact ``sheet_name``,
        plus derived formula columns, column metadata/designations, and full-row deletes.
        """
        return _execute_tool(
            lambda: impl.origin_edit_worksheet(
                bridge_client,
                book_name=book_name,
                sheet_index=sheet_index,
                sheet_name=sheet_name,
                derived_columns=derived_columns or [],
                column_metadata=column_metadata or [],
                delete_rows=delete_rows or [],
                write_columns=write_columns or [],
                start_row=start_row,
                tail_policy=tail_policy,
                target=target,
            )
        )

    @mcp.tool()
    def origin_compose_figure(
        layers: list[LayerComposeSpec],
        folder: str | None = None,
        long_name: str | None = None,
        template: str = "origin",
        fit_page: bool = False,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Compose native XY, histogram, box, polar bar, and virtual-matrix heatmap layers."""
        return _execute_tool(
            lambda: impl.origin_compose_figure(
                bridge_client,
                layers=layers,
                folder=folder,
                long_name=long_name,
                template=template,
                fit_page=fit_page,
                target=target,
            )
        )

    @mcp.tool()
    def origin_style_layers(
        graph_name: str,
        layers: list[LayerStyleSpec] | None = None,
        check_corner_minor_ticks: bool = False,
        target: str | None = None,
        page_size: PageResizeSpec | None = None,
    ) -> dict[str, Any]:
        """Style layers and heatmap colormaps, or resize the canvas while preserving font sizes."""
        return _execute_tool(
            lambda: impl.origin_style_layers(
                bridge_client,
                graph_name=graph_name,
                layers=layers or [],
                check_corner_minor_ticks=check_corner_minor_ticks,
                page_size=page_size,
                target=target,
            )
        )

    @mcp.tool()
    def origin_place_labels(
        graph_name: str,
        labels: list[LabelSpec],
        run_pfit2l_first: bool = False,
        pfit2l_margin: PfitMargin = "tight",
        drift_tolerance: float = 0.02,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Place labels drift-proof with isolated pfit2l round-trip, dy_mm, and readback check."""
        return _execute_tool(
            lambda: impl.origin_place_labels(
                bridge_client,
                graph_name=graph_name,
                labels=labels,
                run_pfit2l_first=run_pfit2l_first,
                pfit2l_margin=pfit2l_margin,
                drift_tolerance=drift_tolerance,
                target=target,
            )
        )

    @mcp.tool()
    def origin_merge_graphs(
        graph_names: list[str],
        folder: str | None = None,
        long_name: str | None = None,
        rows: int = 1,
        cols: int | None = None,
        direction: MergeDirection = "horz",
        keep_sources: bool = True,
        xgap: float = 2.0,
        ygap: float = 2.0,
        left_margin: float = 5.0,
        right_margin: float = 5.0,
        top_margin: float = 5.0,
        bottom_margin: float = 5.0,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Non-destructively merge graphs (keep_sources=True) with +char(10)$+ delimiter."""
        return _execute_tool(
            lambda: impl.origin_merge_graphs(
                bridge_client,
                graph_names=graph_names,
                folder=folder,
                long_name=long_name,
                rows=rows,
                cols=cols,
                direction=direction,
                keep_sources=keep_sources,
                xgap=xgap,
                ygap=ygap,
                left_margin=left_margin,
                right_margin=right_margin,
                top_margin=top_margin,
                bottom_margin=bottom_margin,
                target=target,
            )
        )

    @mcp.tool()
    def origin_render_preview(
        graph_name: str,
        output_path: str | None = None,
        max_width_px: int = 1600,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Activate a graph, export a PNG preview to a local path, and return dimensions."""
        return _execute_tool(
            lambda: impl.origin_render_preview(
                bridge_client,
                graph_name=graph_name,
                output_path=output_path,
                max_width_px=max_width_px,
                target=target,
            )
        )

    @mcp.tool()
    def origin_export_figure(
        graph_name: str,
        output_path: str,
        fmt: ExportFormat = "png",
        dpi: int = 600,
        width_px: int | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Export a publication figure (default PNG-only; PDF only if requested) at target DPI."""
        return _execute_tool(
            lambda: impl.origin_export_figure(
                bridge_client,
                graph_name=graph_name,
                output_path=output_path,
                fmt=fmt,
                dpi=dpi,
                width_px=width_px,
                target=target,
            )
        )

    @mcp.tool()
    def origin_run_labtalk(
        script: str,
        capture_log: bool = True,
        allow_unsafe: bool = False,
        timeout_s: float = 30.0,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Run LabTalk with type-log capture, static syntax guard, and UI-block detection."""
        return _execute_tool(
            lambda: impl.origin_run_labtalk(
                bridge_client,
                script=script,
                capture_log=capture_log,
                allow_unsafe=allow_unsafe,
                timeout_s=timeout_s,
                target=target,
            )
        )

    # Older FastMCP versions serialize a returned CallToolResult as ordinary data.
    # Set the flag on the SDK's final wire result, leaving direct calls unchanged.
    handlers = mcp._mcp_server.request_handlers
    dispatch = handlers[CallToolRequest]

    async def call_tool(request: CallToolRequest) -> ServerResult:
        response = await dispatch(request)
        result = response.root
        if isinstance(result, CallToolResult) and not result.isError:
            envelope = getattr(result, "structuredContent", None)
            if envelope is None and result.content and isinstance(result.content[0], TextContent):
                with contextlib.suppress(json.JSONDecodeError):
                    envelope = json.loads(result.content[0].text)
            if isinstance(envelope, dict) and envelope.get("ok") is False:
                result.isError = True
        return response

    handlers[CallToolRequest] = call_tool
    return mcp
