"""Live Windows Origin 2027 end-to-end verification suite.

Skipped by default in offline runs. Execute during Phase 3 live verification with:
    uv run pytest tests/e2e_origin_live.py --run-live-origin
"""

from __future__ import annotations

import math
import os
import uuid
from pathlib import Path

import pytest

from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.tools import implementations as impl
from origin_mcp.tools.models import (
    ColumnMetadataSpec,
    CurveStyleSpec,
    DerivedColumnSpec,
    LabelSpec,
    LayerComposeSpec,
    LayerStyleSpec,
    PlotBindingSpec,
    PolarAxisSpec,
    PolarReferenceCircleSpec,
)

pytestmark = pytest.mark.live_origin


def test_live_origin_full_publication_workflow(tmp_path: Path) -> None:
    """End-to-end import -> derive -> 1x3 figure -> style -> drift-proof labels -> PNG preview."""
    client = OriginBridgeClient()

    # 1. Verify bridge & UI-thread health
    status = impl.origin_status(client)
    assert status.connected is True
    assert status.ui_healthy is True

    # 2. Generate synthetic 3-panel DOS dataset CSV & import cleanly via WSL->Windows staging
    csv_file = tmp_path / "e2e_synthetic_dos.csv"
    rows = ["Energy,DOS_Fe_0V,DOS_Fe_1V,DOS_Co_0V,DOS_Co_1V,DOS_Ni_0V,DOS_Ni_1V"]
    for i in range(201):
        e = -5.0 + 10.0 * (i / 200.0)
        fe0 = 0.2 + 3.0 * math.exp(-((e - 0.5) ** 2) / 1.2)
        fe1 = 0.2 + 3.4 * math.exp(-((e - 0.3) ** 2) / 1.2)
        co0 = 0.1 + 2.5 * math.exp(-((e + 0.8) ** 2) / 1.5)
        co1 = 0.1 + 2.8 * math.exp(-((e + 0.6) ** 2) / 1.5)
        ni0 = 0.05 + 0.5 * math.exp(-((e + 1.2) ** 2) / 0.9)
        ni1 = 0.05 + 0.55 * math.exp(-((e + 1.0) ** 2) / 0.9)
        rows.append(f"{e:.4f},{fe0:.4f},{fe1:.4f},{co0:.4f},{co1:.4f},{ni0:.4f},{ni1:.4f}")
    csv_file.write_text("\n".join(rows) + "\n", encoding="utf-8")

    imported = impl.origin_import_table(
        client,
        source_path=str(csv_file),
        folder="/OriginMCP_E2E",
        book_name="E2EDOS",
        long_name="E2E_Synthetic_DOS",
    )
    assert imported.rows == 201
    assert imported.cols == 7

    # 3. Safe derived column (unit scaling without mutating original columns)
    edited = impl.origin_edit_worksheet(
        client,
        book_name=imported.short_name,
        derived_columns=[
            DerivedColumnSpec(
                formula="col(B) * 1.0",
                long_name="DOS_Fe_0V_Copy",
                units="states/eV",
            )
        ],
        column_metadata=[
            ColumnMetadataSpec(column="A", long_name="Energy", units="eV", designation="X")
        ],
    )
    assert edited.cols == 8

    # 4. Compose 1x3 physical-size multi-layer figure (33 x 33 mm panels) with binding assertions
    composed = impl.origin_compose_figure(
        client,
        folder="/OriginMCP_E2E",
        long_name="E2E_1x3_Physical",
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=14.0,
                top_mm=8.0,
                width_mm=33.0,
                height_mm=33.0,
                plots=[
                    PlotBindingSpec(
                        book_short_name=imported.short_name,
                        y_col="B",
                        expected_x_first=-5.0,
                        expected_x_last=5.0,
                    ),
                    PlotBindingSpec(book_short_name=imported.short_name, y_col="C"),
                ],
            ),
            LayerComposeSpec(
                layer_index=2,
                left_mm=56.0,
                top_mm=8.0,
                width_mm=33.0,
                height_mm=33.0,
                plots=[
                    PlotBindingSpec(book_short_name=imported.short_name, y_col="D"),
                    PlotBindingSpec(book_short_name=imported.short_name, y_col="E"),
                ],
            ),
            LayerComposeSpec(
                layer_index=3,
                left_mm=98.0,
                top_mm=8.0,
                width_mm=33.0,
                height_mm=33.0,
                plots=[
                    PlotBindingSpec(book_short_name=imported.short_name, y_col="F"),
                    PlotBindingSpec(book_short_name=imported.short_name, y_col="G"),
                ],
            ),
        ],
    )
    assert composed.nlayers == 3
    assert len(composed.verified_bindings) == 6

    # 5. Publication styling with corner-minor-tick checks
    styled = impl.origin_style_layers(
        client,
        graph_name=composed.short_name,
        layers=[
            LayerStyleSpec(
                layer_index=1,
                x_from=-5.0,
                x_to=5.0,
                x_inc=2.0,
                x_minor_ticks=1,
                y_from=-0.5,
                y_to=4.5,
                y_inc=1.0,
                y_minor_ticks=1,
                curves=[
                    CurveStyleSpec(plot_index=1, color_hex="#444444", width_pt=1.05),
                    CurveStyleSpec(plot_index=2, color_hex="#1A73E8", width_pt=1.05),
                ],
                remove_default_titles=True,
            ),
            LayerStyleSpec(
                layer_index=2,
                x_from=-5.0,
                x_to=5.0,
                x_inc=2.0,
                x_minor_ticks=1,
                y_from=-0.5,
                y_to=4.5,
                y_inc=1.0,
                y_minor_ticks=1,
                curves=[
                    CurveStyleSpec(plot_index=1, color_hex="#444444", width_pt=1.05),
                    CurveStyleSpec(plot_index=2, color_hex="#1A73E8", width_pt=1.05),
                ],
                remove_default_titles=True,
            ),
            LayerStyleSpec(
                layer_index=3,
                x_from=-5.0,
                x_to=5.0,
                x_inc=2.0,
                x_minor_ticks=1,
                y_from=-0.1,
                y_to=0.7,
                y_inc=0.2,
                y_minor_ticks=1,
                curves=[
                    CurveStyleSpec(plot_index=1, color_hex="#444444", width_pt=1.05),
                    CurveStyleSpec(plot_index=2, color_hex="#1A73E8", width_pt=1.05),
                ],
                remove_default_titles=True,
            ),
        ],
        check_corner_minor_ticks=True,
    )
    assert styled.warnings == []

    # 6. Drift-proof 2-round-trip pfit2l + uniform physical dy_mm labels
    placed = impl.origin_place_labels(
        client,
        graph_name=composed.short_name,
        run_pfit2l_first=True,
        labels=[
            LabelSpec(layer_index=1, name="hdrFe", text=r"\b(Fe)", x=0.0, dy_mm=2.5, dy_edge="top"),
            LabelSpec(layer_index=2, name="hdrCo", text=r"\b(Co)", x=0.0, dy_mm=2.5, dy_edge="top"),
            LabelSpec(layer_index=3, name="hdrNi", text=r"\b(Ni)", x=0.0, dy_mm=2.5, dy_edge="top"),
            LabelSpec(layer_index=1, name="xT1", text=r"\b(Energy (eV))", x=0.0, dy_mm=6.0),
            LabelSpec(layer_index=2, name="xT2", text=r"\b(Energy (eV))", x=0.0, dy_mm=6.0),
            LabelSpec(layer_index=3, name="xT3", text=r"\b(Energy (eV))", x=0.0, dy_mm=6.0),
        ],
    )
    assert placed.pfit2l_executed is True
    assert len(placed.labels) == 6

    # 7. Render PNG preview & inspect
    preview_file = tmp_path / "e2e_preview.png"
    preview = impl.origin_render_preview(
        client,
        graph_name=composed.short_name,
        output_path=str(preview_file),
        max_width_px=1600,
    )
    assert preview_file.is_file()
    assert preview.pixel_width > 0
    assert preview.width_mm > 0


