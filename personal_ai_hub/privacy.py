"""Deterministic defense-in-depth secret redaction and 800-token budget helpers."""

from __future__ import annotations

import getpass
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class SanitizeResult:
    text: str
    redactions: int


_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_UNCLOSED_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*$"
)

_SECRET_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:sk-ant-[A-Za-z0-9_\-]{16,}|sk-[A-Za-z0-9_\-]{20,}|cr_[A-Za-z0-9_\-]{20,}|pah_[A-Za-z0-9_\-]{24,})\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{25,})\b"),
    re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{35}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_\-]{32,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
)

_CONN_URI_RE = re.compile(
    r"\b((?:postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|mongodb(?:\+srv)?|redis|rediss|amqp)://[^:\s/\"']+:)([^@\s\"']+)(@)"
)

_ENV_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|API_KEY|AUTH_TOKEN|ACCESS_TOKEN|PRIVATE_KEY|BOT_TOKEN)[A-Z0-9_]*)\s*([:=])\s*([\"']?)([^\s\"'#\r\n]{6,})\3"
)


class PrivacyGatekeeper:
    """Additional local redaction guard (complements explicit publish & egress policies)."""

    def __init__(
        self,
        *,
        redact_home_path: bool = True,
        global_aliases: dict[str, str] | None = None,
    ) -> None:
        self.redact_home_path = redact_home_path
        self.global_aliases = dict(global_aliases or {})
        self._home_patterns = self._build_home_patterns()

    @staticmethod
    def _build_home_patterns() -> list[re.Pattern[str]]:
        patterns: list[re.Pattern[str]] = []
        candidates: set[str] = set()
        try:
            home_str = str(Path.home())
            if home_str and home_str not in ("/", "\\"):
                candidates.update({home_str, home_str.replace("\\", "/"), home_str.replace("/", "\\")})
        except Exception:
            pass
        try:
            user = getpass.getuser()
            if user and len(user) >= 2:
                patterns.append(re.compile(rf"(?i)[A-Z]:[\\/]+Users[\\/]+{re.escape(user)}(?=[\\/]|$)"))
                patterns.append(re.compile(rf"/home/{re.escape(user)}(?=/|$)"))
        except Exception:
            pass
        for cand in sorted(candidates, key=len, reverse=True):
            patterns.append(re.compile(re.escape(cand), re.IGNORECASE))
        return patterns

    def sanitize(self, text: str, project_aliases: dict[str, str] | None = None) -> SanitizeResult:
        if not text:
            return SanitizeResult(text="", redactions=0)
        count = 0
        out, n = _PRIVATE_KEY_RE.subn("[REDACTED_PRIVATE_KEY]", text)
        count += n
        out, n = _UNCLOSED_PRIVATE_KEY_RE.subn("[REDACTED_PRIVATE_KEY]", out)
        count += n
        for pat in _SECRET_TOKEN_PATTERNS:
            out, n = pat.subn("[REDACTED_SECRET]", out)
            count += n
        out, n = _CONN_URI_RE.subn(r"\1[REDACTED_SECRET]\3", out)
        count += n

        def _env_repl(match: re.Match[str]) -> str:
            nonlocal count
            if match.group(4).startswith("[REDACTED"):
                return match.group(0)
            count += 1
            q = match.group(3)
            return f"{match.group(1)}{match.group(2)}{q}[REDACTED_SECRET]{q}"

        out = _ENV_ASSIGN_RE.sub(_env_repl, out)
        if self.redact_home_path:
            for hpat in self._home_patterns:
                out, n = hpat.subn("~", out)
                count += n

        merged = {**self.global_aliases, **(project_aliases or {})}
        for raw, alias in sorted(merged.items(), key=lambda kv: len(kv[0]), reverse=True):
            if raw:
                out, n = re.compile(re.escape(raw), re.IGNORECASE).subn(lambda _: alias, out)
                count += n
        return SanitizeResult(text=out, redactions=count)


def estimate_tokens(text: str) -> int:
    """Estimate token count conservatively (1 CJK char = 1 token; 4 non-CJK chars = 1 token)."""
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        code = ord(ch)
        if 0x2E80 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF or 0xFF00 <= code <= 0xFFEF:
            cjk += 1
        else:
            other += 1
    return cjk + ((other + 3) // 4 if other else 0)


def truncate_to_budget(text: str, max_tokens: int) -> str:
    """Strictly cap text within max_tokens (never exceeding max_tokens)."""
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text

    suffix = "\n...(已截断)"
    suffix_tokens = estimate_tokens(suffix)
    if max_tokens <= suffix_tokens:
        return "." * min(max_tokens * 4, 3)
    inner_budget = max_tokens - suffix_tokens

    lines: list[str] = []
    for line in text.splitlines():
        candidate = ("\n".join([*lines, line])) if lines else line
        if estimate_tokens(candidate) > inner_budget:
            if not lines:
                # Truncate single oversized line character by character
                buf: list[str] = []
                for ch in line:
                    buf.append(ch)
                    if estimate_tokens("".join(buf)) > inner_budget:
                        buf.pop()
                        break
                return "".join(buf).rstrip() + suffix
            break
        lines.append(line)

    result = "\n".join(lines).rstrip() + suffix
    while estimate_tokens(result) > max_tokens and len(result) > 1:
        result = result[:-2]
    return result
