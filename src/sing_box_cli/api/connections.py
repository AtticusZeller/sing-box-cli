import asyncio
from dataclasses import dataclass

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    FormattedTextControl,
    HSplit,
    Layout as PTLayout,
    Window,
)
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame, TextArea
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .client import ConnectionData, ConnectionInfo, SingBoxAPIClient
from .monitor import (
    format_bytes,
    format_chain,
    format_duration,
    format_rule,
    sort_connections,
)
from .widget import create_header_panel, render_rich_to_prompt_toolkit

_HIGHLIGHT_COLOR = "blue"


def _display_host(connection: ConnectionInfo) -> str:
    return connection.metadata.host or connection.metadata.destinationIP


def create_connections_table(
    connections_data: ConnectionData,
    total: int,
    highlight_index: int = -1,
    max_display: int = 20,
) -> Panel:
    connections = connections_data.connections
    if not connections:
        return Panel("No active connections", title="Active Connections")

    table = Table(title=f"Active Connections ({total})", expand=True, pad_edge=False)
    table.add_column("Host", style="cyan", no_wrap=True, max_width=20)
    table.add_column("Rule", style="bright_green", no_wrap=True, max_width=15)
    table.add_column("Chain", style="yellow", no_wrap=True, max_width=20)
    table.add_column("Network", justify="center", style="green")
    table.add_column("↑", justify="right", style="bright_blue")
    table.add_column("↓", justify="right", style="magenta")
    table.add_column("Duration", justify="right", style="green")

    for idx, conn in enumerate(connections[:max_display]):
        metadata = conn.metadata
        host = _display_host(conn)

        network = metadata.network.upper()
        upload = format_bytes(conn.upload)
        download = format_bytes(conn.download)

        rule_display = format_rule(conn.rule)

        duration_str = format_duration(conn.start)

        chain_str = format_chain(conn.chains)

        if idx == highlight_index:
            style = f"on {_HIGHLIGHT_COLOR}"
            table.add_row(
                Text(host, style=style),
                Text(rule_display, style=style),
                Text(chain_str, style=style),
                Text(network, style=style),
                Text(upload, style=style),
                Text(download, style=style),
                Text(duration_str, style=style),
            )
        else:
            table.add_row(
                host, rule_display, chain_str, network, upload, download, duration_str
            )

    total_upload = format_bytes(connections_data.uploadTotal)
    total_download = format_bytes(connections_data.downloadTotal)

    summary = f"Total Upload: {total_upload} | Total Download: {total_download}"
    if len(connections) > max_display:
        summary += f" | Showing {max_display} of {len(connections)} connections"

    return Panel(
        Group(table, Text(summary, justify="center")), title="Connection Details"
    )


@dataclass(frozen=True)
class _UnavailableConnections:
    error: str


