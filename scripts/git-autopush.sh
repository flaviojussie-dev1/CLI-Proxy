#!/usr/bin/env bash
# Push semanal automatico: commit do que houver (curadoria, codigo) + push.
# Segredos nunca entram (gitignore: providers.json, keys, db, logs).
set -euo pipefail
cd "$(dirname "$0")/.."
git add -A
if git diff --cached --quiet; then
  echo "$(date '+%F %T') nada novo para commitar."
else
  git -c user.name="flaviojussie" -c user.email="flaviojussie@local" \
    commit -q -m "Auto: atualizacao semanal (curadoria/codigo) $(date '+%F')"
fi
if git remote get-url origin >/dev/null 2>&1; then
  git pull --rebase origin main 2>/dev/null || true
  git push origin main && echo "$(date '+%F %T') push OK" \
    || echo "$(date '+%F %T') push FALHOU (sem rede/credencial; tenta na proxima semana)"
else
  echo "sem remote origin configurado"
fi
