import asyncio
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from personal_ai_hub import auth_policy, cli, code_review


@contextmanager
def _env_vars(updates: dict[str, str | None]):
    """Mutate only named env keys; avoids patch.dict's clear() which drops empty Windows vars."""
    saved = {k: os.environ.get(k) for k in updates}
    try:
        for k, v in updates.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class PeerReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "data"
        self.repo = Path(tmp.name) / "project with spaces"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        auth_policy.register_project_source(self.home, "demo", str(self.repo))

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false", *args],
            cwd=cwd or self.repo,
        )

    def test_client_only_lists_peer_and_clean_tree_skips_cli(self):
        for client, peer in (("codex", "antigravity"), ("antigravity", "codex")):
            server = code_review.build_server(self.home, client)
            self.assertEqual([t.name for t in asyncio.run(server.list_tools())], ["review_with_" + peer])
            result = code_review.review(self.home, peer, str(self.repo))
            self.assertEqual(result["verdict"], "NO_CHANGES")

    def test_staged_unstaged_untracked_and_nested_calls(self):
        src = self.repo / "example.py"
        src.write_text("original = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "--", src.name], cwd=self.repo, check=True)
        src.write_text("changed = 2\n", encoding="utf-8")
        (self.repo / "empty.py").touch()
        (self.repo / "new.py").write_text("untracked = 3\n", encoding="utf-8")
        cfg = auth_policy.load_runtime_config(self.home, include_env=False)
        cfg.providers.antigravity_model = "from-hub"
        auth_policy.save_runtime_config(self.home, cfg)

        def peer(prompt, **kw):
            for item in ("original = 1", "changed = 2", "empty.py", "new.py", "+untracked = 3", "check this"):
                self.assertIn(item, prompt)
            self.assertEqual(kw["model"], "from-hub")
            self.assertEqual(kw["env_overrides"][code_review.CHILD_MARKER], "1")
            with self.assertRaisesRegex(ValueError, "already running"):
                code_review.review(self.home, "codex", str(self.repo))
            return "Finding\nVERDICT: NEEDS_FIX"

        with patch.object(code_review.executors, "run_antigravity", side_effect=peer):
            res = code_review.review(self.home, "antigravity", str(self.repo), "check this")
        self.assertEqual(res["verdict"], "NEEDS_FIX")
        with patch.object(code_review.os, "environ", {code_review.CHILD_MARKER: "1"}):
            with self.assertRaisesRegex(ValueError, "Nested"):
                code_review.review(self.home, "codex", str(self.repo))
        with patch.object(code_review.executors, "run_codex", return_value="unreadable") as run:
            res = code_review.review(self.home, "codex", str(self.repo), model="override")
            self.assertEqual(run.call_args.kwargs["model"], "override")
            self.assertEqual(res["verdict"], "INCOMPLETE")

    def test_verdict_must_be_a_standalone_final_line(self):
        for answer, expected in (
            ("说明\r\n  **VERDICT: PASS**  \r\n\r\n", "PASS"),
            ("`VERDICT: NEEDS_FIX`。", "NEEDS_FIX"),
            ("```text\nVERDICT:  PASS\n```", "PASS"),
            ("VERDICT: PASS.", "PASS"),
            ("VERDICT: INCOMPLETE", "INCOMPLETE"),
            (" \n", "INCOMPLETE"),
            ("VERDICT: PASS\nMore unreviewed files", "INCOMPLETE"),
            ("Example: VERDICT: PASS", "INCOMPLETE"),
            ("VERDICT: PASS or NEEDS_FIX", "INCOMPLETE"),
            ("**VERDICT: PASS", "INCOMPLETE"),
        ):
            with self.subTest(answer=answer):
                self.assertEqual(code_review._parse_verdict(answer), expected)

    def test_large_packet_uses_file_for_agy_and_stdin_for_codex(self):
        content = "变" * 3000 + "end-of-file"
        (self.repo / "large.txt").write_text(content, encoding="utf-8")

        def fake_cli(argv, stdin, *, cwd, env, timeout_sec):
            self.assertEqual(env[code_review.CHILD_MARKER], "1")
            self.assertNotEqual(Path(cwd), self.repo)
            packet = Path(cwd) / "changes.diff"
            if argv[0] == "agy.exe":
                self.assertEqual(stdin, "")
                self.assertIn("--effort", argv)
                self.assertIn(str(packet), argv[-1])
                self.assertNotIn(content, argv[-1])
                self.assertIn(content, packet.read_text(encoding="utf-8"))
            else:
                self.assertIn(content, stdin)
                self.assertFalse(packet.exists())
            return "**VERDICT: PASS**"

        for reviewer, exe in (("antigravity", "agy.exe"), ("codex", "codex.exe")):
            with (
                self.subTest(reviewer=reviewer),
                patch.object(code_review.executors, "_resolve_binary", return_value=exe),
                patch.object(code_review.executors, "_run_cli", side_effect=fake_cli) as run,
            ):
                result = code_review.review(self.home, reviewer, str(self.repo))
                self.assertEqual(result["verdict"], "PASS")
                self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())

    def test_skipped_entries_cannot_produce_pass(self):
        subprocess.run(["git", "init", "-q", "nested"], cwd=self.repo, check=True)
        (self.repo / "big.txt").write_bytes(b"omitted" * 100)
        (self.repo / "small.py").write_bytes(b"included = True\n")
        with (
            patch.object(code_review, "MAX_UNTRACKED_BYTES", 32),
            patch.object(code_review.executors, "run_codex", return_value="VERDICT: PASS") as run,
        ):
            result = code_review.review(self.home, "codex", str(self.repo))
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertIn("nested/", "\n".join(result["skipped"]))
        self.assertIn("big.txt", "\n".join(result["skipped"]))
        prompt = run.call_args.args[0]
        self.assertIn("+included = True", prompt)
        self.assertNotIn("omitted", prompt)

    def test_untracked_collection_limits_are_cumulative(self):
        for name in ("a", "b", "c"):
            (self.repo / name).write_bytes(b"abcd")
        with (
            patch.object(code_review, "MAX_UNTRACKED_BYTES", 6),
            patch.object(code_review, "MAX_UNTRACKED_FILES", 2),
        ):
            packet, skipped = code_review._collect_changes(self.repo)
        self.assertEqual(packet.count("+abcd"), 1)
        self.assertEqual(len(skipped), 2)

    def test_invalid_workspace(self):
        for repo in (self.home, self.repo.parent):
            with self.subTest(repo=repo), self.assertRaisesRegex(ValueError, "Git"):
                code_review.review(self.home, "codex", str(repo))

    def test_serve_review_dispatch(self):
        for client in ("codex", "antigravity"):
            with self.subTest(client=client), patch.object(code_review, "build_server") as build:
                rc = cli.main(["--home", str(self.home), "serve-review", "--client", client])
                self.assertEqual(rc, 0)
                build.assert_called_once_with(self.home.resolve(), client)
                build.return_value.run.assert_called_once_with()

    def test_binary_and_nodiff_changes_force_incomplete(self):
        (self.repo / ".gitattributes").write_text("*.nodiff -diff\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitattributes"], cwd=self.repo, check=True)
        (self.repo / "staged.bin").write_bytes(b"\x00\x01\x02\x03")
        subprocess.run(["git", "add", "staged.bin"], cwd=self.repo, check=True)
        (self.repo / "tracked.nodiff").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.nodiff"], cwd=self.repo, check=True)
        (self.repo / "tracked.nodiff").write_text("v2\n", encoding="utf-8")
        (self.repo / "untracked.bin").write_bytes(b"\x00\xff\xfe\x00")
        (self.repo / "untracked.nodiff").write_text("secret\n", encoding="utf-8")
        with patch.object(code_review.executors, "run_codex", return_value="VERDICT: PASS"):
            result = code_review.review(self.home, "codex", str(self.repo))
        self.assertEqual(result["verdict"], "INCOMPLETE")
        skipped = "\n".join(result["skipped"])
        for name in ("staged.bin", "tracked.nodiff", "untracked.bin", "untracked.nodiff"):
            self.assertIn(name, skipped)

    def test_untracked_dash_filename_is_diffed_not_stdin(self):
        (self.repo / "-").write_text("literal dash file\n", encoding="utf-8")
        (self.repo / "text.py").write_text("Binary files a/x and b/y differ\n", encoding="utf-8")
        packet, skipped = code_review._collect_changes(self.repo)
        self.assertEqual(skipped, [])
        self.assertIn("+literal dash file", packet)
        self.assertIn("+Binary files a/x and b/y differ", packet)

    def test_dirty_submodule_forces_incomplete(self):
        sub_origin = self.repo.parent / "sub-origin"
        sub_origin.mkdir()
        git_cfg = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run(["git", "init", "-q"], cwd=sub_origin, check=True)
        (sub_origin / "a.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=sub_origin, check=True)
        subprocess.run(["git", *git_cfg, "commit", "-qm", "init"], cwd=sub_origin, check=True)
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "sub"],
            cwd=self.repo,
            check=True,
        )
        subprocess.run(["git", *git_cfg, "commit", "-qm", "add sub"], cwd=self.repo, check=True)
        (self.repo / "sub" / "a.txt").write_text("dirty\n", encoding="utf-8")
        with patch.object(code_review.executors, "run_codex", return_value="VERDICT: PASS"):
            result = code_review.review(self.home, "codex", str(self.repo))
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertIn("sub", "\n".join(result["skipped"]))

    def test_non_utf8_text_forces_incomplete(self):
        tracked = self.repo / "latin1.txt"
        tracked.write_bytes(b"caf\xe9\n")
        subprocess.run(["git", "add", tracked.name], cwd=self.repo, check=True)
        tracked.write_bytes(b"caf\xe8\n")
        (self.repo / "gbk.txt").write_bytes(b"\xc4\xe3\xba\xc3\n")
        with patch.object(code_review.executors, "run_codex", return_value="VERDICT: PASS") as run:
            result = code_review.review(self.home, "codex", str(self.repo))
        self.assertEqual(result["verdict"], "INCOMPLETE")
        skipped = "\n".join(result["skipped"])
        self.assertIn("Non-UTF-8", skipped)
        self.assertIn("gbk.txt", skipped)
        self.assertIn("\ufffd", run.call_args.args[0])

    def test_unregistered_roots_rejected_before_running_git(self):
        nested = self.repo / "nested"
        self.git("init", "-q", str(nested))
        with patch.object(code_review, "_git_output") as git:
            with self.assertRaisesRegex(ValueError, "config add-project"):
                code_review.review(self.home, "codex", str(nested))
            git.assert_not_called()

    def test_review_disables_fsmonitor_and_ignores_git_dir_override(self):
        self.git("config", "core.fsmonitor", "true")
        with _env_vars({"GIT_DIR": str(self.home / "unrelated.git")}):
            self.assertEqual(code_review._git(self.repo, ["config", "--get", "core.fsmonitor"]).strip(), b"false")
            result = code_review.review(self.home, "codex", str(self.repo))
        self.assertEqual(result["verdict"], "NO_CHANGES")

    def test_global_excludes_from_xdg_are_not_sent(self):
        temp = self.repo.parent
        config = temp / "xdg" / "git"
        config.mkdir(parents=True)
        (config / "ignore").write_text("hidden.local\n.env\n", encoding="utf-8")
        (self.repo / "hidden.local").write_bytes(b"private-content")
        (self.repo / ".env").write_bytes(b"private-content")
        with (
            _env_vars({"XDG_CONFIG_HOME": str(config.parent), "HOME": str(temp), "GIT_CONFIG_GLOBAL": None}),
            patch.object(code_review.executors, "run_codex", return_value="VERDICT: PASS") as peer,
        ):
            self.assertEqual(self.git("status", "--porcelain"), b"")
            self.assertEqual(code_review.review(self.home, "codex", str(self.repo))["verdict"], "NO_CHANGES")
            peer.assert_not_called()
            (self.repo / "public.py").write_bytes(b"included = 1\n")
            self.assertEqual(code_review.review(self.home, "codex", str(self.repo))["verdict"], "PASS")
            prompt = peer.call_args.args[0]
            self.assertIn("included = 1", prompt)
            self.assertNotIn("private-content", prompt)
            self.assertNotIn("hidden.local", prompt)

    def test_system_autocrlf_matches_normal_git(self):
        config = self.repo.parent / "system.gitconfig"
        config.write_text("[core]\n    autocrlf = true\n", encoding="utf-8")
        env = {"GIT_CONFIG_SYSTEM": str(config), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": None}
        with _env_vars(env), patch.object(code_review.executors, "run_codex") as peer:
            src = self.repo / "lines.txt"
            src.write_bytes(b"text\r\n")
            self.git("add", "lines.txt")
            self.git("commit", "-qm", "initial")
            # Invalidate the index stat cache so Git has to compare content.
            src.write_bytes(b"text\r\n")
            os.utime(src, (1_700_000_000, 1_700_000_000))
            self.assertEqual(self.git("--no-optional-locks", "status", "--porcelain"), b"")
            self.assertEqual(code_review.review(self.home, "codex", str(self.repo))["verdict"], "NO_CHANGES")
            peer.assert_not_called()

    def test_sensitive_changes_stop_before_calling_peer(self):
        with patch.object(code_review.executors, "run_codex") as peer:
            secret = self.repo / ".env.local"
            secret.write_bytes(b"private-content")
            with _env_vars({"GIT_CONFIG_GLOBAL": os.devnull, "XDG_CONFIG_HOME": str(self.home)}):
                for state in ("untracked", "staged", "deleted"):
                    if state == "staged":
                        self.git("add", "-f", secret.name)
                    if state == "deleted":
                        self.git("commit", "-qm", "initial")
                        secret.unlink()
                    with self.subTest(state=state):
                        result = code_review.review(self.home, "codex", str(self.repo))
                        self.assertEqual(result["verdict"], "INCOMPLETE")
                        self.assertIn(secret.name, result["review"])
                        self.assertNotIn("private-content", str(result))
            peer.assert_not_called()

    def test_model_validation_applies_to_input_and_hub_default(self):
        (self.repo / "a.py").touch()
        with patch.object(code_review.executors, "run_codex") as peer:
            for model in ("a&b", "bad\nname", "--flag", "a" * 129, "a%var%"):
                with self.subTest(model=model), self.assertRaisesRegex(ValueError, "model"):
                    code_review.review(self.home, "codex", str(self.repo), model=model)
            cfg = auth_policy.load_runtime_config(self.home, include_env=False)
            cfg.providers.codex_model = "invalid|name"
            auth_policy.save_runtime_config(self.home, cfg)
            with self.assertRaisesRegex(ValueError, "model"):
                code_review.review(self.home, "codex", str(self.repo))
            peer.assert_not_called()

    def test_unmerged_index_blocks_even_after_choosing_a_side(self):
        src = self.repo / "conflict.txt"
        src.write_bytes(b"base\n")
        self.git("add", src.name)
        self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "peer-change")
        src.write_bytes(b"theirs\n")
        self.git("commit", "-qam", "theirs")
        self.git("checkout", "-q", "-")
        src.write_bytes(b"ours\n")
        self.git("commit", "-qam", "ours")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "peer-change")
        self.git("checkout", "--ours", "--", src.name)
        with patch.object(code_review.executors, "run_codex") as peer:
            result = code_review.review(self.home, "codex", str(self.repo))
            self.assertEqual(result["verdict"], "INCOMPLETE")
            self.assertIn("conflict", result["review"])
            peer.assert_not_called()

    def test_staged_clean_submodule_with_ignore_all_is_incomplete(self):
        sub = self.repo / "sub"
        self.git("init", "-q", str(sub))
        self.git("commit", "--allow-empty", "-qm", "first", cwd=sub)
        self.git("-c", "advice.addEmbeddedRepo=false", "add", "sub")
        self.git("config", "diff.ignoreSubmodules", "all")
        with patch.object(code_review.executors, "run_codex", return_value="VERDICT: PASS"):
            for stage in ("added", "updated"):
                if stage == "updated":
                    self.git("commit", "-qm", "add gitlink")
                    self.git("commit", "--allow-empty", "-qm", "second", cwd=sub)
                    self.git("add", "sub")
                with self.subTest(stage=stage):
                    result = code_review.review(self.home, "codex", str(self.repo))
                    self.assertEqual(result["verdict"], "INCOMPLETE")
                    self.assertIn("Submodule", "\n".join(result["skipped"]))

    def test_staging_during_diff_collection_does_not_send_partial_packet(self):
        src = self.repo / "a.txt"
        src.write_bytes(b"original\n")
        self.git("add", src.name)
        src.write_bytes(b"modified\n")
        git = code_review._git

        def stage_during_diff(root, args):
            data = git(root, args)
            if args[0] == "diff" and "--cached" in args and "--numstat" not in args:
                self.git("add", src.name)
            return data

        with (
            patch.object(code_review, "_git", side_effect=stage_during_diff),
            patch.object(code_review.executors, "run_codex") as peer,
        ):
            result = code_review.review(self.home, "codex", str(self.repo))
            self.assertEqual(result["verdict"], "INCOMPLETE")
            self.assertIn("changed", result["review"])
            peer.assert_not_called()

    def test_same_status_content_edit_during_peer_invalidates_pass(self):
        src = self.repo / "a.txt"
        src.write_bytes(b"original\n")
        self.git("add", src.name)
        src.write_bytes(b"modified\n")

        def edit(*args, **kwargs):
            src.write_bytes(b"new text\n")
            return "VERDICT: PASS"

        with patch.object(code_review.executors, "run_codex", side_effect=edit):
            result = code_review.review(self.home, "codex", str(self.repo))
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertIn("changed", "\n".join(result["skipped"]))

    def test_file_removed_after_status_invalidates_snapshot(self):
        src = self.repo / "vanishing.txt"
        src.write_bytes(b"untracked\n")
        git = code_review._git

        def remove_after_status(root, args):
            data = git(root, args)
            if args[0] == "status":
                src.unlink()
            return data

        with (
            patch.object(code_review, "_git", side_effect=remove_after_status),
            patch.object(code_review.executors, "run_codex") as peer,
        ):
            result = code_review.review(self.home, "codex", str(self.repo))
            self.assertEqual(result["verdict"], "INCOMPLETE")
            self.assertIn("changed", result["review"])
            peer.assert_not_called()

    def test_forced_text_with_nul_does_not_reach_agy_argv(self):
        (self.repo / ".gitattributes").write_bytes(b"*.data diff\n")
        (self.repo / "nul-text.data").write_bytes(b"text\0content\n")
        self.git("add", ".gitattributes", "nul-text.data")
        with patch.object(code_review.executors, "run_antigravity") as peer:
            result = code_review.review(self.home, "antigravity", str(self.repo))
        self.assertEqual(result["verdict"], "INCOMPLETE")
        self.assertIn("NUL", result["review"])
        peer.assert_not_called()
