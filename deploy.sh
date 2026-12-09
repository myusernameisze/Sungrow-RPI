#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <user@host> [remote_dir]" >&2
  echo "Example: $0 pi@raspberrypi.local /opt/sungrow-rpi" >&2
  exit 2
fi

TARGET="$1"
REMOTE_DIR="${2:-~/sungrow-rpi}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Syncing Sungrow-RPI to ${TARGET}:${REMOTE_DIR} ..."
ssh "${TARGET}" "mkdir -p ${REMOTE_DIR} ${REMOTE_DIR}/.state"

rsync -az --delete \
  --exclude '.git/' \
  --exclude '.venv/' \
  --exclude '.env' \
  --exclude '.state/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude 'output.png' \
  --exclude 'docs/' \
  "${SCRIPT_DIR}/" "${TARGET}:${REMOTE_DIR}/"

echo "Setting up Python virtual environment and systemd service on ${TARGET} ..."
ssh "${TARGET}" bash -s -- "${REMOTE_DIR}" <<'REMOTE_EOF'
set -euo pipefail
RAW_DIR="$1"
REMOTE_USER="$(id -un)"
REMOTE_DIR="$(eval echo "${RAW_DIR}")"

if [[ ! -f "${REMOTE_DIR}/.env" && -f "${REMOTE_DIR}/.env.example" ]]; then
  cp "${REMOTE_DIR}/.env.example" "${REMOTE_DIR}/.env"
  chmod 600 "${REMOTE_DIR}/.env"
  echo "Created ${REMOTE_DIR}/.env from .env.example (edit SUNGROW_HOST before starting)."
fi

if [[ ! -d "${REMOTE_DIR}/.venv" ]]; then
  python3 -m venv --system-site-packages "${REMOTE_DIR}/.venv"
fi

"${REMOTE_DIR}/.venv/bin/pip" install -r "${REMOTE_DIR}/requirements.txt"

sed -e "s|__USER__|${REMOTE_USER}|g" -e "s|__WORKDIR__|${REMOTE_DIR}|g" \
  "${REMOTE_DIR}/systemd/sungrow-epaper.service" \
  | sudo tee /etc/systemd/system/sungrow-epaper.service >/dev/null
sudo chmod 644 /etc/systemd/system/sungrow-epaper.service

sudo systemctl daemon-reload
sudo systemctl enable sungrow-epaper.service
sudo systemctl restart sungrow-epaper.service
sudo systemctl --no-pager --full status sungrow-epaper.service | head -n 20
REMOTE_EOF
