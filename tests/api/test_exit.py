import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TypeVar
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fake_singbox import FakeSingBox
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.layout import BufferControl
from prompt_toolkit.output import DummyOutput
from typer.testing import CliRunner

from sing_box_cli import api
from sing_box_cli.api.client import (
    ConnectionData,
    ConnectionInfo,
    ConnectionMetadata,
    GroupInfo,
    GroupsData,
    SingBoxAPIClient,
)
from sing_box_cli.api.connections import ConnectionsManager
from sing_box_cli.api.policy import PolicyGroupManager


@pytest.fixture
def client() -> MagicMock:
    client = MagicMock(spec=SingBoxAPIClient)
    client.get_connections.return_value = ConnectionData(connections=[])
    client.get_groups.return_value = GroupsData(proxies=[])
    return client


@pytest.fixture
def connection() -> ConnectionInfo:
    return ConnectionInfo(
        id="original-id",
        rule="MATCH",
        start="2026-10-02T01:00:00Z",
        chains=["DIRECT"],
        metadata=ConnectionMetadata(
            host="original.example",
            destinationPort="443",
            dnsMode="normal",
            network="tcp",
            sourceIP="127.0.0.1",
            sourcePort="1234",
            type="tcp",
        ),
    )


ManagerT = TypeVar("ManagerT", bound=ConnectionsManager | PolicyGroupManager)


class ShortTerminal(DummyOutput):
    def get_size(self) -> Size:
        return Size(rows=12, columns=80)


@asynccontextmanager
async def running_manager(
    manager_type: type[ManagerT],
    client: SingBoxAPIClient | MagicMock,
    *,
    output: DummyOutput | None = None,
) -> AsyncIterator[tuple[ManagerT, PipeInput, asyncio.Task[str]]]:
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=output or DummyOutput()),
    ):
        manager = manager_type(client)
        ready = asyncio.Event()
        manager.app.before_render += lambda _: ready.set()

        async def run() -> str:
            try:
                await manager.run()
            except KeyboardInterrupt:
                return "interrupted"
            except EOFError:
                return "eof"
            return "exited"

        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(ready.wait(), timeout=2)
            yield manager, pipe, task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "manager_type,search_focus",
    [
        (ConnectionsManager, False),
        (ConnectionsManager, True),
        (PolicyGroupManager, False),
    ],
)
@pytest.mark.parametrize("key", ["\x03", "\x11", "sigint"])
def test_exit_keys_do_not_modify_connections(
    manager_type: type[ConnectionsManager] | type[PolicyGroupManager],
    search_focus: bool,
    key: str,
    client: MagicMock,
) -> None:
    async def scenario() -> None:
        async with running_manager(manager_type, client) as (manager, pipe, task):
            if search_focus:
                search = next(
                    control
                    for control in manager.layout.find_all_controls()
                    if isinstance(control, BufferControl)
                )
                manager.layout.focus(search)
            if key == "sigint":
                manager.app.key_processor.send_sigint()
            else:
                pipe.send_text(key)
            assert await asyncio.wait_for(asyncio.shield(task), timeout=1) == "exited"
            client.close_connection.assert_not_awaited()
            client.close_all_connections.assert_not_awaited()
            client.select_proxy.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "manager_type,key,method",
    [
        (ConnectionsManager, "\x18", "close_all_connections"),
        (ConnectionsManager, "\x04", "close_connection"),
        (PolicyGroupManager, "g", "test_group_delay"),
        (PolicyGroupManager, "\tt", "test_proxy_delay"),
        (PolicyGroupManager, "\t\r", "select_proxy"),
    ],
)
def test_exit_cancels_and_waits_for_pending_actions(
    manager_type: type[ConnectionsManager] | type[PolicyGroupManager],
    key: str,
    method: str,
    client: MagicMock,
    connection: ConnectionInfo,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        cleaned = asyncio.Event()
        request_task: asyncio.Task[None] | None = None

        async def request(*_args: object) -> None:
            nonlocal request_task
            request_task = asyncio.current_task()
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        getattr(client, method).side_effect = request
        client.get_connections.return_value = ConnectionData(connections=[connection])
        group = GroupInfo(
            type="Selector", name="group", udp=True, now="DIRECT", all=["DIRECT"]
        )
        client.get_groups.return_value = GroupsData(proxies=[group])
        client.get_group.return_value = group
        try:
            async with running_manager(manager_type, client) as (_manager, pipe, task):
                pipe.send_text(key)
                await asyncio.wait_for(started.wait(), timeout=1)
                pipe.send_text("\x11")
                assert (
                    await asyncio.wait_for(asyncio.shield(task), timeout=1) == "exited"
                )
                assert cleaned.is_set()
                assert request_task is not None and request_task.done()
        finally:
            if request_task is not None:
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)

    asyncio.run(scenario())


