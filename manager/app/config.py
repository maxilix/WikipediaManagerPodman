"""Runtime configuration, read from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    data_dir: Path
    manager_port: int
    kiwix_port: int
    # The data directory as seen on the host (set by install.sh), for messages that tell
    # the user what to run there. None if unknown.
    host_data_dir: str | None = None

    @property
    def zim_dir(self) -> Path:
        return self.data_dir / "zim"

    @property
    def incoming_dir(self) -> Path:
        return self.data_dir / "incoming"

    @property
    def torrents_dir(self) -> Path:
        return self.data_dir / "torrents"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def library_file(self) -> Path:
        return self.data_dir / "library.xml"

    @property
    def kiwix_internal_url(self) -> str:
        """kiwix-serve as seen from inside the pod (shared network namespace)."""
        return f"http://localhost:{self.kiwix_port}"


def load() -> Config:
    return Config(
        data_dir=Path(os.environ.get("DATA_DIR", "/data")),
        manager_port=int(os.environ.get("MANAGER_PORT", "8091")),
        kiwix_port=int(os.environ.get("KIWIX_PORT", "8090")),
        host_data_dir=os.environ.get("HOST_DATA_DIR") or None,
    )
