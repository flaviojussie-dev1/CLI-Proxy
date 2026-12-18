"""Fase 1: precos (catalogo vivo + overrides), cota viva, cooldown e /v1/usage.

Unitarios com catalogo falso injetado (sem rede) + HTTP com proxy real em
processo separado, provedor falso e servidor de catalogo falso local.
"""
import json, os, socket, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("OPENCODE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_PROXY_KEY_FILE", "/tmp/cli-proxy-test-api-key")
sys.path.insert(0, str(ROOT))
import proxy as proxy_mod

FAKE_CATALOG = {
    "acme": {"models": {"model-1": {"cost": {"input": 2, "output": 10, "cache_read": 0.2}, "release_date": "2026-01-01"}}},
    "google": {"models": {"gemini-2.5-flash": {"cost": {"input": 0.3, "output": 2.5, "cache_read": 0.03}}}},
    "openai": {"models": {"gpt-x": {"cost": {"input": 5, "output": 30}}}},
}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class PricingUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cli-proxy-pricing-test-")
        self.providers_file = os.path.join(self.tmp, "providers.json")
        Path(self.providers_file).write_text(json.dumps({"providers": [
            {"name": "acme", "base_url": "http://127.0.0.1:9/v1", "key_env": "TEST_PROVIDER_API_KEY"},
            {"name": "google", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "key_env": "GEMINI_API_KEY"},
        ]}), encoding="utf-8")
        self.prices_file = os.path.join(self.tmp, "prices.json")
        Path(self.prices_file).write_text(json.dumps({"overrides": {
            "muse-ember-1.1": {"note": "assinatura"},
            "acme/model-1": {"input": 9, "output": 99, "verified": "2026-12-01"},
        }}), encoding="utf-8")
        self.old = (proxy_mod.PROVIDERS_FILE, proxy_mod.PRICES_FILE, proxy_mod.fetch_price_catalog,
                    os.environ.get("TEST_PROVIDER_API_KEY"), os.environ.get("PROXY_QUOTA"),
                    proxy_mod.BACKEND_COOLDOWN_S, list(proxy_mod.OPENCODE_MODELS))
        proxy_mod.PROVIDERS_FILE = self.providers_file
        proxy_mod.PRICES_FILE = self.prices_file
        proxy_mod._OVERRIDES_CACHE.update(sig=None, data={})
        os.environ["TEST_PROVIDER_API_KEY"] = "test-key"
        os.environ["PROXY_QUOTA"] = "off"
        proxy_mod.BACKEND_COOLDOWN_S = 600
        proxy_mod.OPENCODE_MODELS = ["opencode/big-pickle-free"]
        proxy_mod.fetch_price_catalog = lambda refresh=False: FAKE_CATALOG
        with proxy_mod._PROVIDER_MODELS_LOCK: proxy_mod._PROVIDER_MODELS_CACHE.clear()
        with proxy_mod._COOLDOWNS_LOCK: proxy_mod._COOLDOWNS.clear()
        with proxy_mod._USAGE_EXTRA_LOCK: proxy_mod._USAGE_EXTRA.clear()
        with proxy_mod._stats_lock: proxy_mod._stats.clear()
        proxy_mod._refresh_provider_registry(force=True)

    def tearDown(self):
        (proxy_mod.PROVIDERS_FILE, proxy_mod.PRICES_FILE, proxy_mod.fetch_price_catalog,
         old_key, old_quota, proxy_mod.BACKEND_COOLDOWN_S, proxy_mod.OPENCODE_MODELS) = self.old
        if old_key is None: os.environ.pop("TEST_PROVIDER_API_KEY", None)
        else: os.environ["TEST_PROVIDER_API_KEY"] = old_key
        if old_quota is None: os.environ.pop("PROXY_QUOTA", None)
        else: os.environ["PROXY_QUOTA"] = old_quota
        proxy_mod._OVERRIDES_CACHE.update(sig=None, data={})
        with proxy_mod._COOLDOWNS_LOCK: proxy_mod._COOLDOWNS.clear()
        with proxy_mod._PROVIDER_MODELS_LOCK: proxy_mod._PROVIDER_MODELS_CACHE.clear()
        proxy_mod._refresh_provider_registry(force=True)

    def test_catalog_pricing_and_aliases(self):
        self.assertEqual(proxy_mod.model_pricing("google/gemini-2.5-flash")["input"], 0.3)
        self.assertEqual(proxy_mod.model_pricing("google/gemini-2.5-flash")["output"], 2.5)
        self.assertEqual(proxy_mod.model_pricing("codex/gpt-x")["input"], 5)
        self.assertIsNone(proxy_mod.model_pricing("google/inexistente"))

    def test_override_note_means_no_per_token_price(self):
        self.assertIsNone(proxy_mod.model_pricing("muse-ember-1.1"))

    def test_override_prices_win_over_catalog(self):
        p = proxy_mod.model_pricing("acme/model-1")
        self.assertEqual(p["input"], 9); self.assertEqual(p["output"], 99)
        self.assertEqual(p["source"], "prices.json")

    def test_estimate_cost(self):
        self.assertAlmostEqual(proxy_mod.estimate_cost_usd("google/gemini-2.5-flash", 1_000_000, 500_000), 0.3 + 1.25)
        self.assertIsNone(proxy_mod.estimate_cost_usd("muse-ember-1.1", 100, 100))

    def test_quota_hint_and_maybe_open_cooldown(self):
        self.assertTrue(proxy_mod.quota_hint("429 RESOURCE_EXHAUSTED quota exceeded"))
        self.assertTrue(proxy_mod.quota_hint("Rate limit reached"))
        self.assertFalse(proxy_mod.quota_hint("syntax error"))
        proxy_mod.maybe_open_cooldown("openai_compat", "acme/err429", proxy_mod.MuseError("slow down", status=429))
        self.assertTrue(proxy_mod.cooldown_active("openai_compat", "acme/err429"))
        proxy_mod.maybe_open_cooldown("codex", "codex", proxy_mod.MuseError("boom", status=502))
        self.assertFalse(proxy_mod.cooldown_active("codex", "codex"))
        self.assertTrue(proxy_mod.auth_hint("Invalid API Key"))
        self.assertTrue(proxy_mod.auth_hint("provider.auth failed"))
        self.assertFalse(proxy_mod.auth_hint("syntax error"))
        self.assertTrue(proxy_mod.is_retriable_model_failure(proxy_mod.MuseError("x", status=401)))
        self.assertTrue(proxy_mod.is_retriable_model_failure(proxy_mod.MuseError("Invalid API Key", status=502)))
        self.assertFalse(proxy_mod.is_retriable_model_failure(proxy_mod.MuseError("bad request", status=400)))

    def test_cooldown_fallback_only_without_explicit_model(self):
        proxy_mod.open_cooldown("muse", proxy_mod.PUBLIC_MODEL, "429")
        backend, label, _arg = proxy_mod.route("")
        self.assertEqual(backend, "opencode")
        self.assertEqual(label, "opencode/opencode/big-pickle-free")
        # modelo explicito sempre vence, mesmo em cooldown
        proxy_mod.open_cooldown("claude", "claude/opus", "429")
        self.assertEqual(proxy_mod.route("claude/opus")[:2], ("claude", "claude/opus"))

    def test_fetch_filters_paid_when_provider_has_free(self):
        # Provedor misto (gratuito confirmado): ficam SO gratuitos
        # confirmados + fixos do cadastro; pago confirmado e desconhecido
        # somem ja no fetch (nao entram no catalogo/roteador).
        reported = {
            "m-free": {"input": 0.0, "output": 0.0, "source": "provider"},
            "m-paid": {"input": 2.0, "output": 5.0, "source": "provider"},
        }
        ids = ["m-free", "m-paid", "m-unknown", "m-static"]
        kept, removed = proxy_mod._filter_paid_models("acme", ids, reported, ["m-static"])
        self.assertEqual(removed, ["m-paid", "m-unknown"])
        self.assertEqual(kept, ["m-free", "m-static"])
        self.assertNotIn("acme/m-paid", proxy_mod.all_public_model_ids())

    def test_no_free_confirmed_keeps_everything(self):
        # Sem gratuito confirmado, provedor pago nao e filtrado.
        reported = {"m-paid": {"input": 3.0, "output": 9.0, "source": "provider"}}
        kept, removed = proxy_mod._filter_paid_models("acme", ["m-paid", "m-unknown"], reported, [])
        self.assertEqual(removed, [])
        self.assertEqual(kept, ["m-paid", "m-unknown"])

    def test_free_only_flag_off_disables_filter(self):
        old = proxy_mod.FREE_ONLY_PROVIDERS
        proxy_mod.FREE_ONLY_PROVIDERS = False
        try:
            reported = {"m-free": {"input": 0.0, "output": 0.0, "source": "provider"},
                        "m-paid": {"input": 2.0, "output": 5.0, "source": "provider"}}
            kept, removed = proxy_mod._filter_paid_models("acme", ["m-free", "m-paid"], reported, [])
            self.assertEqual(removed, [])
            self.assertEqual(kept, ["m-free", "m-paid"])
        finally:
            proxy_mod.FREE_ONLY_PROVIDERS = old

    def test_opencode_listing_only_free_models(self):
        # A listagem do OpenCode expoe somente ids -free (pagos somem do
        # catalogo/roteador; nome explicito continua roteando).
        ids = proxy_mod._opencode_free_models([
            "opencode/big-pickle",
            "opencode/hy4-flash-free",
            "xiaomi-token-plan-ams/mimo-v2.6-pro-ultraspeed",
            "deepseek/deepseek-v4.1-flash-free",
            "zai-coding-plan/glm-5.3-flash",
        ])
        self.assertEqual(ids, ["opencode/hy4-flash-free", "deepseek/deepseek-v4.1-flash-free"])
        self.assertEqual(proxy_mod._route_direct(
            "opencode/xiaomi-token-plan-ams/mimo-v2.6-pro-ultraspeed")[0], "opencode")

    def test_provider_wide_cooldown_after_http_429(self):
        # Conta/chave do provedor HTTP e compartilhada: 429 num modelo
        # bloqueia os irmaos do mesmo provedor (fim do loop de retries).
        proxy_mod.maybe_open_cooldown("openai_compat", "acme/model-1", proxy_mod.MuseError("429 slow down", status=429))
        self.assertTrue(proxy_mod.cooldown_active("openai_compat", "acme/model-1"))
        self.assertTrue(proxy_mod.cooldown_active("openai_compat", "acme/model-2"))
        self.assertFalse(proxy_mod.cooldown_active("openai_compat", "other/model-1"))
        snap = proxy_mod.cooldown_snapshot()
        ent = [c for c in snap if c.get("scope") == "provider:acme"]
        self.assertEqual(len(ent), 1)
        self.assertEqual(ent[0]["trigger_model"], "acme/model-1")
        # sucesso de um irmao encerra o bloqueio do provedor
        proxy_mod.record_stat(True, "acme/model-2", "aaaa", "bbbb", backend="openai_compat")
        self.assertFalse(proxy_mod.cooldown_active("openai_compat", "acme/model-1"))

    def test_retry_after_parsed_and_honored(self):
        class _FakeExc(Exception):
            code = 429
            headers = {"Retry-After": "1800"}
            def read(self): return b'{"error":{"message":"slow down"}}'
        err = proxy_mod._provider_http_error("acme", _FakeExc())
        self.assertEqual(err.status, 429)
        self.assertEqual(err.retry_after, 1800)
        proxy_mod.maybe_open_cooldown("openai_compat", "acme/model-1", err)
        ent = [c for c in proxy_mod.cooldown_snapshot() if c.get("scope") == "provider:acme"][0]
        self.assertGreaterEqual(ent["until"] - time.time(), 1790)
        self.assertEqual(proxy_mod._parse_retry_after("120"), 120)
        self.assertIsNone(proxy_mod._parse_retry_after("banana"))


    def test_opencode_auth_failure_cooldown_provider_scope(self):
        # 401 de credencial no OpenCode: bloqueia o sub-provedor inteiro
        # (mesma chave), nao as outras regioes/provedores do OpenCode.
        body = '{"error":{"message":"Invalid API Key","code":"401","type":"invalid_key"}}'
        class _Proc:
            stdout = ""
            stderr = '{"type":"step_start"} | Invalid API Key. ' + body
        err = proxy_mod.backend_error("opencode", _Proc())
        self.assertEqual(err.status, 401)
        self.assertTrue(proxy_mod.is_retriable_model_failure(err))
        pub = "opencode/xiaomi-token-plan-ams/mimo-v2.6-pro-ultraspeed"
        proxy_mod.maybe_open_cooldown("opencode", pub, err)
        self.assertTrue(proxy_mod.cooldown_active("opencode", pub))
        self.assertTrue(proxy_mod.cooldown_active(
            "opencode", "opencode/xiaomi-token-plan-ams/mimo-v2.6-flash"))
        self.assertFalse(proxy_mod.cooldown_active(
            "opencode", "opencode/xiaomi-token-plan-cn/mimo-v2.6-pro"))
        self.assertFalse(proxy_mod.cooldown_active(
            "opencode", "opencode/opencode/big-pickle-free"))
        # Jev nao pode sugerir o sub-provedor bloqueado de novo
        self.assertTrue(proxy_mod._jev_quota_blocked(
            "opencode/xiaomi-token-plan-ams/mimo-v2.6-flash", {"cooldowns": []}))
        # fallback transparente salta o sub-provedor em cooldown
        decision = {"applied": True,
                    "shortlist": [pub, "opencode/opencode/big-pickle-free"],
                    "free_models": ["opencode/opencode/big-pickle-free"],
                    "suggested_model": pub,
                    "fallback_model": "muse-ember-1.1"}
        fb = proxy_mod._jev_fallback_route(decision, "opencode", pub)
        self.assertIsNotNone(fb)
        self.assertEqual(fb[1], "opencode/opencode/big-pickle-free")

    def test_jev_fallback_skips_rate_limited_provider(self):
        # provedor registrado neste fixture: "acme" (mesma chave p/ irmaos)
        proxy_mod.open_cooldown("openai_compat", "acme/model-1", "429")
        self.assertTrue(proxy_mod._jev_quota_blocked("acme/model-2", {"cooldowns": []}))
        decision = {"applied": True,
                    "shortlist": ["acme/model-2", "opencode/opencode/big-pickle-free"],
                    "free_models": ["opencode/opencode/big-pickle-free"],
                    "suggested_model": "acme/model-1",
                    "fallback_model": "muse-ember-1.1"}
        fb = proxy_mod._jev_fallback_route(decision, "openai_compat", "acme/model-1")
        self.assertIsNotNone(fb)
        self.assertEqual(fb[1], "opencode/opencode/big-pickle-free")
        # sem decisao aplicada (pedido explicito), nao ha fallback transparente
        self.assertIsNone(proxy_mod._jev_fallback_route(None, "openai_compat", "acme/model-1"))
        self.assertIsNone(proxy_mod._jev_fallback_route(
            {"applied": False}, "openai_compat", "acme/model-1"))

    def test_record_stat_success_closes_cooldown(self):
        proxy_mod.open_cooldown("muse", "muse-ember-1.1", "429")
        proxy_mod.record_stat(True, "muse-ember-1.1", "aaaa", "bbbb", backend="muse")
        self.assertFalse(proxy_mod.cooldown_active("muse", "muse-ember-1.1"))

    def test_usage_snapshot_real_tokens_and_cost(self):
        proxy_mod.record_usage_model("acme/model-1", "openai_compat", 1_000_000, 500_000, real=True)
        proxy_mod.record_stat(True, "acme/model-1", "x" * 40, "yy", backend="openai_compat")
        snap = proxy_mod.usage_snapshot()
        entry = next(m for m in snap["models"] if m["model"] == "acme/model-1")
        self.assertEqual(entry["input_tokens"], 1_000_000)
        self.assertEqual(entry["output_tokens"], 500_000)
        self.assertEqual(entry["tokens_real_requests"], 1)
        self.assertEqual(entry["cost_basis"], "real")
        self.assertAlmostEqual(entry["cost_usd"], 1 * 9 + 0.5 * 99)  # override prices.json
        self.assertIn("quota", snap); self.assertIn("cooldowns", snap)

    def test_quota_off_never_reads_live(self):
        snap = proxy_mod.quota_snapshot()
        self.assertNotIn("antigravity", snap); self.assertNotIn("opencode-go", snap)
        self.assertIn("cooldowns", snap)


