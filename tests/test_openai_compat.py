"""Testes de provedores HTTP OpenAI-compatible genericos (cadastro do operador).

Sobe um provedor falso local + um /compress falso e um proxy.py real em
processo separado (backend echo, sem gastar cota). O provedor de teste
("acme") e cadastrado via providers.json temporario — nenhum provedor
vem embutido no proxy.
"""
import json, os, shutil, socket, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
PROVIDER_SECRET = "test-provider-secret-DO-NOT-LOG"
os.environ.setdefault("OPENCODE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_PROXY_KEY_FILE", "/tmp/cli-proxy-test-api-key")
sys.path.insert(0, str(ROOT))
import proxy as proxy_mod

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]

class _FakeProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def _send(self, status, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path.split("?")[0] != "/v1/models": return self._send(404, {"error": {"message": "not found"}})
        if self.headers.get("Authorization") == "Bearer " + PROVIDER_SECRET:
            with self.server.lock: self.server.auth_models_calls += 1
            return self._send(200, {"object": "list", "data": [{"id": "model-1"}, {"id": "model-2"}]})
        return self._send(401, {"error": {"message": "invalid provider key"}})
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0); raw = self.rfile.read(length) if length else b"{}"
        try: body = json.loads(raw.decode("utf-8") or "{}")
        except Exception: body = {}
        with self.server.lock:
            self.server.last_chat = {"auth_present": bool(self.headers.get("Authorization")), "model": body.get("model"), "stream": body.get("stream"), "tools": body.get("tools"), "temperature": body.get("temperature"), "max_tokens": body.get("max_tokens"), "messages": body.get("messages")}
        model = str(body.get("model") or "")
        if "err401" in model: return self._send(401, {"error": {"message": "provider says no"}})
        if "err429" in model: return self._send(429, {"error": {"message": "slow down"}})
        if body.get("stream"):
            chunks = [{"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": {"content": "hel"}}]}, {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": {"content": "lo"}}]}]
            payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            return self._send(200, payload.encode(), ctype="text/event-stream")
        return self._send(200, {"id": "chatcmpl-fake", "object": "chat.completion", "model": model, "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]}}], "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}})

