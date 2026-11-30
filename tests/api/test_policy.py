import pytest
from rich.console import Console

from sing_box_cli.api.client import DelayHistory, GroupInfo
from sing_box_cli.api.policy import create_policy_group_table


@pytest.mark.parametrize(
    ("history", "cache", "expected"),
    [
        ([], None, "Unknown"),
        ([DelayHistory(delay=0)], None, "Timeout"),
        ([DelayHistory(delay=42)], None, "42 ms"),
        ([DelayHistory(delay=42)], {"other": 71}, "42 ms"),
        ([DelayHistory(delay=42)], {"current": 0}, "Timeout"),
        ([DelayHistory(delay=42)], {"current": 71}, "71 ms"),
    ],
)
def test_current_proxy_latency_distinguishes_missing_and_failed_measurements(
    history: list[DelayHistory], cache: dict[str, int] | None, expected: str
) -> None:
    group = GroupInfo(
        type="Selector",
        name="group",
        udp=True,
        now="current",
        all=["other", "current"],
        history=history,
    )
    console = Console(width=80, color_system=None)
    with console.capture() as output:
        console.print(create_policy_group_table(group, cache))
    current_row = next(line for line in output.get().splitlines() if "✓" in line)
    assert expected in current_row