def test_live_origin_indexed_native_types_and_paging(tmp_path: Path) -> None:
    """Real regression for same Y/different X, native plot kind and paged inventory."""
    client = OriginBridgeClient()
    status = impl.origin_status(client)
    assert status.connected and status.instance_count == 1 and status.ui_healthy
    target = status.instance_id
    folder = f"/OriginMCP_E2E_Indexed_{uuid.uuid4().hex[:8]}"
    requested_name = f"Idx{uuid.uuid4().hex[:6]}"
    source = tmp_path / "different_from_requested_name.csv"
    source.write_text("X1,Y,X2\n1,2,101\n2,5,102\n3,3,103\n", encoding="utf-8")
    book = impl.origin_import_table(
        client, source_path=str(source), folder=folder, book_name=requested_name, target=target
    )
    assert book.short_name == requested_name
    assert book.long_name == requested_name
    duplicate = impl.origin_import_table(
        client, source_path=str(source), folder=folder, book_name=requested_name, target=target
    )
    assert duplicate.short_name != book.short_name  # no accidental re-use or overwrite
    # Keep the first row numeric so Origin's auto-header detection does not
    # interpret the first missing/text data row as a header.
    mixed = tmp_path / "mixed_values.csv"
    mixed.write_text("X,Y\n0,0\n1,1\n2,missing\n3,3\n4,\n", encoding="utf-8")
    mixed_name = f"Ti Specimen {uuid.uuid4().hex[:4]}"
    mixed_book = impl.origin_import_table(
        client, source_path=str(mixed), folder=folder, book_name=mixed_name, target=target
    )
    assert mixed_book.long_name == mixed_name
    assert mixed_book.short_name != mixed_name
    assert mixed_book.rows == 5
    assert [(point.x, point.y) for point in mixed_book.sample_points] == [
        (0, 0),
        (2, None),
        (4, None),
    ]
    edited = impl.origin_edit_worksheet(
        client,
        book_name=book.short_name,
        target=target,
        column_metadata=[ColumnMetadataSpec(column="C", designation="X")],
    )
    assert edited.columns[2].designation == "X"
    result = impl.origin_compose_figure(
        client,
        folder=folder,
        long_name="Indexed mixed plot regression",
        target=target,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=10,
                top_mm=10,
                width_mm=80,
                height_mm=45,
                plots=[
                    PlotBindingSpec(
                        book_short_name=book.short_name,
                        x_col="A",
                        y_col="B",
                        plot_kind="line",
                        expected_x_first=1,
                        expected_x_last=3,
                    ),
                    PlotBindingSpec(
                        book_short_name=book.short_name,
                        x_col="C",
                        y_col="B",
                        plot_kind="scatter",
                        expected_x_first=101,
                        expected_x_last=103,
                    ),
                ],
            )
        ],
    )
    assert [(d.x_col, d.native_plot_type) for d in result.verified_bindings] == [
        ("A", 200),
        ("C", 201),
    ]
    inspection = impl.origin_inspect_graph(client, graph_name=result.short_name, target=target)
    assert inspection.complete and [(d.x_col, d.native_plot_type) for d in inspection.datasets] == [
        ("A", 200),
        ("C", 201),
    ]
    assert [point.x for point in inspection.datasets[1].samples] == [101, 102, 103]
    listing = impl.origin_list_project(client, target=target)
    assert (
        listing.complete
        and listing.graph_count == len(listing.graphs)
        and listing.workbook_count == len(listing.workbooks)
    )
    assert any(g.short_name == result.short_name for g in listing.graphs)
    assert any(w.short_name == book.short_name for w in listing.workbooks)
    preview = impl.origin_render_preview(
        client,
        graph_name=result.short_name,
        target=target,
        output_path=str(tmp_path / "indexed_type_regression.png"),
        max_width_px=1000,
    )
    assert Path(preview.image_path).is_file() and preview.pixel_width > 0


