#!/usr/bin/env bash
# Interactive install/reinstall for relocarr. Safe to re-run: with no flags it
# reuses the existing .env, pulls the published image, and restarts the
# container without touching your configured apps/jobs.
set -euo pipefail
cd "$(dirname "$0")"

RECONFIGURE=false
RESET_DB=false
BUILD_LOCAL=false
for arg in "$@"; do
  case "$arg" in
    --reconfigure) RECONFIGURE=true ;;
    --reset-db) RESET_DB=true ;;
    --build) BUILD_LOCAL=true ;;
    -h|--help)
      echo "Usage: ./install.sh [--reconfigure] [--reset-db] [--build]"
      echo
      echo "  (no flags)      first install, or pull the published image + restart with"
      echo "                  existing settings"
      echo "  --reconfigure   re-ask every setup question, even if .env already exists"
      echo "  --reset-db      wipe the relocarr database (all apps/jobs) and start fresh"
      echo "  --build         build the image from this checkout's own source instead of"
      echo "                  pulling ghcr.io/a000a999a/relocarr -- for development only,"
      echo "                  needs the full repo (not just docker-compose.yml + .env)"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (see --help)"
      exit 1
      ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is required but wasn't found. Install it first: https://docs.docker.com/engine/install/"
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"
else
  echo "Neither 'docker compose' nor 'docker-compose' was found. Install the Docker Compose plugin first."
  exit 1
fi

if [ "$BUILD_LOCAL" = true ] && [ ! -f Dockerfile ]; then
  echo "--build needs this checkout's own source (no Dockerfile here) -- clone the full repo instead:"
  echo "  git clone https://github.com/a000a999a/relocarr.git && cd relocarr && ./install.sh --build"
  exit 1
fi

# Only docker-compose.yml + .env + config/ are needed to actually run relocarr -- if this
# script is being run on its own (not from a full git clone), fetch the one file it's missing
# rather than requiring the whole repo. Strips "build: ." (there's no Dockerfile/src to build
# from here) so a stray --build attempt fails fast above instead of confusingly mid-deploy.
if [ ! -f docker-compose.yml ]; then
  echo "docker-compose.yml not found here -- fetching the deploy version from GitHub..."
  if ! curl -fsSL https://raw.githubusercontent.com/a000a999a/relocarr/main/docker-compose.yml \
      | sed '/^    build: \.$/d' > docker-compose.yml || [ ! -s docker-compose.yml ]; then
    echo "Could not download docker-compose.yml. Check your network, or clone the full repo instead:"
    echo "  git clone https://github.com/a000a999a/relocarr.git && cd relocarr && ./install.sh"
    rm -f docker-compose.yml
    exit 1
  fi
  echo "Saved docker-compose.yml."
fi

if [ -f .env ] && [ "$RECONFIGURE" = false ]; then
  echo "Reusing existing .env (run './install.sh --reconfigure' to change settings)."
else
  if [ -f .env ]; then
    backup=".env.bak.$(date +%Y%m%d%H%M%S)"
    cp .env "$backup"
    echo "Backed up existing .env to $backup"
  fi

  echo
  echo "relocarr setup"
  echo "--------------"
  echo "These two paths must match what Radarr/Sonarr/Transmission themselves use --"
  echo "relocarr has to see each file at the exact path the *arr reports it at."
  echo

  read -rp "Downloads/staging root (e.g. /home/user/Downloads): " DOWNLOADS_PATH
  while [ ! -d "$DOWNLOADS_PATH" ]; do
    echo "  '$DOWNLOADS_PATH' doesn't exist on this machine."
    read -rp "Downloads/staging root: " DOWNLOADS_PATH
  done

  read -rp "Media/target root (e.g. /mnt/nvidia): " MEDIA_PATH
  while [ ! -d "$MEDIA_PATH" ]; do
    echo "  '$MEDIA_PATH' doesn't exist on this machine."
    read -rp "Media/target root: " MEDIA_PATH
  done

  echo
  echo "Docker networks on this host (pick the one your *arr stack is on, so"
  echo "relocarr can reach it by container name, e.g. http://radarr:7878):"
  docker network ls --format '  {{.Name}}' | grep -vE '^  (bridge|host|none)$' || echo "  (none found)"
  read -rp "Network name to join [blank = skip, reach *arr apps by host IP instead]: " ARR_NETWORK_NAME

  echo
  echo "GPU recode (Settings -> General's 'Enable GPU recode') needs an NVIDIA GPU with"
  echo "the NVIDIA Container Toolkit installed on this Docker host -- everything else in"
  echo "relocarr works fine without a GPU at all. Only say yes if you have both."
  read -rp "Pass an NVIDIA GPU through to this container? [y/N]: " ENABLE_GPU_IN
  case "$ENABLE_GPU_IN" in
    [Yy]*) ENABLE_GPU=true ;;
    *) ENABLE_GPU=false ;;
  esac

  read -rp "PUID [default: $(id -u)]: " PUID_IN
  PUID="${PUID_IN:-$(id -u)}"
  read -rp "PGID [default: $(id -g)]: " PGID_IN
  PGID="${PGID_IN:-$(id -g)}"

  read -rp "Port for the web UI [default: 8686]: " PORT_IN
  RELOCARR_PORT="${PORT_IN:-8686}"

  # Pin to a real version, so a fresh install is reproducible (the published ghcr.io
  # image for one specific release) rather than silently tracking whatever :latest
  # happens to be by the time someone installs.
  if [ -f src/relocarr/__init__.py ]; then
    # Full clone: pin to the version actually checked out.
    RELOCARR_VERSION="$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' src/relocarr/__init__.py)"
  else
    # Standalone install, no source tree to read a version out of -- ask GitHub
    # directly for the highest vMAJOR.MINOR.PATCH tag. Same source the System page's
    # own update-check uses (the tags API, not /releases/latest -- not every tag gets
    # a formal GitHub Release).
    RELOCARR_VERSION="$(curl -fsSL https://api.github.com/repos/a000a999a/relocarr/tags \
      | grep -o '"name": *"v[0-9][0-9.]*"' | sed 's/.*"v\(.*\)"/\1/' | sort -V | tail -1)"
  fi
  RELOCARR_VERSION="${RELOCARR_VERSION:-latest}"

  cat > .env <<EOF
