# -*- coding: utf-8 -*-
"""离线稳定性回归：不启动矿工，不访问中控，不修改真实配置。

运行：python -B tests/test_client_stability.py
"""
import ast
import copy
import hashlib
import io
import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import miner_client as mc

REAL_ENSURE_KERNEL = mc.ensure_kernel
SOURCE = ast.parse((ROOT / "client" / "miner_client.py").read_text(encoding="utf-8"))
GUI = next(n for n in SOURCE.body if isinstance(n, ast.FunctionDef) and n.name == "run_gui")


def gui_fragment(first, last, namespace):
    """在原有函数作用域执行真实 GUI 片段，省去窗口/托盘/HTTP 等副作用。"""
    start = next(i for i, n in enumerate(GUI.body) if first(n))
    end = next(i for i, n in enumerate(GUI.body[start:], start) if last(n))
    wrapper = ast.parse("def probe():\n    pass\n").body[0]
    wrapper.body = copy.deepcopy(GUI.body[start:end]) + [
        ast.Return(value=ast.Call(func=ast.Name(id="locals", ctx=ast.Load()), args=[], keywords=[]))]
    module = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
    exec(compile(module, "<GUI stability probe>", "exec"), namespace)
    return namespace["probe"]()


def assigned(name):
    return lambda n: isinstance(n, ast.Assign) and any(
        isinstance(t, ast.Name) and t.id == name for t in n.targets)


def function(name):
    return lambda n: isinstance(n, ast.FunctionDef) and n.name == name


class FakeProcess:
    pid = 424242  # 所有系统进程调用均被拦截，不使用这个 PID 操作系统

    def __init__(self, stubborn=False):
        self.stubborn = stubborn
        self.returncode = None
        self.stdout = io.BytesIO()

    def poll(self):
        return self.returncode

    def terminate(self):
        if not self.stubborn:
            self.returncode = 0

    kill = terminate

    def wait(self, timeout=None):
        if self.returncode is None:
            raise TimeoutError("process still alive")
        return self.returncode


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = dict(mc.DEFAULT_CFG, kernel="SRBMiner-MULTI", kernel_dir=self.tmp.name,
                        server="", token="test-token", check_other_miners=False)
        self.engines = []
        for name in ("log_write", "run_hidden", "http_json", "http_get_bytes",
                     "http_download", "popen_hidden", "ensure_kernel",
                     "list_processes_ex", "_terminate_pids"):
            patcher = patch.object(mc, name)
            obj = patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, name, obj)
            if name == "list_processes_ex":
                obj.return_value = []
            elif name not in ("log_write", "run_hidden", "_terminate_pids"):
                obj.side_effect = AssertionError("unexpected external operation: " + name)
        self.addCleanup(self.clean_engines)

    def clean_engines(self):
        for engine in self.engines:
            if isinstance(engine.proc, FakeProcess):
                engine.proc.stubborn = False
            engine.shutdown(timeout=1)

    def engine(self, active=False, real_workers=False):
        engine = mc.MiningEngine(self.cfg, queue.Queue())
        self.engines.append(engine)
        engine._run_requested = active
        if not real_workers:
            engine._ensure_threads = Mock()
        return engine

    def workers(self, engine):
        run_entered, poll_entered = threading.Event(), threading.Event()

        def run():
            run_entered.set()
            engine.stop_flag.wait()

        def poll():
            poll_entered.set()
            engine.stop_flag.wait()

        engine._run, engine._poll_cmds = Mock(side_effect=run), Mock(side_effect=poll)
        return run_entered, poll_entered

    def allow_install(self, side_effect=None):
        self.ensure_kernel.side_effect = side_effect
        self.ensure_kernel.return_value = (None, "v9.9")


