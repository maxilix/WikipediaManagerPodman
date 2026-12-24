#!/usr/bin/env bash
#
# install.sh – install or update the offline Wikipedia pod (kiwix-serve + manager).
#
# Idempotent: run it after the first `git clone`, and again after every `git pull`.
#   1. checks prerequisites
#   2. creates the data directory (never deletes or overwrites anything in it)
#   3. pulls the kiwix image, builds the manager image
#   4. renders the Quadlet units into ~/.config/containers/systemd/
#   5. reloads systemd and (re)starts the pod
#
# Usage: ./install.sh [--data-dir PATH] [--kiwix-port N] [--manager-port N] [--refresh]
#
#   --data-dir PATH    where the ZIM files and the state live (default: ~/wikipedia-zim).
#                      Never inside the git checkout.
#   --kiwix-port N     port of the library, kiwix-serve (default: 8090).
#   --manager-port N   port of the manager (default: 8091).
#   --refresh          rebuild the manager image without cache and pull the kiwix image
#                      again, to get package updates (python3, aria2).
#
# --data-dir and the ports are remembered in ~/.config/wikipedia-zim-manager/install.conf:
# a later `./install.sh` (e.g. after `git pull`) keeps them. Give an option again to
# change it.

set -euo pipefail

# --- Configuration --------------------------------------------------------

KIWIX_IMAGE="ghcr.io/kiwix/kiwix-serve:3.8.2"   # same tag for kiwix and the manager base
MANAGER_IMAGE="localhost/wikipedia-manager:latest"
DEFAULT_KIWIX_PORT=8090
DEFAULT_MANAGER_PORT=8091

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
UNITS=(wikipedia.pod wikipedia-kiwix.container wikipedia-manager.container)
CONF_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/wikipedia-zim-manager/install.conf"
DEFAULT_DATA_DIR="$HOME/wikipedia-zim"

# --- Helpers --------------------------------------------------------------

log()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mWARNING:\033[0m %s\n' "$*" >&2; }
fail() { printf '\033[31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# --- Arguments ------------------------------------------------------------

DATA_DIR_ARG=""
KIWIX_PORT_ARG=""
MANAGER_PORT_ARG=""
REFRESH=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --data-dir|--kiwix-port|--manager-port)
            [[ $# -ge 2 ]] || fail "$1 needs a value"
            case "$1" in
                --data-dir) DATA_DIR_ARG="$2" ;;
                --kiwix-port) KIWIX_PORT_ARG="$2" ;;
                --manager-port) MANAGER_PORT_ARG="$2" ;;
            esac
            shift 2 ;;
        --data-dir=*) DATA_DIR_ARG="${1#*=}"; shift ;;
        --kiwix-port=*) KIWIX_PORT_ARG="${1#*=}"; shift ;;
        --manager-port=*) MANAGER_PORT_ARG="${1#*=}"; shift ;;
        --refresh) REFRESH=true; shift ;;
        -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) fail "unknown option: $1 (see ./install.sh --help)" ;;
    esac
done

# Value remembered by a previous run, or nothing.
saved() { [[ -f "$CONF_FILE" ]] && sed -n "s/^$1=//p" "$CONF_FILE" | tail -n 1 || true; }

# --- 1. Prerequisites -----------------------------------------------------

[[ $EUID -ne 0 ]] || fail "run as your normal user, not root (rootless Podman)"
command -v podman >/dev/null || fail "podman is not installed (use your package manager)"
# Quadlet .pod units need Podman 5.
PODMAN_VERSION="$(podman version --format '{{.Client.Version}}' 2>/dev/null || true)"
[[ "${PODMAN_VERSION%%.*}" =~ ^[0-9]+$ ]] && (( ${PODMAN_VERSION%%.*} >= 5 )) \
    || fail "Podman 5 or newer is needed (found: ${PODMAN_VERSION:-unknown})"
systemctl --user show-environment >/dev/null 2>&1 \
    || fail "no systemd user session (log in directly or over SSH, not via su/sudo)"

