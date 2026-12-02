import asyncio
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from personal_ai_hub import browser_demo, store

ROOT = Path(__file__).resolve().parents[1]


class BrowserDemoTests(unittest.TestCase):
    def test_readonly_stdio_target_cannot_read_owner_home(self):
        async def check():
            with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile(mode="w+") as log:
                home = Path(directory) / "owner data"
                home.mkdir()
                store.initialize(home)
                owner = store.add_private(home, "browser-demo", "An owner fact",
                                          "REALOWNER-NEVER-EXPOSE")
                store.publish(home, owner)
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "personal_ai_hub", "--home", str(home), "browser-demo", "serve"],
                    cwd=str(ROOT), env={"PAH_HOME": str(home)},
                )
                async with stdio_client(params, errlog=log) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        listed = (await session.list_tools()).tools
                        self.assertEqual([tool.name for tool in listed], ["search_context"])
                        self.assertNotIn("project", listed[0].inputSchema["properties"])
                        found = await session.call_tool("search_context", {"query": browser_demo.SHARED_QUERY})
                        self.assertFalse(found.isError)
                        [fact] = found.structuredContent["matches"]
                        self.assertIn("cobalt otter", fact["excerpt"])
                        self.assertEqual(found.structuredContent["project"], browser_demo.PROJECT)
                        for query in (browser_demo.PRIVATE_QUERY, browser_demo.OTHER_QUERY,
                                      "REALOWNER-NEVER-EXPOSE"):
                            denied = await session.call_tool("search_context", {"query": query})
                            self.assertFalse(denied.isError)
                            self.assertEqual(denied.structuredContent["matches"], [])
                log.seek(0)
                self.assertIn(f"expected fact ID: {fact['id']}", log.read())
                self.assertEqual(store.search_shared(home, "browser-demo", "REALOWNER-NEVER-EXPOSE")[0]["id"],
                                 owner)

        asyncio.run(check())

    def test_launch_is_local_stdio_and_does_not_forward_user_settings(self):
        with tempfile.TemporaryDirectory(prefix="user path with spaces ") as directory:
            binary = Path(directory) / "tunnel-client.exe"
            binary.touch()
            python = Path(directory) / "venv" / "python.exe"
            with patch.object(sys, "executable", str(python)), patch.object(
                os, "environ", {"CONTROL_PLANE_API_KEY": "synthetic-test-key",
                             "ANTHROPIC_API_KEY": "never-forward",
                             "MCP_SERVER_URL": "https://unwanted.invalid",
                             "PAH_HOME": "owner"},
            ), patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 9)) as runner:
                self.assertEqual(browser_demo.launch(binary, "tunnel_" + "a" * 32), 9)
            (command,), kwargs = runner.call_args
            argument = next(arg for arg in command if arg.startswith("--mcp.command="))
            self.assertEqual(shlex.split(argument.split("=", 1)[1]),
                             [python.as_posix(), "-I", "-m", "personal_ai_hub", "browser-demo", "serve"])
            self.assertIn("--health.listen-addr=127.0.0.1:0", command)
            self.assertIn("--control-plane.api-key=env:CONTROL_PLANE_API_KEY", command)
            self.assertNotIn("synthetic-test-key", str(command))
            self.assertEqual(kwargs["env"], {"CONTROL_PLANE_API_KEY": "synthetic-test-key"})
            self.assertFalse(kwargs["check"])
            self.assertRegex(str(kwargs["cwd"]), re.compile(r"pah-tunnel-"))

    def test_rejects_bad_id_and_missing_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "tunnel-client.exe"
            with self.assertRaisesRegex(ValueError, "absolute path"):
                browser_demo.tunnel_command(binary, "tunnel_" + "a" * 32)
            binary.touch()
            self.assertTrue(browser_demo.tunnel_command(binary, "tunnel_ab12_" + "0" * 32))
            with self.assertRaisesRegex(ValueError, "tunnel_id"):
                browser_demo.tunnel_command(binary, "tunnel_bad\n--other")
