#!/usr/bin/env bash
# install.sh: one-command setup for the Opalcom MVP on a fresh Ubuntu 24.04 VPS, or a local clone.
#
# Repo-relative: the checkout can live anywhere. REPO_DIR is detected from this script's location.
#
# Usage:
#   sudo bash install.sh            install prerequisites, venv, .env, containers, systemd timer; run the verifier
#   bash install.sh --dry-run       print every step and change nothing
#
# This script performs no live write to any marketplace, ERP, bank or price list (CLAUDE.md §2A).
# The systemd job runs the dry-run full cycle only.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$REPO_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
UNIT_NAME="ecommerce-brain-cycle"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

log() { printf '\n==> %s\n' "$*"; }

# run: execute a command, or print it when --dry-run is set.
run() {
  if [[ $DRY_RUN -eq 1 ]]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

# write_unit PATH: write stdin to PATH, or describe the write when --dry-run is set.
write_unit() {
  if [[ $DRY_RUN -eq 1 ]]; then
    echo "[dry-run] would write $1:"
    sed 's/^/[dry-run]   /'
  else
    cat >"$1"
  fi
}

if [[ $DRY_RUN -eq 0 && $(id -u) -ne 0 ]]; then
  echo "Run as root (sudo bash install.sh), or pass --dry-run to preview." >&2
  exit 1
fi

log "Repo directory: $REPO_DIR"

log "1. System prerequisites (python3-venv, docker)"
run apt-get update
run apt-get install -y python3-venv python3-pip docker.io
run systemctl enable --now docker

log "2. Python virtualenv and pinned requirements"
if [[ ! -x "$VENV_PY" ]]; then
  run python3 -m venv "$VENV_DIR"
else
  echo "Virtualenv already exists at $VENV_DIR."
fi
run "$VENV_DIR/bin/pip" install --quiet -r "$REPO_DIR/requirements.txt"

log "3. Environment file"
if [[ -f "$REPO_DIR/.env" ]]; then
  echo ".env already exists; left unchanged."
elif [[ $DRY_RUN -eq 1 ]]; then
  echo "[dry-run] would copy .env.example to .env with mode 600"
else
  install -m 600 "$REPO_DIR/.env.example" "$REPO_DIR/.env"
  echo "Created .env from .env.example (mode 600). Fill in the values before any live use."
fi

log "4. Containers (MinIO, Uptime Kuma) if docker-compose.yml exists"
if [[ -f "$REPO_DIR/docker-compose.yml" ]]; then
  run docker compose -f "$REPO_DIR/docker-compose.yml" up -d
else
  echo "No docker-compose.yml in the repo; skipping containers."
fi

log "5. Systemd service and daily timer (08:00 IST, dry-run full cycle)"
SERVICE_FILE="/etc/systemd/system/$UNIT_NAME.service"
TIMER_FILE="/etc/systemd/system/$UNIT_NAME.timer"

write_unit "$SERVICE_FILE" <<EOF
[Unit]
Description=Opalcom dry-run daily cycle (repo: $REPO_DIR)
After=network-online.target docker.service

[Service]
Type=oneshot
WorkingDirectory=$REPO_DIR
EnvironmentFile=-$REPO_DIR/.env
ExecStart="$VENV_PY" "$REPO_DIR/scripts/run_engine.py" --dry-run --mode full-cycle
EOF

write_unit "$TIMER_FILE" <<EOF
[Unit]
Description=Run the Opalcom dry-run daily cycle at 08:00 IST

[Timer]
OnCalendar=*-*-* 08:00:00 Asia/Kolkata
Persistent=true
Unit=$UNIT_NAME.service

[Install]
WantedBy=timers.target
EOF

run systemctl daemon-reload
run systemctl enable --now "$UNIT_NAME.timer"

log "6. Verify the install (dry-run self-tests)"
run "$VENV_PY" "$REPO_DIR/scripts/verify_vps_dryrun.py" --require-env

log "Done."
