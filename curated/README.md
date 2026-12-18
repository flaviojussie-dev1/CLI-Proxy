# CLI Proxy — Dataset de Curadoria do Jev

Fonte versionada das listas de curadoria que o CLI Proxy consome ao vivo.

## Arquivo
- `jev-models.json` — tiers, ordem de preferência e strengths por modelo.

## Schema (cli-proxy/curated-v1)
```json
{
  "tiers": {
    "nano":    [],  // modelos mais simples: tarefas faceis/leves
    "cheap":   [],  // free robustos: trabalho real a $0
    "balanced":[],  // assinatura/cotas com pacing
    "premium": []   // os mais caros e robustos: ultimo recurso
  },
  "strengths": { "modelo": ["coding","planning","audit","ux","short","general"] },
  "policies": { ... }
}
```

## Como o proxy consome
- URL padrao: raw.githubusercontent.com/flaviojussie-dev1/CLI-Proxy/main/curated/jev-models.json
- Cache de 1h; se o GitHub estiver fora do ar, usa o cadastro local (~/.config/cli-proxy/jev-models.json)
- Override local sempre vence: edite o arquivo local para personalizar sua maquina

## Como editar
1. Edite `jev-models.json` e commit/push
2. O proxy pega em ate 1h (ou reinicie para pegar na hora)
