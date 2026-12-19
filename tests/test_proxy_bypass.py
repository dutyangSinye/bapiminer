# -*- coding: utf-8 -*-
"""矿机端代理绕过与回退单测（纯离线）。

验证 _open() 的「直连优先 + 仅网络失败且存在代理时回退」策略：
  1. 公网中控 URL 在开启系统代理时优先直连（不经 urlopen/系统代理，避免 502）
  2. 直连收到服务端 HTTPError（如 401/403）直接上抛，不经代理重试
  3. 公网 URL 直连网络失败且存在系统代理时，自动回退走系统代理（含 POST body）
  4. 直连与代理均失败时，保留原始直连异常（不被代理的 502 掩盖）
  5. 无系统代理时直连失败直接抛错，不额外调 urlopen
  6. 本机/局域网 URL 永远不回退代理
"""
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import miner_client as mc  # noqa: E402


class _FakeResp:
    def __init__(self, body=b'{"ok": true}'):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ProxyBypassTests(unittest.TestCase):
    def test_public_url_prefers_direct_when_proxy_enabled(self):
        with patch.object(mc._opener_direct, "open", return_value=_FakeResp(b'{"ok":true}')) as m_dir, \
             patch.object(urllib.request, "urlopen", side_effect=AssertionError("should not use proxy")) as m_proxy, \
             patch.object(urllib.request, "getproxies", return_value={"http": "http://127.0.0.1:7890"}):
            res = mc.http_json("http://bapimine.click:8099/api/health")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(m_dir.call_count, 1)
        self.assertEqual(m_proxy.call_count, 0)

    def test_http_error_does_not_fallback_to_proxy(self):
        err401 = urllib.error.HTTPError(
            "http://bapimine.click:8099/api/report", 401, "Unauthorized", {}, io.BytesIO(b"{}")
        )
        with patch.object(mc._opener_direct, "open", side_effect=err401), \
             patch.object(urllib.request, "urlopen", side_effect=AssertionError("must not retry 401 via proxy")), \
             patch.object(urllib.request, "getproxies", return_value={"http": "http://127.0.0.1:7890"}):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                mc.http_json("http://bapimine.click:8099/api/report", method="POST", payload={"name": "r1"})
        self.assertEqual(ctx.exception.code, 401)

    def test_direct_network_error_falls_back_to_proxy_with_post_body(self):
        seen = {}

        def fake_proxy(req, timeout=10):
            seen["url"] = req.full_url
            seen["data"] = req.data
            return _FakeResp(b'{"ok":true,"via":"proxy"}')

        with patch.object(mc._opener_direct, "open", side_effect=urllib.error.URLError("network unreachable")), \
             patch.object(urllib.request, "urlopen", side_effect=fake_proxy) as m_proxy, \
             patch.object(urllib.request, "getproxies", return_value={"http": "http://127.0.0.1:7890"}):
            res = mc.http_json("http://bapimine.click:8099/api/report", method="POST", payload={"name": "rig1"})
        self.assertEqual(res, {"ok": True, "via": "proxy"})
        self.assertEqual(m_proxy.call_count, 1)
        self.assertEqual(json.loads(seen["data"].decode("utf-8")), {"name": "rig1"})

    def test_both_direct_and_proxy_fail_raises_direct_error(self):
        direct_err = urllib.error.URLError("direct timeout")
        proxy_502 = urllib.error.HTTPError(
            "http://bapimine.click:8099/api/health", 502, "Bad Gateway", {}, io.BytesIO(b"")
        )
        with patch.object(mc._opener_direct, "open", side_effect=direct_err), \
             patch.object(urllib.request, "urlopen", side_effect=proxy_502), \
             patch.object(urllib.request, "getproxies", return_value={"http": "http://127.0.0.1:7890"}):
            with self.assertRaises(urllib.error.URLError) as ctx:
                mc.http_json("http://bapimine.click:8099/api/health")
        self.assertIs(ctx.exception, direct_err)

    def test_no_proxy_configured_does_not_call_urlopen(self):
        direct_err = urllib.error.URLError("offline")
        with patch.object(mc._opener_direct, "open", side_effect=direct_err), \
             patch.object(urllib.request, "urlopen", side_effect=AssertionError("no proxy configured")), \
             patch.object(urllib.request, "getproxies", return_value={}):
            with self.assertRaises(urllib.error.URLError) as ctx:
                mc.http_json("http://bapimine.click:8099/api/health")
        self.assertIs(ctx.exception, direct_err)

    def test_local_url_never_falls_back_to_proxy(self):
        for url in ("http://127.0.0.1:21550/api", "http://192.168.1.10:8099/api/health"):
            with patch.object(mc._opener_direct, "open", side_effect=urllib.error.URLError("refused")), \
                 patch.object(urllib.request, "urlopen", side_effect=AssertionError("local must not use proxy")), \
                 patch.object(urllib.request, "getproxies", return_value={"http": "http://127.0.0.1:7890"}):
                with self.assertRaises(urllib.error.URLError):
                    mc.http_json(url)

    def test_migrate_server_to_https_success(self):
        cfg = {"server": "http://bapimine.click:8099", "token": "rig-1"}
        with patch.object(mc, "http_json", return_value={"ok": True}) as m_http, \
             patch.object(mc, "save_config", return_value=True) as m_save:
            self.assertTrue(mc.migrate_server_to_https(cfg))
        self.assertEqual(cfg["server"], "https://bapimine.click")
        m_http.assert_called_once_with("https://bapimine.click/api/health", timeout=3.0)
        m_save.assert_called_once_with(cfg)

    def test_migrate_server_to_https_keeps_legacy_on_failure(self):
        cfg = {"server": "http://bapimine.click:8099", "token": "rig-1"}
        with patch.object(mc, "http_json", side_effect=urllib.error.URLError("tls fail")), \
             patch.object(mc, "save_config") as m_save:
            self.assertFalse(mc.migrate_server_to_https(cfg))
        self.assertEqual(cfg["server"], "http://bapimine.click:8099")
        m_save.assert_not_called()

    def test_migrate_server_to_https_skips_non_legacy(self):
        for srv in ("https://bapimine.click", "https://custom.local:9000"):
            cfg = {"server": srv}
            with patch.object(mc, "http_json", side_effect=AssertionError("should not probe")):
                self.assertFalse(mc.migrate_server_to_https(cfg))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ProxyBypassTests)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