def test_live_origin_virtual_and_real_matrix_inspection(tmp_path: Path) -> None:
    """Native 3D wireframe and real matrix readbacks must not abort on 2D axis properties."""
    client = OriginBridgeClient()
    status = impl.origin_status(client)
    assert status.connected and status.instance_count == 1 and status.ui_healthy
    target = status.instance_id
    suffix = uuid.uuid4().hex[:6]
    folder = f"/OriginMCP_E2E_Matrix_{suffix}"
    source = tmp_path / "matrix_values.csv"
    source.write_text("A,B,C\n1,2,3\n4,5,6\n7,8,9\n", encoding="utf-8")
    b = impl.origin_import_table(
        client, source_path=str(source), book_name="MatrixQA", folder=folder, target=target
    )
    g = f"Wire{suffix}"
    plot = impl.origin_run_labtalk(
        client,
        target=target,
        script=(
            f"win -a {b.short_name}; "
            "plotvm irng:=1! rowpos:=0 colpos:=0 type:=242 "
            f"ogl:=[<new template:=wirefrm name:={g}>];"
        ),
    )
    assert plot.ok and plot.active_window == g
    info = impl.origin_inspect_graph(client, graph_name=g, target=target)
    assert info.layers[0].is_3d and info.layers[0].z_from is not None
    d = info.datasets[0]
    assert d.native_plot_type == 242 and d.data_kind == "matrix"
    assert (d.matrix_rows, d.matrix_columns, d.n_points) == (3, 3, 9)
    assert d.sample_readback_complete and [s.value for s in d.matrix_samples] == [1, 5, 9]
    assert not info.complete and info.warnings  # 3D tick/label fields explicitly unavailable
    # Create a true matrix and image from the same synthetic worksheet.
    result = impl.origin_run_labtalk(
        client,
        target=target,
        script=f"win -a {b.short_name}; w2m iw:=[{b.short_name}]1!; worksheet -p 220 image;",
    )
    assert result.ok and result.active_window
    real = impl.origin_inspect_graph(client, graph_name=result.active_window, target=target)
    mat = real.datasets[0]
    assert mat.native_plot_type == 220 and mat.data_kind == "matrix"
    assert (mat.matrix_rows, mat.matrix_columns, mat.n_points) == (3, 3, 9)
    assert mat.sample_readback_complete and [s.value for s in mat.matrix_samples] == [1, 5, 9]


