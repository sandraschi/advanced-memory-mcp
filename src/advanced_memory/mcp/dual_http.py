"""Serve the MCP endpoint and the REST API from one process.

SPEC_SINGLE_WRITER allows exactly one writer process per vault. The REST
backend (webapp API, port 10705) and the MCP daemon (port 10732) both open the
vault DB, so as two NSSM services they raced for .writer.lock at every boot and
the loser failed every call. Running both HTTP servers in the daemon's event
loop makes that race impossible: one process, one lock, two ports.
"""

from __future__ import annotations

import asyncio
import socket
from typing import Any

import uvicorn
from loguru import logger


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return True
    return False


async def serve_mcp_and_rest(
    mcp_server: Any,
    rest_app: Any,
    *,
    host: str,
    mcp_port: int,
    rest_port: int,
    path: str = "/mcp",
    transport: str = "streamable-http",
    log_level: str = "INFO",
) -> None:
    """Run the MCP HTTP server and the REST app until either one stops.

    Both must be up or neither: if one server exits, the other is stopped too
    and the call returns (or raises), so the service manager restarts the whole
    process instead of leaving a half-served daemon.
    """
    if _port_in_use(host, rest_port):
        # Checked up front because uvicorn answers a bind failure with
        # sys.exit(1) from inside a task, which is neither catchable here nor
        # explains what to do.
        raise RuntimeError(
            f"REST port {rest_port} is already in use. Stop the standalone REST "
            "service first (nssm stop advanced-memory-mcp): this daemon serves "
            "the REST API itself and must be the only writer on the vault."
        )

    rest_server = uvicorn.Server(
        uvicorn.Config(
            rest_app,
            host=host,
            port=rest_port,
            log_level=log_level.lower(),
            lifespan="on",
            timeout_graceful_shutdown=2,
        )
    )
    mcp_task = asyncio.create_task(
        mcp_server.run_http_async(
            show_banner=False,
            transport=transport,
            host=host,
            port=mcp_port,
            path=path,
            log_level=log_level,
        ),
        name="memops-mcp-http",
    )
    rest_task = asyncio.create_task(rest_server.serve(), name="memops-rest-http")
    logger.info(f"Serving MCP on {host}:{mcp_port}{path} and REST on {host}:{rest_port} from one process")

    try:
        await asyncio.wait({mcp_task, rest_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        rest_server.should_exit = True
        mcp_task.cancel()
        results = await asyncio.gather(mcp_task, rest_task, return_exceptions=True)

    for name, result in zip(("MCP", "REST"), results, strict=True):
        if isinstance(result, Exception):
            raise RuntimeError(f"{name} server stopped with an error: {result!r}") from result
    logger.warning("One of the MCP/REST servers stopped; both are now down")
