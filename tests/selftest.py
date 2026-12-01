"""交付前自测（可直接 `python tests/selftest.py`，无需 pytest）。

覆盖：
  1. 码本自检：n=2..8 码距 >=3、轮数 <=7
  2. n=8 全流程按单回填（无错）-> 唯一对照表
  3. 一轮整份记录误记 -> 仍唯一，且指出疑似误记轮
  4. 两轮误记 -> 记录矛盾
  5. 同号同结果重传幂等；异值重传 409 退回
  6. 未回填重复取单返回同一张单
  7. 重启服务（SQLite 重连）后可接着做
  8. 入参校验：数量不符/重复/越界灯号/不存在的轮号
  9. 状态收口后取单 409
 10. 同轮异值并发：先落库者保留，后到异值 409；同值并发全部幂等成功
 11. 并发取单/加试轮：不产生重复轮号、不跳轮
 12. 跨任务并发：一个任务推断期间，其他任务回填与进度查询不被阻塞
 13. 推断中断：提交事务失败时结果与状态都不落库，可原样重试
 14. 重启对账：残留的“结果已落库/状态仍旧”在启动时收敛为完整一致状态，
     矛盾状态重启后持续停发试灯单
"""

import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from itertools import combinations

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient  # noqa: E402

from app import main as app_module  # noqa: E402
from app.codes import build_codebook, hamming_distance  # noqa: E402
from app.main import app  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="lighttest-test-")
os.environ["LIGHTTEST_DB"] = os.path.join(_TMP, "test.db")
app_module.DB_PATH = os.environ["LIGHTTEST_DB"]


class CodebookTests(unittest.TestCase):
    def test_distance_and_length(self):
        table = {2: 3, 3: 5, 4: 5, 5: 6, 6: 6, 7: 6, 8: 6}
        for n, expected_rounds in table.items():
            cb = build_codebook(n)
            self.assertEqual(len(cb), n)
            self.assertEqual(len(cb[0]), expected_rounds)
            self.assertLessEqual(len(cb[0]), 7)
            for a, b in combinations(cb, 2):
                self.assertGreaterEqual(hamming_distance(a, b), 3,
                                        f"n={n} 出现码距 <3 的码字")


