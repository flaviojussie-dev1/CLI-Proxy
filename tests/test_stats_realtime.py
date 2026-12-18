"""Graficos/tempo real: series de stats_snapshot, GET /v1/stats e SSE /v1/events."""
import json, os, socket, subprocess, sys, tempfile, time, unittest, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("OPENCODE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_BIN", "/bin/echo")
os.environ.setdefault("MUSE_PROXY_KEY_FILE", "/tmp/cli-proxy-test-api-key")
sys.path.insert(0, str(ROOT))
import proxy as proxy_mod


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StatsSnapshotUnitTests(unittest.TestCase):
    def setUp(self):
        with proxy_mod._stats_lock:
            proxy_mod._stats.clear()
        with proxy_mod._stats_changed:
            proxy_mod._stats_version = 0

    def test_series_split_success_failure_and_latency(self):
        proxy_mod.record_stat(True, "muse-x", "aaaa", "bbbb", backend="muse", duration_ms=100, saved=8)
        proxy_mod.record_stat(False, "muse-x", "aaaa", "", backend="muse", duration_ms=300)
        s = proxy_mod.stats_snapshot()
        self.assertEqual(s["version"], 2)
        self.assertEqual(len(s["hourly"]), 24)
        self.assertEqual(len(s["minutely"]), 60)
        self.assertEqual(s["hourly"][-1], 2)
        self.assertEqual(s["hourly_failures"][-1], 1)
        self.assertEqual(s["minutely"][-1], 2)
        self.assertEqual(s["minutely_failures"][-1], 1)
        self.assertEqual(s["hourly_detail"][-1]["tokens"], s["tokens_today"])
        self.assertEqual(s["requests_last_hour"], 2)
        self.assertEqual(s["failures_last_hour"], 1)
        self.assertEqual(s["avg_ms_today"], 200)
        self.assertEqual(s["by_backend"]["muse"]["failures"], 1)
        self.assertEqual(len(s["hourly_labels"]), 24)
        self.assertEqual(len(s["minutely_labels"]), 60)
        self.assertEqual(len(s["minutely_detail"]), 60)
        self.assertEqual(s["minutely_detail"][-1]["requests"], 2)
        import time as _t
        self.assertEqual(s["hourly_labels"][-1],
                         _t.strftime("%H:00", _t.localtime(_t.time() - 3600)))
        self.assertRegex(s["minutely_labels"][-1], r"^\d{2}:\d{2}$")

    def test_p95_is_not_max_on_20_samples(self):
        for ms in range(1, 21):
            proxy_mod.record_stat(True, "m", "a", "b", duration_ms=ms)
        s = proxy_mod.stats_snapshot()
        self.assertEqual(s["p95_ms_today"], 19)
        self.assertEqual(s["avg_ms_today"], 10)

    def test_empty_snapshot_is_zeroed(self):
        s = proxy_mod.stats_snapshot()
        self.assertEqual(s["requests_today"], 0)
        self.assertEqual(max(s["hourly"]), 0)
        self.assertEqual(s["avg_ms_today"], 0)


class StatsHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cli-proxy-stats-test-")
        cls.key_file = os.path.join(cls.tmp, "api-key")
        cls.proxy_port = _free_port()
        cls.log_path = os.path.join(cls.tmp, "proxy.log")
        cls.log_fh = open(cls.log_path, "wb")
        env = dict(os.environ)
        env.update({"PORT": str(cls.proxy_port), "HOST": "127.0.0.1",
                    "MUSE_PROXY_PROVIDER": "echo", "MUSE_PROXY_KEY_FILE": cls.key_file,
                    "MUSE_BIN": "/bin/echo", "PROXY_PROVIDERS_FILE": os.path.join(cls.tmp, "providers.json")})
        cls.proc = subprocess.Popen([sys.executable, "proxy.py"], cwd=str(ROOT), env=env,
                                    stdout=cls.log_fh, stderr=cls.log_fh)
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cls.proxy_port}/health", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError(f"proxy de teste nao subiu; log em {cls.log_path}")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.proc.terminate(); cls.proc.wait(timeout=10)
        except Exception:
            cls.proc.kill()
        cls.log_fh.close()

    def get_json(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.proxy_port}{path}", timeout=5) as r:
            return r.status, json.loads(r.read().decode())

    def test_stats_endpoint_shape(self):
        status, s = self.get_json("/v1/stats")
        self.assertEqual(status, 200)
        for key in ("hourly", "hourly_failures", "hourly_detail", "minutely",
                    "minutely_failures", "avg_ms_today", "p95_ms_today", "version"):
            self.assertIn(key, s)
        self.assertEqual(len(s["minutely"]), 60)

    def test_events_sends_snapshot_then_update_after_request(self):
        key = Path(self.key_file).read_text().strip()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy_port}/v1/events",
            headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            first = b""
            while b"\n\n" not in first:
                chunk = resp.read1() if hasattr(resp, "read1") else resp.read(1)
                if not chunk:
                    break
                first += chunk
            self.assertIn(b"event: stats", first)
            v0 = json.loads(first.split(b"data: ", 1)[1].split(b"\n")[0])["version"]
            # nova requisicao deve gerar um novo evento SSE
            chat = urllib.request.Request(
                f"http://127.0.0.1:{self.proxy_port}/v1/chat/completions",
                data=json.dumps({"model": "muse-ember-1.1",
                                 "messages": [{"role": "user", "content": "oi"}]}).encode(),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + key}, method="POST")
            with urllib.request.urlopen(chat, timeout=30) as r:
                self.assertEqual(r.status, 200)
            second = b""
            deadline = time.time() + 10
            while time.time() < deadline and b"\n\n" not in second:
                chunk = resp.read1() if hasattr(resp, "read1") else resp.read(1)
                if not chunk:
                    break
                second += chunk
            self.assertIn(b"data: ", second)
            v1 = json.loads(second.split(b"data: ", 1)[1].split(b"\n")[0])["version"]
            self.assertGreater(v1, v0)

    def test_events_ticks_without_new_request(self):
        # Sem requisicao nova, um segundo evento tem de chegar (tick ~5s)
        # para as janelas rolantes andarem enquanto o proxy esta ocioso.
        key = Path(self.key_file).read_text().strip()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.proxy_port}/v1/events",
            headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=10) as resp:
            def read_event(deadline_s):
                buf = b""
                deadline = time.time() + deadline_s
                while time.time() < deadline and b"\n\n" not in buf:
                    chunk = resp.read1() if hasattr(resp, "read1") else resp.read(1)
                    if not chunk:
                        break
                    buf += chunk
                return buf
            first = read_event(5)
            self.assertIn(b"event: stats", first)
            now0 = json.loads(first.split(b"data: ", 1)[1].split(b"\n")[0])["now"]
            second = read_event(9)
            self.assertIn(b"data: ", second)
            now1 = json.loads(second.split(b"data: ", 1)[1].split(b"\n")[0])["now"]
            self.assertGreater(now1, now0)

    def test_home_page_is_live_without_meta_refresh(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.proxy_port}/", timeout=5) as r:
            page = r.read().decode()
        self.assertNotIn('http-equiv="refresh"', page)
        self.assertIn('EventSource("/v1/events")', page)
        self.assertIn('id="chart60"', page)


if __name__ == "__main__":
    unittest.main()
