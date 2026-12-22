#!/usr/bin/env bash
# install.sh: one-command setup for the Opalcom MVP on a fresh Ubuntu 24.04 VPS, or a local clone.
#
# Repo-relative: the checkout can live anywhere. REPO_DIR is detected from this script's location.
#
# Usage:
#   sudo bash install.sh            install prerequisites, venv, .env, containers, systemd timer; run the verifier
#   bash install.sh --dry-run       print every step and change nothing
#
# Environment overrides:
#   OPALCOM_SERVICE_USER   dedicated least-privilege account for the timer (default: opalcom)
#
# No live write to any marketplace, ERP, bank or price list is made (CLAUDE.md §2A).
# The daily timer runs the dry-run full cycle and sends only the CEO Digest message.
# The executor timer (opalcom-executor) is installed DISABLED and is never enabled by this script.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$REPO_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
DATA_DIR="$REPO_DIR/data"
UNIT_NAME="ecommerce-brain-cycle"
SERVICE_USER="${OPALCOM_SERVICE_USER:-opalcom}"
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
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

log "Repo directory: $REPO_DIR (service user: $SERVICE_USER)"

log "1. System prerequisites (python3-venv, docker)"
run apt-get update
run apt-get install -y python3-venv python3-pip docker.io
run systemctl enable --now docker

log "2. Dedicated service user (no login shell, no home inside the repo)"
if id -u "$SERVICE_USER" >/dev/null 2>&1; then
  echo "User $SERVICE_USER already exists."
else
  run useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SERVICE_USER"
fi

log "3. Python virtualenv and pinned requirements (code stays root-owned and read-only to the service)"
if [[ ! -x "$VENV_PY" ]]; then
  run python3 -m venv "$VENV_DIR"
else
  echo "Virtualenv already exists at $VENV_DIR."
fi
run "$VENV_DIR/bin/pip" install --quiet -r "$REPO_DIR/requirements.txt"

log "4. Runtime data folders owned by the service user"
run mkdir -p "$DATA_DIR/staging_approvals" "$DATA_DIR/imports/samples"
run chown -R "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"

log "5. Environment file (secrets: readable by root and the service user only)"
if [[ -f "$REPO_DIR/.env" ]]; then
  echo ".env already exists; left unchanged."
elif [[ $DRY_RUN -eq 1 ]]; then
  echo "[dry-run] would copy .env.example to .env"
else
  install -m 640 "$REPO_DIR/.env.example" "$REPO_DIR/.env"
  echo "Created .env from .env.example. Fill in the values before any live use."
fi
run chown "root:$SERVICE_USER" "$REPO_DIR/.env"
run chmod 640 "$REPO_DIR/.env"

log "6. Containers (MinIO, Uptime Kuma) if docker-compose.yml exists"
if [[ -f "$REPO_DIR/docker-compose.yml" ]]; then
  run docker compose -f "$REPO_DIR/docker-compose.yml" up -d
else
  echo "No docker-compose.yml in the repo; skipping containers."
fi

log "7. Systemd service (runs as $SERVICE_USER) and daily timer (08:00 IST)"
SERVICE_FILE="/etc/systemd/system/$UNIT_NAME.service"
TIMER_FILE="/etc/systemd/system/$UNIT_NAME.timer"

write_unit "$SERVICE_FILE" <<EOF
[Unit]
Description=Opalcom daily dry-run cycle and CEO Digest (repo: $REPO_DIR)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$REPO_DIR
EnvironmentFile=-$REPO_DIR/.env
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart="$VENV_PY" "$REPO_DIR/scripts/run_engine.py" --mode full-cycle --notify
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$DATA_DIR
EOF

write_unit "$TIMER_FILE" <<EOF
[Unit]
Description=Run the Opalcom daily cycle and CEO Digest at 08:00 IST

[Timer]
OnCalendar=*-*-* 08:00:00 Asia/Kolkata
Persistent=true
Unit=$UNIT_NAME.service

[Install]
WantedBy=timers.target
EOF

run systemctl daemon-reload
run systemctl enable --now "$UNIT_NAME.timer"

# Executor timer: installed DISABLED. It is never enabled here. Enable it by hand only after
# supervised live staging tests pass (see README, "Executor timer").
EXEC_SERVICE_SRC="$REPO_DIR/deploy/opalcom-executor.service"
EXEC_TIMER_SRC="$REPO_DIR/deploy/opalcom-executor.timer"
EXEC_SERVICE_FILE="/etc/systemd/system/opalcom-executor.service"
EXEC_TIMER_FILE="/etc/systemd/system/opalcom-executor.timer"

# render_unit SRC: print SRC with the @REPO_DIR@, @VENV_PY@ and @SERVICE_USER@ placeholders filled in.
render_unit() {
  sed -e "s|@REPO_DIR@|$REPO_DIR|g" -e "s|@VENV_PY@|$VENV_PY|g" -e "s|@SERVICE_USER@|$SERVICE_USER|g" "$1"
}

render_unit "$EXEC_SERVICE_SRC" | write_unit "$EXEC_SERVICE_FILE"
render_unit "$EXEC_TIMER_SRC" | write_unit "$EXEC_TIMER_FILE"
run systemctl daemon-reload
run systemctl disable --now opalcom-executor.timer
echo "opalcom-executor.timer installed DISABLED. Not started. Enable only after supervised staging tests."

log "8. Verify the install (dry-run self-tests, run as the service user)"
run runuser -u "$SERVICE_USER" -- "$VENV_PY" "$REPO_DIR/scripts/verify_vps_dryrun.py" --require-env

log "Done."
