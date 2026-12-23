# -*- coding: utf-8 -*-
"""服务端异常算力过滤测试：拦截 uint64 下溢等误报值，不污染 samples / daily_hashrate / 告警。"""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_PY = os.path.join(ROOT, "server", "server.py")


def _load_server(tmpdir):
    os.environ["DATA_DIR"] = tmpdir
    spec = importlib.util.spec_from_file_location("srv_ths_test", SERVER_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestServerThsFilter(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="minrigs_ths_", ignore_cleanup_errors=True)
        self.srv = _load_server(self._td.name)
        self.srv.init_db()
        # Seed a valid rig with an existing token
        c = self.srv.db()
        c.execute(
            "INSERT INTO rigs(name, token, first_seen, last_seen, status) VALUES(?,?,?,?,?)",
            ("rig_a", "tok_a", time.time(), time.time(), "online"),
        )
        c.commit()

    def tearDown(self):
        try:
            conn = getattr(self.srv._conn_local, "c", None)
            if conn is not None:
                conn.close()
                self.srv._conn_local.c = None
        except Exception:
            pass
        self._td.cleanup()

    def test_sanitize_and_handle_report_ignore_underflow(self):
        self.assertEqual(self.srv._clean_ths(18446561.7, self.srv.MAX_RIG_THS), 0.0)
        self.assertEqual(self.srv._clean_ths(-10.0, self.srv.MAX_RIG_THS), 0.0)
        self.assertEqual(self.srv._clean_ths(float("nan"), self.srv.MAX_RIG_THS), 0.0)
        self.assertEqual(self.srv._clean_ths(295.4, self.srv.MAX_RIG_THS), 295.4)
        self.assertTrue(self.srv._is_bad_ths(18446561.7, self.srv.MAX_RIG_THS))
        self.assertFalse(self.srv._is_bad_ths(295.4, self.srv.MAX_RIG_THS))

        # 1) Good report inserts into samples
        res1 = self.srv.handle_report({
            "name": "rig_a",
            "token": "tok_a",
            "gpus": [{"index": 0, "model": "RTX 5060 Ti", "temp": 60, "power": 135, "ths": 98.5}],
            "miners": [{"type": "wildrig", "alive": True, "ths": 98.5, "gpu_rates": [98.5]}],
        })
        self.assertTrue(res1["ok"])

        # 2) Glitched uint64 underflow report updates last_seen/power/temp, but does NOT pollute samples
        res2 = self.srv.handle_report({
            "name": "rig_a",
            "token": "tok_a",
            "gpus": [{"index": 0, "model": "RTX 5060 Ti", "temp": 61, "power": 136, "ths": 18446561.7}],
            "miners": [{"type": "wildrig", "alive": True, "ths": 18446561.7, "gpu_rates": [18446561.7]}],
        })
        self.assertTrue(res2["ok"])

        c = self.srv.db()
        rows = c.execute("SELECT ths FROM samples WHERE rig='rig_a'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["ths"], 98.5, places=3)

        # 3) Legacy corrupt row directly in DB must be ignored by rollup/daily/avg/history
        c.execute(
            "INSERT INTO samples(rig,ts,ths,power,temp,fan,accepted,rejected,uptime,pool) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("rig_a", time.time(), 18446561.7, 360.0, 62.0, 40.0, 0, 0, 11, "pool"),
        )
        c.commit()
        self.assertAlmostEqual(self.srv.rig_avg_ths("rig_a", 3600), 98.5, places=3)
        self.srv.rollup_daily_hashrate(c)
        dh = c.execute("SELECT ths FROM daily_hashrate WHERE rig='rig_a'").fetchone()
        self.assertAlmostEqual(dh["ths"], 98.5, places=3)
        hist = self.srv.history_payload("rig_a", 1)
        self.assertEqual([x["ths"] for x in hist["samples"]], [98.5])


if __name__ == "__main__":
    unittest.main()
