import asyncio
import math
import statistics
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from datetime import datetime
from enum import Enum
from typing import Generic, TypeVar

import plotext as plt  # type: ignore
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .client import (
    ConnectionInfo,
    FrozenBaseModel,
    MemoryData,
    SingBoxAPIClient,
    TrafficData,
)
from .widget import RichPlotMixin, create_header_panel


class RefreshRate(Enum):
    SLOW = 1.0
    NORMAL = 0.5
    FAST = 0.25


def format_bytes(num_bytes_i: int | float) -> str:
    num_bytes = float(num_bytes_i)
    for unit in ["B", "KB", "MB"]:
        if num_bytes < 1024.0:
            return f"{num_bytes:.2f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.2f} GB"


def format_speed(bytes_per_sec_i: int | float) -> str:
    bytes_per_sec = float(bytes_per_sec_i)
    for unit in ["B/s", "KB/s", "MB/s"]:
        if bytes_per_sec < 1024.0:
            return f"{bytes_per_sec:.2f} {unit}"
        bytes_per_sec /= 1024.0
    return f"{bytes_per_sec:.2f} GB/s"


def calculate_averages(
    data_history: tuple[TrafficData, ...] | tuple[MemoryData, ...], key: str
) -> tuple[float, float]:
    five_sec_samples = data_history[-5:]
    five_sec_avg = (
        statistics.mean(getattr(item, key) for item in five_sec_samples)
        if five_sec_samples
        else 0
    )

    ten_sec_samples = data_history[-10:]
    ten_sec_avg = (
        statistics.mean(getattr(item, key) for item in ten_sec_samples)
        if ten_sec_samples
        else 0
    )

    return five_sec_avg, ten_sec_avg


def sort_connections(connections: list[ConnectionInfo]) -> list[ConnectionInfo]:
    return sorted(connections, key=lambda x: (x.start, x.metadata.host), reverse=True)


def format_rule(rule: str) -> str:
    if rule:
        if "=>" in rule:
            rule_parts = rule.split("=>")
            return rule_parts[0].strip()
        return rule
    else:
        raise ValueError(f"Invalid rule data: {rule}")


def format_duration(start_str: str) -> str:
    try:
        start_time = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
        now = datetime.now(tz=start_time.tzinfo)
        duration = now - start_time
        seconds = int(duration.total_seconds())
        if seconds < 60:
            return f"{seconds}s"
        elif seconds < 3600:
            return f"{seconds // 60}m {seconds % 60}s"
        elif seconds < 86400:
            return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
        else:
            return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"
    except (ValueError, TypeError):
        raise ValueError(f"Invalid start time: {start_str}")


def format_chain(chains: list[str]) -> str:
    if chains:
        return " → ".join(reversed(chains))
    else:
        raise ValueError(f"Invalid chains data: {chains}")


