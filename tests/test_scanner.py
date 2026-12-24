"""purify.scanner.scan_user_apps 的过滤/排序/容错与"只查候选"形态测试。"""

from __future__ import annotations

import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import psutil

from purify import scanner


class _FakeProc:
    """可注入各属性异常的最小 psutil.Process 替身。"""

    def __init__(
        self,
        pid,
        *,
        name="app.exe",
        username="tester",
        exe=r"D:\Apps\app.exe",
        rss=0,
        create_time=0.0,
        errors=None,
    ):
        self.pid = pid
        self._name = name
        self._username = username
        self._exe = exe
        self._rss = rss
        self._create_time = create_time
        self._errors = dict(errors or {})

    def _maybe_raise(self, key):
        err = self._errors.get(key)
        if err is not None:
            raise err

    def name(self):
        self._maybe_raise("name")
        return self._name

    def username(self):
        self._maybe_raise("username")
        return self._username

    def exe(self):
        self._maybe_raise("exe")
        return self._exe

    def memory_info(self):
        self._maybe_raise("memory_info")
        return SimpleNamespace(rss=self._rss)

    def create_time(self):
        self._maybe_raise("create_time")
        return self._create_time


class ScanUserAppsTests(unittest.TestCase):
    def setUp(self):
        self.procs: dict[int, object] = {}
        self.queried: list[int] = []

        def make_process(pid):
            self.queried.append(pid)
            proc = self.procs.get(pid)
            if proc is None:
                raise AssertionError(f"scan 查询了非候选 PID: {pid}")
            if isinstance(proc, BaseException):
                raise proc
            return proc

        patcher = mock.patch.object(scanner.psutil, "Process", side_effect=make_process)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _scan(self, pids, *, me="tester", desc=None):
        desc = desc or {}
        with mock.patch.object(
            scanner, "_visible_window_pids", return_value=set(pids)
        ), mock.patch.object(
            scanner, "_current_username", return_value=me
        ), mock.patch.object(
            scanner,
            "_file_description",
            side_effect=lambda exe: desc.get(exe, ""),
        ), mock.patch.object(
            scanner.psutil,
            "process_iter",
            side_effect=AssertionError("不应全量遍历 process_iter"),
        ), mock.patch.dict(
            os.environ, {"WINDIR": r"C:\Windows"}
        ):
            return scanner.scan_user_apps()

    # -- 基本行为 / 性能形态 ---------------------------------------------
    def test_queries_only_visible_candidates_and_returns_fields(self):
        self.procs[101] = _FakeProc(
            101,
            name="work.exe",
            username="tester",
            exe=r"D:\Apps\work.exe",
            rss=200 * 1024 * 1024,
            create_time=1700000100.0,
        )
        self.procs[102] = _FakeProc(
            102,
            name="weixin.exe",
            username="tester",
            exe=r"D:\Apps\weixin.exe",
            rss=50 * 1024 * 1024,
            create_time=1700000200.0,
        )

        result = self._scan([101, 102], desc={r"D:\Apps\work.exe": "Work App"})

        # 按启动时间从新到旧
        self.assertEqual([a["pid"] for a in result], [102, 101])
        # 只查候选 PID,不遍历全系统进程
        self.assertEqual(set(self.queried), {101, 102})
        self.assertEqual(len(self.queried), 2)
        self.assertEqual(
            result[1],
            {
                "pid": 101,
                "name": "work.exe",
                "display": "Work App",
                "memory_mb": 200.0,
                "start_time": datetime.fromtimestamp(1700000100.0).strftime("%m-%d %H:%M"),
                "path": r"D:\Apps\work.exe",
            },
        )
        # 没有文件说明时回退到进程名
        self.assertEqual(result[0]["display"], "weixin.exe")
        # 内部排序键不外泄
        self.assertNotIn("_ct", result[0])

    def test_empty_candidates_returns_empty_without_querying(self):
        self.assertEqual(self._scan([]), [])
        self.assertEqual(self.queried, [])

    # -- 四层过滤语义 -----------------------------------------------------
    def test_filters_other_users_system_dir_blacklist_and_small_or_own_pids(self):
        self.procs[201] = _FakeProc(
            201,
            name="App.EXE",
            username="Tester",  # 大小写不敏感
            exe=r"d:\apps\app.exe",
            rss=1024 * 1024,
            create_time=1700000000.0,
        )
        self.procs[202] = _FakeProc(202, username="SYSTEM")  # 其他账户
        self.procs[203] = _FakeProc(
            203, username="tester", exe=r"c:\windows\system32\svc.exe"
        )  # 系统目录(大小写不敏感)
        self.procs[204] = _FakeProc(
            204, name="Explorer.EXE", username="tester", exe=r"D:\Apps\explorer.exe"
        )  # 黑名单(大小写不敏感)

        pids = [201, 202, 203, 204, 0, 4, os.getpid()]
        result = self._scan(pids)

        self.assertEqual([a["pid"] for a in result], [201])
        # 0/4/自身 PID 直接跳过,连进程对象都不创建
        self.assertEqual(set(self.queried), {201, 202, 203, 204})

    # -- 进程消失 / 权限不足 / 僵尸进程容错 -------------------------------
    def test_disappeared_denied_and_zombie_processes_are_skipped_safely(self):
        self.procs[301] = psutil.NoSuchProcess(301)
        self.procs[302] = _FakeProc(302, errors={"name": psutil.AccessDenied(302)})
        self.procs[303] = _FakeProc(303, errors={"username": psutil.AccessDenied(303)})
        self.procs[304] = _FakeProc(304, errors={"username": psutil.ZombieProcess(304)})
        self.procs[305] = _FakeProc(
            305,
            name="noexe.exe",
            errors={"exe": psutil.AccessDenied(305)},
            rss=10 * 1024 * 1024,
            create_time=1700000300.0,
        )
        self.procs[306] = _FakeProc(
            306,
            name="nomem.exe",
            errors={"memory_info": psutil.AccessDenied(306)},
            create_time=1700000400.0,
        )
        self.procs[307] = _FakeProc(
            307,
            name="notime.exe",
            errors={"create_time": psutil.AccessDenied(307)},
            rss=1024 * 1024,
        )
        self.procs[308] = psutil.ZombieProcess(308)
        self.procs[309] = _FakeProc(
            309,
            name="zexe.exe",
            errors={"exe": psutil.ZombieProcess(309)},
            create_time=1700000500.0,
        )

        result = self._scan([301, 302, 303, 304, 305, 306, 307, 308, 309])
        by_pid = {a["pid"]: a for a in result}

        self.assertEqual(set(by_pid), {305, 306, 307, 309})
        # 按 create_time 降序;无时间信息的排在最后
        self.assertEqual([a["pid"] for a in result], [309, 306, 305, 307])
        self.assertEqual(by_pid[305]["path"], "未知(权限不足)")
        self.assertEqual(by_pid[305]["display"], "noexe.exe")
        self.assertEqual(by_pid[305]["memory_mb"], 10.0)
        self.assertEqual(by_pid[306]["memory_mb"], 0.0)
        self.assertEqual(by_pid[307]["start_time"], "?")
        self.assertEqual(by_pid[309]["path"], "未知(权限不足)")

    def test_process_constructor_errors_are_skipped(self):
        self.procs[401] = psutil.AccessDenied(401)
        self.procs[402] = psutil.ZombieProcess(402)
        self.procs[403] = psutil.NoSuchProcess(403)
        self.procs[404] = _FakeProc(404, create_time=1700000000.0)

        result = self._scan([401, 402, 403, 404])

        self.assertEqual([a["pid"] for a in result], [404])

    # -- 排序 -------------------------------------------------------------
    def test_results_sorted_by_create_time_descending(self):
        for pid, ct in ((501, 100.0), (502, 300.0), (503, 200.0)):
            self.procs[pid] = _FakeProc(pid, name=f"a{pid}.exe", create_time=ct)

        result = self._scan([501, 502, 503])

        self.assertEqual([a["pid"] for a in result], [502, 503, 501])
        for app, ct in zip(result, (300.0, 200.0, 100.0)):
            self.assertEqual(
                app["start_time"],
                datetime.fromtimestamp(ct).strftime("%m-%d %H:%M"),
            )


if __name__ == "__main__":
    unittest.main()
