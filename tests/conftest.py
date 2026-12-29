"""Pytest configuration supporting opt-in live Origin 2027 E2E tests."""

from __future__ import annotations

import os

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-live-origin",
        action="store_true",
        default=False,
        help="Run end-to-end tests against a live Windows Origin 2027 bridge.",
    )


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    run_live = bool(config.getoption("--run-live-origin")) or (
        os.environ.get("ORIGIN_MCP_RUN_LIVE_ORIGIN", "").strip().lower() in {"1", "true", "yes"}
    )
    if run_live:
        return
    skip_marker = pytest.mark.skip(
        reason="Skipped by default; pass --run-live-origin or set ORIGIN_MCP_RUN_LIVE_ORIGIN=1."
    )
    for item in items:
        if "live_origin" in item.keywords:
            item.add_marker(skip_marker)
