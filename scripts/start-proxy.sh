#!/usr/bin/env bash
# Inicia o proxy carregando ~/.config/cli-proxy/proxy.env (cotas, planos).
set -euo pipefail
ENV_FILE="$HOME/.config/cli-proxy/proxy.env"
[ -f "$ENV_FILE" ] && set -a && source "$ENV_FILE" && set +a
cd "$(dirname "$0")/.."
nohup python3 proxy.py >> proxy-tray.log 2>&1 &
echo "proxy iniciado (PID $!)"
