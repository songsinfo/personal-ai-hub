import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from personal_ai_hub import access_mcp, auth_policy, daemon, episodes, store


class _FakeSigningKey:
    def __init__(self, key):
        self.key = key


class AccessMcpFlowbackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pah-access-mcp-")
        self.home = Path(self._tmp.name) / "home"
        store.initialize(self.home)
        auth_policy.ensure_auth_store(self.home)
        self.priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pub_key = self.priv_key.public_key()

    def tearDown(self):
        self._tmp.cleanup()

    def _make_jwt(self, *, email: str = "owner@example.com", aud: str = "aud-123", typ: str = "app") -> str:
        return jwt.encode(
            {
                "iss": "https://team.cloudflareaccess.com",
                "aud": aud,
                "email": email,
                "type": typ,
                "exp": 4102444800,
            },
            self.priv_key,
            algorithm="RS256",
        )

    def test_connection_capabilities_and_expiry(self):
        from personal_ai_hub import memory_consolidator, obsidian_index
        from contextlib import closing
        vault = self.home.parent / "allowed"
        vault.mkdir()
        other = self.home.parent / "private"
        other.mkdir()
        auth_policy.add_obsidian_dir(self.home, str(vault))
        (vault / "a.md").write_text("keyword include-me", encoding="utf-8")
        (other / "b.md").write_text("keyword forbidden", encoding="utf-8")
        obsidian_index.sync_obsidian_index(self.home, [str(vault), str(other)])
        with closing(memory_consolidator._open_mem_db(self.home)) as db, db:
            for project in ("demo", "forbidden"):
                db.execute("""INSERT INTO memory_items(id,kind,project,origin,content,norm_content,created_at,updated_at)
                              VALUES(?,'fact',?,'manual',?,'keyword','','')""", (project, project, "keyword " + project))
        with self.assertRaises(ValueError):
            auth_policy.issue_connection(self.home, "test", "demo", ["obsidian.read"], vault=other)
        token = auth_policy.issue_connection(self.home, "test", "demo", ["memory.read", "obsidian.read"],
                                             ttl_days=1, vault=vault)
        app = daemon.create_app(self.home)

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:18765") as client:
                for tool, expected in (("search_obsidian", "include-me"), ("search_memory", "keyword demo")):
                    response = await client.post("/mcp/demo", headers={
                        "Authorization": "Bearer " + token["token"], "Accept": "application/json, text/event-stream"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": tool, "arguments": {"query": "keyword"}}})
                    self.assertIn(expected, response.text)
                    self.assertNotIn("forbidden", response.text)
        asyncio.run(exercise())
        with patch.object(auth_policy.time, "time", return_value=4102444800):
            with self.assertRaises(PermissionError):
                auth_policy.authenticate_client_token(self.home, token["token"])

    def test_independent_project_connections(self):
        auth_policy.register_project_source(self.home, "demo", self.home.parent)
        first = auth_policy.issue_connection(self.home, "same", "demo")
        second = auth_policy.issue_connection(self.home, "same", "demo", ["sessions.read"])
        sid = episodes.record_web_episode(self.home, client="mock", project="demo", title="x", text="visible")
        other = episodes.record_web_episode(self.home, client="mock", project="other", title="x", text="hidden")
        app = daemon.create_app(self.home)

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:18765") as client:
                async def request(connection, target=None):
                    params = {"name": "get_session_turns", "arguments": {"session_id": target}} if target else {}
                    return await client.post("/mcp/demo", headers={
                        "Authorization": "Bearer " + connection["token"],
                        "Accept": "application/json, text/event-stream",
                    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call" if target else "tools/list",
                             "params": params})

                self.assertNotIn("get_session_turns", (await request(first)).text)
                self.assertNotIn("visible", (await request(first, sid)).text)
                self.assertIn("get_session_turns", (await request(second)).text)
                self.assertIn("visible", (await request(second, sid)).text)
                self.assertNotIn("hidden", (await request(second, other)).text)
                rotated = auth_policy.manage_connection(self.home, "rotate", second["connection_id"])
                self.assertEqual((await request(second)).status_code, 403)
                auth_policy.manage_connection(self.home, "narrow", second["connection_id"])
                self.assertNotIn("get_session_turns", (await request(rotated)).text)
                auth_policy.manage_connection(self.home, "revoke", second["connection_id"])
                self.assertEqual((await request(rotated)).status_code, 403)
                self.assertEqual((await request(first)).status_code, 200)

        asyncio.run(exercise())

    def test_http_mcp_propose_memory_sanitizes_and_records_episode(self):
        tok = auth_policy.issue_client_token(
            self.home,
            client="remote-web",
            projects=["demo-proj"],
            allow_proposals=True,
        )["token"]
        app = daemon.create_app(self.home)

        async def run_req():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18765",
            ) as client:
                r = await client.post(
                    "/mcp/demo-proj",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "propose_memory",
                            "arguments": {
                                "title": "网页端讨论结论",
                                "body": "采用本地脱敏回流方案，不要泄露 sk-1234567890abcdef1234567890abcdef。",
                            },
                        },
                    },
                )
                return r

        resp = asyncio.run(run_req())
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertFalse(payload["result"].get("isError", False))

        inbox_items = store.proposals(self.home)
        self.assertEqual(len(inbox_items), 1)
        self.assertEqual(inbox_items[0]["title"], "网页端讨论结论")
        self.assertNotIn("sk-1234567890abcdef", inbox_items[0]["body"])

        found = episodes.search_sessions(self.home, "脱敏回流方案", limit=3, auto_sync=False)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["source"], "web")
        self.assertNotIn("sk-1234567890abcdef", found[0]["excerpt"])

    def test_access_mcp_guards_paths_jwt_and_opt_in_proposals(self):
        ro_tok = auth_policy.issue_client_token(
            self.home,
            client="remote-ro",
            projects=["demo-proj"],
            allow_proposals=False,
        )["token"]
        prop_tok = auth_policy.issue_client_token(
            self.home,
            client="remote-prop",
            projects=["demo-proj"],
            allow_proposals=True,
        )["token"]

        good_jwt = self._make_jwt()

        async def call_app(app, path: str, headers: dict[str, str], body: dict | None = None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18766",
            ) as client:
                return await client.post(path, headers=headers, json=body or {})

        with patch.object(
            jwt.PyJWKClient,
            "get_signing_key_from_jwt",
            return_value=_FakeSigningKey(self.pub_key),
        ):
            # Default: allow_proposals=False rejects proposal token and non-target paths
            ro_app = access_mcp.create_app(
                self.home,
                "demo-proj",
                "https://team.cloudflareaccess.com",
                "aud-123",
                "owner@example.com",
                ro_tok,
            )
            r_404 = asyncio.run(call_app(ro_app, "/api/v1/brief-pack", {"cf-access-jwt-assertion": good_jwt}))
            self.assertEqual(r_404.status_code, 404)

            r_no_jwt = asyncio.run(call_app(ro_app, "/mcp/demo-proj", {}))
            self.assertEqual(r_no_jwt.status_code, 403)

            r_prop_denied = asyncio.run(
                call_app(
                    ro_app,
                    "/mcp/demo-proj",
                    {
                        "cf-access-jwt-assertion": good_jwt,
                        "Authorization": f"Bearer {prop_tok}",
                    },
                )
            )
            self.assertEqual(r_prop_denied.status_code, 403)

            # Opt-in: allow_proposals=True permits proposal token and strips browser Origin
            prop_app = access_mcp.create_app(
                self.home,
                "demo-proj",
                "https://team.cloudflareaccess.com",
                "aud-123",
                "owner@example.com",
                prop_tok,
                allow_proposals=True,
            )
            r_ok = asyncio.run(
                call_app(
                    prop_app,
                    "/mcp/demo-proj",
                    {
                        "cf-access-jwt-assertion": good_jwt,
                        "Origin": "https://gemini.google.com",
                        "Accept": "application/json, text/event-stream",
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/list",
                        "params": {},
                    },
                )
            )
            self.assertEqual(r_ok.status_code, 200)
            tool_names = {t["name"] for t in r_ok.json()["result"]["tools"]}
            self.assertIn("propose_memory", tool_names)
            self.assertIn("search_context", tool_names)

            # /mcp/assistant returns 404 when assistant_token is not enabled
            r_no_asst = asyncio.run(call_app(prop_app, "/mcp/assistant", {"cf-access-jwt-assertion": good_jwt}))
            self.assertEqual(r_no_asst.status_code, 404)

            # With dedicated assistant_token, /mcp/assistant works and stays strictly isolated from project tokens
            asst_tok = auth_policy.issue_client_token(
                self.home,
                client="remote-assistant",
                projects=["assistant"],
                allow_proposals=False,
            )["token"]
            both_app = access_mcp.create_app(
                self.home,
                "demo-proj",
                "https://team.cloudflareaccess.com",
                "aud-123",
                "owner@example.com",
                prop_tok,
                allow_proposals=True,
                assistant_token=asst_tok,
            )
            r_asst = asyncio.run(
                call_app(
                    both_app,
                    "/mcp/assistant",
                    {
                        "cf-access-jwt-assertion": good_jwt,
                        "Accept": "application/json, text/event-stream",
                    },
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                )
            )
            self.assertEqual(r_asst.status_code, 200)
            asst_tools = {t["name"] for t in r_asst.json()["result"]["tools"]}
            self.assertIn("search_obsidian", asst_tools)
            self.assertIn("ask_agent", asst_tools)
            self.assertIn("get_recent_sessions", asst_tools)
            self.assertNotIn("search_notion", asst_tools)

            # Project token cannot access /mcp/assistant; assistant token cannot access /mcp/demo-proj
            r_cross1 = asyncio.run(
                call_app(
                    both_app,
                    "/mcp/assistant",
                    {"cf-access-jwt-assertion": good_jwt, "Authorization": f"Bearer {ro_tok}"},
                )
            )
            self.assertEqual(r_cross1.status_code, 403)
            r_cross2 = asyncio.run(
                call_app(
                    both_app,
                    "/mcp/demo-proj",
                    {"cf-access-jwt-assertion": good_jwt, "Authorization": f"Bearer {asst_tok}"},
                )
            )
            self.assertEqual(r_cross2.status_code, 403)

            # Merged endpoint: include_assistant=True exposes project + assistant tools on /mcp/demo-proj
            merged_tok = auth_policy.issue_client_token(
                self.home,
                client="remote-merged",
                projects=["demo-proj", "assistant"],
                allow_proposals=True,
            )["token"]
            merged_app = access_mcp.create_app(
                self.home,
                "demo-proj",
                "https://team.cloudflareaccess.com",
                "aud-123",
                "owner@example.com",
                merged_tok,
                allow_proposals=True,
                include_assistant=True,
            )
            r_merged = asyncio.run(
                call_app(
                    merged_app,
                    "/mcp/demo-proj",
                    {
                        "cf-access-jwt-assertion": good_jwt,
                        "Accept": "application/json, text/event-stream",
                    },
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
                )
            )
            self.assertEqual(r_merged.status_code, 200)
            merged_tools = {t["name"] for t in r_merged.json()["result"]["tools"]}
            self.assertTrue(
                {
                    "search_context",
                    "get_session_brief",
                    "propose_memory",
                    "search_obsidian",
                    "get_core_memory",
                    "search_memory",
                    "get_recent_sessions",
                    "search_sessions",
                    "get_session_turns",
                    "list_sources",
                    "ask_agent",
                    "get_task_result",
                }.issubset(merged_tools)
            )


if __name__ == "__main__":
    unittest.main()