def test_live_origin_structured_plots_and_polar_rose(tmp_path: Path) -> None:
    """Live verification of 24-sector polar_bar rose + ref circle, horizontal bar, hist, and box."""
    client = OriginBridgeClient()
    target = os.environ.get("ORIGIN_MCP_LIVE_TARGET")
    assert target and target.startswith("pid:"), (
        "Set ORIGIN_MCP_LIVE_TARGET to a scratch Origin PID"
    )
    status = impl.origin_status(client, target=target)
    assert status.connected and status.ui_healthy and status.instance_id == target
    assert status.project_path == "", "Use an untitled scratch project"
    suffix = uuid.uuid4().hex[:6]
    folder = f"/OriginMCP_E2E_Structured_{suffix}"

    # 1. 24-sector pre-binned rose chart with constant-radius reference circle.
    rose_csv = tmp_path / "rose24.csv"
    rose_rows = ["Angle,Value"]
    for i in range(24):
        ang = 7.5 + 15.0 * i
        # Distinct maxima near 0 and 90 degrees make offset and handedness visible in the PNG.
        val = {0: 1.85, 6: 1.55}.get(i, 0.68 + 0.015 * i)
        rose_rows.append(f"{ang:.2f},{val:.4f}")
    rose_csv.write_text("\n".join(rose_rows) + "\n", encoding="utf-8")
    rose_book = impl.origin_import_table(
        client, source_path=str(rose_csv), folder=folder, book_name=f"Rose{suffix}", target=target
    )
    rose_fig = impl.origin_compose_figure(
        client,
        folder=folder,
        long_name="Live_24Sector_Rose",
        fit_page=True,
        target=target,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=20.0,
                top_mm=15.0,
                width_mm=70.0,
                height_mm=70.0,
                plots=[
                    PlotBindingSpec(
                        book_short_name=rose_book.short_name,
                        x_col="A",
                        y_col="B",
                        plot_kind="polar_bar",
                        fill_color_hex="#4C8EDA",
                        border_color_hex="#1F3A5F",
                        bar_gap_pct=18.0,
                        expected_x_first=7.5,
                        expected_x_mid=172.5,
                        expected_x_last=352.5,
                        expected_y_mid=0.845,
                    )
                ],
                polar=PolarAxisSpec(
                    angular_from=0.0,
                    angular_to=360.0,
                    angular_inc=60.0,
                    angular_zero_deg=90.0,
                    angular_direction="cw",
                    radial_from=0.0,
                    radial_to=2.0,
                    radial_inc=0.5,
                    reference_circle=PolarReferenceCircleSpec(
                        radius=1.0,
                        color_hex="#333333",
                        width_pt=0.8,
                        line_style="dash",
                        n_points=361,
                    ),
                ),
            )
        ],
    )
    assert rose_fig.verified_bindings[0].native_plot_type in {203, 230}
    assert rose_fig.verified_bindings[0].n_points == 24
    assert len(rose_fig.layer_scales) == 1 and rose_fig.layer_scales[0].is_polar
    scale = rose_fig.layer_scales[0]
    assert (scale.x_from, scale.x_to, scale.x_inc) == pytest.approx((0, 360, 60))
    assert (scale.y_from, scale.y_to, scale.y_inc) == pytest.approx((0, 2, 0.5))
    assert len(rose_fig.reference_circles) == 1
    circle = rose_fig.reference_circles[0]
    assert (circle.native_plot_type, circle.n_points) == (200, 361)
    assert (circle.angular_first, circle.angular_last) == pytest.approx((0, 360))
    assert (circle.radius_first, circle.radius_mid, circle.radius_last) == pytest.approx((1, 1, 1))
    assert any("90 deg" in w and "direction (cw)" in w for w in rose_fig.warnings)
    rose_insp = impl.origin_inspect_graph(client, graph_name=rose_fig.short_name, target=target)
    assert rose_insp.complete
    sectors, outline = rose_insp.datasets
    assert (sectors.book_short_name, sectors.n_points) == (rose_book.short_name, 24)
    assert sectors.native_plot_type in {203, 230}
    assert (outline.book_short_name, outline.native_plot_type, outline.n_points) == (
        circle.helper_book_short_name,
        200,
        361,
    )
    impl.origin_style_layers(
        client,
        graph_name=rose_fig.short_name,
        target=target,
        layers=[
            LayerStyleSpec(
                layer_index=1,
                polar=True,
                x_tick_label_pt=8.5,
                y_tick_label_pt=7.0,
                y_show_labels=False,
                remove_default_titles=True,
                x_major_ticks="out",
                x_minor_tick_dir="both",
                y_major_ticks="out",
                y_minor_tick_dir="both",
            )
        ],
    )
    impl.origin_style_layers(
        client,
        graph_name=rose_fig.short_name,
        target=target,
        layers=[LayerStyleSpec(layer_index=1, polar=True, y_major_ticks="in")],
    )
    impl.origin_style_layers(
        client,
        graph_name=rose_fig.short_name,
        target=target,
        layers=[LayerStyleSpec(layer_index=1, polar=True, x_minor_tick_dir="in")],
    )
    styled = impl.origin_inspect_graph(client, graph_name=rose_fig.short_name, target=target)
    assert (styled.layers[0].x_ticks, styled.layers[0].y_ticks) == (6, 13)
    rose_png = impl.origin_render_preview(
        client,
        graph_name=rose_fig.short_name,
        target=target,
        output_path=str(tmp_path / "rose24_preview.png"),
        max_width_px=1200,
    )
    assert Path(rose_png.image_path).is_file() and rose_png.pixel_width > 0

    # 2. Horizontal bar (215) with bar styling switches.
    bar_csv = tmp_path / "hbar.csv"
    bar_csv.write_text("Category,Score\n1,12.5\n2,18.0\n3,9.2\n4,21.4\n", encoding="utf-8")
    bar_book = impl.origin_import_table(
        client, source_path=str(bar_csv), folder=folder, book_name=f"HBar{suffix}", target=target
    )
    bar_fig = impl.origin_compose_figure(
        client,
        folder=folder,
        long_name="Live_Horizontal_Bar",
        target=target,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=18.0,
                top_mm=12.0,
                width_mm=65.0,
                height_mm=45.0,
                plots=[
                    PlotBindingSpec(
                        book_short_name=bar_book.short_name,
                        x_col="A",
                        y_col="B",
                        plot_kind="bar",
                        fill_color_hex="#E06C75",
                        border_color_hex="#282C34",
                        bar_gap_pct=20.0,
                        expected_x_first=1.0,
                        expected_x_last=4.0,
                    )
                ],
            )
        ],
    )
    assert bar_fig.verified_bindings[0].native_plot_type == 215
    bar_insp = impl.origin_inspect_graph(client, graph_name=bar_fig.short_name, target=target)
    assert bar_insp.complete and bar_insp.datasets[0].native_plot_type == 215

    # 3. Univariate histogram (219) and box (206) compose + inspect.
    dist_csv = tmp_path / "dist.csv"
    dist_values = [round(10.0 + 2.5 * math.sin(i * 0.3), 4) for i in range(40)]
    dist_rows = ["Index,Sample"] + [f"{i},{v}" for i, v in enumerate(dist_values)]
    dist_csv.write_text("\n".join(dist_rows) + "\n", encoding="utf-8")
    dist_book = impl.origin_import_table(
        client, source_path=str(dist_csv), folder=folder, book_name=f"Dist{suffix}", target=target
    )
    for kind, expected_id in (("histogram", 219), ("box", 206)):
        fig = impl.origin_compose_figure(
            client,
            folder=folder,
            long_name=f"Live_{kind}",
            target=target,
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=18.0,
                    top_mm=12.0,
                    width_mm=65.0,
                    height_mm=45.0,
                    plots=[
                        PlotBindingSpec(
                            book_short_name=dist_book.short_name,
                            y_col="B",
                            plot_kind=kind,  # type: ignore[arg-type]
                        )
                    ],
                )
            ],
        )
        assert fig.verified_bindings[0].native_plot_type == expected_id
        assert fig.verified_bindings[0].data_kind == "y"
        insp = impl.origin_inspect_graph(client, graph_name=fig.short_name, target=target)
        assert insp.complete
        assert insp.datasets[0].native_plot_type == expected_id
        assert insp.datasets[0].data_kind == "y"
        ds = insp.datasets[0]
        assert (ds.book_short_name, ds.y_col, ds.n_points) == (dist_book.short_name, "B", 40)
        assert [point.y for point in ds.samples] == pytest.approx(
            (dist_values[0], dist_values[19], dist_values[-1])
        )
