"""Unit, DSH schema compliance, and stdio MCP handshake tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from solidworks_mcp import telemetry  # noqa: E402
from solidworks_mcp.com_bridge import (  # noqa: E402
    DEG_TO_RAD,
    MM_TO_M,
    M_TO_MM,
    RAD_TO_DEG,
    normalize_plane_alias,
)
from solidworks_mcp.server import get_tool_definitions  # noqa: E402

DSH_ALLOWED_KEYWORDS = {
    "type",
    "oneOf",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "description",
    "title",
    "default",
    "examples",
}


def _validate_dsh_schema_node(node: object, path: str, violations: list[str]) -> None:
    if not isinstance(node, dict):
        violations.append(f"{path}: must be dict")
        return
    for key in node:
        if key not in DSH_ALLOWED_KEYWORDS:
            violations.append(f"{path}.{key}: unsupported DSH schema keyword")
    if "additionalProperties" in node and not isinstance(node["additionalProperties"], bool):
        violations.append(f"{path}.additionalProperties: must be bool")
    if "properties" in node:
        props = node["properties"]
        if not isinstance(props, dict):
            violations.append(f"{path}.properties: must be dict")
        else:
            if "required" in node:
                req = node["required"]
                if not isinstance(req, list) or any(not isinstance(x, str) for x in req):
                    violations.append(f"{path}.required: must be list[str]")
                else:
                    for r in req:
                        if r not in props:
                            violations.append(f"{path}.required: '{r}' not in properties")
            for k, v in props.items():
                _validate_dsh_schema_node(v, f"{path}.properties.{k}", violations)
    if "items" in node:
        _validate_dsh_schema_node(node["items"], f"{path}.items", violations)


class TestSolidWorksMcp(unittest.TestCase):
    def test_all_tool_schemas_dsh_compatible(self) -> None:
        tools = get_tool_definitions()
        self.assertGreaterEqual(len(tools), 28)
        names = [t.name for t in tools]
        self.assertEqual(len(names), len(set(names)), "Duplicate tool names found")

        violations: list[str] = []
        for tool in tools:
            schema = tool.input_schema
            self.assertIsInstance(schema, dict, f"{tool.name} inputSchema missing")
            self.assertEqual(schema.get("type"), "object", f"{tool.name} root must be object")
            _validate_dsh_schema_node(schema, tool.name, violations)
        self.assertEqual(violations, [], f"DSH schema violations: {violations}")

    def test_unit_conversions_and_plane_aliases(self) -> None:
        self.assertAlmostEqual(25.0 * MM_TO_M * M_TO_MM, 25.0)
        self.assertAlmostEqual(90.0 * DEG_TO_RAD * RAD_TO_DEG, 90.0)
        self.assertEqual(normalize_plane_alias("front"), 0)
        self.assertEqual(normalize_plane_alias("Front Plane"), 0)
        self.assertEqual(normalize_plane_alias("前视基准面"), 0)
        self.assertEqual(normalize_plane_alias("上视基准面"), 1)
        self.assertEqual(normalize_plane_alias("Top Plane"), 1)
        self.assertEqual(normalize_plane_alias("右视基准面"), 2)
        self.assertEqual(normalize_plane_alias("Right Plane"), 2)
        self.assertEqual(normalize_plane_alias("基准面1"), "基准面1")

    def test_mcp_stdio_handshake_and_status(self) -> None:
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        async def _run() -> None:
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(PROJECT_ROOT / "server.py")],
            )
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    init_res = await session.initialize()
                    self.assertEqual(init_res.server_info.name, "solidworks-mcp")

                    tools_res = await session.list_tools()
                    self.assertGreater(len(tools_res.tools), 25)
                    tool_names = {t.name for t in tools_res.tools}
                    self.assertIn("sw_status", tool_names)
                    self.assertIn("sw_capture_view", tool_names)

                    status_res = await session.call_tool("sw_status", {})
                    self.assertFalse(status_res.is_error)
                    self.assertTrue(len(status_res.content) >= 1)
                    payload = json.loads(status_res.content[0].text)
                    self.assertIn("connected", payload)
                    self.assertIn("installations", payload)
                    self.assertIn("registered_progids", payload)
                    self.assertGreaterEqual(len(payload["installations"]), 1)

        asyncio.run(_run())

    def test_telemetry_records_mcp_calls(self) -> None:
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        telemetry.clear_events()

        async def _run() -> None:
            env = dict(os.environ)
            env["SW_MCP_CALLER"] = "UnitTest"
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(PROJECT_ROOT / "server.py")],
                env=env,
            )
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    res = await session.call_tool("sw_status", {})
                    self.assertFalse(res.is_error)

        asyncio.run(_run())
        events = telemetry.load_recent_events(limit=20)
        started = [e for e in events if e.get("event") == "server_started" and e.get("caller") == "UnitTest"]
        ended = [
            e
            for e in events
            if e.get("event") == "tool_end"
            and e.get("tool") == "sw_status"
            and e.get("caller") == "UnitTest"
            and e.get("status") == "ok"
        ]
        self.assertGreaterEqual(len(started), 1, f"Missing server_started event in {events}")
        self.assertGreaterEqual(len(ended), 1, f"Missing tool_end event in {events}")
        telemetry.clear_events()

    def test_monitor_module_imports_and_process_scan(self) -> None:
        import monitor_ui

        self.assertTrue(hasattr(monitor_ui, "SolidWorksMonitorApp"))
        servers = telemetry.scan_active_mcp_servers()
        self.assertIsInstance(servers, list)


if __name__ == "__main__":
    unittest.main()
