import asyncio
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from sing_box_cli.api.client import (
    ConnectionData,
    ConnectionInfo,
    ConnectionMetadata,
    SingBoxAPIClient,
)
from sing_box_cli.api.connections import ConnectionsManager, create_connections_table


@pytest.fixture
def ip_connection() -> ConnectionInfo:
    return ConnectionInfo(
        id="connection-id",
        rule="MATCH",
        start="2026-10-02T01:00:00Z",
        chains=["DIRECT"],
        metadata=ConnectionMetadata(
            destinationIP="2001:db8::12",
            destinationPort="443",
            dnsMode="normal",
            network="tcp",
            sourceIP="127.0.0.1",
            sourcePort="1234",
            type="tcp",
        ),
    )


@pytest.fixture
def client() -> MagicMock:
    return MagicMock(spec=SingBoxAPIClient)


@pytest.fixture
def manager(client: MagicMock) -> Iterator[ConnectionsManager]:
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        yield ConnectionsManager(client)


def test_search_matches_destination_ip_shown_without_a_host(
    manager: ConnectionsManager, client: MagicMock, ip_connection: ConnectionInfo
) -> None:
    destination = ip_connection.metadata.destinationIP
    client.get_connections.return_value = ConnectionData(connections=[ip_connection])
    asyncio.run(manager.refresh_connections())
    before = fragment_list_to_text(manager.get_connections_display())
    assert destination in before

    search = manager.get_filter_input()
    search.buffer.text = destination.upper()
    after = fragment_list_to_text(manager.get_connections_display())
    assert destination in after


def test_empty_connections_table_reports_no_active_connections() -> None:
    panel = create_connections_table(ConnectionData(connections=[]), total=0)
    console = Console(width=80, color_system=None)
    with console.capture() as output:
        console.print(panel)
    assert "No active connections" in output.get()


@pytest.mark.parametrize(
    ("chain", "literal"),
    [("[on blue]route[/]", "[on blue]route[/]"), ("\x1b[44mroute", r"\x1b[44mroute")],
)
def test_connection_table_renders_unselected_chain_as_literal_text(
    manager: ConnectionsManager,
    client: MagicMock,
    ip_connection: ConnectionInfo,
    chain: str,
    literal: str,
) -> None:
    unselected = ip_connection.model_copy(update={"id": "other", "chains": [chain]})
    client.get_connections.return_value = ConnectionData(
        connections=[ip_connection, unselected]
    )
    asyncio.run(manager.refresh_connections())
    assert literal in fragment_list_to_text(manager.get_connections_display())


def test_connections_view_distinguishes_no_active_connections_from_no_search_matches(
    manager: ConnectionsManager, client: MagicMock, ip_connection: ConnectionInfo
) -> None:
    client.get_connections.return_value = ConnectionData(connections=[ip_connection])
    asyncio.run(manager.refresh_connections())
    search = manager.get_filter_input()
    search.buffer.text = "unmatched"
    assert "No connections match" in fragment_list_to_text(
        manager.get_connections_display()
    )

    client.get_connections.return_value = ConnectionData(connections=[])
    asyncio.run(manager.refresh_connections())
    assert "No active connections" in fragment_list_to_text(
        manager.get_connections_display()
    )
