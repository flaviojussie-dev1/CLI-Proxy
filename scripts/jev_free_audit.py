#!/usr/bin/env python3
"""Auditoria robusta de modelos gratis vs lista curada do Jev.

Classifica cada modelo de chat do catalogo ao vivo usando a MESMA fonte de
preco do proxy (override curado -> provedor -> models.dev), sem heuristica
de nome para decidir. Saida: relatorio JSON + resumo no stdout.

Modos:
  (sem flag)  so relata: novos gratis, pagos curados, assinatura sem decisao
  --update    adiciona automaticamente ao tier "cheap" do jev-models.json
              todo modelo gratis CONFIRMADO (preco 0/0 ou sufixo -free de
              provedor gratuito) que ainda nao esteja na lista
Uso: python3 scripts/jev_free_audit.py [--update]
"""
import json, os, sys, tempfile, re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("MUSE_BIN", "/bin/echo")
os.environ.setdefault("OPENCODE_BIN", "/bin/echo")
import proxy as px  # noqa: E402

CURATED = os.path.expanduser(
    os.environ.get("PROXY_JEV_MODELS_FILE", "") or "~/.config/cli-proxy/jev-models.json")
REPORT_DIR = os.path.expanduser("~/Backups/cli-proxy")
NON_CHAT = re.compile(
    r"(^|/|-)(image|video|tts|asr|voice|transcribe|realtime|embed|embedding|"
    r"rerank|whisper|voicedesign|voiceclone)(-|/|$|\.)", re.IGNORECASE)
TIERS = ("cheap", "balanced", "premium")


def classify(pub):
    """-> 'free' | 'paid' | 'subscription' | 'unknown'."""
    pr = px.model_pricing(pub)
    if pr is None:
        low = pub.lower()
        if low.endswith("-free") or "-free/" in low:
            return "free"  # provedor declara free explicito (ex.: opencode)
        if px.model_provider_group(pub) in ("muse", "antigravity", "opencode",
                                            "claude", "codex"):
            return "subscription"
        return "unknown"
    if float(pr.get("input") or 0) <= 0 and float(pr.get("output") or 0) <= 0:
        return "free"
    return "paid"


def main():
    update = "--update" in sys.argv
    curated = {}
    try:
        curated = json.load(open(CURATED, encoding="utf-8"))
    except Exception:
        curated = {}
    for t in TIERS:
        curated.setdefault(t, [])
    in_list = {m for t in TIERS for m in curated[t]}

    live = [m for m in px.all_public_model_ids(refresh=True)]
    report = {"generated": px.time.strftime("%Y-%m-%dT%H:%M:%S"),
              "not_curated": [], "paid_but_curated": [], "added_to_cheap": []}
    for pub in live:
        if not pub or pub in in_list or px.is_jev_pseudo(pub) or NON_CHAT.search(pub):
            continue
        kind = classify(pub)
        report["not_curated"].append({"model": pub, "class": kind})

    # Pagos dentro da curadoria (ex.: alguem curou errado)
    for t in TIERS:
        for m in curated[t]:
            if classify(m) == "paid" and t == "cheap":
                report["paid_but_curated"].append({"model": m, "tier": t})

    if update:
        cheap = curated["cheap"]
        for item in report["not_curated"]:
            if item["class"] == "free" and item["model"] not in cheap:
                cheap.append(item["model"])
                report["added_to_cheap"].append(item["model"])
        if report["added_to_cheap"]:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CURATED))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(curated, fh, indent=2, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, CURATED)

    # Custo observado real (SQLite) complementa a classificacao por preco:
    # um modelo "barato" no catalogo pode sair caro na pratica.
    try:
        observed = px.db_observed_costs(days=7)
        if observed:
            report["observed_7d"] = observed
            for item in report["not_curated"]:
                obs = observed.get(item["model"])
                if obs:
                    item["observed_7d"] = obs
    except Exception:
        pass
    # Nivel 3 (sonda): para o que continua sem classe, uma chamada minima
    # (max_tokens=1) decide por evidencia do provedor. free_confirmed libera
    # auto-cura no cheap; paid_confirmed fica no relatorio; resto needs_review.
    try:
        import urllib.request, urllib.error
        key = open(os.path.expanduser("~/.config/cli-proxy/api-key"), encoding="utf-8").read().strip()
        port = os.environ.get("PORT", "8787")
        report["probe_results"] = []
        for item in [i for i in report["not_curated"] if i["class"] == "unknown"]:
            url = f"http://127.0.0.1:{port}/v1/probe?model={urllib.parse.quote(item['model'])}"
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                item["probe"] = {"verdict": res.get("verdict"), "detail": res.get("detail"),
                                 "cached": res.get("cached")}
                report["probe_results"].append(item["model"])
                if res.get("verdict") == "free_confirmed" and update:
                    cheap = curated.setdefault("cheap", [])
                    if item["model"] not in cheap:
                        cheap.append(item["model"])
                        report.setdefault("added_to_cheap", []).append(item["model"])
                        report["added_to_cheap_by_probe"] = True
            except Exception as exc:
                item["probe"] = {"error": str(exc)[:200]}
    except Exception as _e:
        report["probe_error"] = str(_e)
    except Exception as _e:
        report["semantic_error"] = str(_e)
    # Nivel 4 (semantico, MiniLM 23MB): SO SUGERE para os sem rotulo
    # deterministico — nunca adiciona nada ao cheap automaticamente.
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import jev_semantic as js
        unknown = [i["model"] for i in report["not_curated"] if i["class"] == "unknown"]
        if unknown:
            for sug in js.classify(*unknown):
                if sug.get("suggestion") and (sug.get("confidence") or 0) < 0.95:
                    sug["needs_review"] = True
                report.setdefault("semantic_suggestions", []).append(sug)
    except Exception as _e:
        report["semantic_error"] = str(_e)
    report["n_not_curated"] = len(report["not_curated"])
    report["n_added"] = len(report["added_to_cheap"])
    os.makedirs(REPORT_DIR, exist_ok=True)
    out = os.path.join(REPORT_DIR, "jev-audit-report.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    print(f"[jev-audit] {report['n_not_curated']} fora da curadoria | "
          f"pagos no cheap: {len(report['paid_but_curated'])} | "
          f"adicionados ao cheap: {report['n_added']} | relatorio: {out}")
    for item in report["not_curated"]:
        print(f"  {item['class']:<13} {item['model']}")


if __name__ == "__main__":
    main()
