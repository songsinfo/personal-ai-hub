"""Loopback-only Cloudflare Access adapter for one read-only MCP project."""

import argparse
import os
from pathlib import Path

import jwt
import uvicorn
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import auth_policy, daemon, store


def create_app(
    home: Path,
    project: str,
    issuer: str,
    audience: str,
    email: str,
    token: str,
    *,
    allow_proposals: bool = False,
    include_assistant: bool = False,
    assistant_token: str = "",
):
    proj_slug = store.slug(project)
    routes: dict[str, tuple[str, str, bool, bool]] = {
        f"/mcp/{proj_slug}": (proj_slug, token, allow_proposals, include_assistant),
    }
    if assistant_token.strip():
        routes["/mcp/assistant"] = ("assistant", assistant_token.strip(), False, False)
    hub = daemon.create_app(home)
    keys = jwt.PyJWKClient(f"{issuer}/cdn-cgi/access/certs", timeout=5)

    def verify_identity(assertion: str) -> None:
        if not assertion:
            raise PermissionError("Cloudflare Access identity required")
        key = keys.get_signing_key_from_jwt(assertion)
        claims = jwt.decode(
            assertion, key.key, algorithms=["RS256"], issuer=issuer,
            audience=audience, options={"require": ["exp", "iss", "aud", "email"]},
        )
        if claims.get("email") != email or claims.get("type") != "app":
            raise PermissionError("Cloudflare Access identity is not allowed")

    async def app(scope, receive, send):
        if scope["type"] != "http":
            await hub(scope, receive, send)
            return
        route_cfg = routes.get(scope["path"])
        if route_cfg is None:
            await JSONResponse({"error": "not found"}, status_code=404)(scope, receive, send)
            return
        target_project, default_token, route_allow_proposals, route_include_assistant = route_cfg

        request = Request(scope, receive)
        try:
            assertions = request.headers.getlist("cf-access-jwt-assertion")
            if len(assertions) != 1:
                raise PermissionError("one Cloudflare Access identity is required")
            await run_in_threadpool(verify_identity, assertions[0])
            auth = request.headers.get("authorization", "")
            scheme, _, value = auth.partition(" ")
            worker_token = value if scheme.lower() == "bearer" and value.startswith("pah_") else default_token
            access = auth_policy.authenticate_client_token(home, worker_token)
            allowed_set = set(access["allowed_projects"])
            expected_sets = [{target_project}]
            if route_include_assistant:
                expected_sets.append({target_project, "assistant"})
            if allowed_set not in expected_sets:
                raise PermissionError("a token scoped strictly to this endpoint is required")
            if access["allow_proposals"] and not route_allow_proposals:
                raise PermissionError("a read-only token for this endpoint is required")
        except (jwt.PyJWTError, PermissionError):
            await JSONResponse({"error": "access denied"}, status_code=403)(scope, receive, send)
            return

        headers = [(name, value) for name, value in scope["headers"]
                   if name not in (b"authorization", b"cf-access-jwt-assertion", b"origin")]
        headers.append((b"authorization", f"Bearer {worker_token}".encode("ascii")))
        await hub({**scope, "headers": headers}, receive, send)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--audience", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument(
        "--allow-proposals",
        action="store_true",
        help="opt in to inbox-only propose_memory flowback for tokens issued with --allow-proposals",
    )
    parser.add_argument(
        "--include-assistant",
        action="store_true",
        help="opt in to mounting Obsidian, memory, session, and ask_agent tools on /mcp/<project>",
    )
    args = parser.parse_args()
    token = os.environ.pop("PAH_ACCESS_HUB_TOKEN")
    assistant_token = os.environ.pop("PAH_ACCESS_ASSISTANT_TOKEN", "")
    app = create_app(
        args.home,
        args.project,
        args.issuer,
        args.audience,
        args.email,
        token,
        allow_proposals=args.allow_proposals,
        include_assistant=args.include_assistant,
        assistant_token=assistant_token,
    )
    uvicorn.Server(daemon.build_uvicorn_config(app, args.port)).run()


if __name__ == "__main__":
    main()
