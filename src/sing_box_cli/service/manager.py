import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import typer

from ..config.config import ConfigHandler, check_args, run_args, run_cmd

ERROR_SERVICE_DOES_NOT_EXIST = 1060
CONFIG_CHECK_TIMEOUT = 15
STARTUP_GRACE = 1.0
STARTUP_POLL_INTERVAL = 0.05


class ServiceManager:
    requires_root = True
    restarts_in_place = False
    supports_purge_data = False

    def __init__(self, config: ConfigHandler) -> None:
        self.config = config

    def create_service(self) -> None:
        raise NotImplementedError()

    def check_service(self) -> bool:
        raise NotImplementedError()

    def start(self) -> None:
        raise NotImplementedError()

    def stop(self) -> None:
        raise NotImplementedError()

    def restart(self) -> None:
        raise NotImplementedError()

    def status(self) -> str:
        raise NotImplementedError()

    def disable(self) -> None:
        raise NotImplementedError()

    def enable_service(self) -> None:
        self.create_service()
        self.start()

    def disable_service(self) -> str:
        self.stop()
        self.disable()
        return "Autostart disabled."

    def version(self) -> str:
        raise NotImplementedError()

    def sync_service(self) -> None: ...

    def clear_cache(self) -> None:
        self.config.clear_cache()

    def _prepare_service_for_restart(self) -> bool:
        if self.check_service():
            self.sync_service()
            return False
        self.create_service()
        return True

    def _prepare_config_restart(self) -> None:
        if self._prepare_service_for_restart():
            print("⌛ Service created successfully.")

    def _update_restart_config(self, update: bool) -> None:
        if update and not self.config.update_config():
            print("❌ Failed to update configuration.")
            raise typer.Exit(1)

    def restart_service(
        self, *, update: bool, clear_cache: bool, purge_data: bool
    ) -> None:
        self._prepare_service_for_restart()
        self._update_restart_config(update)
        if self.restarts_in_place and not (clear_cache or purge_data):
            self.restart()
        else:
            self.stop()
            if purge_data:
                self.purge_data()
            elif clear_cache:
                self.clear_cache()
            self.start()

    def restart_after_config_update(self) -> None:
        self._prepare_config_restart()
        self.restart()

    def purge_data(self) -> None:
        raise NotImplementedError()


