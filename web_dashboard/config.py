from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AppPaths:
    repo_root: Path
    data_root: Path = field(init=False)
    app_root: Path = field(init=False)
    workspace_root: Path = field(init=False)
    profiles_root: Path = field(init=False)
    jobs_root: Path = field(init=False)
    logs_root: Path = field(init=False)
    state_file: Path = field(init=False)
    history_file: Path = field(init=False)

    def __post_init__(self) -> None:
        data_root = self.repo_root / "data"
        object.__setattr__(self, "data_root", data_root)
        object.__setattr__(self, "app_root", data_root / "app")
        object.__setattr__(self, "workspace_root", data_root / "workspace")
        object.__setattr__(self, "profiles_root", data_root / "workspace" / "profiles")
        object.__setattr__(self, "jobs_root", data_root / "app" / "jobs")
        object.__setattr__(self, "logs_root", data_root / "app" / "logs")
        object.__setattr__(self, "state_file", data_root / "app" / "state.json")
        object.__setattr__(self, "history_file", data_root / "app" / "job_history.json")

    def ensure(self) -> None:
        for path in (
            self.data_root,
            self.app_root,
            self.workspace_root,
            self.profiles_root,
            self.jobs_root,
            self.logs_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
