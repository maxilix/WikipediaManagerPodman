"""aria2c child process and its JSON-RPC client.

aria2 runs one download at a time and keeps no session file: the manager re-adds
unfinished downloads on start-up, and aria2 resumes them from the .aria2 control files
next to the partial files in incoming/.
"""

import base64
import itertools
import json
import logging
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)


class Aria2Error(Exception):
    """aria2 answered with a JSON-RPC error."""


def new_gid() -> str:
    """A GID chosen by us (aria2 accepts 16 hex digits), stored in the row."""
    return secrets.token_hex(8)


class Aria2:
    def __init__(self, incoming_dir: Path, state_dir: Path, port: int = 6800) -> None:
        self.incoming_dir = incoming_dir
        self.state_dir = state_dir
        self.port = port
        self.secret = secrets.token_hex(16)
        self._ids = itertools.count(1)
        self._process: subprocess.Popen | None = None

    # --- process ----------------------------------------------------------

    def command(self) -> list[str]:
        return [
            "aria2c",
            "--enable-rpc", f"--rpc-listen-port={self.port}", "--rpc-listen-all=false",
            f"--rpc-secret={self.secret}",
            f"--stop-with-process={os.getpid()}",
            f"--dir={self.incoming_dir}",
            "--max-concurrent-downloads=1",
            # No seeding, resume partial files, preallocate the whole file (a full disk
            # fails at once, not hours later), no extra .torrent next to the ZIM:
            "--seed-time=0", "--continue=true", "--file-allocation=falloc",
            "--bt-save-metadata=false",
            # Save the .aria2 control files often (default 60 s): after a power cut,
            # the download resumes from at most 15 s ago.
            "--auto-save-interval=15",
            # The .torrent is cached in /data/torrents/ by the manager; aria2 must not
            # write its own copy (<infohash>.torrent) into incoming/.
            "--rpc-save-upload-metadata=false",
            # Never rename or overwrite an existing file.
            "--auto-file-renaming=false", "--allow-overwrite=false",
            f"--dht-file-path={self.state_dir / 'dht.dat'}",
            "--console-log-level=warn", "--summary-interval=0",
        ]

    def start(self, timeout: float = 15) -> None:
        # Own session: the SIGTERM that dumb-init sends to our process group on
        # `podman stop` must not reach aria2 (its graceful shutdown contacts the
        # trackers first and can outlast the stop timeout). stop() shuts it down.
        self._process = subprocess.Popen(self.command(), start_new_session=True)
        deadline = time.monotonic() + timeout
        while True:
            try:
                version = self.call("getVersion")
                log.info("aria2 %s started", version.get("version"))
                return
            except (urllib.error.URLError, OSError):
                if self._process.poll() is not None:
                    raise RuntimeError(f"aria2c exited with code {self._process.returncode}")
                if time.monotonic() > deadline:
                    raise RuntimeError("aria2c did not answer on its RPC port")
                time.sleep(0.2)

    def alive(self) -> bool:
        """False if aria2c was never started or has exited (crash, killed)."""
        return self._process is not None and self._process.poll() is None

    def stop(self) -> None:
        if self._process is None or self._process.poll() is not None:
            return
        try:
            # Writes the .aria2 control files, without waiting for the trackers.
            self.call("forceShutdown")
            self._process.wait(timeout=10)
            log.info("aria2 stopped")
        except Exception:  # noqa: BLE001 – best effort on the way out
            log.warning("aria2 did not stop cleanly; terminating it")
            self._process.terminate()

    # --- RPC --------------------------------------------------------------

    def call(self, method: str, *params):
        payload = json.dumps({
            "jsonrpc": "2.0", "id": next(self._ids), "method": f"aria2.{method}",
            "params": [f"token:{self.secret}", *params],
        }).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/jsonrpc", data=payload,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:  # aria2 reports RPC errors with HTTP 400
            answer = json.load(exc)
        if "error" in answer:
            raise Aria2Error(answer["error"].get("message", str(answer["error"])))
        return answer["result"]

    def add_torrent(self, torrent: bytes, gid: str, paused: bool = False) -> None:
        options = {"gid": gid, "pause": "true" if paused else "false"}
        self.call("addTorrent", base64.b64encode(torrent).decode(), [], options)

    def tell_status(self, gid: str) -> dict | None:
        """aria2 status of a download, or None if aria2 does not know this GID."""
        try:
            return self.call("tellStatus", gid, [
                "status", "totalLength", "completedLength", "downloadSpeed",
                "errorMessage", "files"])
        except Aria2Error as exc:
            if "not found" in str(exc).lower():
                return None
            raise

    def pause(self, gid: str) -> None:
        self.call("forcePause", gid)

    def unpause(self, gid: str) -> None:
        self.call("unpause", gid)

    def set_download_limit(self, bytes_per_second: int) -> None:
        """Global download speed limit, applied at once to running downloads. 0 = none."""
        self.call("changeGlobalOption",
                  {"max-overall-download-limit": str(int(bytes_per_second))})

    def forget(self, gid: str) -> None:
        """Stop a download if running and drop it from aria2 (files are kept)."""
        for method in ("forceRemove", "removeDownloadResult"):
            try:
                self.call(method, gid)
            except Aria2Error:
                pass