async def wait_until(predicate: Callable[[], bool], timeout: float = 10) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


def rendered_screen(app: Application[None], *, highlighted: bool = False) -> str:
    screen = app.renderer.last_rendered_screen
    if screen is None:
        return ""
    return "\n".join(
        "".join(
            cell.char
            for _, cell in sorted(row.items())
            if not highlighted or "bg:ansiblue" in cell.style.split()
        )
        for _, row in sorted(screen.data_buffer.items())
    )


@pytest.mark.parametrize("command", ["stats", "conns", "proxy", "logs"])
@pytest.mark.parametrize(
    "error_type",
    [None, KeyboardInterrupt, EOFError, RuntimeError, ValueError, httpx.ConnectError],
)
def test_command_exit_status(
    command: str,
    error_type: type[BaseException] | None,
    client: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "get_context_obj", lambda _ctx: MagicMock())
    monkeypatch.setattr(api, "create_client", lambda *_args: client)
    manager = MagicMock()
    error = error_type("stopped") if error_type else None
    manager.start = AsyncMock(side_effect=error)
    manager.run = AsyncMock(side_effect=error)
    for name in ["ResourceMonitor", "ConnectionsManager", "PolicyGroupManager"]:
        monkeypatch.setattr(api, name, lambda *_args: manager)
    monkeypatch.setattr(api, "get_logs", AsyncMock(side_effect=error))

    result = CliRunner().invoke(api.api, [command])
    if error_type is httpx.ConnectError:
        assert result.exit_code == 1, result.output
        assert isinstance(result.exception, SystemExit)
        assert result.output.count("Error:") == 1
        assert "stopped" in result.output
    elif error_type in (RuntimeError, ValueError):
        assert result.exit_code != 0
        assert isinstance(result.exception, error_type)
        assert "Exited." not in result.output
    else:
        assert result.exit_code == 0, result.output
        assert "Exited." in result.output
        assert "Traceback" not in result.output


@pytest.mark.parametrize("command", ["stats", "conns", "proxy", "logs"])
def test_interrupt_during_client_initialization_exits_cleanly(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "get_context_obj", lambda _ctx: MagicMock())
    monkeypatch.setattr(api, "create_client", MagicMock(side_effect=KeyboardInterrupt))
    result = CliRunner().invoke(api.api, [command])
    assert result.exit_code == 0, result.output
    assert "Exited." in result.output


@pytest.mark.parametrize("manager_type", [ConnectionsManager, PolicyGroupManager])
def test_end_of_input_exits_without_delay(
    manager_type: type[ConnectionsManager] | type[PolicyGroupManager], client: MagicMock
) -> None:
    async def scenario() -> None:
        async with running_manager(manager_type, client) as (_manager, pipe, task):
            pipe.close()
            assert await asyncio.wait_for(asyncio.shield(task), timeout=1) == "eof"

    asyncio.run(scenario())


def test_close_selected_connection_is_safe_with_empty_list(client: MagicMock) -> None:
    async def scenario() -> None:
        async with running_manager(ConnectionsManager, client) as (
            _manager,
            pipe,
            task,
        ):
            loop = asyncio.get_running_loop()
            previous_handler = loop.get_exception_handler()
            errors: list[dict[str, object]] = []
            loop.set_exception_handler(lambda _loop, context: errors.append(context))
            try:
                pipe.send_text("\x04\x11")
                assert (
                    await asyncio.wait_for(asyncio.shield(task), timeout=1) == "exited"
                )
                assert not errors
                client.close_connection.assert_not_awaited()
            finally:
                loop.set_exception_handler(previous_handler)

    asyncio.run(scenario())


@pytest.mark.parametrize("replacement_host", ["replacement.example", None])
def test_close_status_uses_original_connection_after_refresh(
    client: MagicMock, connection: ConnectionInfo, replacement_host: str | None
) -> None:
    async def scenario() -> None:
        client.get_connections.return_value = ConnectionData(connections=[connection])
        delete_started = asyncio.Event()
        finish_delete = asyncio.Event()

        async def delete(_connection_id: str) -> None:
            delete_started.set()
            await finish_delete.wait()

        client.close_connection.side_effect = delete
        async with running_manager(ConnectionsManager, client) as (manager, pipe, _):
            pipe.send_text("\x04")
            await asyncio.wait_for(delete_started.wait(), timeout=1)
            replacements = []
            if replacement_host is not None:
                replacements = [
                    connection.model_copy(
                        update={
                            "id": "replacement-id",
                            "metadata": connection.metadata.model_copy(
                                update={"host": replacement_host}
                            ),
                        }
                    )
                ]
            client.get_connections.return_value = ConnectionData(
                connections=replacements
            )
            await manager.refresh_connections()
            finish_delete.set()

            def close_result() -> str:
                return next(
                    (
                        line
                        for line in rendered_screen(manager.app).splitlines()
                        if "closed successfully" in line or "Error closing" in line
                    ),
                    "",
                )

            await wait_until(lambda: bool(close_result()))
            client.close_connection.assert_awaited_once_with("original-id")
            assert "original.example" in close_result()
            assert "closed successfully" in close_result()

    asyncio.run(scenario())


