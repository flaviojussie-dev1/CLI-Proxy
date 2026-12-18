#!/usr/bin/env bash
# Backup anti-falha da config externa do cli-proxy (chaves, providers, historico).
# Uso: ./scripts/backup-config.sh [destino]   (padrao: ~/Backups/cli-proxy)
set -euo pipefail
DEST="${1:-$HOME/Backups/cli-proxy}"
mkdir -p "$DEST"
STAMP="$(date +%Y-%m-%d_%H%M%S)"
tar czf "$DEST/cli-proxy-config_$STAMP.tar.gz" -C "$HOME/.config" cli-proxy
chmod 600 "$DEST/cli-proxy-config_$STAMP.tar.gz"
# Mantem os 14 backups mais recentes
ls -1t "$DEST"/cli-proxy-config_*.tar.gz 2>/dev/null | tail -n +15 | xargs rm -f
echo "Backup ok: $DEST/cli-proxy-config_$STAMP.tar.gz"