class _FakeCompressHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0); raw = self.rfile.read(length) if length else b"{}"
        try: body = json.loads(raw.decode("utf-8") or "{}")
        except Exception: body = {}
        data = json.dumps({"modified": True, "tokens_before": 1000, "tokens_after": 100, "tokens_saved": 900, "estimator": "chars/3.5", "blocks": [], "body": body}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

class OpenAICompatHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.provider = ThreadingHTTPServer(("127.0.0.1", 0), _FakeProviderHandler)
        cls.provider.lock = threading.Lock(); cls.provider.auth_models_calls = 0; cls.provider.last_chat = {}
        cls.provider_port = cls.provider.server_address[1]
        threading.Thread(target=cls.provider.serve_forever, daemon=True).start()
        cls.compress = ThreadingHTTPServer(("127.0.0.1", 0), _FakeCompressHandler); cls.compress_port = cls.compress.server_address[1]
        threading.Thread(target=cls.compress.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp(prefix="cli-proxy-compat-test-"); cls.key_file = os.path.join(cls.tmp, "api-key")
        cls.fail_backend = os.path.join(cls.tmp, "opencode-fail.sh")
        Path(cls.fail_backend).write_text("#!/bin/sh\nprintf '%s\n' 'Update OpenCode to the latest version to use free models.' >&2\nexit 1\n", encoding="utf-8")
        os.chmod(cls.fail_backend, 0o755)
        # cadastro generico: provedor "acme" via arquivo (nenhum embutido)
        cls.providers_file = os.path.join(cls.tmp, "providers.json")
        Path(cls.providers_file).write_text(json.dumps({"providers": [{
            "name": "acme", "label": "Acme Test",
            "base_url": f"http://127.0.0.1:{cls.provider_port}/v1",
            "key_env": "TEST_PROVIDER_API_KEY", "timeout": 5,
            "models": ["static-1"],
        }]}), encoding="utf-8")
        cls.proxy_port = _free_port(); cls.log_path = os.path.join(cls.tmp, "proxy.log"); cls.log_fh = open(cls.log_path, "wb")
        env = dict(os.environ)
        env.update({"PORT": str(cls.proxy_port), "HOST": "127.0.0.1", "MUSE_PROXY_PROVIDER": "echo", "MUSE_PROXY_KEY_FILE": cls.key_file, "MUSE_BIN": "/bin/echo", "OPENCODE_BIN": cls.fail_backend, "TEST_PROVIDER_API_KEY": PROVIDER_SECRET, "PROXY_PROVIDERS_FILE": cls.providers_file, "PROXY_COMPRESS_URL": f"http://127.0.0.1:{cls.compress_port}/compress"})
        env.pop("PROXY_ECONOMY_LEVEL", None)
        for k in list(env):
            if k.startswith(("OPENROUTER_", "OLLAMA_", "LMSTUDIO_")): env.pop(k, None)
        cls.proc = subprocess.Popen([sys.executable, "proxy.py"], cwd=str(ROOT), env=env, stdout=cls.log_fh, stderr=cls.log_fh)
        deadline = time.time() + 60; cls.proxy_key = ""
        while time.time() < deadline:
            if os.path.isfile(cls.key_file):
                with open(cls.key_file) as fh: cls.proxy_key = fh.read().strip()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cls.proxy_port}/health", timeout=2) as r:
                    if r.status == 200 and cls.proxy_key: break
            except Exception: pass
            time.sleep(0.3)
        else: raise RuntimeError(f"proxy de teste nao subiu; log em {cls.log_path}")
    @classmethod
    def tearDownClass(cls):
        try: cls.proc.terminate(); cls.proc.wait(timeout=10)
        except Exception: cls.proc.kill()
        try: cls.log_fh.close()
        except Exception: pass
        cls.provider.shutdown(); cls.compress.shutdown()
    def request(self, method, path, data=None, key=None, headers_extra=None):
        headers = {"Content-Type": "application/json"}
        if key: headers["Authorization"] = "Bearer " + key
        for hk, hv in (headers_extra or {}).items(): headers[hk] = hv
        req = urllib.request.Request(f"http://127.0.0.1:{self.proxy_port}{path}", data=(json.dumps(data).encode() if data is not None else None), headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r: return r.status, dict(r.headers), r.read().decode()
        except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
    def test_models_requires_proxy_key(self):
        self.assertEqual(self.request("GET", "/v1/models")[0], 401)
        self.assertEqual(self.request("GET", "/v1/models", key="wrong")[0], 401)
    def test_models_merge_prefix_cache_and_refresh(self):
        with self.provider.lock: self.provider.auth_models_calls = 0
        st, _h, body = self.request("GET", "/v1/models?refresh=1", key=self.proxy_key); self.assertEqual(st, 200)
        data = json.loads(body)["data"]
        ids = [m["id"] for m in data]
        self.assertIn("acme/model-1", ids); self.assertIn("acme/model-2", ids); self.assertIn("acme/static-1", ids); self.assertIn("muse-ember-1.1", ids)
        owners = {m["id"]: m.get("owned_by") for m in data}
        self.assertEqual(owners.get("acme/model-1"), "acme")
        self.assertEqual(owners.get("acme/static-1"), "acme")
        self.assertEqual(owners.get("muse-ember-1.1"), "muse")
        self.assertTrue(all(owners[i] == "opencode" for i in ids if i.startswith("opencode/")))
        self.assertEqual(owners.get("claude"), "claude")
        groups = [owners[i] for i in ids]
        blocks = []
        for g in groups:
            if not blocks or blocks[-1] != g: blocks.append(g)
        self.assertEqual(len(blocks), len(set(blocks)), f"provedores misturados: {blocks}")
        self.assertNotIn(PROVIDER_SECRET, body); self.assertNotIn(self.proxy_key, body)
        with self.provider.lock: first = self.provider.auth_models_calls
        self.assertEqual(first, 1)
        st, _h, _b = self.request("GET", "/v1/models", key=self.proxy_key); self.assertEqual(st, 200)
        with self.provider.lock: self.assertEqual(self.provider.auth_models_calls, first)
        self.request("GET", "/v1/models?refresh=1", key=self.proxy_key)
        with self.provider.lock: self.assertEqual(self.provider.auth_models_calls, first + 1)
    def test_chat_passthrough_tools_usage_and_saved_header(self):
        payload = {"model": "acme/model-1", "messages": [{"role": "user", "content": "lookup please"}], "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}], "temperature": 0.2, "max_tokens": 33}
        st, headers, body = self.request("POST", "/v1/chat/completions", payload, key=self.proxy_key); self.assertEqual(st, 200, body)
        data = json.loads(body); self.assertEqual(data["model"], "acme/model-1"); self.assertEqual(data["usage"], {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})
        self.assertEqual(data["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "lookup")
        self.assertEqual(headers.get("X-Proxy-Tokens-Saved"), "900")
        with self.provider.lock: last = dict(self.provider.last_chat)
        self.assertEqual(last["model"], "model-1"); self.assertTrue(last["auth_present"]); self.assertEqual(last["temperature"], 0.2); self.assertEqual(last["max_tokens"], 33); self.assertEqual(last["tools"][0]["function"]["name"], "lookup")
    def test_chat_stream_forwards_chunks(self):
        payload = {"model": "acme/model-1", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        st, headers, body = self.request("POST", "/v1/chat/completions", payload, key=self.proxy_key); self.assertEqual(st, 200, body)
        self.assertIn("text/event-stream", headers.get("Content-Type", "")); self.assertIn('"model": "acme/model-1"', body); self.assertIn("hel", body); self.assertEqual(body.count("[DONE]"), 1)
    def test_fetch_provider_action_refreshes_one_provider(self):
        with self.provider.lock: self.provider.auth_models_calls = 0
        st, _h, body = self.request("POST", "/v1/providers", {"action": "fetch", "provider": {"name": "acme"}}, key=self.proxy_key)
        self.assertEqual(st, 200, body)
        summary = json.loads(body)["provider"]
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["count"], 3)
        self.assertIn("acme/model-1", summary["models"])
        self.assertIn("acme/static-1", summary["models"])
        with self.provider.lock: first = self.provider.auth_models_calls
        self.assertEqual(first, 1)
        self.request("GET", "/v1/models", key=self.proxy_key)
        with self.provider.lock: self.assertEqual(self.provider.auth_models_calls, first)
        st, _h, _b = self.request("POST", "/v1/providers", {"action": "fetch", "provider": {"name": "inexistente"}}, key=self.proxy_key)
        self.assertEqual(st, 404)
        st, _h, _b = self.request("POST", "/v1/providers", {"action": "fetch", "provider": {"name": "acme"}})
        self.assertEqual(st, 401)
    def test_provider_errors_keep_status(self):
        for model, expected in [("acme/err401", 401), ("acme/err429", 429)]:
            with self.subTest(model=model):
                st, _h, _b = self.request("POST", "/v1/chat/completions", {"model": model, "messages": [{"role": "user", "content": "hi"}]}, key=self.proxy_key); self.assertEqual(st, expected)
    def test_openai_cli_stream_error_is_not_200_sse(self):
        st, headers, body = self.request("POST", "/v1/chat/completions", {"model": "opencode/opencode/big-pickle", "stream": True, "messages": [{"role": "user", "content": "oi"}]}, key=self.proxy_key)
        self.assertEqual(st, 502, body)
        self.assertNotIn("text/event-stream", headers.get("Content-Type", ""))
        self.assertIn("opencode falhou: Update OpenCode", body)
        self.assertFalse(body.lstrip().startswith("data:"))
    def test_anthropic_stream_error_is_not_200_sse(self):
        st, headers, body = self.request("POST", "/v1/messages", {"model": "opencode/opencode/big-pickle", "max_tokens": 10, "stream": True, "messages": [{"role": "user", "content": "oi"}]}, key=self.proxy_key)
        self.assertEqual(st, 502, body)
        self.assertNotIn("text/event-stream", headers.get("Content-Type", ""))
        self.assertIn('"type": "error"', body)
        self.assertIn("opencode falhou: Update OpenCode", body)
    def test_compat_stream_error_keeps_status(self):
        st, _h, _b = self.request("POST", "/v1/chat/completions", {"model": "acme/err401", "stream": True, "messages": [{"role": "user", "content": "hi"}]}, key=self.proxy_key)
        self.assertEqual(st, 401)
    def test_anthropic_compat_rejected_in_phase_one(self):
        st, _h, body = self.request("POST", "/v1/messages", {"model": "acme/model-1", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}, key=self.proxy_key); self.assertEqual(st, 501, body)
    def test_settings_write_mode_roundtrip_and_bad_value(self):
        st, _h, body = self.request("POST", "/v1/settings", {"write_mode": "readonly"}, key=self.proxy_key); self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["write_mode"], "readonly")
        st, _h, body = self.request("GET", "/v1/settings"); self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["write_mode"], "readonly")
        st, _h, body = self.request("POST", "/v1/settings", {"write_mode": "workspace"}, key=self.proxy_key); self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["allow_write"], True)
        st, _h, _b = self.request("POST", "/v1/settings", {"write_mode": "banana"}, key=self.proxy_key); self.assertEqual(st, 400)
    def test_chat_muse_echo_receives_workspace_and_mode(self):
        payload = {"model": "muse-ember-1.1", "messages": [{"role": "user", "content": "oi"}]}
        st, _h, body = self.request("POST", "/v1/chat/completions", payload, key=self.proxy_key)
        self.assertEqual(st, 200, body); self.assertNotIn("--disable-write", body); self.assertIn("--workspace", body)
        st, _h, body = self.request("POST", "/v1/chat/completions", payload, key=self.proxy_key, headers_extra={"X-Proxy-Write": "readonly", "X-Proxy-Workspace": self.tmp})
        self.assertEqual(st, 200, body); self.assertIn("--disable-write", body); self.assertIn(self.tmp, body)
        st, _h, body = self.request("POST", "/v1/chat/completions", payload, key=self.proxy_key, headers_extra={"X-Proxy-Workspace": "/nonexistent-cli-proxy-xyz"})
        self.assertEqual(st, 400, body)
    def test_no_provider_secret_in_proxy_log(self):
        self.log_fh.flush(); text = Path(self.log_path).read_text(errors="ignore"); self.assertNotIn(PROVIDER_SECRET, text); self.assertNotIn(self.proxy_key, text)

class RegistryUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cli-proxy-registry-test-")
        self.providers_file = os.path.join(self.tmp, "providers.json")
        Path(self.providers_file).write_text(json.dumps({"providers": [{
            "name": "acme", "base_url": "http://127.0.0.1:9/v1",
            "key_env": "TEST_PROVIDER_API_KEY", "timeout": 5}]}), encoding="utf-8")
        self.old_file = proxy_mod.PROVIDERS_FILE
        self.old_key = os.environ.get("TEST_PROVIDER_API_KEY")
        proxy_mod.PROVIDERS_FILE = self.providers_file
        os.environ["TEST_PROVIDER_API_KEY"] = PROVIDER_SECRET
        with proxy_mod._PROVIDER_MODELS_LOCK: proxy_mod._PROVIDER_MODELS_CACHE.clear()
        proxy_mod._refresh_provider_registry(force=True)
    def tearDown(self):
        proxy_mod.PROVIDERS_FILE = self.old_file
        if self.old_key is None: os.environ.pop("TEST_PROVIDER_API_KEY", None)
        else: os.environ["TEST_PROVIDER_API_KEY"] = self.old_key
        with proxy_mod._PROVIDER_MODELS_LOCK: proxy_mod._PROVIDER_MODELS_CACHE.clear()
        proxy_mod._refresh_provider_registry(force=True)
    def test_registered_route_splits_only_first_segment(self):
        backend, label, arg = proxy_mod.route("acme/vendor/model-1")
        self.assertEqual(backend, "openai_compat"); self.assertEqual(label, "acme/vendor/model-1"); self.assertEqual(arg, ("acme", "vendor/model-1"))
    def test_unconfigured_key_keeps_opencode_fallback(self):
        os.environ.pop("TEST_PROVIDER_API_KEY", None)
        try: self.assertEqual(proxy_mod.route("acme/vendor/model-1")[0], "opencode")
        finally: os.environ["TEST_PROVIDER_API_KEY"] = PROVIDER_SECRET
    def test_fetch_provider_function_refreshes(self):
        name = "acme"; calls = {"n": 0}; old_urlopen = proxy_mod.urllib.request.urlopen
        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"data": [{"id": "m1"}]}).encode()
        def fake_urlopen(req, timeout=None):
            calls["n"] += 1; return Resp()
        proxy_mod.urllib.request.urlopen = fake_urlopen
        with proxy_mod._PROVIDER_MODELS_LOCK: proxy_mod._PROVIDER_MODELS_CACHE.pop(name, None)
        try:
            summary = proxy_mod.fetch_provider(name)
            self.assertTrue(summary["ok"]); self.assertEqual(summary["count"], 1); self.assertEqual(summary["models"], ["acme/m1"])
            summary = proxy_mod.fetch_provider(name)
            self.assertTrue(summary["ok"]); self.assertEqual(calls["n"], 2)
            with self.assertRaises(KeyError):
                proxy_mod.fetch_provider("inexistente")
        finally: proxy_mod.urllib.request.urlopen = old_urlopen
    def test_cli_version_strips_ansi(self):
        script = Path(self.tmp) / "fake-opencode"
        script.write_text("#!/bin/sh\nprintf '\\033[31mopencode v1.2.3\\033[0m\\n'\n", encoding="utf-8")
        os.chmod(script, 0o755)
        self.assertEqual(proxy_mod.cli_version("opencode", str(script)), "opencode v1.2.3")
        self.assertEqual(proxy_mod.cli_version("opencode", str(script)), "opencode v1.2.3")
    def test_model_provider_group_and_contiguous_blocks(self):
        self.assertEqual(proxy_mod.model_provider_group("muse-ember-1.1"), "muse")
        self.assertEqual(proxy_mod.model_provider_group("antigravity/flash"), "antigravity")
        self.assertEqual(proxy_mod.model_provider_group("opencode/opencode/big-pickle"), "opencode")
        self.assertEqual(proxy_mod.model_provider_group("codex"), "codex")
        self.assertEqual(proxy_mod.model_provider_group("claude-opus-4"), "claude")
        self.assertEqual(proxy_mod.model_provider_group("acme/vendor/model-1"), "acme")
        self.assertEqual(proxy_mod.model_provider_group("desconhecido"), "muse")
        grouped = proxy_mod.grouped_model_ids([
            "opencode/opencode/big-pickle", "muse-ember-1.1", "acme/model-1",
            "claude", "muse-spark-1.2", "acme/model-2", "codex"])
        self.assertEqual(grouped, [
            "muse-ember-1.1", "muse-spark-1.2", "opencode/opencode/big-pickle",
            "codex", "claude", "acme/model-1", "acme/model-2"])
    def test_fetch_cache_and_refresh_unit(self):
        name = "acme"; calls = {"n": 0}; old_urlopen = proxy_mod.urllib.request.urlopen
        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"data": [{"id": "m1"}]}).encode()
        def fake_urlopen(req, timeout=None):
            calls["n"] += 1; return Resp()
        proxy_mod.urllib.request.urlopen = fake_urlopen
        try:
            self.assertEqual(proxy_mod.fetch_provider_models(name), ["m1"]); self.assertEqual(proxy_mod.fetch_provider_models(name), ["m1"]); self.assertEqual(calls["n"], 1)
            self.assertEqual(proxy_mod.fetch_provider_models(name, refresh=True), ["m1"]); self.assertEqual(calls["n"], 2)
        finally: proxy_mod.urllib.request.urlopen = old_urlopen