def test_close_key_targets_highlighted_row_until_repaint(
    client: MagicMock, connection: ConnectionInfo
) -> None:
    async def scenario() -> None:
        last_row = connection.model_copy(
            update={
                "id": "last-id",
                "metadata": connection.metadata.model_copy(
                    update={"host": "last.example"}
                ),
            }
        )
        first_page = [connection] + [
            connection.model_copy(update={"id": str(index)}) for index in range(19)
        ]
        client.get_connections.return_value = ConnectionData(
            connections=[*first_page, last_row]
        )
        async with running_manager(ConnectionsManager, client) as (manager, pipe, _):
            manager.app.min_redraw_interval = 0.01
            pipe.send_text("\x1b[C")
            await wait_until(
                lambda: "last.example" in rendered_screen(manager.app, highlighted=True)
            )
            manager.app.min_redraw_interval = 10
            client.get_connections.return_value = ConnectionData(
                connections=[connection]
            )
            await manager.refresh_connections()
            frame_at_delete = ""

            async def delete(_connection_id: str) -> None:
                nonlocal frame_at_delete
                frame_at_delete = rendered_screen(manager.app, highlighted=True)

            client.close_connection.side_effect = delete
            pipe.send_text("\x04")
            await wait_until(lambda: bool(frame_at_delete), timeout=2)
            assert "last.example" in frame_at_delete
            assert "original.example" not in frame_at_delete
            client.close_connection.assert_awaited_once_with(last_row.id)

    asyncio.run(scenario())


def test_close_key_tracks_visible_row_in_short_terminal_with_markup_chain(
    client: MagicMock, connection: ConnectionInfo
) -> None:
    async def scenario() -> None:
        def row(index: int, host: str, chains: list[str]) -> ConnectionInfo:
            return connection.model_copy(
                update={
                    "id": f"id-{index}",
                    "metadata": connection.metadata.model_copy(update={"host": host}),
                    "chains": chains,
                }
            )

        rows = [
            row(0, "z-first.test", ["[on blue]my route[/]"]),
            *(row(index, f"middle-{index}.test", ["DIRECT"]) for index in range(1, 10)),
            row(10, "a-last.test", ["DIRECT"]),
        ]
        client.get_connections.return_value = ConnectionData(connections=rows)
        async with running_manager(
            ConnectionsManager, client, output=ShortTerminal()
        ) as (manager, pipe, _):
            assert "z-first.test" in rendered_screen(manager.app, highlighted=True)
            assert "[on blue]my route[/]" in rendered_screen(manager.app)
            final_selection_drawn = asyncio.Event()

            def observe_frame(_app: Application[None]) -> None:
                if manager.selected_index == len(rows) - 1:
                    final_selection_drawn.set()

            manager.app.after_render += observe_frame
            pipe.send_text("\x1b[B" * (len(rows) - 1))
            await asyncio.wait_for(final_selection_drawn.wait(), timeout=2)
            highlighted_at_delete = ""

            async def delete(_connection_id: str) -> None:
                nonlocal highlighted_at_delete
                highlighted_at_delete = rendered_screen(manager.app, highlighted=True)

            client.close_connection.side_effect = delete
            pipe.send_text("\x04")
            await wait_until(
                lambda: client.close_connection.await_count == 1, timeout=2
            )
            assert "a-last.test" in highlighted_at_delete
            client.close_connection.assert_awaited_once_with("id-10")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "key,method", [("\x04", "close_connection"), ("\x18", "close_all_connections")]
)
@pytest.mark.parametrize("fail_on_refresh", [False, True])
def test_connection_action_reports_delete_and_refresh_outcomes_separately(
    key: str,
    method: str,
    fail_on_refresh: bool,
    client: MagicMock,
    connection: ConnectionInfo,
) -> None:
    async def scenario() -> None:
        client.get_connections.return_value = ConnectionData(connections=[connection])
        async with running_manager(ConnectionsManager, client) as (manager, pipe, task):
            if fail_on_refresh:
                client.get_connections.side_effect = RuntimeError("refresh failed")
            else:
                getattr(client, method).side_effect = RuntimeError("delete failed")
            pipe.send_text(key)
            if fail_on_refresh:
                await wait_until(
                    lambda: "refresh failed" in rendered_screen(manager.app)
                )
                assert "closed successfully" in rendered_screen(manager.app)
            else:
                await wait_until(
                    lambda: "delete failed" in rendered_screen(manager.app)
                )
                assert "Error closing" in rendered_screen(manager.app)
            assert not task.done()
            pipe.send_text("\x11")
            assert await asyncio.wait_for(asyncio.shield(task), timeout=1) == "exited"

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["stats", "conns", "proxy", "logs"])
@pytest.mark.parametrize("cause", ["stopped", "bad_token"])
def test_unreachable_api_is_reported_without_traceback(
    command: str, cause: str, fake_singbox: FakeSingBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "get_context_obj", lambda _ctx: MagicMock())
    if cause == "stopped":
        fake_singbox.stop()
    else:
        fake_singbox.token = "secret"
    args = [command, "--base-url", fake_singbox.base_url, "--token", "wrong"]
    result = CliRunner().invoke(api.api, args)
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "not reachable" in result.output
    assert fake_singbox.base_url in result.output


