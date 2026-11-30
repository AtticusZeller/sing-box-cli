import asyncio
import importlib
from collections.abc import AsyncIterator, Callable
from io import StringIO
from typing import cast
from unittest.mock import MagicMock

import httpx
import pytest
from fake_singbox import FakeSingBox
from rich.console import Console
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from sing_box_cli.api import monitor
from sing_box_cli.api.client import MemoryData, SingBoxAPIClient, TrafficData


async def wait_until(predicate: Callable[[], bool], timeout: float = 10) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("sample_count", [0, 1, 3])
def test_traffic_graph_renders_without_clf_alias(
    monkeypatch: pytest.MonkeyPatch, sample_count: int
) -> None:
    monkeypatch.delattr(importlib.import_module("plotext"), "clf", raising=False)
    graph = monitor.TrafficGraph((TrafficData(up=1024, down=2048),) * sample_count)

    output = StringIO()
    console = Console(file=output, width=80, height=20, color_system=None)
    for _ in range(2):
        console.print(graph)

    rendered = output.getvalue()
    assert "Error rendering graph" not in rendered
    if sample_count == 0:
        assert "Collecting data..." in rendered
    else:
        assert "Upload" in rendered
        assert "Download" in rendered


def test_monitor_cleans_up_tasks_if_live_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        visualizer = MagicMock()
        resource_monitor = monitor.ResourceMonitor(MagicMock(), visualizer)
        tasks: list[asyncio.Task[None]] = []
        create_task = asyncio.create_task

        def track_task(coro):  # type: ignore[no-untyped-def]
            task = create_task(coro)
            tasks.append(task)
            return task

        live = MagicMock()
        live.__enter__.side_effect = RuntimeError("terminal unavailable")
        monkeypatch.setattr(monitor, "Live", MagicMock(return_value=live))
        monkeypatch.setattr(asyncio, "create_task", track_task)
        try:
            with pytest.raises(RuntimeError, match="terminal unavailable"):
                await resource_monitor.refresh_display()
            assert not resource_monitor.running
            assert len(tasks) == 2
            assert all(task.done() for task in tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("yield_first", [False, True])
def test_monitor_propagates_cancellation_after_cleanup(
    monkeypatch: pytest.MonkeyPatch, yield_first: bool
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        closed: list[str] = []

        async def stream(name: str):  # type: ignore[no-untyped-def]
            started.set()
            try:
                if yield_first:
                    yield TrafficData() if name == "traffic" else MemoryData()
                await asyncio.Event().wait()
            finally:
                closed.append(name)

        client = MagicMock()
        traffic_stream = stream("traffic")
        memory_stream = stream("memory")
        client.traffic_stream.return_value = traffic_stream
        client.memory_stream.return_value = memory_stream
        visualizer = MagicMock(refresh_rate=0.25)
        resource_monitor = monitor.ResourceMonitor(client, visualizer)
        monkeypatch.setattr(monitor, "Live", MagicMock())
        task = asyncio.create_task(resource_monitor.start())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not resource_monitor.running
            assert sorted(closed) == ["memory", "traffic"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await traffic_stream.aclose()
            await memory_stream.aclose()

    asyncio.run(scenario())


def test_monitor_reconnects_after_singbox_restart(
    fake_singbox: FakeSingBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        visualizer = MagicMock(refresh_rate=0.05)
        client = SingBoxAPIClient(fake_singbox.base_url)
        resource_monitor = monitor.ResourceMonitor(client, visualizer)
        resource_monitor.reconnect_interval = 0.05
        monkeypatch.setattr(monitor, "Live", MagicMock())

        def footer_error() -> str | None:
            call = visualizer.create_resources_layout.call_args
            return call.args[2] if call and len(call.args) > 2 else None

        task = asyncio.create_task(resource_monitor.start())
        try:
            await wait_until(
                lambda: resource_monitor.current_traffic
                == TrafficData(up=100, down=200)
                and resource_monitor.current_memory.inuse == 1024
            )
            assert footer_error() is None

            fake_singbox.stop()
            await wait_until(
                lambda: resource_monitor.current_traffic == TrafficData()
                and resource_monitor.current_memory == MemoryData()
            )
            await wait_until(lambda: "reconnecting" in (footer_error() or ""))

            fake_singbox.traffic = {"up": 300, "down": 400}
            fake_singbox.start()
            await wait_until(lambda: resource_monitor.current_traffic.up == 300)
            await wait_until(lambda: footer_error() is None)
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["eof", "error"])
def test_monitor_reopens_stream_after_it_ends(
    ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        opened = 0

        async def traffic_stream() -> AsyncIterator[TrafficData]:
            nonlocal opened
            opened += 1
            if opened > 3:
                await asyncio.Event().wait()
            yield TrafficData(up=opened)
            if ending == "error":
                raise httpx.ReadError("connection reset")

        async def memory_stream() -> AsyncIterator[MemoryData]:
            yield MemoryData(inuse=1)
            await asyncio.Event().wait()

        client = MagicMock()
        client.traffic_stream.side_effect = traffic_stream
        client.memory_stream.side_effect = memory_stream
        visualizer = MagicMock(refresh_rate=0.25)
        resource_monitor = monitor.ResourceMonitor(client, visualizer)
        resource_monitor.reconnect_interval = 0.01
        monkeypatch.setattr(monitor, "Live", MagicMock())

        def traffic_history() -> tuple[TrafficData, ...]:
            call = visualizer.create_resources_layout.call_args
            return (
                cast(tuple[TrafficData, ...], call.kwargs["traffic_history"])
                if call
                else ()
            )

        task = asyncio.create_task(resource_monitor.start())
        try:
            await wait_until(lambda: len(traffic_history()) >= 3)
            assert traffic_history() == tuple(TrafficData(up=i) for i in range(1, 4))
            assert resource_monitor.current_traffic == TrafficData()
            assert resource_monitor.current_memory.inuse == 1
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["eof", "error"])
def test_healthy_memory_does_not_hide_traffic_disconnect(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    async def scenario() -> None:
        traffic_ended = asyncio.Event()
        resume_traffic = asyncio.Event()
        footers: dict[tuple[str, str], str] = {}

        async def initial_traffic() -> AsyncIterator[TrafficData]:
            yield TrafficData(up=10)
            traffic_ended.set()
            if ending == "error":
                raise httpx.ReadError("connection reset")

        async def resumed_traffic() -> AsyncIterator[TrafficData]:
            await resume_traffic.wait()
            yield TrafficData(up=20)
            await asyncio.Event().wait()

        async def memory_stream() -> AsyncIterator[MemoryData]:
            yield MemoryData(inuse=1)
            await asyncio.Event().wait()

        def update(layout: Layout) -> None:
            if not traffic_ended.is_set():
                return
            footer = layout["footer"].renderable
            assert isinstance(footer, Text)
            traffic = stat_columns(layout, "traffic_stats")[1][0]
            memory = stat_columns(layout, "memory_stats")[1][0]
            footers[traffic, memory] = footer.plain

        live = MagicMock()
        live.return_value.__enter__.return_value.update.side_effect = update
        monkeypatch.setattr(monitor, "Live", live)
        client = MagicMock(memory_stream=memory_stream)
        client.traffic_stream.side_effect = [initial_traffic(), resumed_traffic()]
        resource_monitor = monitor.ResourceMonitor(client, monitor.ResourceVisualizer())
        resource_monitor.reconnect_interval = 0.05
        task = asyncio.create_task(resource_monitor.start())
        try:
            disconnected = ("0.00 B/s", "1.00 B")
            await wait_until(lambda: disconnected in footers, timeout=3)
            assert "reconnecting" in footers[disconnected]
            resume_traffic.set()
            recovered = ("20.00 B/s", "1.00 B")
            await wait_until(lambda: recovered in footers, timeout=3)
            assert "reconnecting" not in footers[recovered]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_resources_layout_shows_api_error() -> None:
    visualizer = monitor.ResourceVisualizer()
    output = StringIO()
    console = Console(file=output, width=100, height=30, color_system=None)
    console.print(
        visualizer.create_resources_layout(
            TrafficData(),
            MemoryData(),
            "sing-box API unreachable, reconnecting...",
            traffic_history=(),
            memory_history=(),
        )
    )
    assert "sing-box API unreachable, reconnecting..." in output.getvalue()


def test_format_rule_strips_route_action() -> None:
    assert (
        monitor.format_rule("rule_set=proxy-rule => route(proxy)")
        == "rule_set=proxy-rule"
    )


@pytest.mark.parametrize(
    ("value", "unit_text"),
    [
        (0, "0.00 B"),
        (1023, "1023.00 B"),
        (1024, "1.00 KB"),
        (1024**2, "1.00 MB"),
        (1024**3, "1.00 GB"),
        (1024**4, "1024.00 GB"),
    ],
)
def test_format_bytes_and_speed_switch_units_at_1024(
    value: int, unit_text: str
) -> None:
    assert monitor.format_bytes(value) == unit_text
    assert monitor.format_speed(value) == f"{unit_text}/s"


def stat_columns(layout: Layout, table: str) -> list[list[str]]:
    renderable = layout[table].renderable
    assert isinstance(renderable, Table)
    return [[str(cell) for cell in column.cells] for column in renderable.columns]


def test_redraws_do_not_repeat_stream_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        redrawn = asyncio.Event()
        first_sample_draws = 0
        latest: Layout | None = None

        async def traffic_stream() -> AsyncIterator[TrafficData]:
            yield TrafficData(up=10, down=20)
            await redrawn.wait()
            yield TrafficData(up=30, down=40)
            await asyncio.Event().wait()

        async def memory_stream() -> AsyncIterator[MemoryData]:
            yield MemoryData(inuse=10, total=100)
            await redrawn.wait()
            yield MemoryData(inuse=30, total=100)
            await asyncio.Event().wait()

        def update(layout: Layout) -> None:
            nonlocal first_sample_draws, latest
            current_memory = stat_columns(layout, "memory_stats")[1][0]
            current_traffic = stat_columns(layout, "traffic_stats")[1][0]
            if current_memory == "10.00 B" and current_traffic == "10.00 B/s":
                first_sample_draws += 1
                if first_sample_draws == 4:
                    redrawn.set()
            if current_memory == "30.00 B" and current_traffic == "30.00 B/s":
                latest = layout

        client = MagicMock(traffic_stream=traffic_stream, memory_stream=memory_stream)
        live = MagicMock()
        live.return_value.__enter__.return_value.update.side_effect = update
        monkeypatch.setattr(monitor, "Live", live)
        resource_monitor = monitor.ResourceMonitor(client, monitor.ResourceVisualizer())
        task = asyncio.create_task(resource_monitor.start())
        try:
            await wait_until(lambda: latest is not None)
            assert latest is not None
            assert stat_columns(latest, "traffic_stats")[2:] == [
                ["20.00 B/s", "30.00 B/s"],
                ["20.00 B/s", "30.00 B/s"],
            ]
            assert stat_columns(latest, "memory_stats")[2:] == [
                ["20.00 B", "100.00 B", "20.0%"],
                ["20.00 B", "100.00 B", "20.0%"],
            ]
            panel = latest["graph"].renderable
            assert isinstance(panel, Panel)
            graph = panel.renderable
            assert isinstance(graph, monitor.TrafficGraph)
            assert graph.samples == (
                TrafficData(up=10, down=20),
                TrafficData(up=30, down=40),
            )
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_monitor_consumes_buffered_samples_without_delay() -> None:
    async def scenario() -> None:
        async def traffic_stream() -> AsyncIterator[TrafficData]:
            for up in range(1, 13):
                yield TrafficData(up=up)
            await asyncio.Event().wait()

        async def memory_stream() -> AsyncIterator[MemoryData]:
            for inuse in range(1, 13):
                yield MemoryData(inuse=inuse, total=100)
            await asyncio.Event().wait()

        client = MagicMock(traffic_stream=traffic_stream, memory_stream=memory_stream)
        visualizer = monitor.ResourceVisualizer()
        resource_monitor = monitor.ResourceMonitor(client, visualizer)
        resource_monitor.running = True
        tasks = [
            asyncio.create_task(resource_monitor.monitor_traffic()),
            asyncio.create_task(resource_monitor.monitor_memory()),
        ]
        try:
            await asyncio.sleep(0)
            assert resource_monitor.current_traffic.up == 12
            assert resource_monitor.current_memory.inuse == 12
            traffic = visualizer.create_traffic_table(
                resource_monitor.current_traffic,
                tuple(resource_monitor._traffic.samples),
            )
            memory = visualizer.create_memory_table(
                resource_monitor.current_memory, tuple(resource_monitor._memory.samples)
            )
            assert [next(iter(column.cells)) for column in traffic.columns] == [
                "Upload",
                "12.00 B/s",
                "10.00 B/s",
                "7.50 B/s",
            ]
            assert [next(iter(column.cells)) for column in memory.columns] == [
                "In Use",
                "12.00 B",
                "10.00 B",
                "7.50 B",
            ]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
