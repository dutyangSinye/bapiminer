#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BaPiMiner 离线回归测试统一入口。

用法：
    python -B tests/run_tests.py              # 运行全部纯离线核心回归测试
    python -B tests/run_tests.py --all        # 包含需要桌面/WebView 环境的冒烟测试
    python -B tests/run_tests.py -k signing   # 按关键字筛选运行
"""
import argparse
import os
import subprocess
import sys
import time

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)

# 需要桌面 GUI / WebView / 已运行的外部服务 / 实体 EXE 或外网的测试，默认跳过，传 --all 才跑
EXTERNAL_ENV_TESTS = {
    "test_webview_smoke.py",
    "test_webview_smoke3.py",
    "test_webview_smoke4.py",
    "test_silent_launch.py",
    "test_update_bat_silent.py",
    "test_dashboard_change_pwd.py",   # 需要预启动的中控服务 (MU_BASE)
    "test_root_route_split.py",       # 需要预启动的预览服务 (PREVIEW_BASE)
    "test_dup_instance_fix.py",       # 需要真实打包的 D:\mine\BaPiMiner.exe
    "test_keepalive_body_drain.py",   # 调用 /api/kernel/check 依赖外网 GitHub API
}


def discover_tests(include_all=False, keyword=""):
    files = []
    for fn in sorted(os.listdir(TESTS_DIR)):
        if not (fn.startswith("test_") and fn.endswith(".py")):
            continue
        if not include_all and fn in EXTERNAL_ENV_TESTS:
            continue
        if keyword and keyword.lower() not in fn.lower():
            continue
        files.append(fn)
    return files


def main():
    ap = argparse.ArgumentParser(description="BaPiMiner 离线回归测试运行器")
    ap.add_argument("--all", action="store_true", help="包含需要桌面 GUI / WebView 的测试")
    ap.add_argument("-k", "--keyword", default="", help="只运行文件名包含关键字的测试")
    ap.add_argument("--timeout", type=int, default=60, help="单个测试超时秒数（默认 60）")
    args = ap.parse_args()

    tests = discover_tests(include_all=args.all, keyword=args.keyword)
    if not tests:
        print("未匹配到任何测试文件。")
        return 1

    print(f"== BaPiMiner Test Runner ({len(tests)} files) ==\n")
    passed, failed = [], []
    t_total = time.time()

    for fn in tests:
        fp = os.path.join(TESTS_DIR, fn)
        t0 = time.time()
        try:
            r = subprocess.run(
                [sys.executable, "-B", fp],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=args.timeout,
            )
            dt = time.time() - t0
            if r.returncode == 0:
                passed.append(fn)
                print(f"  PASS  {fn:36s} ({dt:.2f}s)")
            else:
                failed.append((fn, f"rc={r.returncode}", (r.stdout + "\n" + r.stderr).strip()))
                print(f"  FAIL  {fn:36s} ({dt:.2f}s) rc={r.returncode}")
        except subprocess.TimeoutExpired:
            dt = time.time() - t0
            failed.append((fn, "TIMEOUT", f"超过 {args.timeout}s 未结束"))
            print(f"  FAIL  {fn:36s} ({dt:.2f}s) TIMEOUT")

    print(f"\n== Summary: {len(passed)} passed, {len(failed)} failed ({time.time() - t_total:.2f}s) ==")
    if failed:
        print("\n--- Failure Details ---")
        for fn, reason, out in failed:
            print(f"\n[{fn}] ({reason})")
            tail = "\n".join(out.splitlines()[-25:])
            print(tail)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
