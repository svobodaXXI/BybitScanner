"""Pure desktop component layout; no directory creation or migration.

Legacy callers supply their existing application-data base. A caller may
describe a future product home explicitly, but no environment override or
automatic cutover is supported here. Path calculation is not authorization.
"""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DesktopPaths:
    home: Path

    @classmethod
    def legacy(cls, app_data: Path) -> "DesktopPaths":
        return cls(app_data / "BybitScanner")

    @property
    def manager(self) -> Path:
        return self.home / "VPSManager"

    @property
    def machine_time(self) -> Path:
        return self.home / "MachineTime"

    @property
    def simulator2(self) -> Path:
        return self.home / "Simulator2"

    @property
    def machine_time_releases(self) -> Path:
        return self.machine_time / "releases"

    @property
    def machine_time_environments(self) -> Path:
        return self.machine_time / "python-envs"

    @property
    def machine_time_public_cache(self) -> Path:
        return self.machine_time / "public-m5-cache"
