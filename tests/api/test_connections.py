import asyncio
from unittest.mock import MagicMock

from prompt_toolkit.application import create_app_session
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from sing_box_cli.api.client import (
    ConnectionData,
    ConnectionInfo,
    ConnectionMetadata,
    SingBoxAPIClient,
)
from sing_box_cli.api.connections import ConnectionsManager


def test_search_matches_destination_ip_shown_without_a_host() -> None:
    destination = "2001:db8::12"
    connection = ConnectionInfo(
        id="connection-id",
        rule="MATCH",
        start="2026-10-02T01:00:00Z",
        chains=["DIRECT"],
        metadata=ConnectionMetadata(
            destinationIP=destination,
            destinationPort="443",
            dnsMode="normal",
            network="tcp",
            sourceIP="127.0.0.1",
            sourcePort="1234",
            type="tcp",
        ),
    )
    client = MagicMock(spec=SingBoxAPIClient)
    client.get_connections.return_value = ConnectionData(connections=[connection])
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        manager = ConnectionsManager(client)
        asyncio.run(manager.refresh_connections())
        before = fragment_list_to_text(manager.get_connections_display())
        assert destination in before

        search = manager.get_filter_input()
        search.buffer.text = destination.upper()
        after = fragment_list_to_text(manager.get_connections_display())
        assert destination in after