class TestKernelMaintenance(EngineCase):
    def test_failed_extraction_restores_previous_executable(self):
        raw = b"fake archive for extraction fault injection"
        manifest = {"kernels": {"srbminer": {
            "version": "9.9", "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}}}
        exe = Path(mc.kernel_dir_for("SRBMiner-MULTI", self.tmp.name)) / "SRBMiner-MULTI.exe"
        exe.parent.mkdir(parents=True)
        mc.save_kernel_version("SRBMiner-MULTI", self.tmp.name, "1.0")
        self.http_get_bytes.side_effect = None
        self.http_get_bytes.return_value = raw
        for failure in ("disk full", OSError("file locked"), None):
            with self.subTest(failure=failure):
                exe.write_bytes(b"previous executable")
                with patch.object(mc, "extract_kernel_zip", return_value=failure,
                                  side_effect=failure if isinstance(failure, Exception) else None):
                    err, _ = REAL_ENSURE_KERNEL("SRBMiner-MULTI", self.tmp.name,
                                               "http://unused.invalid", "test", force=True,
                                               manifest=manifest)
                self.assertIsNotNone(err)
                self.assertEqual(exe.read_bytes(), b"previous executable")
                self.assertEqual(mc.kernel_local_version("SRBMiner-MULTI", self.tmp.name), "1.0")

    def test_rollback_cannot_replace_files_during_an_install(self):
        engine = self.engine()
        proc = engine.proc = FakeProcess()
        proc.returncode = 1
        engine._proc_cfg_ver = engine._cfg_ver
        exe = Path(mc.kernel_dir_for("SRBMiner-MULTI", self.tmp.name)) / "SRBMiner-MULTI.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"new")
        Path(str(exe) + ".old").write_bytes(b"old")
        with engine._maintenance_lock:
            self.assertFalse(engine._rollback_kernel(proc))
        self.assertEqual(exe.read_bytes(), b"new")
        self.assertTrue(engine._rollback_kernel(proc))
        self.assertEqual(exe.read_bytes(), b"old")

    def test_switch_errors_restore_running_intent_and_old_configuration(self):
        for failure in (("download interrupted", ""), RuntimeError("disk unavailable")):
            with self.subTest(failure=failure):
                engine = self.engine(active=True)
                old_cfg = dict(engine.cfg)
                engine.proc = FakeProcess()
                self.allow_install(failure if isinstance(failure, Exception) else None)
                if isinstance(failure, tuple):
                    self.ensure_kernel.return_value = failure
                ok, _ = engine._handle_cmd("set_kernel", {"kernel": "BzMiner"})
                self.assertFalse(ok)
                self.assertEqual(engine.cfg, old_cfg)
                self.assertFalse(engine.remote_stop)
                self.assertFalse(engine._maintenance.is_set())
                engine._ensure_threads.assert_called_once()

    def test_success_commits_kernel_directory_and_version_before_resume(self):
        engine = self.engine(active=True)
        self.allow_install()
        persisted = []
        engine.persist = lambda: persisted.append(dict(engine.cfg))
        ok, _ = engine.install_kernel("BzMiner", settings={"kernel_dir": self.tmp.name + "/new"})
        self.assertTrue(ok)
        self.assertEqual(engine.cfg["kernel"], "BzMiner")
        self.assertEqual(engine.cfg["kernel_dir"], self.tmp.name + "/new")
        self.assertEqual(engine.kernel_ver, "v9.9")
        self.assertEqual(persisted[0]["kernel"], "BzMiner")
        engine._ensure_threads.assert_called_once()

    def test_install_preserves_local_stop_remote_stop_and_game_pause(self):
        for mode in ("idle", "local", "remote", "game"):
            for failure in (False, True):
                with self.subTest(mode=mode, failure=failure):
                    engine = self.engine(active=mode != "idle")
                    if mode == "local":
                        engine.stop_flag.set()
                        engine._run_requested = False
                    engine.remote_stop = mode == "remote"
                    engine.paused = mode == "game"
                    self.allow_install()
                    if failure:
                        self.ensure_kernel.return_value = ("failed", "")
                    engine._handle_cmd("update_kernel")
                    self.assertEqual(engine.remote_stop, mode == "remote")
                    self.assertEqual(engine.paused, mode == "game")
                    self.assertEqual(engine.stop_flag.is_set(), mode == "local")
                    if mode != "game":
                        engine._ensure_threads.assert_not_called()

    def test_install_blocks_spawn_duplicate_install_start_and_revive(self):
        engine = self.engine(active=True)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def install(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return None, "v9.9"

        self.allow_install(install)
        result = []
        thread = threading.Thread(target=lambda: result.append(engine.install_kernel("BzMiner")))
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            self.assertIsNone(engine._launch_miner())
            self.assertFalse(engine.install_kernel("WildRig")[0])
            self.assertFalse(engine.start(self.cfg))
            self.assertFalse(engine.revive())
            self.assertEqual(self.ensure_kernel.call_count, 1)
        finally:
            release.set()
            thread.join(3)
        self.assertTrue(result[0][0])
        self.assertFalse(engine._maintenance.is_set())
        self.popen_hidden.assert_not_called()

    def test_stop_during_install_is_not_undone_on_completion(self):
        for command in ("local", "remote"):
            with self.subTest(command=command):
                engine = self.engine(active=True)

                def install(*args, **kwargs):
                    if command == "local":
                        engine.stop()
                    else:
                        engine._handle_cmd("stop_miner")
                    return None, "v9.9"

                self.allow_install(install)
                self.assertTrue(engine.install_kernel("BzMiner")[0])
                engine._ensure_threads.assert_not_called()
                self.assertIsNone(engine._launch_miner())

    def test_unstoppable_process_prevents_file_replacement(self):
        engine = self.engine(active=True)
        proc = engine.proc = FakeProcess(stubborn=True)
        self.assertFalse(engine.install_kernel("BzMiner")[0])
        self.assertIs(engine.proc, proc)
        self.ensure_kernel.assert_not_called()
        self.assertIsNone(engine._launch_miner())
        self.popen_hidden.assert_not_called()

    def test_startup_download_must_pass_second_command_validation(self):
        engine = self.engine()
        self.allow_install()
        with patch.object(mc, "build_cmd", side_effect=[ValueError("未找到内核"),
                                                       ValueError("仍缺少入口")]):
            engine._run()
        self.assertEqual(engine.state, "error")
        self.assertIn("仍缺少入口", engine.q.get_nowait()["msg"])
        self.popen_hidden.assert_not_called()

    def test_startup_exception_is_reported(self):
        engine = self.engine()
        self.allow_install(RuntimeError("disk failure"))
        with patch.object(mc, "build_cmd", side_effect=ValueError("未找到内核")):
            engine._run()
        self.assertEqual(engine.state, "error")
        self.assertIn("disk failure", engine.q.get_nowait()["msg"])


class TestThreadLifecycle(EngineCase):
    def test_real_run_circuit_breaks_then_accepts_explicit_restart(self):
        engine = self.engine(active=True)

        def exited_process(*args, **kwargs):
            proc = FakeProcess()
            proc.returncode = 1
            return proc

        self.popen_hidden.side_effect = exited_process
        with patch.object(mc, "build_cmd", return_value=(self.tmp.name + "/miner.exe", [])), \
                patch.object(mc, "query_gpus", return_value=[]), \
                patch.object(mc, "poll_miner_api", return_value={}) as poll, \
                patch.object(mc, "estimate_income", return_value=None), \
                patch.object(engine.stop_flag, "wait", side_effect=[False] * 30):
            engine._run()
            self.assertEqual(engine.state, "error")
            self.assertEqual(self.popen_hidden.call_count, 6)
            self.assertTrue(engine.revive())
            self.popen_hidden.side_effect = lambda *args, **kwargs: FakeProcess()

            def stop_after_metrics(*args):
                engine.stop_flag.set()
                return {}

            poll.side_effect = stop_after_metrics
            engine._run()
        self.assertEqual(self.popen_hidden.call_count, 7)
        self.assertEqual(engine.state, "stopped")
        self.assertIsNone(engine.proc)

    def test_live_poll_thread_does_not_prevent_supervisor_recovery(self):
        for action in ("revive", "start"):
            with self.subTest(action=action):
                engine = self.engine(real_workers=True)
                _, poll_entered = self.workers(engine)
                engine._run = Mock()  # 模拟启动失败/熔断导致监督线程退出
                self.assertTrue(engine.start(self.cfg))
                first = engine._threads[0]
                self.assertTrue(poll_entered.wait(1))
                first.join(1)
                self.assertFalse(first.is_alive())
                poll = engine._poll_thread
                entered, _ = self.workers(engine)
                ok = engine.revive() if action == "revive" else engine.start(self.cfg)
                self.assertTrue(ok)
                self.assertTrue(entered.wait(1))
                self.assertIs(engine._poll_thread, poll)
                self.assertTrue(engine.supervisor_alive())

    def test_duplicate_start_does_not_change_config_or_create_threads(self):
        engine = self.engine(real_workers=True)
        entered, _ = self.workers(engine)
        self.assertTrue(engine.start(self.cfg))
        self.assertTrue(entered.wait(1))
        self.assertFalse(engine.start(dict(self.cfg, kernel="BzMiner")))
        self.assertEqual(engine.cfg["kernel"], "SRBMiner-MULTI")
        self.assertEqual(engine._run.call_count, 1)

    def test_simultaneous_start_creates_one_supervisor(self):
        engine = self.engine(real_workers=True)
        entered, _ = self.workers(engine)
        gate = threading.Barrier(3)
        results = []

        def start():
            gate.wait()
            results.append(engine.start(self.cfg))

        threads = [threading.Thread(target=start) for _ in range(2)]
        for thread in threads:
            thread.start()
        gate.wait()
        for thread in threads:
            thread.join(2)
        self.assertCountEqual(results, [True, False])
        self.assertTrue(entered.wait(1))
        self.assertEqual(engine._run.call_count, 1)

    def test_recovery_arriving_while_supervisor_exits_is_not_lost(self):
        engine = self.engine(real_workers=True)
        first, release, recovered = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.workers(engine)

        def run():
            if not first.is_set():
                first.set()
                release.wait(3)
            else:
                recovered.set()
                engine.stop_flag.wait()

        engine._run = run
        self.assertTrue(engine.start(self.cfg))
        self.assertTrue(first.wait(1))
        self.assertTrue(engine.revive())
        release.set()
        self.assertTrue(recovered.wait(1))

    def test_restart_waits_for_old_workers_and_stop_cleanup(self):
        engine = self.engine()
        engine.stop_flag.set()
        engine._threads = [SimpleNamespace(is_alive=lambda: True)]
        self.assertFalse(engine.start(self.cfg))
        self.assertFalse(engine.revive())
        self.assertTrue(engine.stop_flag.is_set())
        engine._threads = []
        engine._stop_thread = SimpleNamespace(is_alive=lambda: True)
        self.assertFalse(engine.start(self.cfg))
        engine._stop_thread = None


class TestProcessLifecycle(EngineCase):
    def test_local_stop_reports_process_failure_even_without_supervisor(self):
        engine = self.engine(active=True)
        engine.proc = FakeProcess(stubborn=True)
        engine.stop()
        engine._stop_thread.join(1)
        self.assertEqual(engine.state, "error")
        self.assertEqual(engine.q.get_nowait()["event"], "error")

    def test_failed_kill_keeps_reference_and_shutdown_reports_failure(self):
        engine = self.engine(active=True)
        proc = engine.proc = FakeProcess(stubborn=True)
        self.assertFalse(engine._kill())
        self.assertIs(engine.proc, proc)
        self.assertFalse(proc.stdout.closed)
        self.assertFalse(engine.shutdown(timeout=0))
        self.assertEqual(engine.state, "error")
        self.assertIs(engine.proc, proc)
        self.assertFalse(engine.start(self.cfg))

    def test_successful_kill_clears_reference_and_is_repeatable(self):
        engine = self.engine()
        proc = engine.proc = FakeProcess()
        self.assertTrue(engine._kill())
        self.assertIsNone(engine.proc)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(engine._kill())

    def test_spawn_waits_for_kill_and_does_not_overlap_resistant_process(self):
        engine = self.engine(active=True)
        proc = engine.proc = FakeProcess(stubborn=True)
        terminating, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def terminate():
            terminating.set()
            release.wait(3)

        proc.terminate = terminate
        killer = threading.Thread(target=engine._kill)
        launcher = threading.Thread(target=engine._launch_miner)
        killer.start()
        self.assertTrue(terminating.wait(1))
        launcher.start()
        try:
            self.popen_hidden.assert_not_called()
        finally:
            release.set()
            killer.join(2)
            launcher.join(2)
        self.assertIs(engine.proc, proc)
        self.popen_hidden.assert_not_called()

    def test_spawn_uses_current_config_and_honors_all_holds(self):
        engine = self.engine(active=True)
        engine.cfg["kernel"] = "BzMiner"
        for hold in ("remote_stop", "paused", "_maintenance", "stop_flag"):
            with self.subTest(hold=hold):
                field = getattr(engine, hold)
                if isinstance(field, threading.Event):
                    field.set()
                else:
                    setattr(engine, hold, True)
                self.assertIsNone(engine._launch_miner())
                if isinstance(field, threading.Event):
                    field.clear()
                else:
                    setattr(engine, hold, False)
        self.popen_hidden.side_effect = None
        self.popen_hidden.return_value = FakeProcess()
        with patch.object(mc, "build_cmd", return_value=(self.tmp.name + "/miner.exe", [])) as build:
            self.assertEqual(engine._launch_miner(), "BzMiner")
            self.assertEqual(engine.state, "running")
            self.assertEqual(build.call_args.args[0], "BzMiner")
            self.assertIsNone(engine._launch_miner())
        self.assertEqual(self.popen_hidden.call_count, 1)


class TestGuiAndWatcher(EngineCase):
    def test_engine_persistence_keeps_gui_account_changes(self):
        engine = self.engine()
        engine.cfg["kernel"] = "BzMiner"
        saved = Mock(return_value=True)
        namespace = dict(vars(mc), engine=engine, cfg=dict(self.cfg, user_token="new-login"),
                         save_config=saved, q=queue.Queue())
        node = next(n for n in GUI.body if function("persist_engine_cfg")(n))
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<GUI persist>", "exec"), namespace)
        namespace["persist_engine_cfg"]()
        snapshot = saved.call_args.args[0]
        self.assertEqual(snapshot["kernel"], "BzMiner")
        self.assertEqual(snapshot["user_token"], "new-login")

    def test_copied_install_logs_after_logger_initialization(self):
        namespace = dict(vars(mc), cfg=dict(self.cfg), ensure_machine_identity=Mock(return_value=True))
        state = gui_fragment(assigned("identity_reset"), function("clear_log"), namespace)
        self.assertTrue(state["identity_reset"])
        self.assertEqual(len(state["log_buf"]), 1)
        self.assertIn("从别的矿机复制", state["log_buf"][0]["msg"])

    def test_gui_watcher_getter_is_zero_argument_and_returns_independent_snapshot(self):
        engine = self.engine()
        start_watcher = Mock()
        timer = Mock()
        namespace = dict(vars(mc), current_cfg=lambda: dict(self.cfg), quitting=[False],
                         engine=engine, q=queue.Queue(), start_update_watcher=start_watcher,
                         threading=SimpleNamespace(Lock=threading.Lock, Timer=timer))
        state = gui_fragment(assigned("watcher_cfg"), lambda n: isinstance(n, ast.While), namespace)
        getter = start_watcher.call_args.args[0]
        snapshot = getter()
        snapshot["server"] = "changed"
        self.assertEqual(getter()["server"], "")
        self.cfg["server"] = "http://new.invalid"
        state["_sync_watcher_cfg"]()
        self.assertEqual(getter()["server"], "http://new.invalid")
        self.assertEqual(start_watcher.call_args.kwargs["update_client"], engine.update_client)

    def watcher_once(self, getter, emit=None, update_client=None):
        class EndLoop(BaseException):
            pass

        with patch.object(mc.threading, "Thread") as thread, \
                patch.object(mc.time, "sleep", side_effect=[None, EndLoop]):
            mc.start_update_watcher(getter, emit=emit, update_client=update_client)
            loop = thread.call_args.kwargs["target"]
            with self.assertRaises(EndLoop):
                loop()

    def test_watcher_checks_and_calls_coordinated_update(self):
        latest = {"ok": True, "version": "9.9"}
        update = Mock(return_value=(False, "simulated failure"))
        with patch.object(mc, "client_update_status", return_value=(True, "", latest)) as status:
            self.watcher_once(lambda: {"server": "http://unused.invalid"}, update_client=update)
        status.assert_called_once()
        update.assert_called_once_with("http://unused.invalid", latest, emit=None)

    def test_watcher_callback_error_is_visible(self):
        emit = Mock()
        self.watcher_once(Mock(side_effect=RuntimeError("snapshot failed")), emit=emit)
        self.assertIn("snapshot failed", self.log_write.call_args.args[0])
        self.assertIn("snapshot failed", emit.call_args.kwargs["msg"])

    def test_gui_install_uses_coordinated_maintenance_without_early_selection(self):
        engine = self.engine()
        engine.install_kernel = Mock(return_value=(False, "interrupted"))
        select = Mock()
        namespace = dict(vars(mc), engine=engine, S={"fields": {"kernel_dir": self.tmp.name}},
                         latest_meta={}, kernel_installed=lambda *args: (False, "", ""),
                         append_log=Mock(), push=Mock(), q=queue.Queue(),
                         current_cfg=lambda: dict(self.cfg), select_kernel=select)
        node = next(n for n in GUI.body if function("do_kernel_action")(n))
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<GUI action>", "exec"), namespace)
        with patch.object(mc.threading, "Thread") as thread:
            namespace["do_kernel_action"]("BzMiner")
            thread.call_args.kwargs["target"]()
        select.assert_not_called()
        engine.install_kernel.assert_called_once_with("BzMiner", force=True, settings=self.cfg)


class TestClientReplacement(EngineCase):
    def test_client_update_failure_releases_hold_success_retains_it(self):
        for success in (False, True):
            with self.subTest(success=success):
                engine = self.engine(active=True)
                engine.proc = FakeProcess()

                def apply(*args, before_exit, **kwargs):
                    self.assertFalse(engine._maintenance.is_set())  # 下载阶段不暂停挖矿
                    self.assertTrue(before_exit())
                    self.assertTrue(engine._maintenance.is_set())
                    self.assertIsNone(engine._launch_miner())
                    return success, "result"

                with patch.object(mc, "apply_client_update", side_effect=apply):
                    self.assertEqual(engine.update_client("unused", {})[0], success)
                self.assertEqual(engine._maintenance.is_set(), success)
                self.assertEqual(engine._ensure_threads.call_count, 0 if success else 1)

    def test_client_update_exception_restores_hold_without_overriding_stop(self):
        engine = self.engine(active=True)

        def apply(*args, before_exit, **kwargs):
            before_exit()
            engine._handle_cmd("stop_miner")
            raise RuntimeError("failed replacement")

        with patch.object(mc, "apply_client_update", side_effect=apply):
            with self.assertRaises(RuntimeError):
                engine.update_client("unused", {})
        self.assertFalse(engine._maintenance.is_set())
        self.assertTrue(engine.remote_stop)
        engine._ensure_threads.assert_not_called()

    def test_actual_updater_aborts_if_stop_fails_or_raises(self):
        payload = b"test build, never executable"
        exe = str(Path(self.tmp.name) / "client.exe")
        latest = {"signed": True, "sha256": hashlib.sha256(payload).hexdigest(),
                  "version": "99.0"}

        def download(url, path, **kwargs):
            Path(path).write_bytes(payload)
            return len(payload)

        self.http_download.side_effect = download
        with patch.object(mc, "EXE_PATH", exe), \
                patch.object(mc, "_UPDATE_LOCK_FILE", str(Path(self.tmp.name) / "update.lock")):
            for callback in (Mock(return_value=False), Mock(side_effect=OSError("busy"))):
                ok, _ = mc.apply_client_update("http://unused.invalid", latest, before_exit=callback)
                self.assertFalse(ok)
                self.assertFalse(Path(mc._UPDATE_LOCK_FILE).exists())
        self.popen_hidden.assert_not_called()


class TestGameModeDetection(EngineCase):
    def test_delta_force_and_variants_match_without_launcher_false_positive(self):
        # 官方启动器 / WeGame / Steam 下三角洲行动真实游戏进程
        for exe in ("DeltaForceClient-Win64-Shipping.exe", "DeltaForceClient.exe", "deltaforce.exe"):
            gp, label = mc.find_game_process([], ["explorer.exe", exe])
            self.assertEqual(gp, exe.lower())
            self.assertEqual(label, "三角洲行动")
        # 仅开着后台驻留启动器或网页登录组件，不应误停挖矿
        gp, label = mc.find_game_process([], ["delta_force_launcher.exe", "browser.exe", "ace-tray.exe"])
        self.assertIsNone(gp)
        self.assertIsNone(label)
        # Apex DX12 与其他热门主进程
        self.assertEqual(mc.find_game_process([], ["r5apex_dx12.exe"]), ("r5apex_dx12.exe", "Apex英雄"))
        self.assertEqual(mc.find_game_process([], ["b1-Win64-Shipping.exe"]), ("b1-win64-shipping.exe", "黑神话：悟空"))

    def test_custom_game_matches_with_or_without_exe_suffix(self):
        gp, _ = mc.find_game_process(["MyCustomGame"], ["mycustomgame.exe"])
        self.assertEqual(gp, "mycustomgame.exe")
        gp2, _ = mc.find_game_process(["strata.exe"], ["STRATA.EXE"])
        self.assertEqual(gp2, "strata.exe")

    def test_preset_game_labels_are_deduplicated_in_boot_payload(self):
        labels = list(dict.fromkeys(mc.GAME_PROCESSES.values()))
        self.assertEqual(len(labels), len(set(labels)))
        self.assertIn("三角洲行动", labels)
        self.assertEqual(labels.count("三角洲行动"), 1)
        src = (ROOT / "client" / "miner_client.py").read_text(encoding="utf-8")
        self.assertIn("list(dict.fromkeys(GAME_PROCESSES.values()))", src)


class TestSingleKernelGuarantee(EngineCase):
    def test_collect_descendant_pids_walks_multi_level_tree_and_ignores_cycles(self):
        procs = [
            {"pid": 10, "ppid": 1, "name": "bzminer.exe"},
            {"pid": 20, "ppid": 10, "name": "bzminer.exe"},
            {"pid": 30, "ppid": 20, "name": "conhost.exe"},
            {"pid": 40, "ppid": 40, "name": "self.exe"},
            {"pid": 50, "ppid": 60, "name": "cyc1.exe"},
            {"pid": 60, "ppid": 50, "name": "cyc2.exe"},
            {"pid": 99, "ppid": 1, "name": "wildrig.exe"},
        ]
        self.assertEqual(mc._collect_descendant_pids([10], procs=procs), {20, 30})
        self.assertEqual(mc._collect_descendant_pids([50], procs=procs), {60})

    def test_kill_orphan_kernels_preserves_active_tree_and_cleans_strays(self):
        fake_procs = [
            {"pid": 100, "ppid": 1, "name": "bapiminer.exe"},
            {"pid": 101, "ppid": 100, "name": "bzminer.exe"},    # 当前受控父进程
            {"pid": 102, "ppid": 101, "name": "bzminer.exe"},    # 当前受控 worker 子进程
            {"pid": 201, "ppid": 999, "name": "bzminer.exe"},    # 上次残留孤儿（外壳死后的子进程）
            {"pid": 202, "ppid": 201, "name": "bzminer.exe"},    # 孤儿后代
            {"pid": 301, "ppid": 1, "name": "srbminer-multi.exe"},
            {"pid": 401, "ppid": 1, "name": "chrome.exe"},
        ]
        self.list_processes_ex.return_value = fake_procs
        with patch.object(mc, "_mutex_handle", 12345), patch.object(mc.os, "name", "nt"):
            killed = mc.kill_orphan_kernels(exclude_pids=[101], wait=False)
        self.assertIn("bzminer.exe(pid=201)", killed)
        self.assertIn("srbminer-multi.exe(pid=301)", killed)
        self.assertFalse(any("101" in x or "102" in x or "401" in x for x in killed))
        # _terminate_pids 必须收到 201/301 和后代 202，不得含 101/102
        called_sets = [set(call.args[0]) for call in self._terminate_pids.call_args_list]
        flattened = set().union(*called_sets)
        self.assertEqual(flattened, {201, 202, 301})

    def test_engine_kill_snapshots_children_before_parent_exits_and_cleans_survivors(self):
        engine = self.engine(active=True)
        proc = FakeProcess()
        proc.pid = 700
        engine.proc = proc
        before_tree = [
            {"pid": 700, "ppid": 1, "name": "bzminer.exe"},
            {"pid": 701, "ppid": 700, "name": "bzminer.exe"},  # BzMiner worker 子进程
            {"pid": 888, "ppid": 1, "name": "wildrig.exe"},    # 残留其它内核
        ]
        # 第1次枚举在杀父前找后代 701；第2次发现 701 仍活着；第3次扫全机只剩 888
        after_tree = [
            {"pid": 701, "ppid": 700, "name": "bzminer.exe"},
            {"pid": 888, "ppid": 1, "name": "wildrig.exe"},
        ]
        only_orphan = [{"pid": 888, "ppid": 1, "name": "wildrig.exe"}]
        self.list_processes_ex.side_effect = [before_tree, after_tree, only_orphan]
        try:
            with patch.object(mc, "_mutex_handle", 12345), patch.object(mc.os, "name", "nt"):
                self.assertTrue(engine._kill())
        finally:
            self.list_processes_ex.side_effect = None
            self.list_processes_ex.return_value = []
        self.assertIsNone(engine.proc)
        # 优先跑了 taskkill /PID 700 /T /F
        first_cmd = self.run_hidden.call_args_list[0].args[0]
        self.assertEqual(first_cmd, ["taskkill", "/PID", "700", "/T", "/F"])
        killed_all = set().union(*(set(c.args[0]) for c in self._terminate_pids.call_args_list))
        self.assertEqual(killed_all, {701, 888})

    def test_run_periodic_guard_keeps_live_worker_tree_and_reaps_stray_kernel(self):
        engine = self.engine(active=True)
        proc = FakeProcess()
        proc.pid = 700
        engine.proc = proc
        engine._tick = 0
        self.list_processes_ex.return_value = [
            {"pid": 700, "ppid": 1, "name": "bzminer.exe"},
            {"pid": 701, "ppid": 700, "name": "bzminer.exe"},
            {"pid": 902, "ppid": 1, "name": "wildrig.exe"},
        ]

        during_run = []

        def stop_after_one_tick(*args):
            during_run.extend(set(c.args[0]) for c in self._terminate_pids.call_args_list)
            engine.stop_flag.set()
            return {}

        with patch.object(mc, "_mutex_handle", 12345), \
                patch.object(mc.os, "name", "nt"), \
                patch.object(mc, "build_cmd", return_value=(self.tmp.name + "/bzminer.exe", [])), \
                patch.object(mc, "query_gpus", return_value=[]), \
                patch.object(mc, "poll_miner_api", side_effect=stop_after_one_tick), \
                patch.object(mc, "estimate_income", return_value=None):
            engine._run()
        # 运行中巡检：只清掉多余的 902，绝不误杀存活中的 700 及其子进程 701
        self.assertEqual(set().union(*during_run), {902})
        # 退出收尾 _kill：把 700 及其后代 701 一并清干净
        killed_all = set().union(*(set(c.args[0]) for c in self._terminate_pids.call_args_list))
        self.assertEqual(killed_all, {700, 701, 902})

    def test_launch_miner_clears_orphan_kernels_before_spawning_new_process(self):
        engine = self.engine(active=True)
        self.popen_hidden.side_effect = None
        self.popen_hidden.return_value = FakeProcess()
        call_order = []
        self.list_processes_ex.return_value = [
            {"pid": 555, "ppid": 1, "name": "bzminer.exe"},
        ]
        self._terminate_pids.side_effect = lambda pids, **kw: call_order.append(("kill", set(pids)))
        self.popen_hidden.side_effect = lambda *a, **kw: (call_order.append(("spawn",)), FakeProcess())[1]
        with patch.object(mc, "build_cmd", return_value=(self.tmp.name + "/miner.exe", [])), \
                patch.object(mc, "_mutex_handle", 12345), \
                patch.object(mc.os, "name", "nt"), \
                patch.object(mc.time, "sleep"):
            launched = engine._launch_miner()
        self.assertEqual(launched, "SRBMiner-MULTI")
        self.assertEqual(call_order, [("kill", {555}), ("spawn",)])

    def test_detect_conflicts_catches_orphan_in_kernel_dir_but_keeps_active_child(self):
        kdir = str(Path(self.tmp.name) / "kernels")
        fake = [
            {"pid": 1, "ppid": 0, "name": "explorer.exe", "path": r"C:\Windows\explorer.exe"},
            {"pid": mc.os.getpid(), "ppid": 1, "name": "python.exe", "path": "python.exe"},
            {"pid": 500, "ppid": 1, "name": "bzminer.exe", "path": kdir + r"\BzMiner\bzminer.exe"},
            {"pid": 501, "ppid": 500, "name": "bzminer.exe", "path": kdir + r"\BzMiner\bzminer.exe"},
            {"pid": 600, "ppid": 999, "name": "bzminer.exe", "path": kdir + r"\BzMiner\bzminer.exe"},
        ]
        got = mc.detect_conflicts(own_pids=[500], own_dirs=[kdir], procs=fake)
        self.assertEqual([c["pid"] for c in got], [600])

    def test_set_pool_aborts_if_kill_fails_and_install_formats_single_v(self):
        engine = self.engine(active=True)
        old_pool = engine.cfg["pool_url"]
        engine.proc = FakeProcess(stubborn=True)
        ok, _ = engine._handle_cmd("set_pool", {"pool_url": "stratum+tcp://pool.pearlhash.xyz:9000"})
        self.assertFalse(ok)
        self.assertEqual(engine.cfg["pool_url"], old_pool)

        engine.proc = None
        self.allow_install()
        ok2, msg2 = engine.install_kernel("BzMiner")
        self.assertTrue(ok2)
        self.assertIn("（v9.9）", msg2)
        self.assertNotIn("vv", msg2)

    def test_parse_nvidia_smi_csv_and_query_gpus_retry(self):
        raw = "\n".join([
            "2, NVIDIA GeForce RTX 5060 Ti, 62, 100, 700, 8151, [N/A], 134.2",
            "bad-line-with-no-commas",
            "notanint, Broken GPU, 1, 2, 3, 4, 5, 6",
            "0, Quadro, Foo Edition, 55, 99, 1024, 8192, 50, NaN",
            "2, NVIDIA GeForce RTX 5060 Ti, 63, 100, 700, 8151, 48, 135.0",
        ])
        parsed = mc._parse_nvidia_smi_csv(raw)
        self.assertEqual([g["index"] for g in parsed], [0, 2])
        self.assertEqual(parsed[0]["model"], "Quadro, Foo Edition")
        self.assertEqual(parsed[0]["power"], 0.0)
        self.assertEqual(parsed[1]["power"], 135.0)

        old_max, old_warn, old_diag = mc._GPU_MAX_SEEN, mc._GPU_LAST_WARN_N, mc.GPU_DIAG
        calls = []

        class _Res:
            def __init__(self, rc, out, err=b""):
                self.returncode, self.stdout, self.stderr = rc, out, err

        try:
            mc._GPU_MAX_SEEN = 0
            mc._GPU_LAST_WARN_N = -1
            mc.GPU_DIAG = ""
            # First poll sees 3 GPUs
            full = (
                "0, RTX 5060 Ti, 60, 100, 700, 8151, 50, 140\n"
                "1, RTX 5060 Ti, 61, 100, 700, 8151, 50, 140\n"
                "2, RTX 5060 Ti, 62, 100, 700, 8151, 50, 140\n"
            ).encode()
            partial = (
                "0, RTX 5060 Ti, 60, 100, 700, 8151, 50, 140\n"
                "1, RTX 5060 Ti, 61, 100, 700, 8151, 50, 140\n"
            ).encode()

            def fake_run(cmd, **kw):
                calls.append(1)
                if len(calls) == 1:
                    return _Res(0, full)
                if len(calls) == 2:
                    return _Res(0, partial, b"Unable to determine the device handle for GPU 0000:03:00.0")
                return _Res(0, full)

            with patch.object(mc.subprocess, "run", side_effect=fake_run), \
                 patch.object(mc.time, "sleep"):
                g1 = mc.query_gpus()
                self.assertEqual(len(g1), 3)
                # Second call drops to 2 on first attempt, retries and recovers 3!
                g2 = mc.query_gpus()
                self.assertEqual(len(g2), 3)
                self.assertEqual(len(calls), 3)
                self.assertEqual(mc.GPU_DIAG, "")

            # Persistent drop preserves GPU_DIAG and stderr reason
            with patch.object(mc.subprocess, "run", return_value=_Res(
                    0, partial, b"GPU is lost on 0000:03:00.0")), \
                 patch.object(mc.time, "sleep"):
                g3 = mc.query_gpus()
                self.assertEqual(len(g3), 2)
                self.assertIn("2/3", mc.GPU_DIAG)
                self.assertIn("GPU is lost", mc.GPU_DIAG)
        finally:
            mc._GPU_MAX_SEEN, mc._GPU_LAST_WARN_N, mc.GPU_DIAG = old_max, old_warn, old_diag

    def test_parse_gpu_rates_bzminer_wildrig_gap_and_pending_exe_path(self):
        # BzMiner multi-field: trailing efficiency/pool hashrate must NOT overwrite real hashrate
        bz = {
            "devices": [
                {
                    "hashrate": [120e12, 138e12, 140e12],
                    "hashrate_eff": 0.055e12,
                    "hashrate_per_watt": 0.04e12,
                    "pools": [{"hashrate": 12e12}],
                },
                {
                    "hashrate": 83e12,
                    "hashrate_eff": 0.03e12,
                },
            ]
        }
        self.assertEqual(mc.parse_gpu_rates(bz, 2), [140.0, 83.0])

        # SRBMiner 3.8.3+ 0-based (desktop without iGPU): gpu0 must NOT be dropped/shifted
        srb_zero = {
            "algorithms": [{
                "hashrate": {
                    "gpu": {
                        "gpu0": 127.45e12,
                        "gpu1": 126.69e12,
                        "gpu2": 128.56e12,
                        "gpu3": 126.40e12,
                        "gpu4": 127.21e12,
                        "total": 636.31e12,
                    }
                }
            }]
        }
        self.assertEqual(
            mc.parse_gpu_rates(srb_zero, 5),
            [127.45, 126.69, 128.56, 126.4, 127.21],
        )
        # Single desktop GPU keyed gpu0
        self.assertEqual(
            mc.parse_gpu_rates({"algorithms": [{"hashrate": {"gpu": {"gpu0": 339.11e12, "total": 339.11e12}}}]}, 1),
            [339.11],
        )
        # Genuinely dead gpu0 (value 0) must stay at slot 0, not shift #1..#4 left
        srb_dead0 = {
            "algorithms": [{
                "hashrate": {
                    "gpu": {
                        "gpu0": 0,
                        "gpu1": 126.69e12,
                        "gpu2": 128.56e12,
                        "gpu3": 126.40e12,
                        "gpu4": 127.21e12,
                    }
                }
            }]
        }
        self.assertEqual(
            mc.parse_gpu_rates(srb_dead0, 5),
            [0.0, 126.69, 128.56, 126.4, 127.21],
        )
        # Laptop / 1-based SRBMiner (iGPU occupies gpu0, so only gpu1 present)
        self.assertEqual(
            mc.parse_gpu_rates({"algorithms": [{"hashrate": {"gpu": {"gpu1": 150.43e12, "total": 150.43e12}}}]}, 1),
            [150.43],
        )
        self.assertEqual(
            mc.parse_gpu_rates({"algorithms": [{"hashrate": {"gpu": {"gpu1": 100.0e12, "gpu2": 110.0e12}}}]}, 2),
            [100.0, 110.0],
        )
        # Single discrete GPU behind two skipped adapters (only gpu2 present)
        self.assertEqual(
            mc.parse_gpu_rates({"algorithms": [{"hashrate": {"gpu": {"gpu2": 150.43e12}}}]}, 1),
            [150.43],
        )

        # uint64 underflow / absurd outlier readings must be ignored on both total & per-GPU
        underflow = 18446561.7e12
        self.assertEqual(mc._to_ths(underflow), 0.0)
        self.assertEqual(mc._to_ths(-5e12), 0.0)
        self.assertEqual(mc._to_ths(float("nan")), 0.0)
        self.assertEqual(mc._to_ths(float("inf")), 0.0)
        wr_glitch = {
            "hashrate": {
                "total": [underflow, 295.0e12, 295.1e12],
                "threads": [[underflow, 98.0e12], [99.0e12, 99.1e12], [98.0e12, 97.9e12]],
            }
        }
        self.assertAlmostEqual(mc._best_hashrate(wr_glitch), 295.1, places=3)
        self.assertEqual(mc.parse_gpu_rates(wr_glitch, 3), [98.0, 99.1, 97.9])

        # WildRig hashrate.threads format
        wr = {
            "hashrate": {
                "total": [290e12, 295e12, 296e12],
                "threads": [[95e12, 98e12, 99.1e12], [94e12, 97e12, 98.5e12], [96e12, 98e12, 98.4e12]],
            }
        }
        self.assertEqual(mc.parse_gpu_rates(wr, 3), [99.1, 98.5, 98.4])

        # Non-contiguous nvidia-smi indices [0, 2] map cleanly without out-of-bounds zeroing
        gpus_gap = [{"index": 0}, {"index": 2}]
        mc.map_gpu_rates(gpus_gap, [120.5, 94.2])
        self.assertEqual([g["ths"] for g in gpus_gap], [120.5, 94.2])

        # Pending exe target path avoids .exe.exe double suffix
        self.assertEqual(
            mc._real_exe_path_from_pending(r"D:\kkkkk\BaPiMiner.exe.new.exe"),
            r"D:\kkkkk\BaPiMiner.exe",
        )
        self.assertEqual(
            mc._real_exe_path_from_pending(r"D:\kkkkk\BaPiMiner.new.exe"),
            r"D:\kkkkk\BaPiMiner.exe",
        )

    def test_wildrig_total_fallback_bzminer_filter_and_metrics_display(self):
        # BzMiner devices[] containing CPU/iGPU ahead of real GPUs
        bz_with_cpu = {
            "devices": [
                {"type": "cpu", "name": "Intel(R) Core(TM) i7-4790K", "hashrate": 0.091e12},
                {"type": "nvidia", "name": "NVIDIA GeForce RTX 3080 Ti", "hashrate": 115.756e12},
                {"type": "nvidia", "name": "NVIDIA GeForce RTX 3060 Ti", "hashrate": 66.604e12},
            ]
        }
        self.assertEqual(mc.parse_gpu_rates(bz_with_cpu, 2), [115.756, 66.604])

        # WildRig hashrate.total dropping #0 is repaired from all-positive threads sum
        wr_json = json.dumps({
            "hashrate": {
                "total": [197.17e12, 197.17e12, 197.17e12],
                "threads": [[99.172e12], [98.304e12], [98.868e12]],
            },
            "results": {"shares_good": 5, "shares_rejected": [0]},
        }).encode("utf-8")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return wr_json

        with patch.object(mc, "_open", return_value=_Resp()):
            mi = mc.poll_miner_api("wildrig", 17799, ngpu=3)
        self.assertAlmostEqual(mi["ths"], 296.344, places=3)
        self.assertEqual(mi["gpu_rates"], [99.172, 98.304, 98.868])

        # metrics_from_stats hides misleading 0.1 TH/s when sum disagrees with total
        m_bad = mc.metrics_from_stats({
            "ths": 178.2,
            "gpus": [
                {"model": "NVIDIA GeForce RTX 3080 Ti", "ths": 0.1, "temp": 55, "power": 238, "fan": 60},
                {"model": "NVIDIA GeForce RTX 3060 Ti", "ths": 107.8, "temp": 44, "power": 53, "fan": 60},
            ],
        })
        self.assertNotIn("0.1 TH/s", m_bad["gpu_text"])
        self.assertIn("单卡算力待校准", m_bad["gpu_text"])

        # Aligned WildRig shows real per-card TH/s
        m_ok = mc.metrics_from_stats({
            "ths": 296.344,
            "gpus": [
                {"model": "NVIDIA GeForce RTX 5060 Ti", "ths": 99.172, "temp": 66, "power": 150, "fan": 48},
                {"model": "NVIDIA GeForce RTX 5060 Ti", "ths": 98.304, "temp": 67, "power": 137, "fan": 49},
                {"model": "NVIDIA GeForce RTX 5060 Ti", "ths": 98.868, "temp": 63, "power": 134, "fan": 50},
            ],
        })
        self.assertIn("99.2 TH/s", m_ok["gpu_text"])
        self.assertNotIn("待校准", m_ok["gpu_text"])

        # Redaction masks wallet/pool/user fields
        red = mc._redact_miner_api({
            "wallet": "prl1secret",
            "pool": "stratum+tcp://x:1",
            "devices": [{"name": "RTX 3080 Ti", "hashrate": 123}],
        })
        self.assertEqual(red["wallet"], "<redacted>")
        self.assertEqual(red["pool"], "<redacted>")
        self.assertEqual(red["devices"][0]["name"], "RTX 3080 Ti")


if __name__ == "__main__":
    unittest.main(verbosity=2)