class ApiTests(unittest.TestCase):
    def setUp(self):
        # with 进入触发 FastAPI lifespan；测试内手动控制“重启”
        self._cm = TestClient(app)
        self.c = self._cm.__enter__()
        self._entered = True

    def tearDown(self):
        if self._entered:
            self._cm.__exit__(None, None, None)
            self._entered = False

    def _new_session(self, n=8):
        lights = [f"L{i}" for i in range(1, n + 1)]
        channels = list(range(101, 101 + n))
        r = self.c.post("/sessions",
                        json={"lights": lights, "channels": channels})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json(), lights, channels

    def _fill_round(self, sid, lights, mapping, round_no, corrupt=False):
        t_resp = self.c.post(f"/sessions/{sid}/ticket")
        self.assertEqual(t_resp.status_code, 200, t_resp.text)
        t = t_resp.json()
        self.assertEqual(t["round_no"], round_no)
        lit_channels = set(t["lit_channels"])
        lights_on = [lt for lt in lights if mapping[lt] in lit_channels]
        if corrupt:  # 整份记录记错：亮灭全部取反
            lights_on = [lt for lt in lights if lt not in set(lights_on)]
        r = self.c.post(
            f"/sessions/{sid}/rounds/{round_no}/result",
            json={"lights_on": lights_on},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _fill_all(self, sid, lights, mapping, total, bad_rounds=()):
        """逐轮回填；允许系统提前收口，返回最终快照。"""
        for round_no in range(1, total + 1):
            snap = self.c.get(f"/sessions/{sid}").json()
            if snap["status"] in ("unique", "contradiction") and \
                    snap["filled_rounds"] == total:
                break
            if self.c.post(f"/sessions/{sid}/ticket").status_code == 409:
                break
            self._fill_round(sid, lights, mapping, round_no,
                             corrupt=(round_no in bad_rounds))
        return self.c.get(f"/sessions/{sid}").json()

    def test_01_full_correct_run_n8(self):
        sess, lights, _ = self._new_session(8)
        sid = sess["session_id"]
        total = sess["total_rounds"]
        self.assertEqual(total, 6)
        # 真实接法：L_i -> 通道 100+i
        mapping = {lt: 100 + i for i, lt in enumerate(lights, start=1)}
        for round_no in range(1, total + 1):
            body = self._fill_round(sid, lights, mapping, round_no)
            if round_no < total:
                self.assertNotEqual(body["status"], "contradiction")
        final = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(final["status"], "unique")
        self.assertEqual(final["candidate_count"], 1)
        self.assertEqual(final["mapping"], mapping)
        self.assertIsNone(final["suspected_bad_round"])
        # 收口后再取单 -> 409
        self.assertEqual(
            self.c.post(f"/sessions/{sid}/ticket").status_code, 409)

    def test_02_duplicate_ticket_returns_same(self):
        sess, _, _ = self._new_session(4)
        sid = sess["session_id"]
        t1 = self.c.post(f"/sessions/{sid}/ticket").json()
        t2 = self.c.post(f"/sessions/{sid}/ticket").json()
        self.assertEqual(t1["round_no"], t2["round_no"])
        self.assertEqual(t1["lit_channels"], t2["lit_channels"])

    def test_03_retransmission_idempotent_and_conflict(self):
        sess, lights, _ = self._new_session(4)
        sid = sess["session_id"]
        ticket = self.c.post(f"/sessions/{sid}/ticket").json()
        lit_channels = set(ticket["lit_channels"])
        mapping = {lt: 101 + i for i, lt in enumerate(lights)}
        correct = [lt for lt in lights if mapping[lt] in lit_channels]

        r1 = self.c.post(f"/sessions/{sid}/rounds/1/result",
                         json={"lights_on": correct})
        self.assertEqual(r1.status_code, 200)
        filled_after_first = r1.json()["filled_rounds"]
        # 同号同结果重传（换个顺序，集合相同）：200，计数不增加
        r2 = self.c.post(f"/sessions/{sid}/rounds/1/result",
                         json={"lights_on": list(reversed(correct))})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["filled_rounds"], filled_after_first)
        # 异值重传：409 退回
        other = [lt for lt in lights if lt not in set(correct)]
        r3 = self.c.post(f"/sessions/{sid}/rounds/1/result",
                         json={"lights_on": other})
        self.assertEqual(r3.status_code, 409)
        detail = r3.json()["detail"]
        self.assertEqual(detail["existing"], correct)
        self.assertEqual(detail["rejected"], other)
        # 原结果未被覆盖
        snap = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(snap["rounds"][0]["result"], correct)

    def test_04_one_bad_round_still_unique(self):
        for n in (2, 3, 8):
            with self.subTest(n=n):
                sess, lights, _ = self._new_session(n)
                sid = sess["session_id"]
                total = sess["total_rounds"]
                mapping = {lt: 101 + i for i, lt in enumerate(lights)}
                bad_round = 2
                final = self._fill_all(sid, lights, mapping, total,
                                       bad_rounds=(bad_round,))
                self.assertEqual(final["status"], "unique",
                                 f"n={n} 一轮误记后应仍唯一")
                self.assertEqual(final["mapping"], mapping)
                self.assertEqual(final["suspected_bad_round"], bad_round)

    def test_05_two_bad_rounds_contradiction(self):
        sess, lights, _ = self._new_session(6)
        sid = sess["session_id"]
        total = sess["total_rounds"]
        mapping = {lt: 101 + i for i, lt in enumerate(lights)}
        statuses = []
        for round_no in range(1, total + 1):
            # 矛盾一旦成立，取单会被 409 拒绝，属预期行为
            if self.c.post(f"/sessions/{sid}/ticket").status_code == 409:
                break
            body = self._fill_round(sid, lights, mapping, round_no,
                                    corrupt=(round_no in (1, 4)))
            statuses.append(body["status"])
        final = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(final["status"], "contradiction")
        self.assertEqual(final["candidate_count"], 0)
        self.assertIsNone(final["mapping"])
        self.assertIn("contradiction", statuses)
        # 矛盾状态取单 -> 409
        self.assertEqual(
            self.c.post(f"/sessions/{sid}/ticket").status_code, 409)

    def test_06_persistence_across_restart(self):
        sess, lights, _ = self._new_session(5)
        sid = sess["session_id"]
        total = sess["total_rounds"]
        mapping = {lt: 101 + i for i, lt in enumerate(lights)}
        # 先填前 3 轮
        for round_no in range(1, 4):
            self._fill_round(sid, lights, mapping, round_no)
        before = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(before["filled_rounds"], 3)

        # 模拟重启：销毁连接池，下次请求按同一 SQLite 文件惰性重建
        app_module.reset_pool()
        # TestClient 底层连接复用不受影响（它只是 ASGI 调用入口）
        after = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(after["filled_rounds"], 3)
        self.assertEqual(after["rounds"][0]["result"],
                         before["rounds"][0]["result"])
        # 接着把剩余轮次填完（若已提前收口则直接核验）
        if self.c.post(f"/sessions/{sid}/ticket").status_code == 200:
            for round_no in range(4, total + 1):
                if self.c.post(f"/sessions/{sid}/ticket").status_code == 409:
                    break
                self._fill_round(sid, lights, mapping, round_no)
        final = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(final["status"], "unique")
        self.assertEqual(final["mapping"], mapping)

    def test_07_validation_errors(self):
        # 数量不符
        r = self.c.post("/sessions", json={"lights": [1, 2],
                                           "channels": [1, 2, 3]})
        self.assertEqual(r.status_code, 422)
        # 灯号重复
        r = self.c.post("/sessions", json={"lights": [1, 1, 2],
                                           "channels": [1, 2, 3]})
        self.assertEqual(r.status_code, 422)
        # 数量越界（1 个灯）
        r = self.c.post("/sessions",
                        json={"lights": [1], "channels": [2]})
        self.assertEqual(r.status_code, 422)
        # 不存在的任务
        self.assertEqual(self.c.get("/sessions/nope").status_code, 404)

        sess, lights, _ = self._new_session(3)
        sid = sess["session_id"]
        # 轮号越界
        r = self.c.post(f"/sessions/{sid}/rounds/99/result",
                        json={"lights_on": []})
        self.assertEqual(r.status_code, 404)
        # 回填未登记灯号
        r = self.c.post(f"/sessions/{sid}/rounds/1/result",
                        json={"lights_on": ["X9"]})
        self.assertEqual(r.status_code, 422)
        # 回填重复灯号
        r = self.c.post(f"/sessions/{sid}/rounds/1/result",
                        json={"lights_on": [lights[0], lights[0]]})
        self.assertEqual(r.status_code, 422)


