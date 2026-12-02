"""Isolated synthetic MCP target and a foreground Secure MCP Tunnel launcher."""
import getpass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import warnings

from . import store

PROJECT = "browser-demo"
SHARED_QUERY = "COBALTSIGNAL733"
PRIVATE_QUERY = "SABLEVAULT482"
OTHER_QUERY = "AMBERFENCE619"


def serve():
    from .server import run

    # The official launcher may inherit the runtime key into its stdio child.
    os.environ.pop("CONTROL_PLANE_API_KEY", None)
    with tempfile.TemporaryDirectory(prefix="pah-browser-demo-") as directory:
        home = Path(directory)
        store.initialize(home)
        shared = store.add_private(home, PROJECT, "Browser demo shared fact",
                                   f"{SHARED_QUERY}: The fictional project mascot is a cobalt otter.")
        store.publish(home, shared, source_alias="Synthetic browser test")
        store.add_private(home, PROJECT, "Private test marker", PRIVATE_QUERY)
        other = store.add_private(home, "browser-demo-other", "Other project marker", OTHER_QUERY)
        store.publish(home, other, source_alias="Synthetic browser test")
        print(f"Personal AI Hub browser demo expected fact ID: {shared}", file=sys.stderr, flush=True)
        run(home, PROJECT, "browser-tunnel", proposals_enabled=False)


def tunnel_command(tunnel_client, tunnel_id):
    binary = Path(tunnel_client).expanduser()
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("provide the absolute path to the official tunnel-client executable")
    if os.name == "nt" and binary.suffix.lower() != ".exe":
        raise ValueError("tunnel-client must be an .exe on Windows")
    if not re.fullmatch(r"tunnel_(?:[a-z0-9]{4}_)?[a-z0-9]{32}", tunnel_id):
        raise ValueError("provide a tunnel_id from OpenAI Platform")
    # The stdio command is parsed by tunnel-client, not by PowerShell or cmd.
    # Use forward slashes on Windows to avoid backslash escaping by its parser.
    python_path = Path(sys.executable).as_posix()
    if any(c in python_path for c in ('"', '\n', '\r')):
        raise ValueError("the Python executable path contains an unsupported character")
    mcp = f'"{python_path}" -I -m personal_ai_hub browser-demo serve'
    return [str(binary), "run", f"--control-plane.tunnel-id={tunnel_id}",
            "--control-plane.api-key=env:CONTROL_PLANE_API_KEY", f"--mcp.command={mcp}",
            "--health.listen-addr=127.0.0.1:0", "--log.level=info"]


def launch(tunnel_client, tunnel_id):
    command = tunnel_command(tunnel_client, tunnel_id)
    key = os.environ.get("CONTROL_PLANE_API_KEY")
    if not key:
        if not sys.stdin.isatty():
            raise ValueError("use an interactive terminal or set CONTROL_PLANE_API_KEY locally")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                key = getpass.getpass("Tunnel runtime key (hidden): ")
            except (getpass.GetPassWarning, EOFError) as exc:
                raise ValueError("hidden entry unavailable; set CONTROL_PLANE_API_KEY locally") from exc
    key = key.strip()
    if not key:
        raise ValueError("a tunnel runtime key is required")
    # Avoid imported connector settings, MCP targets or other provider credentials.
    inherited = {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
                 "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME", "TEMP", "TMP", "TMPDIR",
                 "LANG", "LC_ALL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
                 "SSL_CERT_FILE", "SSL_CERT_DIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() in inherited}
    env["CONTROL_PLANE_API_KEY"] = key
    with tempfile.TemporaryDirectory(prefix="pah-tunnel-") as directory:
        return subprocess.run(command, env=env, cwd=directory, check=False).returncode
