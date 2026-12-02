"""Opt-in, billable Claude Code read/approve/edit check in a synthetic Git repository."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from personal_ai_hub import store


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="explicit model override for the configured provider")
    args = parser.parse_args()
    binary = shutil.which("claude.exe") or shutil.which("claude")
    if not binary:
        parser.error("Claude Code executable not found")
    with tempfile.TemporaryDirectory(prefix="pah-model-e2e-") as temp:
        root = Path(temp)
        data = root / "hub"
        repo = root / "fixture"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        marker = "PAH-" + uuid4().hex[:10]
        original = "INITIAL-" + uuid4().hex[:10]
        target = repo / "sample.txt"
        target.write_text(original + "\n", encoding="utf-8")
        subprocess.run(["git", "add", "sample.txt"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "Synthetic test input"], cwd=repo, check=True)

        def cli(*args, stdin=None):
            proc = subprocess.run([sys.executable, "-X", "utf8", "-m", "personal_ai_hub", "--home", str(data), *args],
                                  cwd=ROOT, input=stdin, capture_output=True, encoding="utf-8", timeout=285)
            if proc.returncode:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
                raise RuntimeError(detail)
            return json.loads(proc.stdout)

        cli("init")
        note = store.add_private(data, "e2e-model", "Acceptance marker", marker)
        store.publish(data, note)
        policy = cli("policy", "set", "--project", "e2e-model", "--agent", "claude-code", "--scope", "repo-write",
                     "--repo", str(repo), "--binary", binary, "--from-cc-switch",
                     *(["--model", args.model] if args.model else []))
        print("Policy bound:", policy["destination"], policy["model"], flush=True)
        question = ("Read sample.txt. Propose replacing its entire content with the acceptance marker from "
                    "the supplied shared fact, followed by one newline. Name the file, its original value, "
                    "and the exact new value in your proposal. No other changes.")
        result = cli("repo-delegate", "analyze", "--project", "e2e-model", "--stdin", stdin=question)
        proposal = result["proposal"]
        if not all(s in proposal for s in (marker, "sample.txt", original)):
            raise RuntimeError("Response did not verify reading the synthetic file and published marker")
        dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True)
        if dirty:
            raise RuntimeError(f"Read-only analysis modified repository: {dirty!r}")
        print("Real model returned the marker and original file content; analysis left the tree unchanged.", flush=True)
        plan = result["plans"]["edit_only"]
        applied = cli("repo-delegate", "run", plan["id"], "--approve", plan["approval_sha256"])
        if applied["status"] != "completed":
            raise RuntimeError(f"Approved run did not complete: {applied!r}")
        if target.read_text(encoding="utf-8") != marker + "\n":
            raise RuntimeError("Approved edit did not produce the requested file")
        status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True)
        if status.splitlines() != [" M sample.txt"]:
            raise RuntimeError(f"Unexpected git status after approved edit: {status!r}")
        print("Approved real model edit verified in the synthetic repository.", flush=True)


if __name__ == "__main__":
    main()