# Each setting: the option, else the remembered value, else the default.
KIWIX_PORT="${KIWIX_PORT_ARG:-$(saved KIWIX_PORT)}"
KIWIX_PORT="${KIWIX_PORT:-$DEFAULT_KIWIX_PORT}"
MANAGER_PORT="${MANAGER_PORT_ARG:-$(saved MANAGER_PORT)}"
MANAGER_PORT="${MANAGER_PORT:-$DEFAULT_MANAGER_PORT}"
for port in "$KIWIX_PORT" "$MANAGER_PORT"; do
    # Rootless Podman cannot publish ports below 1024 (by default).
    [[ "$port" =~ ^[0-9]+$ ]] && (( port >= 1024 && port <= 65535 )) \
        || fail "invalid port: $port (expected 1024-65535)"
done
[[ "$KIWIX_PORT" != "$MANAGER_PORT" ]] || fail "the two ports must differ ($KIWIX_PORT)"

SAVED_DATA_DIR="$(saved DATA_DIR)"
DATA_DIR="${DATA_DIR_ARG:-${SAVED_DATA_DIR:-$DEFAULT_DATA_DIR}}"
DATA_DIR="${DATA_DIR/#\~/$HOME}"
[[ "$DATA_DIR" == /* ]] || DATA_DIR="$PWD/$DATA_DIR"
DATA_DIR="$(realpath -m "$DATA_DIR")"
[[ "$DATA_DIR" != *[[:space:]]* ]] || fail "the data directory must not contain spaces: $DATA_DIR"
case "$DATA_DIR/" in
    "$REPO_DIR"/*) fail "the data directory must be outside the git checkout ($REPO_DIR): $DATA_DIR" ;;
esac
if [[ -n "$SAVED_DATA_DIR" && "$DATA_DIR" != "$SAVED_DATA_DIR" && -d "$SAVED_DATA_DIR" ]]; then
    warn "the data directory changes from $SAVED_DATA_DIR to $DATA_DIR."
    warn "Nothing is moved: stop the pod and move the files yourself if you want to keep them."
fi

if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]]; then
    warn "linger is off: the pod stops when you log out and does not start at boot."
    warn "On the server, enable it once with: sudo loginctl enable-linger $USER"
fi

# An active firewalld blocks the ports from the LAN unless they are open (other
# firewalls are not checked; the README explains how to open the ports).
if systemctl is-active --quiet firewalld 2>/dev/null; then
    open_ports="sudo firewall-cmd --permanent --add-port=$KIWIX_PORT/tcp --add-port=$MANAGER_PORT/tcp && sudo firewall-cmd --reload"
    for port in "$KIWIX_PORT" "$MANAGER_PORT"; do
        answer="$(firewall-cmd --query-port="$port/tcp" 2>/dev/null || true)"
        if [[ "$answer" == "no" ]]; then
            warn "the firewall blocks port $port from the LAN. Open the ports once with:"
            warn "  $open_ports"
            break
        elif [[ "$answer" != "yes" ]]; then
            warn "could not check the firewall; make sure ports $KIWIX_PORT and $MANAGER_PORT/tcp are open:"
            warn "  $open_ports"
            break
        fi
    done
fi

# Another unit publishing the same ports would prevent the pod from starting.
for f in "$UNIT_DIR"/*.container "$UNIT_DIR"/*.pod; do
    [[ -e "$f" ]] || continue
    case "$(basename "$f")" in wikipedia.pod|wikipedia-kiwix.container|wikipedia-manager.container) continue ;; esac
    if grep -qE "^PublishPort=.*\b($KIWIX_PORT|$MANAGER_PORT)\b" "$f"; then
        warn "$f also publishes port $KIWIX_PORT or $MANAGER_PORT; stop/remove it if the pod fails to start."
    fi
done

# --- 2. Data directory ----------------------------------------------------

log "Data directory: $DATA_DIR"
mkdir -p "$DATA_DIR"/{zim,torrents,state} "$(dirname "$CONF_FILE")"
printf '%s\nDATA_DIR=%s\nKIWIX_PORT=%s\nMANAGER_PORT=%s\n' \
    "# Written by install.sh; change with its options (./install.sh --help)." \
    "$DATA_DIR" "$KIWIX_PORT" "$MANAGER_PORT" > "$CONF_FILE"
if [[ ! -d "$DATA_DIR/incoming" ]]; then
    mkdir -p "$DATA_DIR/incoming"
    # On btrfs, disable copy-on-write for downloads (torrent random writes fragment
    # CoW files badly). Only works on an empty directory; new files inherit it.
    if [[ "$(stat -f -c %T "$DATA_DIR/incoming")" == "btrfs" ]]; then
        chattr +C "$DATA_DIR/incoming" 2>/dev/null \
            || warn "could not set No_COW on $DATA_DIR/incoming (not critical)"
    fi
fi
if [[ ! -e "$DATA_DIR/library.xml" ]]; then
    printf '<library version="20110515">\n</library>\n' > "$DATA_DIR/library.xml"
    log "Created empty library.xml"
fi

# --- 3. Images ------------------------------------------------------------

if $REFRESH || ! podman image exists "$KIWIX_IMAGE"; then
    log "Pulling $KIWIX_IMAGE"
    podman pull "$KIWIX_IMAGE"
fi

BUILD_OPTS=(--quiet --build-arg "KIWIX_IMAGE=$KIWIX_IMAGE")
# Without --refresh the cached "apk add" layer is reused: fast, but no package updates.
$REFRESH && BUILD_OPTS+=(--no-cache)
log "Building $MANAGER_IMAGE$($REFRESH && echo ' (no cache)')"
podman build "${BUILD_OPTS[@]}" -t "$MANAGER_IMAGE" "$REPO_DIR/manager" >/dev/null

# --- 4. Quadlet units -----------------------------------------------------

log "Installing Quadlet units into $UNIT_DIR"
mkdir -p "$UNIT_DIR"
for unit in "${UNITS[@]}"; do
    sed -e "s|@DATA_DIR@|$DATA_DIR|g" \
        -e "s|@KIWIX_IMAGE@|$KIWIX_IMAGE|g" \
        -e "s|@MANAGER_IMAGE@|$MANAGER_IMAGE|g" \
        -e "s|@KIWIX_PORT@|$KIWIX_PORT|g" \
        -e "s|@MANAGER_PORT@|$MANAGER_PORT|g" \
        "$REPO_DIR/deploy/$unit" > "$UNIT_DIR/$unit"
done

# --- 5. Start -------------------------------------------------------------

systemctl --user daemon-reload
if ! systemctl --user cat wikipedia-pod.service >/dev/null 2>&1; then
    warn "Quadlet did not generate the units. Diagnostics:"
    /usr/libexec/podman/quadlet -dryrun -user >/dev/null || true
    fail "fix the errors above and run ./install.sh again"
fi

log "(Re)starting the pod"
systemctl --user restart wikipedia-pod.service

# Drop previous, now untagged, manager images once no container uses them
# (manager images only, never data).
podman image prune --force \
    --filter "label=io.github.wikipedia-manager.component=manager" >/dev/null || true

# Wait for both services to accept connections (bash's /dev/tcp: no curl needed).
port_open() { (exec 3<>"/dev/tcp/localhost/$1") 2>/dev/null; }
for i in $(seq 1 30); do
    if port_open "$MANAGER_PORT" && port_open "$KIWIX_PORT"; then
        host="$(hostname)"
        log "Ready:"
        echo "    Manager: http://$host:$MANAGER_PORT/"
        echo "    Library: http://$host:$KIWIX_PORT/"
        exit 0
    fi
    sleep 1
done

warn "the pod did not answer within 30 s. Check:"
echo "    systemctl --user status wikipedia-pod wikipedia-kiwix wikipedia-manager"
echo "    journalctl --user -u wikipedia-manager -u wikipedia-kiwix -n 50"
exit 1
