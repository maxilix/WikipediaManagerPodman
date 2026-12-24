# CLAUDE.md

An offline Wikipedia for a home LAN: `kiwix-serve` plus a web manager (Python standard library, aria2) that downloads, updates and tracks Kiwix ZIM files, in one rootless Podman pod deployed with Quadlet by `./install.sh`.

Read before changing anything:

- `README.md` – what it is, install, update, useful commands
- `docs.md` – architecture and how it works
- `manager/tests/README.md` – tests and how to try changes