class ConcurrencyTests(unittest.TestCase):
    """同轮回填并发、并发取单、跨任务不阻塞。"""

    def setUp(self):
        self._cm = TestClient(app)
        self.c = self._cm.__enter__()
        self._entered = True

    def tearDown(self):
        if self._entered:
            self._cm.__exit__(None, None, None)
            self._entered = False

    def _new_session(self, n=6):
        lights = [f"L{i}" for i in range(1, n + 1)]
        channels = list(range(101, 101 + n))
        r = self.c.post("/sessions",
                        json={"lights": lights, "channels": channels})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["session_id"], lights, channels

    def _post_result(self, sid, round_no, lights_on):
        return self.c.post(
            f"/sessions/{sid}/rounds/{round_no}/result",
            json={"lights_on": lights_on},
        )

    def test_08_same_round_conflicting_concurrent_backfill(self):
        """两台终端同轮异值并发：恰好一个 200 落库，另一个 409，先落库者保留。"""
        for trial in range(12):
            with self.subTest(trial=trial):
                sid, lights, _ = self._new_session()
                payload_a = lights[: len(lights) // 2]
                payload_b = lights[len(lights) // 2:]
                self.assertNotEqual(set(payload_a), set(payload_b))
                barrier = threading.Barrier(2)
                results = {}

                def worker(tag, payload):
                    barrier.wait()
                    results[tag] = self._post_result(sid, 1, payload)

                t1 = threading.Thread(target=worker, args=("a", payload_a))
                t2 = threading.Thread(target=worker, args=("b", payload_b))
                t1.start(); t2.start(); t1.join(); t2.join()

                codes = sorted([results["a"].status_code,
                                results["b"].status_code])
                self.assertEqual(codes, [200, 409],
                                 f"trial={trial} 响应码应为 200+409: {codes}")
                winner = payload_a if results["a"].status_code == 200 else payload_b
                loser_tag = "b" if results["a"].status_code == 200 else "a"
                # 409 响应体必须带 existing/rejected，且 existing 正是先落库那份
                detail = results[loser_tag].json()["detail"]
                self.assertEqual(set(detail["existing"]), set(winner))
                # 库里只保留先落库的一份，filled_rounds 恰为 1（无覆盖、无重复）
                snap = self.c.get(f"/sessions/{sid}").json()
                self.assertEqual(snap["filled_rounds"], 1)
                self.assertEqual(set(snap["rounds"][0]["result"]), set(winner))
                # 异值再试仍是 409，记录不变（始终提交落败方的值）
                loser_value = payload_b if results["a"].status_code == 200 \
                    else payload_a
                again = self._post_result(sid, 1, loser_value)
                self.assertEqual(again.status_code, 409)
                self.assertEqual(
                    set(self.c.get(f"/sessions/{sid}").json()
                        ["rounds"][0]["result"]),
                    set(winner),
                )

    def test_09_same_round_identical_concurrent_is_idempotent(self):
        """同轮同值（含顺序不同）并发：全部 200，只落一份。"""
        sid, lights, _ = self._new_session()
        value = lights[:3]
        barrier = threading.Barrier(3)
        outcomes = []

        def worker(payload):
            barrier.wait()
            outcomes.append(self._post_result(sid, 1, payload).status_code)

        threads = [
            threading.Thread(target=worker, args=(value,)),
            threading.Thread(target=worker, args=(list(reversed(value)),)),
            threading.Thread(target=worker, args=(list(value),)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(outcomes), [200, 200, 200])
        snap = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(snap["filled_rounds"], 1)
        self.assertEqual(set(snap["rounds"][0]["result"]), set(value))

    def test_10_concurrent_ticket_no_duplicate_rounds(self):
        """并发取单（含加试轮追加）：轮号唯一、不跳轮。"""
        sid, lights, _ = self._new_session(n=4)  # 5 轮计划单
        # 按真实接法把计划单全部回填（正常会收口 unique，稍后再强制多解）
        mapping = {lt: 101 + i for i, lt in enumerate(lights)}
        for round_no in range(1, 6):
            ticket = self.c.post(f"/sessions/{sid}/ticket").json()
            self.assertEqual(ticket["round_no"], round_no)
            lit = set(ticket["lit_channels"])
            lights_on = [lt for lt in lights if mapping[lt] in lit]
            self.assertEqual(
                self._post_result(sid, round_no, lights_on).status_code, 200)
        # 强制推断器报告“仍多解”，并把持久化状态改回 open，确定性地把
        # 下次取单导向加试轮追加分支（get_ticket 依据持久化 status 判分支）
        original = app_module.infer_candidates
        app_module.infer_candidates = lambda *a, **k: [
            {f"L{i}": 100 + i for i in range(1, 5)},
            {f"L{i}": 100 + ((i % 4) + 1) for i in range(1, 5)},
        ]
        pool = app_module._get_pool()
        admin = pool.acquire()
        try:
            admin.execute("UPDATE sessions SET status='open' WHERE id=?",
                          (sid,))
            admin.commit()
        finally:
            pool.release(admin)
        try:
            barrier = threading.Barrier(4)
            tickets = []
            lock = threading.Lock()

            def grab():
                barrier.wait()
                r = self.c.post(f"/sessions/{sid}/ticket")
                with lock:
                    tickets.append(r)

            threads = [threading.Thread(target=grab) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            app_module.infer_candidates = original
        ok = [r for r in tickets if r.status_code == 200]
        self.assertTrue(ok, "至少应能取出一张加试单")
        round_nos = [r.json()["round_no"] for r in ok]
        # 所有请求都复用同一张未回填的加试单（第 6 轮），不跳轮
        self.assertEqual(set(round_nos), {6}, "加试轮应统一为第 6 轮，不跳轮")
        # 库里只能有一轮第 6 轮：原子“检查或追加”没有产生重复轮号
        snap = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(snap["total_rounds"], 6)
        self.assertEqual(len(snap["rounds"]), 6)
        self.assertEqual(
            sorted(r["round_no"] for r in snap["rounds"]),
            list(range(1, 7)),
        )

    def test_11_other_sessions_unblocked_during_slow_inference(self):
        """推断被人为拖慢时：同任务读到的仍是上一完整状态，其他任务照常回填。"""
        sid_a, lights_a, _ = self._new_session()
        sid_b, lights_b, _ = self._new_session()
        entered = threading.Event()
        release = threading.Event()
        original = app_module.infer_candidates
        state = {"calls": 0}
        lock = threading.Lock()

        def slow_infer(*args, **kwargs):
            # 端点运行在 anyio 工作线程，无法用线程名/thread-local 标识来源；
            # 后台回填是本次场景的第一次推断，仅门控第一次调用，其余直通。
            with lock:
                state["calls"] += 1
                gated = state["calls"] == 1
            if gated:
                entered.set()
                if not release.wait(timeout=5):
                    release.set()  # 超时自保，避免污染后续用例
                    raise AssertionError("慢推断未在超时内释放")
            return original(*args, **kwargs)

        app_module.infer_candidates = slow_infer
        try:
            th = threading.Thread(
                target=self._post_result, args=(sid_a, 1, lights_a[:2]),
                name="slow-backfill")
            th.start()
            self.assertTrue(entered.wait(timeout=5), "未进入推断阶段")
            # A 任务推断期间：进度查询返回的是上一完整已提交状态（第 1 轮未收）
            snap_a = self.c.get(f"/sessions/{sid_a}").json()
            self.assertEqual(snap_a["filled_rounds"], 0)
            self.assertIsNone(snap_a["rounds"][0]["result"])
            # 取单仍返回同一张未回填单
            ticket = self.c.post(f"/sessions/{sid_a}/ticket").json()
            self.assertEqual(ticket["round_no"], 1)
            # 其他任务 B 完全不受影响，可正常取单、回填、查进度
            tb = self.c.post(f"/sessions/{sid_b}/ticket").json()
            self.assertEqual(tb["round_no"], 1)
            rb = self._post_result(sid_b, 1, lights_b[:1])
            self.assertEqual(rb.status_code, 200)
            self.assertEqual(rb.json()["filled_rounds"], 1)
            release.set()
            th.join(timeout=5)
            self.assertFalse(th.is_alive(), "后台回填线程未正常结束")
        finally:
            app_module.infer_candidates = original
            release.set()
        # 释放后 A 的回填与结论一起生效
        snap_a2 = self.c.get(f"/sessions/{sid_a}").json()
        self.assertEqual(snap_a2["filled_rounds"], 1)
        self.assertEqual(set(snap_a2["rounds"][0]["result"]),
                         set(lights_a[:2]))


class CrashAndRecoveryTests(unittest.TestCase):
    """推断中断（事务回滚）与重启后状态对账。"""

    def setUp(self):
        self._cm = TestClient(app)
        self.c = self._cm.__enter__()
        self._entered = True

    def tearDown(self):
        if self._entered:
            self._cm.__exit__(None, None, None)
            self._entered = False

    def _new_session(self, n=6):
        lights = [f"L{i}" for i in range(1, n + 1)]
        channels = list(range(101, 101 + n))
        r = self.c.post("/sessions",
                        json={"lights": lights, "channels": channels})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["session_id"], lights, channels

    def test_12_inference_interrupted_nothing_committed(self):
        """回填落库事务提交前失败：结果与状态都不落库，请求可原样重试成功。"""
        sid, lights, _ = self._new_session()
        # 该客户端不把服务端异常重抛到测试线程，便于观察真实的 500 响应
        client = TestClient(app, raise_server_exceptions=False)
        original = app_module.db.save_result_atomic
        call = {"n": 0}

        def flaky(conn, *args, **kwargs):
            call["n"] += 1
            if call["n"] == 1:
                # 模拟进程在事务提交前崩溃：transaction() 上下文负责回滚
                raise sqlite3.OperationalError("simulated crash before commit")
            return original(conn, *args, **kwargs)

        app_module.db.save_result_atomic = flaky
        try:
            r1 = client.post(
                f"/sessions/{sid}/rounds/1/result",
                json={"lights_on": lights[:2]},
            )
            self.assertEqual(r1.status_code, 500)
        finally:
            app_module.db.save_result_atomic = original

        # 中断后仍是完整旧状态：第 1 轮未回填、任务仍 open
        snap = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(snap["filled_rounds"], 0)
        self.assertEqual(snap["status"], "open")
        self.assertIsNone(snap["rounds"][0]["result"])
        # 原样重试 -> 成功，且只落一份
        r2 = self.c.post(
            f"/sessions/{sid}/rounds/1/result",
            json={"lights_on": lights[:2]},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["filled_rounds"], 1)
        snap2 = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(snap2["filled_rounds"], 1)
        self.assertEqual(set(snap2["rounds"][0]["result"]), set(lights[:2]))

    def test_13_restart_reconciles_torn_state(self):
        """模拟旧版本“结果已落库、状态未更新”的残留：重启对账后状态与记录一致。"""
        sid, lights, _ = self._new_session()
        # 全部轮次按真实接法回填，正常收口为 unique
        mapping = {lt: 101 + i for i, lt in enumerate(lights)}
        total = self.c.get(f"/sessions/{sid}").json()["total_rounds"]
        for round_no in range(1, total + 1):
            if self.c.post(f"/sessions/{sid}/ticket").status_code == 409:
                break
            ticket = self.c.post(f"/sessions/{sid}/ticket").json()
            lit = set(ticket["lit_channels"])
            lights_on = [lt for lt in lights if mapping[lt] in lit]
            r = self.c.post(
                f"/sessions/{sid}/rounds/{round_no}/result",
                json={"lights_on": lights_on},
            )
            self.assertEqual(r.status_code, 200, r.text)
        healthy = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(healthy["status"], "unique")

        # 直接把状态改回 open，制造“记录已收、结论仍旧”的撕裂状态
        pool = app_module._get_pool()
        conn = pool.acquire()
        try:
            conn.execute("UPDATE sessions SET status='open' WHERE id=?", (sid,))
            conn.commit()
        finally:
            pool.release(conn)
        stale = self.c.get(f"/sessions/{sid}").json()
        self.assertEqual(stale["status"], "open")
        self.assertEqual(stale["filled_rounds"], total)

        # 模拟重启：销毁连接池并重新走 lifespan 启动对账
        app_module.reset_pool()
        with TestClient(app) as client:
            fixed = client.get(f"/sessions/{sid}").json()
            # 对账必须把状态从过期的 open 修正回与记录一致的 unique
            self.assertEqual(fixed["status"], "unique")
            self.assertEqual(fixed["filled_rounds"], total)
            self.assertEqual(fixed["mapping"], mapping)
            self.assertEqual(fixed["rounds"][0]["result"],
                             stale["rounds"][0]["result"])

    def test_14_contradiction_persists_and_blocks_tickets_after_restart(self):
        """新结论判定矛盾：停发试灯单；重启后矛盾状态仍在，继续停发。"""
        sid, lights, _ = self._new_session(n=6)
        total = self.c.get(f"/sessions/{sid}").json()["total_rounds"]
        mapping = {lt: 101 + i for i, lt in enumerate(lights)}
        became_contradiction = False
        for round_no in range(1, total + 1):
            if self.c.post(f"/sessions/{sid}/ticket").status_code == 409:
                break
            t = self.c.post(f"/sessions/{sid}/ticket").json()
            lit = set(t["lit_channels"])
            lights_on = [lt for lt in lights if mapping[lt] in lit]
            if round_no in (1, 4):  # 两轮整份取反 => 超出容错，候选归零
                lights_on = [lt for lt in lights if lt not in set(lights_on)]
            body = self.c.post(
                f"/sessions/{sid}/rounds/{round_no}/result",
                json={"lights_on": lights_on},
            )
            self.assertEqual(body.status_code, 200, body.text)
            if body.json()["status"] == "contradiction":
                became_contradiction = True
                break
        self.assertTrue(became_contradiction, "构造数据应触发矛盾结论")
        # 矛盾即停发
        self.assertEqual(
            self.c.post(f"/sessions/{sid}/ticket").status_code, 409)

        # 重启：销毁连接池并重新走 lifespan，状态由持久化记录对账恢复，
        # 矛盾结论不丢，继续停发
        app_module.reset_pool()
        with TestClient(app) as client:
            snap = client.get(f"/sessions/{sid}").json()
            self.assertEqual(snap["status"], "contradiction")
            self.assertEqual(snap["candidate_count"], 0)
            self.assertEqual(
                client.post(f"/sessions/{sid}/ticket").status_code, 409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
