"""`mcp --rest-port` makes the daemon serve the REST API itself (SPEC_SINGLE_WRITER)."""

from typer.testing import CliRunner


def _stub_blocking_parts(monkeypatch, calls: dict) -> None:
    """Replace only what would block the test or touch the file watcher."""
    import advanced_memory.cli.commands.mcp as mcp_cmd

    async def record_dual_serve(mcp_server, rest_app, **kwargs):
        calls["dual"] = {"mcp_server": mcp_server, "rest_app": rest_app, **kwargs}

    async def no_file_sync(app_config):
        return None

    monkeypatch.setattr("advanced_memory.mcp.dual_http.serve_mcp_and_rest", record_dual_serve)
    monkeypatch.setattr("advanced_memory.services.initialization.initialize_file_sync", no_file_sync)
    monkeypatch.setattr(mcp_cmd.mcp_server, "run", lambda **kwargs: calls.setdefault("mcp_only", kwargs))


def test_rest_port_option_serves_the_rest_app_from_the_daemon_process(monkeypatch):
    import advanced_memory.cli.commands.mcp as mcp_cmd
    from advanced_memory.api.app import app as rest_app
    from advanced_memory.cli.app import app as cli_app

    calls: dict = {}
    _stub_blocking_parts(monkeypatch, calls)

    result = CliRunner().invoke(
        cli_app,
        ["mcp", "--transport", "streamable-http", "--port", "10732", "--rest-port", "10705"],
    )

    assert result.exit_code == 0, result.output
    assert "mcp_only" not in calls
    assert calls["dual"]["mcp_server"] is mcp_cmd.mcp_server
    assert calls["dual"]["rest_app"] is rest_app
    assert calls["dual"]["mcp_port"] == 10732
    assert calls["dual"]["rest_port"] == 10705
    assert calls["dual"]["host"] == "127.0.0.1"


def test_without_rest_port_the_daemon_serves_mcp_only(monkeypatch):
    from advanced_memory.cli.app import app as cli_app

    calls: dict = {}
    _stub_blocking_parts(monkeypatch, calls)

    result = CliRunner().invoke(cli_app, ["mcp", "--transport", "streamable-http", "--port", "10732"])

    assert result.exit_code == 0, result.output
    assert "dual" not in calls
    assert calls["mcp_only"]["port"] == 10732
