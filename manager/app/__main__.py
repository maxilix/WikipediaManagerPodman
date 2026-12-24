"""Entry point: python3 -m app"""

import logging
import signal
import sys
import threading
import time

from . import config as config_module
from .aria2 import Aria2
from .library import Library
from .manager import Manager
from .store import Store
from .upstream import UpstreamCatalog
from .web import serve

log = logging.getLogger("app")

TICK_SECONDS = 2
UPSTREAM_CHECK_SECONDS = 60  # how often to check whether the listing cache expired


def background_loop(manager: Manager) -> None:
    while True:
        try:
            manager.tick()
        except Exception:  # noqa: BLE001 – keep following downloads whatever happens
            log.exception("Error in background loop")
        time.sleep(TICK_SECONDS)


def upstream_loop(manager: Manager) -> None:
    """Refresh the download.kiwix.org listing in the background, so that no web
    request ever waits for the network."""
    while True:
        try:
            manager.refresh_upstream_if_stale()
        except Exception:  # noqa: BLE001
            log.exception("Error refreshing the upstream listing")
        time.sleep(UPSTREAM_CHECK_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = config_module.load()
    for directory in (config.zim_dir, config.incoming_dir, config.torrents_dir,
                      config.state_dir):
        directory.mkdir(parents=True, exist_ok=True)

    aria2 = Aria2(config.incoming_dir, config.state_dir)
    aria2.start()
    # podman stop sends SIGTERM: exit cleanly so aria2 writes its control files.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        manager = Manager(
            config,
            Store(config.state_dir / "manager.sqlite3"),
            aria2,
            Library(config.library_file, config.kiwix_internal_url),
            UpstreamCatalog(config.state_dir),
        )
        manager.restore()
        threading.Thread(target=background_loop, args=(manager,), daemon=True).start()
        threading.Thread(target=upstream_loop, args=(manager,), daemon=True).start()
        serve(manager, config.manager_port)
    finally:
        aria2.stop()


if __name__ == "__main__":
    main()