class ConnectionsManager:
    def __init__(self, api_client: SingBoxAPIClient) -> None:
        self.api_client = api_client
        self._snapshot: ConnectionData | _UnavailableConnections | None = None
        self.filtered_connections: list[ConnectionInfo] = []
        self.page = 0
        self.page_size = 20
        self.selected_index = 0
        self.filter_text = ""
        self._action_status = ""
        self._selection_in_frame: ConnectionInfo | None = None
        self._displayed_selection: ConnectionInfo | None = None

        self.kb = KeyBindings()
        self.setup_keybindings()

        self.layout = self.create_layout()

        self.app: Application[None] = Application(
            layout=self.layout,
            key_bindings=self.kb,
            mouse_support=True,
            full_screen=True,
            style=self.get_style(),
            refresh_interval=0.5,
            after_render=self._record_displayed_selection,
        )

    def get_style(self) -> Style:
        return Style.from_dict({"status-bar": "bg:#333333 #ffffff"})

    def setup_keybindings(self) -> None:

        @self.kb.add("c-c")
        @self.kb.add("c-q")
        @self.kb.add(Keys.SIGINT)
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            event.app.exit()

        @self.kb.add("c-d")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            if self._displayed_selection is not None:
                event.app.create_background_task(
                    self.close_connection(self._displayed_selection)
                )

        @self.kb.add("c-x", eager=True)
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            event.app.create_background_task(self.close_all_connections())

        @self.kb.add("down")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            if self.selected_index < min(
                self.page_size - 1,
                len(self.filtered_connections) - 1 - self.page * self.page_size,
            ):
                self.selected_index += 1

        @self.kb.add("up")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            if self.selected_index > 0:
                self.selected_index -= 1

        @self.kb.add("right")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            if (self.page + 1) * self.page_size < len(self.filtered_connections):
                self.page += 1
                self.selected_index = 0
            self._action_status = ""

        @self.kb.add("left")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            if self.page > 0:
                self.page -= 1
                self.selected_index = 0
            self._action_status = ""

        @self.kb.add("home")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            self.page = 0
            self.selected_index = 0
            self._action_status = ""

        @self.kb.add("end")
        def _(event) -> None:  # type: ignore[no-untyped-def]  # noqa: ARG001
            self.page = max(0, (len(self.filtered_connections) - 1) // self.page_size)
            self.selected_index = 0
            self._action_status = ""

    def apply_filter(self, buffer: Buffer) -> None:
        self.filter_text = buffer.text.lower()
        self.page = 0
        self.selected_index = 0
        self.filter_connections()
        self._action_status = ""

    def filter_connections(self) -> None:
        snapshot = self._snapshot
        if not isinstance(snapshot, ConnectionData):
            self.filtered_connections = []
            return
        if not self.filter_text:
            self.filtered_connections = snapshot.connections
            return

        self.filtered_connections = []
        for conn in snapshot.connections:
            host = _display_host(conn).lower()
            if self.filter_text in host:
                self.filtered_connections.append(conn)
                continue

            chains = format_chain(conn.chains).lower()
            if self.filter_text in chains:
                self.filtered_connections.append(conn)
                continue

            network = conn.metadata.network.lower()
            if self.filter_text in network:
                self.filtered_connections.append(conn)
                continue

    def create_layout(self) -> PTLayout:

        title_panel = create_header_panel("Sing-Box Connections Manager")
        title_window = Window(
            height=3,
            content=FormattedTextControl(render_rich_to_prompt_toolkit(title_panel)),
        )

        filter_input_window = Frame(
            body=self.get_filter_input(), style="class:filter-input"
        )

        self.connections_window = Window(
            content=FormattedTextControl(self.get_connections_display),
            always_hide_cursor=False,
            wrap_lines=False,
            allow_scroll_beyond_bottom=True,
        )

        status_window = Window(
            content=FormattedTextControl(self.get_status_display),
            height=1,
            style="class:status-bar",
        )

        help_window = Window(
            height=1,
            content=FormattedTextControl(
                lambda: [
                    (
                        "class:status-bar",
                        " Ctrl+C/Ctrl+Q: Quit, Ctrl+D: Close, Ctrl+X: Close All, "
                        " ↑/↓: Move,  ←/→: Page, "
                        " Home/End: First/Last Page, "
                        " Input: Search",
                    )
                ]
            ),
            style="class:status-bar",
        )

        root_container = HSplit(
            [
                title_window,
                filter_input_window,
                self.connections_window,
                status_window,
                help_window,
            ]
        )

        return PTLayout(root_container, focused_element=self.connections_window)

    def get_filter_state(self) -> str:
        count = len(self.filtered_connections)
        current_range = (
            f"{self.page * self.page_size + 1}-{min((self.page + 1) * self.page_size, count)}"
            if count
            else "0"
        )
        return f"Showing {current_range} of {count} connections "

    def get_filter_input(self) -> TextArea:
        filter_input = TextArea(
            height=1,
            prompt=" Search: ",
            style="class:search-field",
            multiline=False,
            wrap_lines=False,
        )
        filter_input.buffer.on_text_changed += self.apply_filter
        return filter_input

    def get_status_display(self) -> FormattedText:
        snapshot = self._snapshot
        if snapshot is None:
            view_status = "Loading connections..."
        elif isinstance(snapshot, _UnavailableConnections):
            view_status = f"Error refreshing connections: {snapshot.error}"
        else:
            view_status = self.get_filter_state()
        status = " | ".join(part for part in (self._action_status, view_status) if part)
        return FormattedText([("class:status-bar", f" Status: {status}")])

    def _record_displayed_selection(self, app: Application[None]) -> None:
        render_info = self.connections_window.render_info
        self._displayed_selection = None
        if (
            render_info is not None
            and self.connections_window in app.layout.visible_windows
            and render_info.ui_content.cursor_position.y in render_info.displayed_lines
        ):
            self._displayed_selection = self._selection_in_frame

    def get_connections_display(self) -> FormattedText:
        self._selection_in_frame = None
        snapshot = self._snapshot
        if snapshot is None:
            return FormattedText([("", "Loading connections...")])
        if isinstance(snapshot, _UnavailableConnections):
            return FormattedText(
                [("", f"Connection data unavailable: {snapshot.error}")]
            )
        if snapshot.connections and not self.filtered_connections:
            return FormattedText([("", "No connections match your filter.")])

        start_idx = self.page * self.page_size
        end_idx = min(start_idx + self.page_size, len(self.filtered_connections))

        page_connections = ConnectionData(
            connections=self.filtered_connections[start_idx:end_idx],
            uploadTotal=snapshot.uploadTotal,
            downloadTotal=snapshot.downloadTotal,
        )

        panel = create_connections_table(
            connections_data=page_connections,
            total=len(self.filtered_connections),
            highlight_index=self.selected_index,
            max_display=self.page_size,
        )

        fragments = render_rich_to_prompt_toolkit(panel)
        if not page_connections.connections:
            return fragments

        line_start = 0
        for index, (style, text, *_) in enumerate(fragments):
            if f"bg:ansi{_HIGHLIGHT_COLOR}" in style.split():
                self._selection_in_frame = page_connections.connections[
                    self.selected_index
                ]
                fragments.insert(line_start, ("[SetCursorPosition]", ""))
                break
            if text == "\n":
                line_start = index + 1
        return fragments

    async def close_connection(self, connection: ConnectionInfo) -> None:
        conn_id = connection.id
        host = _display_host(connection)
        target = host or conn_id
        try:
            await self.api_client.close_connection(conn_id)
        except Exception as e:
            self._action_status = f"Error closing {target}: {e}"
            return

        await self._refresh_after_close(f"{target} closed successfully")

    async def close_all_connections(self) -> None:
        try:
            await self.api_client.close_all_connections()
        except Exception as e:
            self._action_status = f"Error closing all connections: {e}"
            return

        await self._refresh_after_close("All connections closed successfully")

    async def _refresh_after_close(self, message: str) -> None:
        self._action_status = message
        try:
            await self.refresh_connections()
        except Exception:
            return

    async def refresh_connections(self) -> None:
        try:
            data = await self.api_client.get_connections()
        except Exception as e:
            self._snapshot = _UnavailableConnections(str(e))
            self.filter_connections()
            self.page = 0
            self.selected_index = 0
            raise

        self._snapshot = data.model_copy(
            update={"connections": sort_connections(data.connections)}
        )
        self.filter_connections()
        count = len(self.filtered_connections)
        self.page = min(self.page, max(0, (count - 1) // self.page_size))
        self.selected_index = min(
            self.selected_index, max(0, count - 1 - self.page * self.page_size)
        )

    async def run(self) -> None:
        self.running = True
        refresh_task = None
        try:
            await self.refresh_connections()
            refresh_task = asyncio.create_task(self.periodic_refresh())
            await self.app.run_async()
        finally:
            self.running = False
            if refresh_task is not None:
                refresh_task.cancel()
                try:
                    await refresh_task
                except asyncio.CancelledError:
                    pass

    async def periodic_refresh(self, interval: float = 0.5) -> None:
        while self.running:
            try:
                await asyncio.sleep(interval)
                await self.refresh_connections()
            except asyncio.CancelledError:
                break
            except Exception:
                continue
