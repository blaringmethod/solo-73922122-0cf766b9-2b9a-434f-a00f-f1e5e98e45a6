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
"""

import os
import sys
import tempfile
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

        # 模拟重启：关闭并丢弃旧连接，下次请求会惰性重连同一个 SQLite 文件
        app_module._db_conn.close()
        app_module._db_conn = None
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