class _FakeProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def _send(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path.split("?")[0] != "/v1/models": return self._send(404, {"error": {"message": "nf"}})
        return self._send(200, {"object": "list", "data": [{"id": "model-1"}]})
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0); raw = self.rfile.read(length) if length else b"{}"
        try: body = json.loads(raw.decode("utf-8") or "{}")
        except Exception: body = {}
        if "err429" in str(body.get("model") or ""): return self._send(429, {"error": {"message": "slow down"}})
        return self._send(200, {"id": "x", "object": "chat.completion", "model": body.get("model"),
                                 "choices": [{"message": {"content": "ok"}}],
                                 "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}})


class _FakeCatalogHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass
    def do_GET(self):
        data = json.dumps(FAKE_CATALOG).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)


class PricingHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provider = ThreadingHTTPServer(("127.0.0.1", 0), _FakeProviderHandler)
        cls.catalog = ThreadingHTTPServer(("127.0.0.1", 0), _FakeCatalogHandler)
        threading.Thread(target=cls.provider.serve_forever, daemon=True).start()
        threading.Thread(target=cls.catalog.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp(prefix="cli-proxy-pricing-http-")
        cls.key_file = os.path.join(cls.tmp, "api-key")
        cls.providers_file = os.path.join(cls.tmp, "providers.json")
        Path(cls.providers_file).write_text(json.dumps({"providers": [{
            "name": "acme", "base_url": f"http://127.0.0.1:{cls.provider.server_address[1]}/v1",
            "key_env": "TEST_PROVIDER_API_KEY", "timeout": 5}]}), encoding="utf-8")
        cls.prices_file = os.path.join(cls.tmp, "prices.json")
        Path(cls.prices_file).write_text(json.dumps({"overrides": {"muse-ember-1.1": {"note": "assinatura"}}}), encoding="utf-8")
        cls.codec = None
        cls.proxy_port = _free_port(); cls.log_path = os.path.join(cls.tmp, "proxy.log"); cls.log_fh = open(cls.log_path, "wb")
        env = dict(os.environ)
        env.update({"PORT": str(cls.proxy_port), "HOST": "127.0.0.1", "MUSE_PROXY_PROVIDER": "echo",
                    "MUSE_PROXY_KEY_FILE": cls.key_file, "MUSE_BIN": "/bin/echo", "OPENCODE_BIN": "/bin/echo",
                    "TEST_PROVIDER_API_KEY": "test-key", "PROXY_PROVIDERS_FILE": cls.providers_file,
                    "PROXY_PRICES_URL": f"http://127.0.0.1:{cls.catalog.server_address[1]}/api.json",
                    "PROXY_PRICES_FILE": cls.prices_file, "PROXY_QUOTA": "off", "PROXY_COOLDOWN_S": "600"})
        env.pop("PROXY_ECONOMY_LEVEL", None)
        cls.proc = subprocess.Popen([sys.executable, "proxy.py"], cwd=str(ROOT), env=env, stdout=cls.log_fh, stderr=cls.log_fh)
        cls.proxy_key = ""
        deadline = time.time() + 60
        while time.time() < deadline:
            if os.path.isfile(cls.key_file): cls.proxy_key = Path(cls.key_file).read_text().strip()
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
        cls.provider.shutdown(); cls.catalog.shutdown()

    def request(self, method, path, data=None, key=None):
        headers = {"Content-Type": "application/json"}
        if key: headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(f"http://127.0.0.1:{self.proxy_port}{path}",
                                     data=(json.dumps(data).encode() if data is not None else None), headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r: return r.status, r.read().decode()
        except urllib.error.HTTPError as e: return e.code, e.read().decode()

    def test_models_carry_pricing_and_quota(self):
        self.assertEqual(self.request("GET", "/v1/models")[0], 401)
        self.assertEqual(self.request("GET", "/v1/usage")[0], 401)
        entry = None
        for _ in range(40):  # catalogo chega pelo warm em background
            st, body = self.request("GET", "/v1/models", key=self.proxy_key)
            self.assertEqual(st, 200, body)
            data = {m["id"]: m for m in json.loads(body)["data"]}
            entry = data.get("acme/model-1")
            if entry and entry.get("pricing"): break
            time.sleep(0.3)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["pricing"]["input"], 2)
        self.assertIn("quota", entry); self.assertIn("state", entry["quota"])
        self.assertIsNone(data["muse-ember-1.1"]["pricing"])

    def test_usage_reports_real_tokens_cost_and_cooldown(self):
        st, body = self.request("POST", "/v1/chat/completions",
                                {"model": "acme/model-1", "messages": [{"role": "user", "content": "oi"}]}, key=self.proxy_key)
        self.assertEqual(st, 200, body)
        st, body = self.request("POST", "/v1/chat/completions",
                                {"model": "acme/err429", "messages": [{"role": "user", "content": "oi"}]}, key=self.proxy_key)
        self.assertEqual(st, 429, body)
        st, body = self.request("GET", "/v1/usage", key=self.proxy_key)
        self.assertEqual(st, 200, body)
        snap = json.loads(body)
        entry = next(m for m in snap["models"] if m["model"] == "acme/model-1")
        self.assertEqual(entry["input_tokens"], 11); self.assertEqual(entry["output_tokens"], 7)
        self.assertAlmostEqual(entry["cost_usd"], (11 * 2 + 7 * 10) / 1_000_000)
        cds = {(c["backend"], c["model"]) for c in snap["cooldowns"]}
        self.assertIn(("openai_compat", "acme/err429"), cds)
        st, body = self.request("GET", "/v1/settings")
        self.assertEqual(st, 200)
        self.assertIn("prices_url", json.loads(body)); self.assertIn("cooldown_s", json.loads(body))




class AllBackendsUsageQuotaTests(unittest.TestCase):
    """Consumo real + cota de todos os backends (parsers puros, leitores com
    binario/arquivo falsos e runners com CLI falsa). Sem rede, sem cota."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cli-proxy-all-backends-")
        self.old = (proxy_mod.MUSE_BIN, proxy_mod.OPENCODE_BIN, proxy_mod.CODEX_BIN, proxy_mod.CLAUDE_BIN,
                    proxy_mod.AGY_BIN, proxy_mod.PROVIDER, os.environ.get("CODEX_HOME"))
        self.fakebin = os.path.join(self.tmp, "fake-bin")
        Path(self.fakebin).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.fakebin, 0o755)
        with proxy_mod._USAGE_EXTRA_LOCK: proxy_mod._USAGE_EXTRA.clear()
        proxy_mod._USAGE_CTX.last = None

    def tearDown(self):
        (proxy_mod.MUSE_BIN, proxy_mod.OPENCODE_BIN, proxy_mod.CODEX_BIN, proxy_mod.CLAUDE_BIN,
         proxy_mod.AGY_BIN, proxy_mod.PROVIDER, old_home) = self.old
        if old_home is None: os.environ.pop("CODEX_HOME", None)
        else: os.environ["CODEX_HOME"] = old_home
        proxy_mod._USAGE_CTX.last = None

    def _script(self, name, body):
        path = os.path.join(self.tmp, name)
        Path(path).write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        os.chmod(path, 0o755)
        return path

    def test_muse_usage_payload_sums_models(self):
        tin, tout = proxy_mod._muse_usage_from_payload({"models": [
            {"input_tokens": 10, "output_tokens": 3}, {"input_tokens": 5, "output_tokens": 2}]})
        self.assertEqual((tin, tout), (15, 5))
        self.assertEqual(proxy_mod._muse_usage_from_payload({"models": []}), (None, None))

    def test_agy_usage_shapes(self):
        self.assertEqual(proxy_mod._agy_usage_from_obj({"usage": {"input_tokens": 7, "output_tokens": 2}}), (7, 2))
        self.assertEqual(proxy_mod._agy_usage_from_obj(
            {"cache_read_input_tokens": 4, "cache_creation_input_tokens": 1, "outputTokens": 9}), (5, 9))
        self.assertEqual(proxy_mod._agy_usage_from_obj({"result": "ok"}), (None, None))

    def test_codex_args_request_json_events(self):
        self.assertIn("--json", proxy_mod.codex_args(None, "oi"))

    def test_read_muse_quota_fake_cli(self):
        script = self._script("fake-muse", "cat <<'JSON'\n" + json.dumps({"allowance": {
            "tier": "High", "window": {"usedPercent": 33, "resetsAtMs": 1797599465000},
            "weekly": {"usedPercent": 46, "resetsAtMs": 1797811200000}}}) + "\nJSON")
        proxy_mod.MUSE_BIN = script; proxy_mod.PROVIDER = "meta"
        q = proxy_mod.read_muse_quota()
        self.assertEqual(q["primary"]["used_percent"], 33)
        self.assertEqual(q["secondary"]["used_percent"], 46)
        self.assertEqual(q["primary"]["resets_at"], 1797599465)

    def test_read_opencode_stats_fake_cli(self):
        payload = {"tokens": {"input": 100, "output": 10, "reasoning": 3}, "cost": 0, "sessions": 2, "steps": 9,
                   "models": [{"model": {"id": "x-free"}, "tokens": {"input": 100, "output": 10}, "cost": 0}]}
        script = self._script("fake-oc", "cat <<'JSON'\n" + json.dumps(payload) + "\nJSON")
        proxy_mod.OPENCODE_BIN = script
        st = proxy_mod.read_opencode_stats()
        self.assertEqual(st["input"], 100); self.assertEqual(st["models"][0]["model"], "x-free")

    def test_read_codex_quota_from_rollout(self):
        home = os.path.join(self.tmp, "codex-home")
        sess = os.path.join(home, "sessions", "2026", "01", "01")
        os.makedirs(sess)
        ev = {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "rate_limits": {"primary": {"used_percent": 12, "resets_at": 1797600000},
                            "secondary": {"used_percent": 40, "resets_at": 1798000000}}}}}
        Path(os.path.join(sess, "r.jsonl")).write_text(json.dumps(ev) + "\n", encoding="utf-8")
        proxy_mod.CODEX_BIN = self.fakebin
        os.environ["CODEX_HOME"] = home
        q = proxy_mod.read_codex_quota()
        self.assertEqual(q["primary"]["used_percent"], 12)
        self.assertEqual(q["secondary"]["used_percent"], 40)

    def test_run_claude_records_real_usage_and_reported_cost(self):
        payload = {"result": "ok", "usage": {"input_tokens": 10, "output_tokens": 4,
                   "cache_read_input_tokens": 5, "cache_creation_input_tokens": 1}, "total_cost_usd": 0.25}
        script = self._script("fake-claude", "cat <<'JSON'\n" + json.dumps(payload) + "\nJSON")
        proxy_mod.CLAUDE_BIN = script
        self.assertEqual(proxy_mod.run_claude("sonnet", "oi", usage_label="claude/sonnet"), "ok")
        tin, tout, rcost = proxy_mod.take_last_usage("claude")
        self.assertEqual((tin, tout), (16, 4)); self.assertAlmostEqual(rcost, 0.25)
        snap = proxy_mod.usage_snapshot()
        self.assertEqual(snap["totals"]["tokens_real_requests"], 1)

    def test_run_codex_parses_json_events(self):
        lines = [
            {"type": "item.completed", "item": {"type": "agent_message", "content": [{"text": "hello"}]}},
            {"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 6}},
        ]
        body = "cat <<'JSONL'\n" + "\n".join(json.dumps(x) for x in lines) + "\nJSONL"
        script = self._script("fake-codex", body)
        proxy_mod.CODEX_BIN = script
        self.assertEqual(proxy_mod.run_codex(None, "oi", usage_label="codex"), "hello")
        self.assertEqual(proxy_mod.take_last_usage("codex")[:2], (20, 6))

    def test_run_opencode_sums_step_finish(self):
        ev1 = {"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2, "reasoning": 1, "cache": {"read": 5, "write": 1}}}}
        ev2 = {"type": "step_finish", "part": {"tokens": {"input": 3, "output": 4, "reasoning": 0, "cache": {"read": 0, "write": 0}}}}
        ev3 = {"type": "text", "part": {"id": "p1", "type": "text", "text": "hi"}}
        body = "cat <<'JSONL'\n" + "\n".join(json.dumps(x) for x in (ev1, ev2, ev3)) + "\nJSONL"
        script = self._script("fake-oc-run", body)
        proxy_mod.OPENCODE_BIN = script
        self.assertEqual(proxy_mod.run_opencode("acme/x", "oi", usage_label="opencode/acme/x"), "hi")
        self.assertEqual(proxy_mod.take_last_usage("opencode")[:2], (19, 7))


if __name__ == "__main__": unittest.main()
