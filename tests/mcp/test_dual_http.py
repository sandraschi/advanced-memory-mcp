"""One process serves the REST API and the MCP endpoint (SPEC_SINGLE_WRITER).

Two NSSM services (REST backend on 10705, MCP daemon on 10732) used to open the
vault DB as writers and race for .writer.lock at boot. The loser failed every
call until the next reboot. The daemon now serves both ports from one process,
so there is one writer by construction.
"""

import asyncio
import contextlib
import socket

import httpx
import pytest
from fastapi import FastAPI
from fastmcp import FastMCP

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "dual-http-test", "version": "1"},
    },
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _is_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


async def _wait_listening(port: int, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if _is_listening(port):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"nothing listening on port {port} after {timeout}s")


def _rest_app(started: list[str]) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        started.append("rest")
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/api/v1/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def _mcp_server() -> FastMCP:
    server = FastMCP("dual-http-test-server")

    @server.tool
    def ping() -> str:
        return "pong"

    return server


@pytest.mark.asyncio
async def test_one_event_loop_serves_rest_and_mcp_on_separate_ports():
    from advanced_memory.mcp.dual_http import serve_mcp_and_rest

    started: list[str] = []
    mcp_port, rest_port = _free_port(), _free_port()
    task = asyncio.create_task(
        serve_mcp_and_rest(
            _mcp_server(),
            _rest_app(started),
            host="127.0.0.1",
            mcp_port=mcp_port,
            rest_port=rest_port,
        )
    )
    try:
        await _wait_listening(mcp_port)
        await _wait_listening(rest_port)
        async with httpx.AsyncClient(timeout=10.0) as client:
            rest = await client.get(f"http://127.0.0.1:{rest_port}/api/v1/health")
            mcp = await client.post(
                f"http://127.0.0.1:{mcp_port}/mcp",
                json=INITIALIZE,
                headers={"Accept": "application/json, text/event-stream"},
            )
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert rest.status_code == 200
    assert rest.json() == {"status": "ok"}
    assert mcp.status_code == 200
    assert "dual-http-test-server" in mcp.text
    assert started == ["rest"]


@pytest.mark.asyncio
async def test_refuses_to_start_when_the_rest_port_is_taken():
    """A leftover REST service on the port must not leave a half-served daemon."""
    from advanced_memory.mcp.dual_http import serve_mcp_and_rest

    mcp_port, rest_port = _free_port(), _free_port()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as squatter:
        squatter.bind(("127.0.0.1", rest_port))
        squatter.listen(1)

        with pytest.raises(RuntimeError, match=f"REST port {rest_port} is already in use"):
            await asyncio.wait_for(
                serve_mcp_and_rest(
                    _mcp_server(),
                    _rest_app([]),
                    host="127.0.0.1",
                    mcp_port=mcp_port,
                    rest_port=rest_port,
                ),
                timeout=15.0,
            )

    assert not _is_listening(mcp_port)