class WindowsServiceManager(ServiceManager):
    def __init__(self, config: ConfigHandler) -> None:
        super().__init__(config)
        self.service_name = "sing-box-service"

    @property
    def helper_bin(self) -> str:
        # KEEP: sing-box-bin ships only the Windows amd64 core, so only the amd64 helper is bundled (#25)
        binary = Path(__file__).parents[1] / "bin" / "sbc-service-windows-amd64.exe"
        if not binary.is_file():
            raise FileNotFoundError(
                f"Windows service helper not found: {binary}. Reinstall sing-box-cli from a built wheel."
            )
        return str(binary)

    def create_service(self) -> None:
        self.check_service()
        subprocess.run(
            [
                self.helper_bin,
                "install",
                self.service_name,
                "--work-dir",
                str(self.config.config_dir),
                "--",
                *run_args(self.config),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def sync_service(self) -> None:
        legacy = self.config.legacy_config
        if legacy is None:
            return
        self.create_service()
        legacy.replace(legacy.with_name("config.json.migrated"))

    def check_service(self) -> bool:
        result = subprocess.run(
            [self.helper_bin, "exists", self.service_name],
            capture_output=True,
            text=True,
        )
        if result.returncode == ERROR_SERVICE_DOES_NOT_EXIST:
            return False
        result.check_returncode()
        return True

    def _service_state(self) -> str:
        result = subprocess.run(
            [self.helper_bin, "status", self.service_name],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def start(self) -> None:
        if self.check_service() and self._service_state() == "SERVICE_RUNNING":
            return
        subprocess.run(
            [self.helper_bin, "start", self.service_name],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def stop(self) -> None:
        if not self.check_service() or self._service_state() == "SERVICE_STOPPED":
            return
        subprocess.run(
            [self.helper_bin, "stop", self.service_name],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def restart(self) -> None:
        subprocess.run(
            [self.helper_bin, "restart", self.service_name],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def status(self) -> str:
        if not self.check_service():
            return "Service not installed"
        return self._service_state().replace("_", " ").title()

    def disable(self) -> None:
        if not self.check_service():
            return
        subprocess.run(
            [self.helper_bin, "remove", self.service_name],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def version(self) -> str:
        result = subprocess.run([self.config.bin_path, "version"], capture_output=True)
        return result.stdout.decode("utf-8").strip()


class LinuxServiceManager(ServiceManager):
    def __init__(self, config: ConfigHandler) -> None:
        super().__init__(config)
        self.service_name = "sing-box"
        self.service_file = Path("/etc/systemd/system/sing-box.service")

    def create_service(self) -> None:
        self.service_file.write_text(self._unit_content())
        subprocess.run(["systemctl", "daemon-reload"])
        subprocess.run(["systemctl", "enable", self.service_name])

    def _unit_content(self) -> str:
        return f"""
[Unit]
Description=sing-box service
Documentation=https://sing-box.sagernet.org
After=network-online.target nss-lookup.target

[Service]
Type=exec
LimitNOFILE=infinity
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_RAW CAP_NET_BIND_SERVICE CAP_SYS_TIME CAP_SYS_PTRACE CAP_DAC_READ_SEARCH CAP_DAC_OVERRIDE
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW CAP_NET_BIND_SERVICE CAP_SYS_TIME CAP_SYS_PTRACE CAP_DAC_READ_SEARCH CAP_DAC_OVERRIDE

# restart
Restart=on-failure
RestartSec=5
StartLimitInterval=60
StartLimitBurst=3
# start commands
ExecStart={run_cmd(self.config)}
ExecReload=/bin/kill -HUP $MAINPID

[Install]
WantedBy=multi-user.target
"""

    def sync_service(self) -> None:
        if (
            self.service_file.exists()
            and self.service_file.read_text() != self._unit_content()
        ):
            self.service_file.write_text(self._unit_content())
            subprocess.run(["systemctl", "daemon-reload"])

    def check_service(self) -> bool:
        return self.service_file.exists()

    def _validate_config(self) -> None:
        try:
            result = subprocess.run(
                check_args(self.config),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=CONFIG_CHECK_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            typer.echo(
                f"❌ sing-box check timed out after {CONFIG_CHECK_TIMEOUT}s.", err=True
            )
            raise typer.Exit(1) from None
        except OSError as e:
            typer.echo(f"❌ Could not run sing-box check: {e}", err=True)
            raise typer.Exit(1) from None
        if result.returncode:
            typer.echo("❌ sing-box configuration check failed.", err=True)
            if details := (result.stderr or result.stdout or "").strip():
                typer.echo(details, err=True)
            raise typer.Exit(1)

    def _bring_up(
        self, action: str, *, before_start: Callable[[], None] | None = None
    ) -> None:
        self._validate_config()
        if before_start is not None:
            before_start()
        if subprocess.run(["systemctl", action, self.service_name]).returncode != 0:
            print(f"❌ Failed to {action} service.")
            raise typer.Exit(1)

        deadline = time.monotonic() + STARTUP_GRACE
        while True:
            active = subprocess.run(
                ["systemctl", "is-active", "--quiet", self.service_name]
            )
            if active.returncode != 0:
                print(
                    "❌ Service exited right after starting, "
                    f"see: journalctl -u {self.service_name} -e"
                )
                raise typer.Exit(1)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(STARTUP_POLL_INTERVAL, remaining))

    def start(self) -> None:
        self._bring_up("start")

    def stop(self) -> None:
        subprocess.run(["systemctl", "stop", self.service_name])

    def restart(self) -> None:
        self._bring_up("restart")

    def enable_service(self) -> None:
        self._bring_up("start", before_start=self.create_service)

    def restart_service(
        self, *, update: bool, clear_cache: bool, purge_data: bool
    ) -> None:
        self._update_restart_config(update)

        def prepare_stop_start() -> None:
            self._prepare_service_for_restart()
            self.stop()
            if clear_cache:
                self.clear_cache()

        self._bring_up("start", before_start=prepare_stop_start)

    def restart_after_config_update(self) -> None:
        self._bring_up("restart", before_start=self._prepare_config_restart)

    def status(self) -> str:
        try:
            subprocess.check_call(["systemctl", "is-active", self.service_name])
            return "Running"
        except Exception:
            return "Stopped"

    def disable(self) -> None:
        self.stop()
        subprocess.run(["systemctl", "disable", self.service_name])
        if self.service_file.exists():
            self.service_file.unlink()

    def version(self) -> str:
        result = subprocess.run([self.config.bin_path, "version"], capture_output=True)
        return result.stdout.decode("utf-8").strip()


def create_service(config: ConfigHandler) -> ServiceManager:
    if config.external_config is True:
        if config.is_windows:
            from .desktop_windows import WindowsDesktopServiceManager

            return WindowsDesktopServiceManager(config)
        from .desktop import DesktopDaemonServiceManager

        return DesktopDaemonServiceManager(config)
    if config.is_windows:
        return WindowsServiceManager(config)
    return LinuxServiceManager(config)
