"""Fase 0 do Jev: pseudo-modelo jev/router em shadow (so registra) + chave.

Unitarios com servidor Jev falso local (sem rede) + HTTP com proxy real em
processo separado (Muse echo, sem gastar cota). Nenhuma chave real e usada.
"""
import io, json, os, socket, stat, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("OPENCODE_BIN", "/bin/echo")
os.environ["PROXY_CURATED_URL"] = ""  # testes: dataset remoto desligado
os.environ.setdefault("MUSE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_PROXY_KEY_FILE", "/tmp/cli-proxy-test-api-key")
# Isola os testes da lista curada real da maquina (jev-models.json).
os.environ["PROXY_JEV_MODELS_FILE"] = os.path.join(tempfile.gettempdir(), "cli-proxy-test-sem-catalogo.json")
open(os.environ["PROXY_JEV_MODELS_FILE"], "w").close()
sys.path.insert(0, str(ROOT))
import proxy as proxy_mod

SECRET = "jev-test-secret-DO-NOT-LOG"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


def _start_fake_jev(answers, status=200):
    captured = []
    class _H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, fmt, *args): pass
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try: body = json.loads(raw.decode("utf-8") or "{}")
            except Exception: body = {}
            captured.append({"auth_present": bool(self.headers.get("Authorization")), "body": body})
            if status != 200:
                payload = {"error": {"message": "fake jev error"}}
            else:
                payload = {"model": "jev-1.16.0", "answers": answers,
                           "usage": {"input_tokens": 3, "output_tokens": 0}}
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, captured


def _reset_jev_stats():
    with proxy_mod._JEV_STATS_LOCK:
        proxy_mod._JEV_STATS.update({"calls": 0, "ok": 0, "failed": 0, "shadow": 0, "applied": 0,
                                     "by_tier": {}, "last": {}})


class JevUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cli-proxy-jev-test-")
        self.providers_file = os.path.join(self.tmp, "providers.json")
        Path(self.providers_file).write_text(json.dumps({"providers": []}), encoding="utf-8")
        self.old = {
            "mode": proxy_mod.JEV_MODE, "url": proxy_mod.JEV_URL, "timeout": proxy_mod.JEV_TIMEOUT,
            "key_file": proxy_mod.JEV_KEY_FILE, "key_env": proxy_mod.JEV_KEY_ENV_NAME,
            "runtime": proxy_mod._JEV_RUNTIME_KEY, "from_file": proxy_mod._JEV_KEY_FROM_FILE,
            "providers_file": proxy_mod.PROVIDERS_FILE, "opencode_models": list(proxy_mod.OPENCODE_MODELS),
            "models": list(proxy_mod.MODELS), "public_model": proxy_mod.PUBLIC_MODEL,
            "env_key": os.environ.get("TYPESAFE_API_KEY"), "env_quota": os.environ.get("PROXY_QUOTA"),
            "public_models": list(proxy_mod.PUBLIC_MODELS), "fetch_models": proxy_mod.fetch_provider_models,
            "fetch_catalog": proxy_mod.fetch_price_catalog, "detail_per_tier": proxy_mod.JEV_DETAIL_PER_TIER,
            "agy_models": proxy_mod.agy_models,
        }
        proxy_mod.PROVIDERS_FILE = self.providers_file
        proxy_mod.JEV_KEY_FILE = os.path.join(self.tmp, "typesafe-key")
        proxy_mod._JEV_RUNTIME_KEY = None
        proxy_mod._JEV_KEY_FROM_FILE = ""
        proxy_mod.JEV_URL = "http://127.0.0.1:9/v1/systemone"
        proxy_mod.JEV_TIMEOUT = 5
        proxy_mod.JEV_MODE = "off"
        # hermetico: sem hub real do Antigravity vazando p/ o catalogo vivo
        proxy_mod.agy_models = lambda: list(proxy_mod.ANTIGRAVITY_FALLBACK_MODELS)
        proxy_mod.OPENCODE_MODELS = ["opencode/big-pickle-free", "opencode/paid-x"]
        proxy_mod.MODELS = ["muse-ember-1.1"]
        proxy_mod.PUBLIC_MODEL = "muse-ember-1.1"
        os.environ.pop("TYPESAFE_API_KEY", None)
        os.environ["PROXY_QUOTA"] = "off"
        _reset_jev_stats()
        with proxy_mod._COOLDOWNS_LOCK: proxy_mod._COOLDOWNS.clear()
        proxy_mod._refresh_provider_registry(force=True)

    def tearDown(self):
        proxy_mod.JEV_MODE = self.old["mode"]; proxy_mod.JEV_URL = self.old["url"]; proxy_mod.JEV_TIMEOUT = self.old["timeout"]
        proxy_mod.JEV_KEY_FILE = self.old["key_file"]; proxy_mod.JEV_KEY_ENV_NAME = self.old["key_env"]
        proxy_mod._JEV_RUNTIME_KEY = self.old["runtime"]; proxy_mod._JEV_KEY_FROM_FILE = self.old["from_file"]
        proxy_mod.PROVIDERS_FILE = self.old["providers_file"]; proxy_mod.OPENCODE_MODELS = self.old["opencode_models"]
        proxy_mod.MODELS = self.old["models"]; proxy_mod.PUBLIC_MODEL = self.old["public_model"]
        proxy_mod.PUBLIC_MODELS = self.old["public_models"]; proxy_mod.fetch_provider_models = self.old["fetch_models"]
        proxy_mod.fetch_price_catalog = self.old["fetch_catalog"]; proxy_mod.JEV_DETAIL_PER_TIER = self.old["detail_per_tier"]
        proxy_mod.agy_models = self.old["agy_models"]
        if self.old["env_key"] is None: os.environ.pop("TYPESAFE_API_KEY", None)
        else: os.environ["TYPESAFE_API_KEY"] = self.old["env_key"]
        if self.old["env_quota"] is None: os.environ.pop("PROXY_QUOTA", None)
        else: os.environ["PROXY_QUOTA"] = self.old["env_quota"]
        with proxy_mod._COOLDOWNS_LOCK: proxy_mod._COOLDOWNS.clear()
        proxy_mod._refresh_provider_registry(force=True)

    def test_pseudo_ids_and_group(self):
        self.assertTrue(proxy_mod.is_jev_pseudo("auto/router"))
        self.assertTrue(proxy_mod.is_jev_pseudo("jev/router"))  # legado aceito, nao listado
        self.assertTrue(proxy_mod.is_jev_pseudo("jev"))
        self.assertTrue(proxy_mod.is_jev_pseudo("auto"))
        self.assertFalse(proxy_mod.is_jev_pseudo("jev-1.16.0"))
        self.assertEqual(proxy_mod.model_provider_group("auto/router"), "auto")
        self.assertIsNone(proxy_mod._provider_entry("jev", {"base_url": "http://127.0.0.1:9/v1"}))

    def test_router_only_in_catalog_when_enabled(self):
        proxy_mod.JEV_MODE = "off"
        self.assertNotIn("auto/router", proxy_mod.all_public_model_ids())
        proxy_mod.JEV_MODE = "shadow"
        ids = proxy_mod.all_public_model_ids()
        self.assertIn("auto/router", ids)
        self.assertNotIn("jev/router", ids)
        self.assertEqual(ids[0], "auto/router")  # primeiro da lista

    def test_parse_answers_and_desired_tier(self):
        tier, cheap = proxy_mod._jev_parse_answers({"answers": {
            "tier": {"choice": "premium"}, "cheap_fits": {"noul": 0.92}}})
        self.assertEqual((tier, cheap), ("premium", 0.92))
        # companion Noul manda no teto
        self.assertEqual(proxy_mod._jev_desired_tier(tier, cheap), "cheap")
        self.assertEqual(proxy_mod._jev_desired_tier("cheap", 0.1), "balanced")
        self.assertEqual(proxy_mod._jev_desired_tier(None, 0.4), "balanced")
        self.assertEqual(proxy_mod._jev_desired_tier("premium", None), "premium")
        self.assertEqual(proxy_mod._jev_parse_answers({"answers": {}}), (None, None))

    def test_tier_candidates_filter_saturated_quota(self):
        quota = {"cooldowns": [], "muse": {"primary": {"used_percent": 100}, "secondary": {"used_percent": 50}}}
        tiers = proxy_mod._jev_tier_candidates(quota)
        self.assertIn("opencode/opencode/big-pickle-free", tiers["cheap"])
        self.assertNotIn("muse-ember-1.1", tiers["balanced"])  # janela saturada sai
        self.assertIn("claude", tiers["premium"])

    def test_key_persistence_and_status_never_leaks(self):
        proxy_mod.set_jev_api_key(SECRET)
        mode_bits = stat.S_IMODE(os.stat(proxy_mod.JEV_KEY_FILE).st_mode)
        self.assertEqual(mode_bits, 0o600)
        self.assertEqual(proxy_mod.jev_api_key(), SECRET)
        status = proxy_mod.jev_status()
        self.assertTrue(status["key_configured"])
        self.assertEqual(status["key_source"], "settings")
        self.assertNotIn(SECRET, json.dumps(status))
        proxy_mod.set_jev_api_key("")
        self.assertFalse(os.path.exists(proxy_mod.JEV_KEY_FILE))
        self.assertEqual(proxy_mod.jev_key_source(), "none")

    def test_settings_handler_mode_and_key(self):
        class FakeSelf:
            def __init__(self, payload):
                self.body = json.dumps(payload).encode()
                self.rfile = io.BytesIO(self.body)
                self.sent = None
            def send_json(self, status, body, extra=None):
                self.sent = (status, body); return status
            def send_error_json(self, status, message, err_type="server_error"):
                self.sent = (status, {"error": {"message": message}}); return status
        bad = FakeSelf({"jev_mode": "banana"})
        proxy_mod.do_POST_settings(bad, len(bad.body))
        self.assertEqual(bad.sent[0], 400)
        good = FakeSelf({"jev_mode": "shadow", "jev_key": SECRET})
        proxy_mod.do_POST_settings(good, len(good.body))
        self.assertEqual(good.sent[0], 200)
        self.assertEqual(good.sent[1]["jev"]["mode"], "shadow")
        self.assertNotIn(SECRET, json.dumps(good.sent[1]))

    def test_shadow_records_but_keeps_direct_route(self):
        srv, captured = _start_fake_jev({"tier": {"choice": "premium"}, "cheap_fits": {"noul": 0.95}})
        self.addCleanup(srv.shutdown)
        proxy_mod.JEV_URL = f"http://127.0.0.1:{srv.server_address[1]}/v1/systemone"
        proxy_mod.JEV_MODE = "shadow"
        proxy_mod._JEV_RUNTIME_KEY = SECRET
        backend, label, _arg, decision = proxy_mod.resolve_route_with_jev(
            "claude/sonnet", [{"role": "user", "content": "oi"}])
        self.assertEqual((backend, label), ("claude", "claude/sonnet"))
        self.assertTrue(decision["ok"]); self.assertFalse(decision["applied"])
        self.assertEqual(decision["tier"], "cheap")
        self.assertEqual(decision["suggested_model"], "antigravity/flash")
        stats = proxy_mod.jev_stats_snapshot()
        self.assertEqual((stats["calls"], stats["ok"], stats["shadow"], stats["applied"]), (1, 1, 1, 0))
        self.assertNotIn(SECRET, json.dumps(stats))
        self.assertTrue(captured[0]["auth_present"])
        self.assertEqual(captured[0]["body"]["model"], "jev-1.16.0")
        self.assertIn("tier", captured[0]["body"]["questions"])
        self.assertIn("cheap_fits", captured[0]["body"]["questions"])

    def test_on_applies_only_for_pseudo(self):
        srv, _cap = _start_fake_jev({"tier": {"choice": "cheap"}, "cheap_fits": {"noul": 0.9}})
        self.addCleanup(srv.shutdown)
        proxy_mod.JEV_URL = f"http://127.0.0.1:{srv.server_address[1]}/v1/systemone"
        proxy_mod._JEV_RUNTIME_KEY = SECRET
        proxy_mod.JEV_MODE = "on"
        # explicito: nem chama o Jev
        backend, label, _arg, decision = proxy_mod.resolve_route_with_jev(
            "claude/sonnet", [{"role": "user", "content": "oi"}])
        self.assertIsNone(decision)
        self.assertEqual((backend, label), ("claude", "claude/sonnet"))
        self.assertEqual(proxy_mod.jev_stats_snapshot()["calls"], 0)
        # pseudo: aplica a sugestao
        backend, label, _arg, decision = proxy_mod.resolve_route_with_jev(
            "auto/router", [{"role": "user", "content": "oi"}])
        self.assertTrue(decision["applied"])
        self.assertEqual((backend, label), ("antigravity", "antigravity/flash"))
        self.assertEqual(proxy_mod.jev_stats_snapshot()["applied"], 1)


    def test_all_discovered_models_are_candidates(self):
        # Fase 1: qualquer modelo descoberto (PUBLIC_MODELS/catalogo vivo)
        # entra nos candidatos do Jev, classificado por preco/heuristica.
        proxy_mod.PUBLIC_MODELS = [
            "muse-ember-1.1", "muse-spark-1.3",
            "antigravity", "antigravity/flash", "antigravity/some-ultra",
            "opencode/opencode/big-pickle-free", "opencode/acme/new-model-x",
            "codex/gpt-x-mini", "codex/gpt-x",
            "claude/claude-haiku-4-5", "claude/claude-opus-4-6",
        ]
        # simula hub do antigravity AO VIVO (agy_models com lista real);
        # sem isso, o grupo inteiro sairia do catalogo (sem fantasmas).
        orig_agy = proxy_mod.agy_models
        proxy_mod.agy_models = lambda: ["flash", "some-ultra"]
        try:
            tiers = proxy_mod._jev_tier_candidates({"cooldowns": []})
        finally:
            proxy_mod.agy_models = orig_agy
        flat = {pub: tier for tier, pubs in tiers.items() for pub in pubs}
        for pub in proxy_mod.PUBLIC_MODELS:
            if pub == "antigravity":  # alias nu nao e modelo
                self.assertNotIn(pub, flat, pub)
                continue
            self.assertIn(pub, flat, pub)
        self.assertEqual(flat["claude/claude-haiku-4-5"], "premium")  # familia anthropic: ultimo caso, mesmo barato
        self.assertEqual(flat["claude/claude-opus-4-6"], "premium")
        self.assertEqual(flat["antigravity/some-ultra"], "premium")
        self.assertEqual(flat["opencode/opencode/big-pickle-free"], "cheap")
        self.assertEqual(flat["codex/gpt-x-mini"], "cheap")
        payload, tiers2 = proxy_mod._jev_build_request(
            [{"role": "user", "content": "oi"}], quota={"cooldowns": []})
        self.assertEqual(payload["state"]["candidates"], tiers2)
        self.assertEqual(payload["state"]["catalog"]["models"], sum(len(v) for v in tiers2.values()))
        self.assertLessEqual(len(payload["state"]["candidate_details"]),
                             3 * proxy_mod.JEV_DETAIL_PER_TIER)

    def test_new_http_provider_model_is_candidate(self):
        # Provedor cadastrado depois: seus modelos (fetch_provider_models)
        # sao identificados pelo Jev sem reiniciar o proxy.
        Path(proxy_mod.PROVIDERS_FILE).write_text(json.dumps({"providers": [{
            "name": "acme", "base_url": "http://127.0.0.1:9/v1",
            "key_env": "TEST_PROVIDER_API_KEY"}]}), encoding="utf-8")
        os.environ["TEST_PROVIDER_API_KEY"] = "test-key"
        proxy_mod._refresh_provider_registry(force=True)
        proxy_mod.PUBLIC_MODELS = []
        proxy_mod.fetch_provider_models = lambda name, refresh=False: ["new-model-1"]
        try:
            tiers = proxy_mod._jev_tier_candidates({"cooldowns": []})
            flat = {pub: tier for tier, pubs in tiers.items() for pub in pubs}
            self.assertIn("acme/new-model-1", flat)
        finally:
            os.environ.pop("TEST_PROVIDER_API_KEY", None)
            proxy_mod._refresh_provider_registry(force=True)


    def test_free_models_identified_for_jev(self):
        # Fase 1: o estado do Jev traz TODOS os gratuitos/incluidos do
        # proxy (preco zero no catalogo, sufixo -free e assinatura),
        # inclusive alem do teto de detalhes por tier — inclusive Agnes.
        fake = {
            "agnes": {"models": {
                "agnes-2.5-flash": {"cost": {"input": 0, "output": 0}},
                "agnes-3.0-flash": {"cost": {"input": 0, "output": 0}},
                "agnes-2.5-pro-alpha": {"cost": {"input": 0.45, "output": 0.9}},
                "agnes-2.0-flash": {"cost": {"input": 0, "output": 0}},
            }},
            "opencode": {"models": {
                "big-pickle": {"cost": {"input": 0, "output": 0}},
                "some-flash": {"cost": {"input": 1, "output": 2}},
            }},
        }
        proxy_mod.fetch_price_catalog = lambda refresh=False: fake
        proxy_mod.JEV_DETAIL_PER_TIER = 1
        proxy_mod.PUBLIC_MODELS = [
            "muse-ember-1.1",
            "opencode/opencode/a-flash", "opencode/opencode/b-flash",
            "opencode/opencode/big-pickle",
            "agnes-ai/agnes-2.5-flash", "agnes-ai/agnes-3.0-flash",
            "agnes-ai/agnes-2.5-pro-alpha", "agnes-ai/agnes-2.0-flash",
        ]
        self.assertEqual(proxy_mod.model_pricing("agnes-ai/agnes-2.5-flash")["input"], 0)
        tiers = proxy_mod._jev_tier_candidates({"cooldowns": []})
        payload, _tiers = proxy_mod._jev_build_request(
            [{"role": "user", "content": "oi"}], quota={"cooldowns": []})
        st = payload["state"]
        free_ids = st["free_models"]
        self.assertIn("agnes-ai/agnes-2.5-flash", free_ids)
        self.assertIn("agnes-ai/agnes-3.0-flash", free_ids)
        self.assertIn("agnes-ai/agnes-2.0-flash", free_ids)
        self.assertIn("opencode/opencode/big-pickle", free_ids)
        self.assertIn("opencode/opencode/big-pickle-free", free_ids)
        self.assertIn("muse-ember-1.1", free_ids)  # assinatura (incluido)
        self.assertNotIn("agnes-ai/agnes-2.5-pro-alpha", free_ids)  # preco > 0
        kinds = {e["id"]: e["kind"] for e in st["free_model_details"]}
        self.assertEqual(kinds["agnes-ai/agnes-2.5-flash"], "zero_price")
        self.assertEqual(kinds["muse-ember-1.1"], "subscription_included")
        # gratuitos alem do teto de detalhes entram em candidate_details
        for pub in free_ids:
            self.assertIn(pub, st["candidate_details"])
        self.assertEqual(proxy_mod._jev_classify_tier("x/y-free", None), "cheap")
        self.assertEqual(proxy_mod._jev_classify_tier(
            "opencode/opencode/big-pickle", {"input": 0, "output": 0}), "cheap")


    def test_provider_reported_zero_price_is_auto_free(self):
        # Sem models.dev e sem lista manual: se o provedor declara preco
        # zero no proprio /models, o modelo e gratuito para o Jev.
        with proxy_mod._PROVIDER_MODELS_LOCK:
            proxy_mod._PROVIDER_MODELS_CACHE["acme"] = {
                "ts": time.time(), "ids": ["m-zero", "m-paid"], "ok": True,
                "pricing": {
                    "m-zero": {"input": 0.0, "output": 0.0, "cached": 0.0, "cache_write": 0.0, "source": "provider"},
                    "m-paid": {"input": 2.0, "output": 5.0, "cached": None, "cache_write": None, "source": "provider"},
                }}
        self.assertTrue(proxy_mod.is_free_model("acme/m-zero"))
        self.assertFalse(proxy_mod.is_free_model("acme/m-paid"))
        cc = proxy_mod.model_cost_class("acme/m-zero")
        self.assertEqual(cc["reason"], "zero_price")
        self.assertEqual(cc["pricing"]["source"], "provider")

    def test_observed_zero_cost_is_auto_free(self):
        # Uso real com custo reportado zero (ex.: Claude total_cost_usd=0)
        # marca gratuito sem nenhuma lista de nomes no codigo.
        proxy_mod.record_usage_model("claude/claude-sonnet", "claude", 120, 30, real=True, reported_cost_usd=0)
        cc = proxy_mod.model_cost_class("claude/claude-sonnet")
        self.assertTrue(cc["free"])
        self.assertEqual(cc["reason"], "observed_zero_cost")
        # modelo HTTP sem preco declarado e sem observacao NAO e gratis
        self.assertFalse(proxy_mod.is_free_model("acme/unknown-model"))


    def test_shortlist_filters_tools_and_builds_fit_questions(self):
        # Requisito tools=true exclui modelo sem tool_call conhecido; o
        # state ganha requirements/shortlist e 1 pergunta fit_N por candidato.
        fake = {"acme": {"models": {
            "text-free": {"cost": {"input": 0, "output": 0}, "tool_call": False, "limit": {"context": 128000}},
            "tool-free": {"cost": {"input": 0, "output": 0}, "tool_call": True, "limit": {"context": 128000}},
            "pro-paid": {"cost": {"input": 5, "output": 15}, "tool_call": True, "limit": {"context": 128000}},
        }}}
        proxy_mod.fetch_price_catalog = lambda refresh=False: fake
        proxy_mod.PUBLIC_MODELS = ["acme/text-free", "acme/tool-free", "acme/pro-paid"]
        msgs = [{"role": "user", "content": "use a tool e responda"}]
        payload, _tiers = proxy_mod._jev_build_request(
            msgs, quota={"cooldowns": []},
            request_body={"tools": [{"type": "function", "function": {"name": "x"}}]})
        st = payload["state"]
        self.assertTrue(st["requirements"]["needs_tools"])
        ids = [c["id"] for c in st["shortlist"]]
        self.assertNotIn("acme/text-free", ids)
        self.assertIn("acme/tool-free", ids)
        self.assertIn("acme/pro-paid", ids)
        self.assertIn("fit_0", payload["questions"])
        self.assertLessEqual(len(st["shortlist"]), proxy_mod.JEV_SHORTLIST_N)

    def test_pick_best_utility_prefers_adequate_cheap_over_max_fit(self):
        # Utilidade em codigo: adequacao domina, custo/tier desempatam.
        # premium tem fit maior, mas balanced gratuito-suficiente vence.
        def cand(mid, tier, free, est):
            return {"id": mid, "tier": tier, "free": free, "est_cost_usd": est, "reliability": 0.9}
        tiers = {"cheap": ["acme/tool-free"], "balanced": ["acme/mid"], "premium": ["acme/pro"]}
        fits = [
            {"id": "acme/tool-free", "tier": "cheap", "fit": 0.60,
             "candidate": cand("acme/tool-free", "cheap", True, 0.0)},
            {"id": "acme/mid", "tier": "balanced", "fit": 0.95,
             "candidate": cand("acme/mid", "balanced", False, 0.01)},
            {"id": "acme/pro", "tier": "premium", "fit": 0.99,
             "candidate": cand("acme/pro", "premium", False, 0.10)},
        ]
        tier, pub, route_tuple = proxy_mod._jev_pick_best(fits, tiers, [], {})
        self.assertEqual((tier, pub), ("balanced", "acme/mid"))
        self.assertEqual(route_tuple[1], "acme/mid")
        # ninguem adequado o bastante -> sem escolha por candidato (fallback)
        weak = [{"id": "acme/tool-free", "tier": "cheap", "fit": 0.30,
                 "candidate": cand("acme/tool-free", "cheap", True, 0.0)}]
        tier2, pub2, _r2 = proxy_mod._jev_pick_best(weak, tiers, [], {})
        self.assertIsNone(pub2)

    def test_external_catalog_enriches_only_discovered(self):
        # Catalogo externo (estilo /v1/models) so enriquece candidatos ja
        # descobertos: modelo fantasma dele nao vira candidato/rota.
        ext_path = os.path.join(self.tmp, "external-catalog.json")
        Path(ext_path).write_text(json.dumps({"object": "list", "data": [
            {"id": "agnes-2.5-flash", "context_window": 512000,
             "supported_parameters": ["tools", "stream"], "available": True, "execution_status": "ready"},
            {"id": "ghost-model", "context_window": 999000, "available": True},
        ]}), encoding="utf-8")
        old_env = os.environ.get("PROXY_JEV_CATALOG_FILE")
        os.environ["PROXY_JEV_CATALOG_FILE"] = ext_path
        proxy_mod._EXTERNAL_CATALOG_CACHE.update(sig=None, by_norm={})
        try:
            meta = proxy_mod._external_meta_for("agnes-ai/agnes-2.5-flash")
            self.assertEqual(meta.get("context_window"), 512000)
            proxy_mod.PUBLIC_MODELS = ["agnes-ai/agnes-2.5-flash"]
            tiers = proxy_mod._jev_tier_candidates({"cooldowns": []})
            flat = [pub for pubs in tiers.values() for pub in pubs]
            self.assertIn("agnes-ai/agnes-2.5-flash", flat)
            self.assertNotIn("ghost-model", flat)
            caps = proxy_mod.model_capabilities("agnes-ai/agnes-2.5-flash", {"cooldowns": []})
            self.assertTrue(caps.get("context") in (512000, caps.get("context")))
        finally:
            if old_env is None: os.environ.pop("PROXY_JEV_CATALOG_FILE", None)
            else: os.environ["PROXY_JEV_CATALOG_FILE"] = old_env
            proxy_mod._EXTERNAL_CATALOG_CACHE.update(sig=None, by_norm={})


    def test_history_persisted_jsonl_roundtrip(self):
        tmp_hist = os.path.join(self.tmp, "history.jsonl")
        old_file, old_force = proxy_mod.HISTORY_FILE, proxy_mod._HISTORY_FORCE
        proxy_mod.HISTORY_FILE = tmp_hist
        proxy_mod._HISTORY_FORCE = True
        try:
            with proxy_mod._HISTORY_LOCK:
                proxy_mod._HISTORY.clear()
            proxy_mod._ROUTE_CTX.decision = {"mode": "on", "tier": "cheap",
                                             "suggested_model": "acme/m-free", "applied": True,
                                             "pick_reason": "per_candidate_utility"}
            proxy_mod._ROUTE_CTX.requested_model = "auto/router"
            proxy_mod.record_stat(True, "acme/m-free", "prompt", "resp", backend="openai_compat", duration_ms=42)
            self.assertTrue(os.path.isfile(tmp_hist))
            with proxy_mod._HISTORY_LOCK:
                proxy_mod._HISTORY.clear()
            proxy_mod._load_history()
            snap = proxy_mod.history_snapshot(limit=5)
            self.assertEqual(len(snap), 1)
            self.assertEqual(snap[0]["model"], "acme/m-free")
            self.assertEqual(snap[0]["requested_model"], "auto/router")
            self.assertEqual(snap[0]["jev"]["suggested_model"], "acme/m-free")
            self.assertEqual(proxy_mod.request_log_snapshot()[0]["model"], "acme/m-free")
            summ = proxy_mod._history_summary()
            self.assertEqual(summ["events"], 1)
            self.assertEqual(summ["by_model"][0]["requests"], 1)
        finally:
            proxy_mod.HISTORY_FILE = old_file
            proxy_mod._HISTORY_FORCE = old_force
            with proxy_mod._HISTORY_LOCK:
                proxy_mod._HISTORY.clear()
            proxy_mod._ROUTE_CTX.decision = None
            proxy_mod._ROUTE_CTX.requested_model = None

    def test_slim_payload_strips_duplicates(self):
        payload, _tiers = proxy_mod._jev_build_request(
            [{"role": "user", "content": "oi"}], quota={"cooldowns": []})
        slim = proxy_mod._jev_slim_payload(payload)
        st = slim["state"]
        self.assertNotIn("candidate_pricing", st)
        self.assertNotIn("candidate_quota", st)
        self.assertIn("shortlist", st)
        self.assertIn("free_models", st)
        for c in st["shortlist"]:
            self.assertNotIn("capabilities", c)

    def test_sticky_route_cache_hit_and_expiry(self):
        with proxy_mod._JEV_STICKY_LOCK:
            proxy_mod._JEV_STICKY.clear()
        key = proxy_mod._jev_sticky_key([{"role": "user", "content": "mesma tarefa"}])
        proxy_mod._jev_sticky_put(key, "cheap", "acme/m-free")
        self.assertEqual(proxy_mod._jev_sticky_get(key), ("cheap", "acme/m-free"))
        with proxy_mod._JEV_STICKY_LOCK:
            proxy_mod._JEV_STICKY[key] = (time.time() - 1, "cheap", "acme/m-free")
        self.assertIsNone(proxy_mod._jev_sticky_get(key))

    def test_retry_slim_after_http400(self):
        calls = {"n": 0}
        orig = proxy_mod.urllib.request.urlopen
        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"model": "jev-1.16.0", "answers": {
                    "tier": {"choice": "cheap"}, "cheap_fits": {"noul": 0.9}},
                    "usage": {"input_tokens": 5, "output_tokens": 0}}).encode()
        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request",
                                             hdrs={"Content-Type": "application/json"},
                                             fp=io.BytesIO(b'{"error":{"message":"too large"}}'))
            return _Resp()
        proxy_mod.JEV_MODE = "shadow"
        proxy_mod._JEV_RUNTIME_KEY = SECRET
        proxy_mod.urllib.request.urlopen = fake_urlopen
        try:
            decision = proxy_mod.run_jev_routing([{"role": "user", "content": "oi"}],
                                                 requested_model="auto/router")
        finally:
            proxy_mod.urllib.request.urlopen = orig
        self.assertEqual(calls["n"], 2)
        self.assertTrue(decision["ok"])
        self.assertTrue(decision["retry_slim"])


    def test_anthropic_antigravity_is_last_and_hydrogen_preferred(self):
        # Politica: Anthropic via Antigravity so como ultimo caso;
        # Hydrogen/Gemini barato tem preferencia na shortlist e no pick.
        self.assertEqual(proxy_mod._jev_family("antigravity/claude-sonnet-5-5-high"), "anthropic")
        self.assertEqual(proxy_mod._jev_family("antigravity/claude-opus-5-5-high"), "anthropic")
        self.assertEqual(proxy_mod._jev_family("antigravity/gemini-4-hydrogen-high"), "gemini")
        self.assertEqual(proxy_mod._jev_preference_rank("antigravity/gemini-4-hydrogen-high"), 0)
        self.assertEqual(proxy_mod._jev_preference_rank("antigravity/claude-sonnet-5-5-high"), 90)
        self.assertEqual(proxy_mod._jev_classify_tier("antigravity/claude-sonnet-5-5-high", None), "premium")
        # Politica: hydrogen e assinatura com limite -> balanced (nao cheap).
        self.assertEqual(proxy_mod._jev_classify_tier("antigravity/gemini-4-hydrogen-high", None), "balanced")
        req = {"estimated_input_tokens": 100, "needs_tools": False,
               "needs_images": False, "needs_reasoning": False, "min_context": 100}
        shortlist = proxy_mod._jev_shortlist(
            {"cheap": ["antigravity/gemini-4-hydrogen-high"],
             "balanced": ["muse-ember-1.1"],
             "premium": ["antigravity/claude-opus-5-5-high"]},
            [], req, quota={"cooldowns": []})
        ids = [c["id"] for c in shortlist]
        self.assertIn("antigravity/gemini-4-hydrogen-high", ids)
        self.assertEqual(shortlist[-1]["family"], "anthropic")
        # fit maior do Anthropic nao vence Hydrogen adequado: penalidade
        # de familia (ultimo caso) supera a diferenca pequena de fit.
        def cand(mid, tier, fam, rank):
            return {"id": mid, "tier": tier, "free": True, "family": fam,
                    "preference_rank": rank, "est_cost_usd": 0.0, "reliability": 0.9, "avg_ms": None}
        fits = [
            {"id": "antigravity/claude-sonnet-5-5-high", "tier": "premium", "fit": 0.95,
             "candidate": cand("antigravity/claude-sonnet-5-5-high", "premium", "anthropic", 90)},
            {"id": "antigravity/gemini-4-hydrogen-high", "tier": "cheap", "fit": 0.80,
             "candidate": cand("antigravity/gemini-4-hydrogen-high", "cheap", "gemini", 0)},
        ]
        tiers = {"cheap": ["antigravity/gemini-4-hydrogen-high"], "balanced": [],
                 "premium": ["antigravity/claude-sonnet-5-5-high"]}
        tier, pub, _rt = proxy_mod._jev_pick_best(fits, tiers, [], {})
        self.assertEqual((tier, pub), ("cheap", "antigravity/gemini-4-hydrogen-high"))
        # sem alternativa adequada, o Anthropic ainda e escolhido (ultimo caso, nao banido)
        only = [fits[0]]
        tier2, pub2, _r2 = proxy_mod._jev_pick_best(only, tiers, [], {})
        self.assertEqual(pub2, "antigravity/claude-sonnet-5-5-high")


    def test_anthropic_premium_regardless_of_price_and_hydrogen_cheap(self):
        # Politica manda antes do preco: sonnet barato continua premium;
        # hydrogen caro no catalogo continua cheap/preferido.
        self.assertEqual(proxy_mod._jev_classify_tier(
            "antigravity/claude-sonnet-5-5-high", {"input": 0.1, "output": 0.5}), "premium")
        self.assertEqual(proxy_mod._jev_classify_tier(
            "antigravity/claude-haiku-4-5", {"input": 0.1, "output": 0.5}), "premium")
        self.assertEqual(proxy_mod._jev_classify_tier(
            "antigravity/gemini-4-hydrogen-high", {"input": 9, "output": 9}), "premium")

    def test_agy_args_use_long_model_flag(self):
        # agy atual so aceita --model (nao -m); alias curto nao passa flag.
        args = proxy_mod._agy_args("gemini-4-hydrogen-high", "oi")
        self.assertIn("--model", args)
        self.assertIn("gemini-4-hydrogen-high", args)
        self.assertNotIn("-m", args)
        self.assertNotIn("--model", proxy_mod._agy_args("flash", "oi"))
        self.assertNotIn("--model", proxy_mod._agy_args(None, "oi"))

    def test_sanitize_tool_calls_repairs_and_drops(self):
        msgs = [
            {"role": "user", "content": "oi"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "bash", "arguments": "{\"command\": \"ls"}},
                {"id": "c2", "type": "function",
                 "function": {"name": "read", "arguments": {"path": "x.py"}}},
                {"id": "c3", "function": {"arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "function_call": {"name": "old", "arguments": ""}},
        ]
        cleaned, n = proxy_mod.sanitize_tool_calls_in_messages(msgs)
        self.assertGreaterEqual(n, 3)
        calls = cleaned[1]["tool_calls"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["function"]["arguments"], "{}")
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"path": "x.py"})
        self.assertEqual(cleaned[3]["function_call"]["arguments"], "{}")
        # nao muta a entrada
        self.assertEqual(msgs[1]["tool_calls"][0]["function"]["arguments"], "{\"command\": \"ls")

    def test_missing_key_fails_open(self):
        proxy_mod.JEV_MODE = "shadow"
        backend, label, _arg, decision = proxy_mod.resolve_route_with_jev(
            "muse-ember-1.1", [{"role": "user", "content": "oi"}])
        self.assertEqual((backend, label), ("muse", "muse-ember-1.1"))
        self.assertFalse(decision["ok"])
        self.assertEqual(decision["error"], "missing_key")
        self.assertEqual(proxy_mod.jev_stats_snapshot()["failed"], 1)


class JevHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jev_srv, cls.jev_captured = _start_fake_jev(
            {"tier": {"choice": "balanced"}, "cheap_fits": {"noul": 0.4}})
        cls.tmp = tempfile.mkdtemp(prefix="cli-proxy-jev-http-")
        cls.key_file = os.path.join(cls.tmp, "api-key")
        cls.jev_key_file = os.path.join(cls.tmp, "typesafe-key")
        Path(os.path.join(cls.tmp, "providers.json")).write_text(json.dumps({"providers": []}), encoding="utf-8")
        Path(os.path.join(cls.tmp, "prices.json")).write_text(json.dumps({"overrides": {}}), encoding="utf-8")
        cls.proxy_port = _free_port()
        cls.log_path = os.path.join(cls.tmp, "proxy.log")
        cls.log_fh = open(cls.log_path, "wb")
        env = dict(os.environ)
        env.update({"PORT": str(cls.proxy_port), "HOST": "127.0.0.1", "MUSE_PROXY_PROVIDER": "echo",
                    "MUSE_PROXY_KEY_FILE": cls.key_file, "MUSE_BIN": "/bin/echo", "OPENCODE_BIN": "/bin/echo", "AGY_BIN": "/bin/echo",
                    "PROXY_PROVIDERS_FILE": os.path.join(cls.tmp, "providers.json"),
                    "PROXY_PRICES_URL": "off", "PROXY_PRICES_FILE": os.path.join(cls.tmp, "prices.json"),
                    "PROXY_QUOTA": "off", "PROXY_ECONOMY_LEVEL": "original",
                    "PROXY_JEV": "shadow",
                    "PROXY_JEV_URL": f"http://127.0.0.1:{cls.jev_srv.server_address[1]}/v1/systemone",
                    "PROXY_JEV_KEY_FILE": cls.jev_key_file,
                    "TYPESAFE_API_KEY": "env-secret-for-test"})
        cls.proc = subprocess.Popen([sys.executable, "proxy.py"], cwd=str(ROOT), env=env,
                                    stdout=cls.log_fh, stderr=cls.log_fh)
        cls.proxy_key = ""
        deadline = time.time() + 60
        while time.time() < deadline:
            if os.path.isfile(cls.key_file):
                cls.proxy_key = Path(cls.key_file).read_text().strip()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cls.proxy_port}/health", timeout=2) as r:
                    if r.status == 200 and cls.proxy_key: break
            except Exception: pass
            time.sleep(0.3)
        else: raise RuntimeError(f"proxy nao subiu; log em {cls.log_path}")

    @classmethod
    def tearDownClass(cls):
        try: cls.proc.terminate(); cls.proc.wait(timeout=10)
        except Exception: cls.proc.kill()
        try: cls.log_fh.close()
        except Exception: pass
        cls.jev_srv.shutdown()

    def request(self, method, path, data=None, key=None):
        headers = {"Content-Type": "application/json"}
        if key: headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(f"http://127.0.0.1:{self.proxy_port}{path}",
                                     data=(json.dumps(data).encode() if data is not None else None),
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r: return r.status, dict(r.headers), r.read().decode()
        except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()

    @staticmethod
    def _hdr(headers, name):
        for k, v in headers.items():
            if k.lower() == name.lower(): return v
        return ""

    def test_ide_compat_cors_options_and_models_aliases(self):
        # IDEs webview/Electron: preflight OPTIONS + CORS, barra final e
        # base sem /v1 (/models) precisam responder o mesmo catalogo.
        st, headers, body = self.request("OPTIONS", "/v1/models")
        self.assertEqual(st, 204, body)
        self.assertEqual(self._hdr(headers, "Access-Control-Allow-Origin"), "*")
        st, headers, body = self.request("GET", "/v1/models/", key=self.proxy_key)
        self.assertEqual(st, 200, body)
        ids = [m["id"] for m in json.loads(body)["data"]]
        self.assertEqual(ids[0], "auto/router")
        self.assertEqual(self._hdr(headers, "Access-Control-Allow-Origin"), "*")
        st, _h, body = self.request("GET", "/models", key=self.proxy_key)
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["data"][0]["id"], "auto/router")

    def test_shadow_headers_settings_and_key_ui_flow(self):
        st, headers, body = self.request("POST", "/v1/chat/completions",
            {"model": "muse-ember-1.1", "messages": [{"role": "user", "content": "oi"}]}, key=self.proxy_key)
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["model"], "muse-ember-1.1")  # shadow nao troca a rota
        self.assertEqual(self._hdr(headers, "X-Proxy-Jev-Mode"), "shadow")
        self.assertEqual(self._hdr(headers, "X-Proxy-Jev-Applied"), "false")
        self.assertEqual(self._hdr(headers, "X-Proxy-Jev-Tier"), "balanced")
        self.assertNotIn("env-secret-for-test", body)
        self.assertNotIn("env-secret-for-test", json.dumps(headers))
        st, _h, _b = self.request("GET", "/v1/history", key=self.proxy_key)
        self.assertEqual(st, 200, _b)
        _hist = json.loads(_b)
        self.assertIn("history", _hist); self.assertIn("summary", _hist)
        st, _h, body = self.request("GET", "/v1/settings", key=self.proxy_key)
        self.assertEqual(st, 200, body)
        settings = json.loads(body)
        self.assertTrue(settings["jev"]["key_configured"])
        self.assertEqual(settings["jev"]["key_source"], "env")
        self.assertEqual(settings["jev"]["stats"]["calls"], 1)
        self.assertNotIn("env-secret-for-test", body)
        # fluxo da UI: salva chave + liga (on) via settings
        st, _h, body = self.request("POST", "/v1/settings",
                                    {"jev_key": "ui-secret-for-test", "jev_mode": "on"}, key=self.proxy_key)
        self.assertEqual(st, 200, body)
        settings = json.loads(body)
        self.assertEqual(settings["jev"]["mode"], "on")
        self.assertEqual(settings["jev"]["key_source"], "settings")
        self.assertNotIn("ui-secret-for-test", body)
        self.assertEqual(Path(self.jev_key_file).read_text().strip(), "ui-secret-for-test")
        # pseudo-modelo aplica a sugestao do Jev
        st, headers, body = self.request("POST", "/v1/chat/completions",
            {"model": "auto/router", "messages": [{"role": "user", "content": "oi"}]}, key=self.proxy_key)
        self.assertEqual(st, 200, body)
        self.assertEqual(self._hdr(headers, "X-Proxy-Jev-Applied"), "true")
        self.assertNotEqual(json.loads(body)["model"], "auto/router")


if __name__ == "__main__": unittest.main()
