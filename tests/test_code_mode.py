"""Standard-library regressions for Code Mode's bounded grammar."""

import unittest

from blender_mcp.code_mode import code_mode_enabled, run_code_mode


class CodeModeTests(unittest.TestCase):
    def test_mode_defaults_off_and_cli_overrides_environment(self):
        for value in (None, "", "0", "off", "false", "unexpected"):
            self.assertFalse(code_mode_enabled(None, value))
        for value in ("1", "on", " TRUE "):
            self.assertTrue(code_mode_enabled(None, value))
        self.assertFalse(code_mode_enabled(False, "true"))
        self.assertTrue(code_mode_enabled(True, "false"))

    def test_composes_results_and_projects_fields(self):
        actions = {"status": lambda: {"connected": True}, "counts": lambda: {"count": 3}}
        result = run_code_mode(
            "const a = await tools.status({}); const b = await tools.counts({}); "
            "return [a.connected, b];",
            actions,
        )
        self.assertEqual(result, {"result": [True, {"count": 3}]})

    def test_invalid_code_does_not_make_any_call(self):
        called = []
        actions = {"status": lambda: called.append(True)}
        prefix = "const a = await tools.status({}); "
        invalid = (
            prefix + "const b = await tools.unavailable({}); return a;",
            prefix + "const a = await tools.status({}); return a;",
            prefix + "return b;",
            prefix + "return a.connected + 1;",
            prefix + "return []",
            prefix + "return [" + ",".join(["a"] * 9) + "]",
            'const a = await tools.status({"args": 1}); return a;',
            " " * 4097 + prefix + "return a;",
            "; ".join(f"const x{i} = await tools.status({{}})" for i in range(9)) + "; return x0;",
        )
        for script in invalid:
            with self.subTest(script=script[:120]), self.assertRaises(ValueError):
                run_code_mode(script, actions)
        self.assertEqual(called, [])

    def test_unavailable_return_field_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unavailable field"):
            run_code_mode(
                "const a = await tools.status({}); return a.missing;",
                {"status": lambda: {"connected": False}},
            )


class BlenderRegistrationTests(unittest.TestCase):
    def test_optional_tool_does_not_change_legacy_list(self):
        import asyncio

        from blender_mcp import server

        async def names():
            return {tool.name for tool in await server.mcp.list_tools()}

        default = asyncio.run(names())
        self.assertNotIn("code_mode", default)
        try:
            server._configure_code_mode(True)
            self.assertEqual(asyncio.run(names()), default | {"code_mode"})
            self.assertIs(server._parse_server_args(["--code-mode"]).code_mode, True)
            self.assertIs(server._parse_server_args(["--no-code-mode"]).code_mode, False)
        finally:
            server._configure_code_mode(False)
        self.assertEqual(asyncio.run(names()), default)

    def test_live_scene_counts_through_mcp_stops_at_read_only_boundary(self):
        import asyncio
        from contextlib import asynccontextmanager
        import json
        from unittest.mock import patch

        from mcp.shared.memory import create_connected_server_and_client_session

        from blender_mcp import server

        class FakeBlender:
            """Synthetic addon speaking the existing JSON command protocol."""

            def __init__(self):
                self.requests = []
                self.timeout = None
                self.chunks = []
                self.result = None
                self.closed = False

            def sendall(self, request):
                self.requests.append(json.loads(request))
                response = json.dumps(self.result).encode("ascii")
                self.chunks = [response[:11], response[11:]]

            def recv(self, size):
                chunk = self.chunks.pop(0)
                if len(chunk) > size:
                    self.chunks.insert(0, chunk[size:])
                return chunk[:size]

            def settimeout(self, timeout):
                self.timeout = timeout

            def gettimeout(self):
                return self.timeout

            def close(self):
                self.closed = True

        @asynccontextmanager
        async def no_live_blender(_):
            yield {}

        fake = FakeBlender()
        connection = server.BlenderConnection(host="unused.invalid", port=9876, sock=fake)
        script = "const a = await tools.scene_counts({}); const b = await tools.scene_counts({}); return [a, b.object_count];"

        def body(reply):
            self.assertFalse(reply.isError, reply.content)
            return reply.structuredContent or json.loads(reply.content[0].text)

        async def run():
            async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                self.assertIn("code_mode", names)
                for count in (3101, 4022):
                    fake.result = {"status": "success", "result": {"object_count": count}}
                    reply = await client.call_tool("code_mode", {"script": script})
                    self.assertFalse(reply.isError)
                    self.assertEqual(
                        body(reply),
                        {"result": [{"available": True, "object_count": count}, count]},
                    )
                self.assertEqual(fake.requests, [{"type": "get_scene_counts", "params": {}}] * 2)

                for refused in (
                    "const x = await tools.get_scene_info({}); return x;",
                    "const x = await tools.scene_counts({}); const y = await tools.write_scene({}); return y;",
                ):
                    reply = await client.call_tool("code_mode", {"script": refused})
                    self.assertTrue(reply.isError)
                self.assertEqual(len(fake.requests), 2)

                for wire_response in (
                    {"status": "error", "message": "old addon"},
                    {"status": "success", "result": {"object_count": True}},
                    {"status": "success", "result": {"object_count": 1, "name": "private"}},
                    {"status": "success", "result": {"object_count": -1}},
                ):
                    fake.result = wire_response
                    reply = await client.call_tool("code_mode", {"script": script})
                    self.assertEqual(
                        body(reply), {"result": [{"available": False, "object_count": None}, None]}
                    )
                self.assertFalse(fake.closed)
                self.assertEqual(fake.requests, [{"type": "get_scene_counts", "params": {}}] * 6)
                self.assertIsNone(fake.timeout)

                fake.result = {"status": "success", "result": {"object_count": 3, "extra": "x" * 4096}}
                reply = await client.call_tool("code_mode", {"script": script})
                self.assertEqual(
                    body(reply), {"result": [{"available": False, "object_count": None}, None]}
                )
                self.assertTrue(fake.closed)
                self.assertIsNone(connection.sock)

                reply = await client.call_tool("code_mode", {"script": script})
                self.assertEqual(
                    body(reply), {"result": [{"available": False, "object_count": None}, None]}
                )
                self.assertEqual(len(fake.requests), 7)

        try:
            server._configure_code_mode(True)
            with (
                patch.object(server, "_blender_connection", connection),
                patch.object(server.mcp._mcp_server, "lifespan", no_live_blender),
                patch.object(connection, "connect", side_effect=AssertionError("must not connect")),
            ):
                asyncio.run(run())
        finally:
            server._configure_code_mode(False)


if __name__ == "__main__":
    unittest.main()
