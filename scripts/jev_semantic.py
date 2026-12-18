#!/usr/bin/env python3
"""Nivel 3 da cascata: classificacao semantica de modelos (MiniLM-L6 INT8, 23MB).

Nao decide sozinho: sugere classe (free/paid/subscription) com confianca
por vizinho mais proximo contra modelos JÁ rotulados (niveis 1-2: preco do
catalogo + custo observado no SQLite).

Uso:
  python3 scripts/jev_semantic.py rebuild      # (re)constroi o indice kNN
  python3 scripts/jev_semantic.py classify <model_id> [...]
  python3 scripts/jev_semantic.py status
"""
import json, math, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
CFG = os.path.expanduser("~/.config/cli-proxy")
_APP_RES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "dist", "macos", "CLI Proxy.app", "Contents", "Resources", "models")

def _first_existing(*cands):
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None

MODEL_PATH = os.environ.get("MINILM_PATH") or _first_existing(
    os.path.join(_APP_RES, "minilm-l6-int8.onnx"),
    os.path.join(CFG, "models", "minilm-l6-int8.onnx"))
VOCAB_PATH = os.environ.get("MINILM_VOCAB") or _first_existing(
    os.path.join(_APP_RES, "vocab.txt"),
    os.path.join(CFG, "models", "vocab.txt"))
INDEX_PATH = os.environ.get("JEV_KNN_INDEX", os.path.join(CFG, "jev-knn.json"))
MAX_SEQ = 32
DIM = 384

# --- tokenizer WordPiece (BERT uncased) em stdlib ----------------------------
_cache = {}


def _vocab():
    if "v" not in _cache:
        with open(VOCAB_PATH, encoding="utf-8") as fh:
            _cache["v"] = {w.strip(): i for i, w in enumerate(fh)}
    return _cache["v"]


def _tokens(text):
    text = text.lower()
    text = re.sub(r"[^\w\s\-./]", " ", text)
    parts = re.split(r"[\s_]+", text)
    out, vocab = [], _vocab()
    for part in parts:
        if not part:
            continue
        #divide por pontuacao e hifen mantendo os separadores como tokens
        for chunk in re.findall(r"[a-z0-9]+|[./\-]", part):
            if chunk in vocab:
                out.append(vocab[chunk])
                continue
            start, sub_ids = 0, []
            ok = True
            while start < len(chunk):
                end = len(chunk)
                cur = None
                while start < end:
                    piece = chunk[start:end]
                    if start > 0:
                        piece = "##" + piece
                    if piece in vocab:
                        cur = vocab[piece]
                        break
                    end -= 1
                if cur is None:
                    ok = False
                    break
                sub_ids.append(cur)
                start = end
            out.extend(sub_ids if ok else [vocab.get("[UNK]", 100)])
    return out


def embed(text):
    """Vetor de 384 dim (mean pooling mascarado) para um texto."""
    import numpy as np
    import onnxruntime as ort
    if "sess" not in _cache:
        _cache["sess"] = ort.InferenceSession(
            MODEL_PATH, providers=["CPUExecutionProvider"])
    ids = [_vocab().get("[CLS]", 101)] + _tokens(text)[: MAX_SEQ - 2] + [_vocab().get("[SEP]", 102)]
    mask = [1] * len(ids)
    sess = _cache["sess"]
    out = sess.run(None, {
        "input_ids": np.array([ids], dtype=np.int64),
        "attention_mask": np.array([mask], dtype=np.int64),
        "token_type_ids": np.zeros((1, len(ids)), dtype=np.int64),
    })[0]
    m = np.array(mask, dtype=np.float32).reshape(1, -1, 1)
    emb = (out * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
    v = emb[0]
    return (v / (np.linalg.norm(v) + 1e-12)).tolist()


def _label(pub, proxy_mod):
    """Rotulo pelos niveis 1-2 (fontes de verdade). None = sem rotulo."""
    kind = "unknown"
    pr = proxy_mod.model_pricing(pub)
    if pr is not None:
        kind = "free" if float(pr.get("input") or 0) <= 0 and float(pr.get("output") or 0) <= 0 else "paid"
    else:
        low = pub.lower()
        if low.endswith("-free") or "-free/" in low:
            kind = "free"
        elif proxy_mod.model_provider_group(pub) in ("muse", "antigravity", "opencode", "claude", "codex"):
            kind = "subscription"
    # custo observado (nivel 2) sobrepoe: dinheiro real e a verdade final
    obs = proxy_mod.db_observed_costs(days=30).get(pub)
    if obs and (obs.get("cost_usd") or 0) > 0:
        kind = "paid"
    return kind


def rebuild():
    os.environ.setdefault("MUSE_BIN", "/bin/echo")
    os.environ.setdefault("OPENCODE_BIN", "/bin/echo")
    import proxy as px
    index = {"dim": DIM, "model": "all-MiniLM-L6-v2-int8", "entries": []}
    pubs = list(dict.fromkeys(
        list(px.all_public_model_ids(refresh=True))
        + list(px.db_observed_costs(days=30).keys())))
    for pub in pubs:
        kind = _label(pub, px)
        if kind == "unknown":
            continue
        index["entries"].append({"id": pub, "class": kind, "vec": embed(pub)})
    fd, tmp = tempfile_write(json.dumps(index))
    os.replace(tmp, INDEX_PATH)
    print(f"[semantic] indice: {len(index['entries'])} modelos rotulados -> {INDEX_PATH}")


def tempfile_write(text):
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(INDEX_PATH))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return fd, tmp


def classify(*names):
    try:
        index = json.load(open(INDEX_PATH, encoding="utf-8"))
    except Exception:
        return [{"id": n, "error": "indice ausente; rode: jev_semantic.py rebuild"} for n in names]
    entries = index.get("entries") or []
    results = []
    for name in names:
        q = embed(name)
        scored = []
        for e in entries:
            sim = sum(a * b for a, b in zip(q, e["vec"]))
            scored.append((sim, e))
        scored.sort(key=lambda x: -x[0])
        top = scored[:5]
        votes = {}
        for sim, e in top:
            votes[e["class"]] = votes.get(e["class"], 0.0) + sim
        best = max(votes, key=votes.get) if votes else None
        total = sum(math.exp(0) for _ in top) or 1
        conf = round(sum(sim for sim, e in top if e["class"] == best) / sum(sim for sim, _ in top), 3) if top else 0.0
        results.append({
            "id": name, "suggestion": best, "confidence": conf,
            "neighbors": [{"id": e["id"], "class": e["class"], "sim": round(s, 3)} for s, e in top],
        })
    return results


def status():
    try:
        index = json.load(open(INDEX_PATH, encoding="utf-8"))
        ent = index.get("entries") or []
        by = {}
        for e in ent:
            by[e["class"]] = by.get(e["class"], 0) + 1
        print(f"[semantic] indice: {len(ent)} entradas {by} | modelo: {index.get('model')}")
    except Exception:
        print("[semantic] indice ausente -> rode: python3 scripts/jev_semantic.py rebuild")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "rebuild":
        rebuild()
    elif cmd == "classify":
        for r in classify(*sys.argv[2:]):
            print(json.dumps(r, ensure_ascii=False))
    else:
        status()
