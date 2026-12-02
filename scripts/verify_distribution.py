"""Runtime checks for an extracted MCPB. Feedly requests are simulated."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import _common as c

ACCESS = "mcpb-test-expired-access"
REFRESH = "mcpb-test-old-refresh"
NEW_ACCESS = "mcpb-test-renewed-access"
NEW_REFRESH = "mcpb-test-rotated-refresh"
BEARER = "mcpb-test-http-bearer"


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def test_env() -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("FEEDLY_", "MCP_", "PYTHON", "VIRTUAL_ENV", "UV_"))
    }
    env.update(FEEDLY_ACCESS_TOKEN=ACCESS, FEEDLY_REFRESH_TOKEN=REFRESH,
               FEEDLY_CLIENT_ID="feedlydev", FEEDLY_CLIENT_SECRET="feedlydev",
               FEEDLY_PERSIST_TOKEN="0", PYTHONDONTWRITEBYTECODE="1")
    return env


def probe(root: Path, uv: str | None, work: Path) -> dict:
    env = test_env()
    args = ["-B", str(root / "feedly_mcp_server.py"), "--transport", "stdio"]
    command = sys.executable
    if uv:
        command = uv
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        args = [arg.replace("${__dirname}", str(root)) for arg in manifest["server"]["mcp_config"]["args"]]
        env.update(UV_PROJECT_ENVIRONMENT=str(work / "runtime"), UV_CACHE_DIR=str(work / "uv-cache"))
        subprocess.run([uv, "sync", "--project", str(root)], env=env, check=True, timeout=180)
    client = c.StdioClient(command, args, env)
    try:
        version = client.handshake()["serverInfo"]["version"]
        tools = sorted(tool["name"] for tool in client.request("tools/list")["tools"])
        status = json.loads(client.call_tool("feedly_status", {"params": {"response_format": "json"}}))
    finally:
        client.proc.stdin.close()
        try:
            client.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            client.close()
            client.proc.wait(timeout=5)
    check(bool(tools), "Stdio returned no tools")
    print(f"Passed stdio handshake and tools/list ({len(tools)} tools)", flush=True)
    python = work / "runtime" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return {"version": version, "tools": tools, "status": status, "python": str(python if uv else sys.executable)}


def verify_runtime(root: Path, stdio: dict, version: str, work: Path) -> None:
    status = stdio["status"]
    check(stdio["version"] == status["version"] == version, "Stdio reports the wrong version")
    check(status["transport"] == "stdio" and status["tools"] == len(stdio["tools"]), "Stdio status mismatch")
    check(status["distribution"]["target"] == "mcpb-uv", "Build metadata missing from status")
    subprocess.run(
        [stdio["python"], "-B", __file__, str(root), str(work), version, json.dumps(stdio["tools"])],
        env=test_env(), check=True, timeout=90,
    )


async def verify_http(root: Path, version: str, tools: list[str]) -> None:
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    addr = f"http://127.0.0.1:{port}/mcp"
    env = dict(test_env(), MCP_BEARER_TOKEN=BEARER)
    process = subprocess.Popen(
        [sys.executable, "-B", str(root / "feedly_mcp_server.py"), "--transport", "http",
         "--host", "127.0.0.1", "--port", str(port)],
        env=env,
    )
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                check(process.poll() is None, "HTTP server exited during startup")
                try:
                    rejected = await client.get(addr)
                    break
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("HTTP server did not start")
            check(rejected.status_code == 401, "HTTP accepted a request without bearer")
            wrong = await client.get(addr, headers={"Authorization": "Bearer wrong"})
            check(wrong.status_code == 401, "HTTP accepted an incorrect bearer")

        async with httpx.AsyncClient(trust_env=False, headers={"Authorization": f"Bearer {BEARER}"}) as client:
            async with streamable_http_client(addr, http_client=client, terminate_on_close=False) as (read, write, _):
                async with ClientSession(read, write) as session:
                    info = await session.initialize()
                    check(info.serverInfo.version == version, "HTTP handshake version mismatch")
                    check(sorted(tool.name for tool in (await session.list_tools()).tools) == tools,
                          "HTTP and stdio tool inventories differ")
                    result = await session.call_tool("feedly_status", {"params": {"response_format": "json"}})
                    status = json.loads(result.content[0].text)
                    check(status["transport"] == "streamable-http", "HTTP status did not identify its transport")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)
    print("Passed HTTP bearer enforcement, authenticated handshake and tools/list", flush=True)


# Keep the real setter, isolated child and registry operations. Change only the
# registry key in the test processes so the user's installed tokens are untouched.
REDIRECT_REGISTRY = """
import runpy
import sys
import winreg