class WriteModeUnitTests(unittest.TestCase):
    def setUp(self):
        self.old_mode = proxy_mod.WRITE_MODE
        self.old_agent = proxy_mod.OPENCODE_AGENT
        proxy_mod.WRITE_MODE = "workspace"
        proxy_mod.OPENCODE_AGENT = None
        self.tmp = tempfile.mkdtemp(prefix="cli-proxy-writemode-test-")
    def tearDown(self):
        proxy_mod.WRITE_MODE = self.old_mode
        proxy_mod.OPENCODE_AGENT = self.old_agent
        shutil.rmtree(self.tmp, ignore_errors=True)
    def test_muse_args_workspace_allows_write_and_shell(self):
        args = proxy_mod.muse_args("muse-ember-1.1", "/tmp/p.txt", jsonl=False)
        self.assertNotIn("--disable-write", args); self.assertNotIn("--disable-shell", args)
        self.assertIn("--disable-web-tools", args)
        self.assertEqual(args[args.index("--workspace") + 1], proxy_mod.WORKSPACE)
    def test_muse_args_readonly_keeps_disables(self):
        args = proxy_mod.muse_args("muse-ember-1.1", "/tmp/p.txt", jsonl=False, write_mode="readonly")
        self.assertIn("--disable-write", args); self.assertIn("--disable-shell", args)
    def test_muse_args_explicit_workspace(self):
        args = proxy_mod.muse_args("muse-ember-1.1", "/tmp/p.txt", jsonl=False, workspace=self.tmp)
        self.assertEqual(args[args.index("--workspace") + 1], self.tmp)
    def test_codex_args_sandbox_per_mode(self):
        self.assertIn("workspace-write", proxy_mod.codex_args(None, "oi", write_mode="workspace"))
        self.assertIn("read-only", proxy_mod.codex_args(None, "oi", write_mode="readonly"))
    def test_claude_args_permission_mode_per_mode(self):
        self.assertIn("acceptEdits", proxy_mod.claude_args(None, "oi", write_mode="workspace"))
        self.assertIn("dontAsk", proxy_mod.claude_args(None, "oi", write_mode="readonly"))
    def test_opencode_args_agent_and_auto(self):
        ws = proxy_mod.opencode_args(None, "oi", write_mode="workspace")
        self.assertIn("build", ws); self.assertIn("--auto", ws)
        ro = proxy_mod.opencode_args(None, "oi", write_mode="readonly")
        self.assertIn("plan", ro); self.assertNotIn("--auto", ro)
    def test_resolve_workspace_priority_and_bad_explicit(self):
        self.assertEqual(proxy_mod.resolve_workspace({"X-Proxy-Workspace": self.tmp}), os.path.normpath(self.tmp))
        self.assertEqual(proxy_mod.resolve_workspace(None, {"cwd": self.tmp}), os.path.normpath(self.tmp))
        msgs = [{"role": "system", "content": f"cwd: {self.tmp}\nresponda"}]
        self.assertEqual(proxy_mod.resolve_workspace(None, None, msgs), os.path.normpath(self.tmp))
        with self.assertRaises(proxy_mod.MuseError) as cm:
            proxy_mod.resolve_workspace({"X-Proxy-Workspace": "/nonexistent-cli-proxy-xyz"})
        self.assertEqual(cm.exception.status, 400)
    def test_resolve_write_mode_header_and_settings(self):
        proxy_mod.WRITE_MODE = "readonly"
        self.assertEqual(proxy_mod.resolve_write_mode({"X-Proxy-Write": "workspace"}), "workspace")
        self.assertEqual(proxy_mod.resolve_write_mode({}), "readonly")
        self.assertIsNone(proxy_mod._normalize_write_mode("banana"))
        snap = proxy_mod.settings_snapshot()
        self.assertEqual(snap["write_mode"], "readonly"); self.assertFalse(snap["allow_write"])
        self.assertEqual(snap["workspace"], proxy_mod.WORKSPACE)

if __name__ == "__main__": unittest.main()
