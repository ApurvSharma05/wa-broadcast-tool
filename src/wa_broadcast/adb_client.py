"""Safe, read-only-friendly subprocess wrapper around adb."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass

from .config import find_adb


class AdbError(RuntimeError):
    """Raised when an adb command fails or no authorized device is ready."""


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    raw_line: str


class AdbClient:
    def __init__(self, adb_path: str | None = None, serial: str | None = None) -> None:
        self.adb_path = find_adb(adb_path)
        self.serial = serial

    def _base_cmd(self, with_serial: bool = True) -> list[str]:
        cmd = [self.adb_path]
        if with_serial and self.serial:
            cmd.extend(["-s", self.serial])
        return cmd

    def ensure_server(self) -> None:
        res = subprocess.run(
            [self.adb_path, "start-server"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if res.returncode != 0:
            raise AdbError(f"adb start-server failed: {res.stderr.strip()}")

    def list_devices(self) -> list[AdbDevice]:
        self.ensure_server()
        res = subprocess.run(
            [self.adb_path, "devices", "-l"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if res.returncode != 0:
            raise AdbError(f"adb devices failed: {res.stderr.strip()}")
        devices: list[AdbDevice] = []
        for line in res.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2:
                devices.append(AdbDevice(serial=parts[0], state=parts[1], raw_line=line))
        return devices

    def ensure_device_ready(self) -> str:
        devices = self.list_devices()
        if self.serial:
            matches = [d for d in devices if d.serial == self.serial]
            if not matches:
                raise AdbError(f"Requested device {self.serial[:6]}... not found.")
            if matches[0].state != "device":
                raise AdbError(
                    f"Device {self.serial[:6]}... is in state '{matches[0].state}' (expected 'device')."
                )
            return self.serial
        ready = [d for d in devices if d.state == "device"]
        if len(ready) == 1:
            self.serial = ready[0].serial
            return self.serial
        if not ready:
            states = ", ".join(d.state for d in devices) or "none connected"
            raise AdbError(f"No authorized Android device ready (found: {states}).")
        raise AdbError("Multiple authorized Android devices found; pass --serial explicitly.")

    def shell(self, command: str, timeout: int = 120) -> str:
        self.ensure_device_ready()
        res = subprocess.run(
            [*self._base_cmd(), "shell", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if res.returncode != 0:
            raise AdbError(
                f"adb shell failed (exit {res.returncode}): {res.stderr.strip()[:300]}"
            )
        return res.stdout