key_path, operation, target = sys.argv[1:4]
open_key = winreg.OpenKey

def isolated_open_key(hive, path, *args, **kwargs):
    if hive == winreg.HKEY_CURRENT_USER and path == "Environment":
        path = key_path
    return open_key(hive, path, *args, **kwargs)

winreg.OpenKey = isolated_open_key
if operation == "save":
    sys.argv = [target, "--silent"]
    runpy.run_path(target, run_name="__main__")
else:
    sys.path.insert(0, target)
    from feedly_mcp.auth import get_env
    import json
    print(json.dumps([get_env("FEEDLY_ACCESS_TOKEN"), get_env("FEEDLY_REFRESH_TOKEN")]))
"""


async def verify_rotation(root: Path, work: Path) -> None:
    import httpx

    sys.path.insert(0, str(root))
    from feedly_mcp import persist
    from feedly_mcp.auth import TokenManager
    from feedly_mcp.client import FeedlyClient

    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/token"):
            requests.append("refresh")
            check(json.loads(request.content)["refresh_token"] == REFRESH, "Wrong token sent for renewal")
            return httpx.Response(200, json={"access_token": NEW_ACCESS, "refresh_token": NEW_REFRESH,
                                             "expires_in": 3600})
        if request.headers.get("Authorization") == f"Bearer {ACCESS}":
            requests.append("expired")
            return httpx.Response(401)
        check(request.headers.get("Authorization") == f"Bearer {NEW_ACCESS}", "Retry did not use new access token")
        requests.append("retried")
        return httpx.Response(200, json={"id": "test-profile"})

    client_class = httpx.AsyncClient

    def mocked_client(*args, **kwargs):
        return client_class(*args, **kwargs, transport=httpx.MockTransport(respond), trust_env=False)

    log = work / "rotation.log"
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, FEEDLY_PERSIST_TOKEN="1", FEEDLY_MCP_LOG=str(log)))
        stack.enter_context(patch.object(httpx, "AsyncClient", mocked_client))
        if os.name == "nt":
            import winreg

            key_path = "Software\\mcp-feedly-build-" + uuid4().hex
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path):
                pass
            stack.callback(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key_path)
            real_run = subprocess.run

            def isolated_setter(command, *args, **kwargs):
                check(command[1:3] == ["-I", "-S"] and command[-1] == "--silent",
                      "Windows setter did not run in isolation")
                check(Path(command[-2]) == root / "scripts" / "set_feedly_token.py",
                      "Windows setter did not come from the extracted bundle")
                return real_run([*command[:3], "-c", REDIRECT_REGISTRY, key_path, "save", command[-2]],
                                *args, **kwargs)

            stack.enter_context(patch.object(persist.subprocess, "run", isolated_setter))

        profile = await FeedlyClient(TokenManager.from_env()).get_profile()
        check(profile == {"id": "test-profile"} and requests == ["expired", "refresh", "retried"],
              "Unexpected renewal or retry sequence")
        check([os.environ["FEEDLY_ACCESS_TOKEN"], os.environ["FEEDLY_REFRESH_TOKEN"]] == [NEW_ACCESS, NEW_REFRESH],
              "Renewed tokens were not updated in the process environment")
        log_text = log.read_text(encoding="utf-8")
        check("TOKEN_REFRESHED" in log_text and all(token not in log_text for token in
                                                   (ACCESS, REFRESH, NEW_ACCESS, NEW_REFRESH)), "Renewal log mismatch")
        if os.name == "nt":
            restart_env = test_env()
            del restart_env["FEEDLY_ACCESS_TOKEN"], restart_env["FEEDLY_REFRESH_TOKEN"]
            restarted = real_run([sys.executable, "-I", "-B", "-c", REDIRECT_REGISTRY, key_path, "read", str(root)],
                                 env=restart_env, capture_output=True, text=True, timeout=15, check=True)
            check(json.loads(restarted.stdout) == [NEW_ACCESS, NEW_REFRESH] and "user-env-updated" in log_text,
                  "Windows registry did not keep both tokens across processes")
            print("Passed 401, refresh rotation, retry and Windows registry persistence after restart", flush=True)
        else:
            print("Passed 401, refresh rotation and retry (Windows registry check requires Windows)", flush=True)


if __name__ == "__main__":
    bundle, scratch, expected_version, tool_list = sys.argv[1:]
    asyncio.run(verify_http(Path(bundle), expected_version, json.loads(tool_list)))
    asyncio.run(verify_rotation(Path(bundle), Path(scratch)))
