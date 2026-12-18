#!/usr/bin/env bash
# Lista modelos de chat do catalogo ao vivo que estao FORA da lista curada
# do Jev (jev-models.json), marcando se parecem gratuitos.
# Uso: ./scripts/jev-audit-models.sh  (proxy precisa estar rodando)
set -euo pipefail
KEY="$(cat ~/.config/cli-proxy/api-key)"
PORT="${PORT:-8787}"
curl -s -H "Authorization: Bearer $KEY" "http://127.0.0.1:$PORT/v1/models" | python3 -c "
import json, os, re, sys
live = json.load(sys.stdin)['data']
cur = json.load(open(os.path.expanduser('~/.config/cli-proxy/jev-models.json')))
curados = {m for t in ('cheap','balanced','premium') for m in cur[t]}
NON_CHAT = re.compile(r'(^|/|-)(image|video|tts|asr|voice|transcribe|realtime|embed|embedding|rerank|whisper|voicedesign|voiceclone)(-|/|\$|\.)', re.I)
FREE_HINT = re.compile(r'-free|flashx|lite|nano|mini', re.I)
fora = [m['id'] for m in live if m['id'] not in curados and not m['id'].startswith('auto/') and not NON_CHAT.search(m['id'])]
print(f'{len(fora)} modelo(s) de chat fora da lista curada:')
for mid in fora:
    p = next((m.get('pricing') or {} for m in live if m['id'] == mid), {})
    i, o = p.get('prompt'), p.get('completion')
    if i == 0 and o == 0: tag = 'GRATIS confirmado (preco 0)'
    elif FREE_HINT.search(mid): tag = 'provavelmente gratis (nome) - confirmar'
    else: tag = 'provavelmente pago'
    print(f'  {mid} | {tag}')
"