def test_conns_displays_unavailable_during_search_until_refresh_succeeds(
    client: MagicMock, connection: ConnectionInfo
) -> None:
    async def scenario() -> None:
        client.get_connections.return_value = ConnectionData(connections=[connection])
        async with running_manager(ConnectionsManager, client) as (manager, pipe, _):

            def screen() -> str:
                return rendered_screen(manager.app)

            assert "original.example" in screen()
            assert "Showing 1-1 of 1 connections" in screen()
            client.get_connections.side_effect = httpx.ConnectError("API offline")
            await wait_until(lambda: "API offline" in screen())

            search = next(
                control
                for control in manager.layout.find_all_controls()
                if isinstance(control, BufferControl)
            )
            manager.layout.focus(search)
            pipe.send_text("unmatched")
            await wait_until(lambda: "Search: unmatched" in screen())
            failed_frame = screen()
            assert "Connection data unavailable" in failed_frame
            assert "API offline" in failed_frame
            assert "No active connections" not in failed_frame
            assert "No connections match" not in failed_frame
            assert "Showing 0 of 0" not in failed_frame

            client.get_connections.side_effect = None
            await wait_until(lambda: "No connections match" in screen())
            assert "API offline" not in screen()
            pipe.send_text("\x15")
            await wait_until(lambda: "Showing 1-1 of 1 connections" in screen())
            client.get_connections.return_value = ConnectionData(connections=[])
            await wait_until(lambda: "No active connections" in screen())
            assert "Showing 0 of 0 connections" in screen()

    asyncio.run(scenario())


def test_conns_exits_cleanly_after_repeated_failed_refreshes(
    fake_singbox: FakeSingBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        client = SingBoxAPIClient(fake_singbox.base_url)
        get_connections = client.get_connections
        failed_refreshes = 0

        async def count_failed_refreshes() -> ConnectionData:
            nonlocal failed_refreshes
            try:
                return await get_connections()
            except httpx.HTTPError:
                failed_refreshes += 1
                raise

        monkeypatch.setattr(client, "get_connections", count_failed_refreshes)
        async with running_manager(ConnectionsManager, client) as (manager, pipe, task):
            fake_singbox.stop()
            await wait_until(lambda: failed_refreshes >= 3)
            await wait_until(lambda: "Error refreshing" in rendered_screen(manager.app))
            pipe.send_text("\x11")
            assert await asyncio.wait_for(asyncio.shield(task), timeout=5) == "exited"

    asyncio.run(scenario())


def test_conns_resumes_refreshing_after_singbox_restarts(
    fake_singbox: FakeSingBox, connection: ConnectionInfo
) -> None:
    async def scenario() -> None:
        fake_singbox.connections["connections"] = [connection.model_dump()]
        client = SingBoxAPIClient(fake_singbox.base_url)
        async with running_manager(ConnectionsManager, client) as (manager, pipe, task):
            assert "Total Upload: 10.00 B" in rendered_screen(manager.app)
            fake_singbox.stop()
            await wait_until(
                lambda: "Connection data unavailable" in rendered_screen(manager.app)
            )
            assert "Total Upload" not in rendered_screen(manager.app)

            fake_singbox.connections = {**fake_singbox.connections, "uploadTotal": 99}
            fake_singbox.start()
            await wait_until(
                lambda: "Total Upload: 99.00 B" in rendered_screen(manager.app)
            )
            assert "Error refreshing" not in rendered_screen(manager.app)
            assert not task.done()
            pipe.send_text("\x11")
            assert await asyncio.wait_for(asyncio.shield(task), timeout=5) == "exited"

    asyncio.run(scenario())
