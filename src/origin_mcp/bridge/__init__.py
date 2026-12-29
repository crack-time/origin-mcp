"""Zero-dependency Windows Origin 2027 embedded bridge package.

Every module in this package (except ``installer.py`` when invoked from the CLI)
uses only the Python standard library and Origin's bundled ``originpro`` module
so it can be deployed directly into Origin 2027's embedded Python runtime.
"""

from __future__ import annotations

from origin_mcp.bridge.dispatcher import (
    ThreadPumpDispatcher,
    UiDispatcher,
    UiHealthSnapshot,
    Win32MessagePumpDispatcher,
    create_default_dispatcher,
)
from origin_mcp.bridge.runtime import EmbeddedOriginRuntime, OriginRuntime
from origin_mcp.bridge.server import (
    OriginBridgeServer,
    get_active_bridge,
    start_bridge,
    stop_bridge,
)
from origin_mcp.bridge.ux import BridgeStatusIndicator, FloatingStatusPill

__all__ = [
    "BridgeStatusIndicator",
    "EmbeddedOriginRuntime",
    "FloatingStatusPill",
    "OriginBridgeServer",
    "OriginRuntime",
    "ThreadPumpDispatcher",
    "UiDispatcher",
    "UiHealthSnapshot",
    "Win32MessagePumpDispatcher",
    "create_default_dispatcher",
    "get_active_bridge",
    "start_bridge",
    "stop_bridge",
]