def advanced_smooth_bezier(
    data: list[float], tension: float = 1, points_per_segment: int = 50
) -> tuple[list[float], list[float]]:
    if len(data) < 3:
        return list(range(len(data))), data

    x_orig = list(range(len(data)))
    y_orig = data

    smoothed_input = []
    window_size = 3

    for i in range(len(y_orig)):
        window_start = max(0, i - window_size // 2)
        window_end = min(len(y_orig), i + window_size // 2 + 1)
        window = y_orig[window_start:window_end]
        weights = [
            0.5 + 0.5 * (1 - abs(i - j) / (window_size / 2))
            for j in range(window_start, window_end)
        ]
        smoothed_input.append(
            sum(w * v for w, v in zip(weights, window, strict=True)) / sum(weights)
        )

    y_orig = smoothed_input

    x_smooth = []
    y_smooth = []

    control_points_x1 = []
    control_points_y1 = []
    control_points_x2 = []
    control_points_y2 = []

    for i in range(len(data)):
        if i == 0:
            ctrl_x1 = x_orig[i]
            ctrl_y1 = y_orig[i]

            dx = x_orig[i + 1] - x_orig[i]
            dy = y_orig[i + 1] - y_orig[i]

            ctrl_x2 = x_orig[i] + dx * tension / 2
            ctrl_y2 = y_orig[i] + dy * tension / 2

        elif i == len(data) - 1:
            dx = x_orig[i] - x_orig[i - 1]
            dy = y_orig[i] - y_orig[i - 1]

            ctrl_x1 = int(x_orig[i] - dx * tension / 2)
            ctrl_y1 = int(y_orig[i] - dy * tension / 2)

            ctrl_x2 = x_orig[i]
            ctrl_y2 = y_orig[i]

        else:
            dx1 = x_orig[i] - x_orig[i - 1]
            dy1 = y_orig[i] - y_orig[i - 1]
            dx2 = x_orig[i + 1] - x_orig[i]
            dy2 = y_orig[i + 1] - y_orig[i]

            len1 = (dx1**2 + dy1**2) ** 0.5
            len2 = (dx2**2 + dy2**2) ** 0.5
            total_len = len1 + len2

            if len1 > 0:
                nx1, ny1 = dx1 / len1, dy1 / len1
            else:
                nx1, ny1 = 0, 0

            if len2 > 0:
                nx2, ny2 = dx2 / len2, dy2 / len2
            else:
                nx2, ny2 = 0, 0

            avg_nx = (nx1 * len1 + nx2 * len2) / total_len if total_len > 0 else 0
            avg_ny = (ny1 * len1 + ny2 * len2) / total_len if total_len > 0 else 0

            scale = min(len1, len2) * tension

            ctrl_x1 = x_orig[i] - avg_nx * scale
            ctrl_y1 = y_orig[i] - avg_ny * scale
            ctrl_x2 = x_orig[i] + avg_nx * scale
            ctrl_y2 = y_orig[i] + avg_ny * scale

        control_points_x1.append(ctrl_x1)
        control_points_y1.append(ctrl_y1)
        control_points_x2.append(ctrl_x2)
        control_points_y2.append(ctrl_y2)

    for i in range(len(data) - 1):
        x0, y0 = x_orig[i], y_orig[i]
        x1, y1 = x_orig[i + 1], y_orig[i + 1]

        cx1, cy1 = control_points_x2[i], control_points_y2[i]
        cx2, cy2 = control_points_x1[i + 1], control_points_y1[i + 1]

        for t in range(points_per_segment + 1):
            t_norm = t / points_per_segment

            x_point = (
                (1 - t_norm) ** 3 * x0
                + 3 * (1 - t_norm) ** 2 * t_norm * cx1
                + 3 * (1 - t_norm) * t_norm**2 * cx2
                + t_norm**3 * x1
            )
            y_point = (
                (1 - t_norm) ** 3 * y0
                + 3 * (1 - t_norm) ** 2 * t_norm * cy1
                + 3 * (1 - t_norm) * t_norm**2 * cy2
                + t_norm**3 * y1
            )

            x_smooth.append(x_point)
            y_smooth.append(y_point)

    return x_smooth, y_smooth


class TrafficGraph(RichPlotMixin):
    def __init__(self, samples: tuple[TrafficData, ...]) -> None:
        super().__init__()
        self.samples = samples

    def make_plot(self, width: int, height: int, tension: float = 0.8) -> str:
        plt.clear_figure()

        plt.theme("dark")
        plt.axes_color((10, 14, 27))
        plt.ticks_color((133, 159, 213))
        plt.plotsize(width, height)

        plt.xlabel("Time")
        plt.ylabel("Speed")
        plt.grid(False)

        y_upload = [float(sample.up) for sample in self.samples]
        y_download = [float(sample.down) for sample in self.samples]

        if self.samples:
            x_upload, y_upload_smooth = advanced_smooth_bezier(
                y_upload, tension=tension, points_per_segment=30
            )
            x_download, y_download_smooth = advanced_smooth_bezier(
                y_download, tension=tension, points_per_segment=30
            )

            plt.plot(
                x_upload,
                y_upload_smooth,
                marker=".",
                label="Upload",
                color=(255, 73, 112),
            )
            plt.plot(
                x_download,
                y_download_smooth,
                marker=".",
                label="Download",
                color=(68, 180, 255),
            )

            all_y_values = y_upload_smooth + y_download_smooth
            max_y_value = max(all_y_values) if all_y_values else 1.0
            max_y_value = max(max_y_value, 1.0)

            magnitude = 10 ** math.floor(math.log10(max_y_value))
            scaled = max_y_value / magnitude

            if scaled <= 1:
                nice_max = 1
            elif scaled <= 2:
                nice_max = 2
            elif scaled <= 5:
                nice_max = 5
            else:
                nice_max = 10

            nice_max_value = nice_max * magnitude

            num_ticks = 5
            y_ticks = [i * (nice_max_value / (num_ticks - 1)) for i in range(num_ticks)]
            y_labels = [format_speed(val) for val in y_ticks]

            plt.yticks(y_ticks, y_labels)

            return str(plt.build())
        else:
            return "Collecting data..."


class ResourceVisualizer:
    def __init__(self, refresh_rate: float = RefreshRate.FAST.value) -> None:
        self.refresh_rate = refresh_rate
        self.console = Console()

    def create_traffic_table(
        self, traffic_data: TrafficData, history: tuple[TrafficData, ...]
    ) -> Table:
        up_bytes = traffic_data.up
        down_bytes = traffic_data.down

        up_5s_avg, up_10s_avg = calculate_averages(history, "up")
        down_5s_avg, down_10s_avg = calculate_averages(history, "down")

        table = Table(title="Network Traffic", expand=True)
        table.add_column("Direction", style="cyan")
        table.add_column("Current", justify="right", style="green", width=10)
        table.add_column("5s Avg", justify="right", style="yellow", width=10)
        table.add_column("10s Avg", justify="right", style="bright_blue", width=10)

        table.add_row(
            "Upload",
            format_speed(up_bytes),
            format_speed(up_5s_avg),
            format_speed(up_10s_avg),
        )
        table.add_row(
            "Download",
            format_speed(down_bytes),
            format_speed(down_5s_avg),
            format_speed(down_10s_avg),
        )
        return table

    def create_memory_table(
        self, memory_data: MemoryData, history: tuple[MemoryData, ...]
    ) -> Table:
        inuse = memory_data.inuse
        total = memory_data.total

        inuse_5s_avg, inuse_10s_avg = calculate_averages(history, "inuse")
        total_5s_avg, total_10s_avg = calculate_averages(history, "total")

        table = Table(title="Memory Usage", expand=True)
        table.add_column("Metric", style="cyan")
        table.add_column("Current", justify="right", style="green", width=10)
        table.add_column("5s Avg", justify="right", style="yellow", width=10)
        table.add_column("10s Avg", justify="right", style="bright_blue", width=10)

        table.add_row(
            "In Use",
            format_bytes(inuse),
            format_bytes(inuse_5s_avg),
            format_bytes(inuse_10s_avg),
        )
        table.add_row(
            "Total Allocated",
            format_bytes(total),
            format_bytes(total_5s_avg),
            format_bytes(total_10s_avg),
        )

        if total > 0:
            current_percent = (inuse / total) * 100
            avg_5s_percent = (inuse_5s_avg / total) * 100 if total else 0
            avg_10s_percent = (inuse_10s_avg / total) * 100 if total else 0

            table.add_row(
                "Usage",
                f"{current_percent:.1f}%",
                f"{avg_5s_percent:.1f}%",
                f"{avg_10s_percent:.1f}%",
            )

        return table

    def create_resources_layout(
        self,
        traffic_data: TrafficData,
        memory_data: MemoryData,
        api_error: str | None,
        *,
        traffic_history: tuple[TrafficData, ...],
        memory_history: tuple[MemoryData, ...],
    ) -> Layout:
        layout = Layout()

        layout.split(
            Layout(name="header", size=3),
            Layout(name="main"),
            Layout(name="footer", size=1),
        )

        layout["main"].split(
            Layout(name="stats", ratio=1), Layout(name="graph", ratio=3)
        )

        layout["stats"].split_row(
            Layout(name="traffic_stats"), Layout(name="memory_stats")
        )

        layout["header"].update(create_header_panel("Sing-Box Resource Monitor"))

        layout["stats"]["traffic_stats"].update(
            self.create_traffic_table(traffic_data, traffic_history)
        )
        layout["stats"]["memory_stats"].update(
            self.create_memory_table(memory_data, memory_history)
        )

        layout["graph"].update(
            Panel(
                TrafficGraph(traffic_history),
                title="Network Traffic Over Time",
                border_style="cyan",
            )
        )

        if api_error:
            footer = Text(
                f"{api_error} | Press Ctrl+C to exit",
                style="bold red",
                justify="center",
                no_wrap=True,
                overflow="ellipsis",
            )
        else:
            footer = Text("Press Ctrl+C to exit", justify="center")
        layout["footer"].update(footer)

        return layout


Sample = TypeVar("Sample", bound=FrozenBaseModel)


class _SampleHistory(Generic[Sample]):
    def __init__(self, empty: Sample, max_samples: int) -> None:
        self.empty = empty
        self.current = empty
        self.samples: deque[Sample] = deque(maxlen=max_samples)
        self.error: str | None = None


class ResourceMonitor:
    def __init__(
        self, api_client: SingBoxAPIClient, visualizer: ResourceVisualizer
    ) -> None:
        self.api_client = api_client
        self.visualizer = visualizer
        self.running = False
        self._traffic = _SampleHistory(TrafficData(), max_samples=60)
        self._memory = _SampleHistory(MemoryData(), max_samples=10)
        self.reconnect_interval = RefreshRate.SLOW.value

    @property
    def current_traffic(self) -> TrafficData:
        return self._traffic.current

    @property
    def current_memory(self) -> MemoryData:
        return self._memory.current

    @property
    def api_error(self) -> str | None:
        errors = [
            f"{name} ({state.error})"
            for name, state in (("traffic", self._traffic), ("memory", self._memory))
            if state.error is not None
        ]
        return (
            f"sing-box API stream lost: {', '.join(errors)}, reconnecting..."
            if errors
            else None
        )

    async def monitor_traffic(self) -> None:
        await self._follow_stream(self.api_client.traffic_stream, self._traffic)

    async def monitor_memory(self) -> None:
        await self._follow_stream(self.api_client.memory_stream, self._memory)

    async def _follow_stream(
        self,
        open_stream: Callable[[], AsyncGenerator[Sample, None]],
        history: _SampleHistory[Sample],
    ) -> None:
        while self.running:
            try:
                async with aclosing(open_stream()) as stream:
                    async for data in stream:
                        history.current = data
                        history.samples.append(data)
                        history.error = None
                        if not self.running:
                            return
                reason = "closed by sing-box"
            except Exception as e:
                reason = str(e) or type(e).__name__
            history.current = history.empty
            history.error = reason
            await asyncio.sleep(self.reconnect_interval)

    async def refresh_display(self) -> None:
        self.running = True
        traffic_task = asyncio.create_task(self.monitor_traffic())
        memory_task = asyncio.create_task(self.monitor_memory())
        try:
            with Live(
                refresh_per_second=1 / self.visualizer.refresh_rate, screen=True
            ) as live:
                while self.running:
                    try:
                        layout = self.visualizer.create_resources_layout(
                            self.current_traffic,
                            self.current_memory,
                            self.api_error,
                            traffic_history=tuple(self._traffic.samples),
                            memory_history=tuple(self._memory.samples),
                        )
                        live.update(layout)

                        await asyncio.sleep(self.visualizer.refresh_rate - 0.1)
                    except Exception as e:
                        live.update(
                            Panel(
                                f"Unexpected error: {str(e)}",
                                title="Error",
                                border_style="red",
                            )
                        )
                        await asyncio.sleep(2)
        finally:
            self.running = False
            traffic_task.cancel()
            memory_task.cancel()
            await asyncio.gather(traffic_task, memory_task, return_exceptions=True)

    async def start(self) -> None:
        await self.refresh_display()
