"""Read-only local Git status inspector and worktree state digest calculator."""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _short(text: str, limit: int = 72) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


@dataclass(slots=True)
class GitSnapshot:
    available: bool = False
    branch: str = ""
    head_sha: str = ""
    dirty_files: list[str] = field(default_factory=list)
    recent_commits: list[str] = field(default_factory=list)
    diff_stat: str = ""

    def format_compact(self, max_files: int = 5) -> str:
        if not self.available:
            return "Git: 未绑定本地仓库"
        lines = [f"- 分支: `{_short(self.branch or 'HEAD', 40)}`"]
        if self.dirty_files:
            shown = [f"`{_short(p, 56)}`" for p in self.dirty_files[:max_files]]
            rem = len(self.dirty_files) - len(shown)
            tail = f" 等共 {len(self.dirty_files)} 项变更" if rem > 0 else ""
            lines.append(f"- 未提交变更: {', '.join(shown)}{tail}")
        else:
            lines.append("- 工作区: 干净")
        if self.recent_commits:
            commits = [_short(c, 56) for c in self.recent_commits[:2]]
            lines.append(f"- 最近提交: {' | '.join(commits)}")
        return "\n".join(lines)


def _git_output(repo: Path, args: list[str], timeout: float = 4.0, *, trusted_config: bool = False) -> bytes:
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE"}
    if trusted_config:
        # Registered review roots need the user's ignore and line-ending rules, but
        # never inherit overrides that redirect Git to a different worktree/index.
        allowed.update({"XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
                        "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA"})
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    if not trusted_config:
        env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True,
        timeout=timeout, creationflags=_CREATION_FLAGS,
    ).stdout


def _run_git(repo: Path, args: list[str]) -> tuple[int, str]:
    try:
        return 0, _git_output(repo, args).decode("utf-8", errors="replace").rstrip("\r\n")
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def worktree_digest(repo: Path) -> str:
    """Freeze HEAD, staged objects and the contents of modified and untracked files."""
    try:
        root = Path(os.fsdecode(_git_output(repo, ["rev-parse", "--show-toplevel"]).rstrip(b"\r\n")))
        # The branch header includes the commit ID, also identifying an unborn or detached HEAD.
        status = _git_output(root, ["status", "--porcelain=v2", "--branch", "-z", "--no-renames",
                                    "-uall", "--ignore-submodules=none"])
        digest = hashlib.sha256(status)
        for entry in status.split(b"\0"):
            if entry.startswith(b"? "):
                name = entry[2:]
            elif entry.startswith(b"1 "):
                fields = entry.split(b" ", 8)
                if fields[1][1:] in (b".", b"D"):
                    continue
                name = fields[-1]
            elif entry.startswith(b"u "):
                raise ValueError("resolve repository merge conflicts before freezing a write plan")
            else:
                continue
            path = root / os.fsdecode(name)
            if path.is_symlink():
                digest.update(hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            elif path.is_file():
                with path.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ValueError("cannot freeze repository entry; check for changed submodules or special files")
        return digest.hexdigest()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot verify repository worktree; check the Git repository and create a fresh plan") from exc


def inspect_git_repo(repo_path: Path | str | None, *, include_diff_stat: bool = False) -> GitSnapshot:
    if not repo_path:
        return GitSnapshot(available=False)
    repo = Path(repo_path).expanduser()
    if not repo.is_dir():
        return GitSnapshot(available=False)

    rc, inside = _run_git(repo, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or inside.lower() != "true":
        return GitSnapshot(available=False)

    _, branch = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    _, head_sha = _run_git(repo, ["rev-parse", "HEAD"])
    _, porcelain = _run_git(repo, ["status", "--porcelain"])

    dirty: list[str] = []
    for line in porcelain.splitlines():
        if len(line) >= 4:
            dirty.append(f"{line[:2].strip()}:{line[3:].strip()}")

    _, log_out = _run_git(repo, ["log", "-n", "3", "--pretty=format:%h %s"])
    commits = [c.strip() for c in log_out.splitlines() if c.strip()]

    diff_stat = ""
    if include_diff_stat:
        _, unstaged = _run_git(repo, ["diff", "--stat"])
        _, staged = _run_git(repo, ["diff", "--cached", "--stat"])
        parts = [p for p in (unstaged, f"[staged]\n{staged}" if staged else "") if p]
        diff_stat = "\n".join(parts).strip()

    return GitSnapshot(
        available=True,
        branch=branch,
        head_sha=head_sha,
        dirty_files=dirty,
        recent_commits=commits,
        diff_stat=diff_stat,
    )
