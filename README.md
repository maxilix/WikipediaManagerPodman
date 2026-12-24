# WikipediaManagerPodman

Offline Wikipedia for your home network, from the [Kiwix](https://kiwix.org) copies. A web page picks the editions, downloads them and keeps them up to date. Technical details: [docs.md](docs.md).

> Co-written with Claude, Anthropic's AI assistant.

## Install

Requires: Linux with systemd, rootless Podman 5 or newer (tested with 6.2), `git`.

```bash
sudo loginctl enable-linger $USER
git clone https://github.com/maxilix/WikipediaManagerPodman WikipediaManagerPodman
cd WikipediaManagerPodman
./install.sh
```

Open TCP 8090–8091 in your firewall if any.

- Library: `http://<server>:8090/`
- Manager: `http://<server>:8091/`

### Install options

| Option               | Description                                  | Default             |
| -------------------- | -------------------------------------------- | ------------------- |
| `--data-dir PATH`  | where the ZIM files live (outside the clone) | `~/wikipedia-zim` |
| `--kiwix-port N`   | library port                                 | `8090`            |
| `--manager-port N` | manager port                                 | `8091`            |
| `--refresh`        | rebuild with package updates                 | —                  |
| `--help`           | show the options                             | —                  |

## Update

```bash
git pull && ./install.sh
```

`install.sh` is idempotent: run it as often as needed, it never touches the ZIM files. Options not given are read from `~/.config/wikipedia-zim-manager/install.conf`; options given again are applied and saved there, e.g. `./install.sh --kiwix-port 8080`.

## Uninstall

```bash
systemctl --user stop wikipedia-pod.service
rm ~/.config/containers/systemd/wikipedia.pod
rm ~/.config/containers/systemd/wikipedia-kiwix.container
rm ~/.config/containers/systemd/wikipedia-manager.container
rm -r ~/.config/wikipedia-zim-manager
systemctl --user daemon-reload
podman rmi localhost/wikipedia-manager:latest ghcr.io/kiwix/kiwix-serve:3.8.2
```

The data directory (`~/wikipedia-zim` by default) is kept: delete it yourself if you no longer want the ZIM files.

## Useful commands

```bash
./install.sh --help
./install.sh --refresh               # rebuild with package updates
systemctl --user status wikipedia-pod wikipedia-kiwix wikipedia-manager
journalctl --user -u wikipedia-manager -f
systemctl --user restart wikipedia-pod.service
```