DOWNLOADS_PATH=$DOWNLOADS_PATH
MEDIA_PATH=$MEDIA_PATH
ARR_NETWORK_NAME=$ARR_NETWORK_NAME
ENABLE_GPU=$ENABLE_GPU
PUID=$PUID
PGID=$PGID
RELOCARR_PORT=$RELOCARR_PORT
RELOCARR_VERSION=$RELOCARR_VERSION
EOF
  echo "Saved .env."
fi

# shellcheck disable=SC1091
source .env

if [ -n "${ARR_NETWORK_NAME:-}" ]; then
  if ! docker network inspect "$ARR_NETWORK_NAME" >/dev/null 2>&1; then
    echo "Warning: network '$ARR_NETWORK_NAME' doesn't exist yet -- 'docker compose up' will fail."
    echo "Start your *arr stack first, or re-run with --reconfigure to pick a different network."
    exit 1
  fi
fi

if [ "${ENABLE_GPU:-false}" = true ] && ! docker info 2>/dev/null | grep -qi nvidia; then
  echo "Warning: Docker doesn't report an nvidia runtime on this host -- 'docker compose up' will"
  echo "likely fail. Install the NVIDIA Container Toolkit first, or re-run with --reconfigure and"
  echo "say no to GPU passthrough."
  exit 1
fi

# Both the *arr network join and GPU passthrough are optional, per-host infrastructure --
# written into the one override file Compose picks up automatically, rather than baked into
# docker-compose.yml itself. A host with no NVIDIA GPU/Container Toolkit must still be able to
# run relocarr for everything except GPU recode (off by default in Settings either way).
if [ -n "${ARR_NETWORK_NAME:-}" ] || [ "${ENABLE_GPU:-false}" = true ]; then
  {
    echo "services:"
    echo "  relocarr:"
    if [ -n "${ARR_NETWORK_NAME:-}" ]; then
      echo "    networks:"
      echo "      - arr-net"
    fi
    if [ "${ENABLE_GPU:-false}" = true ]; then
      echo "    environment:"
      echo "      - NVIDIA_VISIBLE_DEVICES=all"
      echo "      - NVIDIA_DRIVER_CAPABILITIES=compute,video,utility"
      echo "    deploy:"
      echo "      resources:"
      echo "        reservations:"
      echo "          devices:"
      echo "            - driver: nvidia"
      echo "              count: 1"
      echo "              capabilities: [compute, video, utility]"
    fi
    if [ -n "${ARR_NETWORK_NAME:-}" ]; then
      echo
      echo "networks:"
      echo "  arr-net:"
      echo "    external: true"
      echo "    name: ${ARR_NETWORK_NAME}"
    fi
  } > docker-compose.override.yml
else
  rm -f docker-compose.override.yml
fi

mkdir -p config

if [ "$RESET_DB" = true ] && [ -f config/relocarr.db ]; then
  backup="config/relocarr.db.bak.$(date +%Y%m%d%H%M%S)"
  mv config/relocarr.db "$backup"
  echo "Backed up database to $backup -- apps will need to be re-added through the UI."
fi

echo
if [ "$BUILD_LOCAL" = true ]; then
  echo "Building relocarr from source..."
  $COMPOSE build
else
  echo "Pulling relocarr..."
  $COMPOSE pull
fi
$COMPOSE up -d

echo
echo "Done. Web UI: http://localhost:${RELOCARR_PORT}/"
echo "(or http://<this host's LAN IP>:${RELOCARR_PORT}/ from another machine)"
