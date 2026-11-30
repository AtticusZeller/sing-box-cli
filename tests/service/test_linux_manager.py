import importlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer
from typer.testing import CliRunner

from sing_box_cli.config.config import ConfigHandler
from sing_box_cli.service import manager as manager_module
from sing_box_cli.service.manager import LinuxServiceManager


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    elapsed = 0.0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    clock = SimpleNamespace(sleep=sleep, monotonic=lambda: elapsed)
    monkeypatch.setattr(manager_module, "time", clock)
    return clock


@pytest.fixture
def manager(clock: SimpleNamespace, tmp_path: Path) -> LinuxServiceManager:
    config = MagicMock(spec=ConfigHandler)
    config.bin_path = Path("/usr/bin/sing-box")
    config.config_dir = tmp_path
    config.config_file = tmp_path / "config.json"
    config.api_base_url = ""
    service = LinuxServiceManager(config)
    service.service_file = tmp_path / "sing-box.service"
    return service


def mock_systemctl(
    monkeypatch: pytest.MonkeyPatch, **exit_codes: int
) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        action = command[1].replace("-", "_")
        return subprocess.CompletedProcess(command, exit_codes.get(action, 0))

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize("action", ["start", "restart"])
def test_service_that_stays_up_is_started(
    manager: LinuxServiceManager, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    calls = mock_systemctl(monkeypatch)

    getattr(manager, action)()

    assert [command[1] for command in calls[:2]] == ["check", action]
    assert len(calls[2:]) > 1
    assert all(
        call == ["systemctl", "is-active", "--quiet", "sing-box"] for call in calls[2:]
    )


@pytest.mark.parametrize("action", ["start", "restart", "enable_service"])
def test_rejected_config_prevents_service_start(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[1] == "check":
            assert kwargs["timeout"] == 15
            return subprocess.CompletedProcess(command, 1, "", "invalid outbound\n")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(typer.Exit) as failure:
        getattr(manager, action)()

    assert failure.value.exit_code == 1
    assert calls == [
        [
            str(manager.config.bin_path),
            "check",
            "-c",
            str(manager.config.config_file),
            "-D",
            str(manager.config.config_dir),
        ]
    ]
    assert "invalid outbound" in capsys.readouterr().err
    assert not manager.service_file.exists()


def test_config_check_timeout_prevents_restart(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []

    def run(
        command: list[str], *, timeout: float | None = None, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command[1])
        if command[1] == "check":
            assert timeout is not None
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(typer.Exit) as failure:
        manager.restart()

    assert failure.value.exit_code == 1
    assert calls == ["check"]
    assert "sing-box check timed out" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["start", "restart"])
def test_refused_start_ends_the_command(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    calls = mock_systemctl(monkeypatch, **{action: 1})

    with pytest.raises(typer.Exit) as failure:
        getattr(manager, action)()

    assert failure.value.exit_code == 1
    assert [command[1] for command in calls] == ["check", action]
    assert f"Failed to {action} service" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["start", "restart"])
def test_core_that_exits_right_after_starting_ends_the_command(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    mock_systemctl(monkeypatch, is_active=3)

    with pytest.raises(typer.Exit) as failure:
        getattr(manager, action)()

    assert failure.value.exit_code == 1
    assert "journalctl -u sing-box" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["start", "restart"])
def test_core_exiting_soon_after_type_exec_start_ends_the_command(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    clock: SimpleNamespace,
) -> None:
    core_lifetime = 0.01
    core_exits_at: float | None = None

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal core_exits_at
        if command[:2] == ["systemctl", action]:
            core_exits_at = clock.monotonic() + core_lifetime
            return subprocess.CompletedProcess(command, 0)
        if command[:2] == ["systemctl", "is-active"]:
            running = core_exits_at is not None and clock.monotonic() < core_exits_at
            return subprocess.CompletedProcess(command, 0 if running else 3)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(typer.Exit) as failure:
        getattr(manager, action)()

    assert failure.value.exit_code == 1
    assert core_lifetime <= clock.monotonic() < 1
    assert "journalctl -u sing-box" in capsys.readouterr().out


@pytest.fixture
def invoke_linux_cli(
    manager: LinuxServiceManager, monkeypatch: pytest.MonkeyPatch
) -> CliRunner:
    main = importlib.import_module("sing_box_cli.main")
    service = importlib.import_module("sing_box_cli.service")
    config = importlib.import_module("sing_box_cli.config")
    for module in (main, config):
        monkeypatch.setattr(module, "get_config", lambda **_: manager.config)
        monkeypatch.setattr(module, "create_service", lambda _config: manager)
    for module in (service, config):
        monkeypatch.setattr(module, "ensure_root", lambda: None)
    return CliRunner()


@pytest.mark.parametrize("existing_unit", [False, True])
@pytest.mark.parametrize(
    "command",
    [
        ["service", "restart"],
        ["service", "restart", "--clear-cache"],
        ["service", "restart", "--update"],
        ["config", "update", "--restart"],
    ],
)
def test_cli_rejected_config_leaves_unit_and_service_untouched(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    invoke_linux_cli: CliRunner,
    command: list[str],
    existing_unit: bool,
) -> None:
    main = importlib.import_module("sing_box_cli.main")
    old_unit = b"[Service]\nExecStart=/usr/bin/sing-box run -c /old/config.json\n"
    if existing_unit:
        manager.service_file.write_bytes(old_unit)
    clear_cache = MagicMock()
    monkeypatch.setattr(manager.config, "clear_cache", clear_cache)
    previous_config_file = manager.config.config_file
    new_config_file = previous_config_file.with_name("downloaded.json")

    def update(*_args: object, **_kwargs: object) -> bool:
        monkeypatch.setattr(manager.config, "config_file", new_config_file)
        return True

    monkeypatch.setattr(manager.config, "update_config", update)
    calls = mock_systemctl(monkeypatch, check=1)

    result = invoke_linux_cli.invoke(main.app, command)

    assert result.exit_code == 1, result.output
    assert "sing-box configuration check failed" in result.output
    if existing_unit:
        assert manager.service_file.read_bytes() == old_unit
    else:
        assert not manager.service_file.exists()
    assert [call[1] for call in calls] == ["check"]
    checked_config = (
        new_config_file
        if "--update" in command or command[0] == "config"
        else previous_config_file
    )
    assert calls[0][3] == str(checked_config)
    clear_cache.assert_not_called()
    assert "Service restarted" not in result.output


@pytest.mark.parametrize(
    ("command", "systemctl_actions"),
    [
        (["service", "restart"], ["stop", "start"]),
        (["service", "restart", "--clear-cache"], ["stop", "start"]),
        (["config", "update", "--restart"], ["restart"]),
    ],
)
def test_cli_restarts_follow_existing_systemd_semantics_after_preflight(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    invoke_linux_cli: CliRunner,
    command: list[str],
    systemctl_actions: list[str],
) -> None:
    main = importlib.import_module("sing_box_cli.main")
    manager.service_file.write_text(manager._unit_content())
    calls = mock_systemctl(monkeypatch)
    monkeypatch.setattr(manager.config, "update_config", lambda *_, **__: True)
    monkeypatch.setattr(
        manager.config, "clear_cache", lambda: calls.append(["cache", "clear"])
    )

    result = invoke_linux_cli.invoke(main.app, command)

    assert result.exit_code == 0, result.output
    expected = ["check", *systemctl_actions]
    if "--clear-cache" in command:
        expected.insert(-1, "clear")
    assert [call[1] for call in calls if call[1] != "is-active"] == expected
    assert manager.service_file.read_text() == manager._unit_content()


@pytest.mark.parametrize(
    ("command", "success"),
    [
        (["service", "enable"], "Service started"),
        (["service", "restart"], "Service restarted"),
    ],
)
def test_commands_do_not_report_success_on_start_failure(
    manager: LinuxServiceManager,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    success: str,
) -> None:
    main = importlib.import_module("sing_box_cli.main")
    service = importlib.import_module("sing_box_cli.service")
    monkeypatch.setattr(main, "get_config", lambda **_: manager.config)
    monkeypatch.setattr(main, "create_service", lambda _config: manager)
    monkeypatch.setattr(service, "ensure_root", lambda: None)

    mock_systemctl(monkeypatch)
    result = CliRunner().invoke(main.app, command)
    assert result.exit_code == 0, result.output
    assert success in result.output

    mock_systemctl(monkeypatch, start=1)
    result = CliRunner().invoke(main.app, command)
    assert result.exit_code == 1
    assert success not in result.output
