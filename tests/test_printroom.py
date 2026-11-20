"""端到端测试：通过真实 HTTP 服务和 SQLite 校验打印队列。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printroom import db as dbmod  # noqa: E402
from printroom import service  # noqa: E402
from printroom.server import create_server  # noqa: E402


class ServerFixture:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.server = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body if body is not None else {})


class BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.srv = ServerFixture(self.db_path)

    def tearDown(self) -> None:
        self.srv.close()
        self.tmp.cleanup()

    # ---- 辅助 ----
    def make_doc(self, title: str, pages: int) -> int:
        status, doc = self.srv.post("/api/documents", {"title": title})
        self.assertEqual(status, 201, doc)
        for i in range(pages):
            code, body = self.srv.post(f"/api/documents/{doc['id']}/pages", {"content": f"第{i + 1}页内容"})
            self.assertEqual(code, 201, body)
        return doc["id"]

    def finalize(self, doc_id: int) -> dict:
        code, job = self.srv.post(f"/api/documents/{doc_id}/finalize")
        self.assertEqual(code, 200, job)
        return job

    def start(self, job_id: int, printer: str) -> dict:
        code, job = self.srv.post(f"/api/jobs/{job_id}/start", {"printer_id": printer})
        self.assertEqual(code, 200, job)
        return job

    def print_side(self, job_id: int, side: str, sheet_no=None):
        payload = {"side": side}
        if sheet_no is not None:
            payload["sheet_no"] = sheet_no
        return self.srv.post(f"/api/jobs/{job_id}/print", payload)

    def print_sheet(self, job_id: int, sheet_no: int) -> dict:
        code, job = self.print_side(job_id, "front", sheet_no)
        self.assertEqual(code, 200, job)
        if job["status"] == "printing" and job["current_sheet"] == sheet_no and sheet_no * 2 <= job["page_count"]:
            code, job = self.print_side(job_id, "back", sheet_no)
            self.assertEqual(code, 200, job)
        return job

    def state(self) -> dict:
        code, data = self.srv.get("/api/state")
        self.assertEqual(code, 200, data)
        return data

    def printer(self, printer_id: str) -> dict:
        return next(p for p in self.state()["printers"] if p["id"] == printer_id)

    def job(self, job_id: int) -> dict:
        return next(j for j in self.state()["jobs"] if j["id"] == job_id)

    def tray(self, printer_id: str) -> list:
        return self.printer(printer_id)["tray"]

    def collect(self, printer_id: str, request_id: str, expected: list):
        return self.srv.post(
            f"/api/printers/{printer_id}/collect",
            {"request_id": request_id, "expected": expected},
        )


class DocumentTests(BaseCase):
    def test_page_entry_and_finalize(self):
        doc_id = self.make_doc("会议纪要", 3)
        code, doc = self.srv.get(f"/api/documents/{doc_id}")
        self.assertEqual(code, 200)
        self.assertEqual(doc["page_count"], 3)
        self.assertEqual([p["page_no"] for p in doc["pages"]], [1, 2, 3])

        code, doc = self.srv.post(f"/api/documents/{doc_id}/pages/last")
        self.assertEqual(code, 200)
        self.assertEqual(doc["page_count"], 2)

        job = self.finalize(doc_id)
        self.assertEqual(job["page_count"], 2)
        self.assertEqual(job["total_sheets"], 1)
        self.assertEqual(job["status"], "queued")

        # 入队后页面锁定
        code, body = self.srv.post(f"/api/documents/{doc_id}/pages", {"content": "迟到页"})
        self.assertEqual(code, 409, body)

        # 重复提交返回同一作业
        again = self.finalize(doc_id)
        self.assertEqual(again["id"], job["id"])
        self.assertEqual(len(self.state()["jobs"]), 1)

    def test_empty_document_cannot_be_finalized(self):
        _, doc = self.srv.post("/api/documents", {"title": "空文档"})
        code, body = self.srv.post(f"/api/documents/{doc['id']}/finalize")
        self.assertEqual(code, 400, body)
        self.assertEqual(body["code"], "empty_document")

    def test_blank_title_rejected(self):
        code, body = self.srv.post("/api/documents", {"title": "   "})
        self.assertEqual(code, 400, body)


class NormalPrintTests(BaseCase):
    def test_even_pages_two_sheets(self):
        job_id = self.finalize(self.make_doc("偶数页", 4))["id"]
        job = self.start(job_id, "P1")
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 1)

        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["printed_sheets"], 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(self.printer("P1")["state"], "idle")
        self.assertEqual(len(job["segments"]), 1)

    def test_odd_pages_last_back_blank(self):
        job_id = self.finalize(self.make_doc("奇数页", 3))["id"]
        self.start(job_id, "P1")

        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["printed_sheets"], 1)

        # 末张只有正面：出正面后整张完成，背面留白不能单独出
        code, job = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 2)

        rec = job["records"][0]
        self.assertEqual(rec["sheet_no"], 2)
        self.assertEqual(rec["front_page"], 3)
        self.assertIsNone(rec["back_page"])
        self.assertFalse(rec["required_back"])
        self.assertEqual(rec["status"], "complete")

    def test_single_page_document(self):
        job_id = self.finalize(self.make_doc("单页", 1))["id"]
        job = self.start(job_id, "P1")
        self.assertEqual(job["total_sheets"], 1)
        code, job = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")

    def test_back_before_front_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.print_side(job_id, "back", 1)
        self.assertEqual(code, 409, body)

    def test_double_front_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, _ = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 200)
        code, body = self.print_side(job_id, "front", 1)
        self.assertEqual(code, 409, body)

    def test_sheet_mismatch_rejected(self):
        job_id = self.finalize(self.make_doc("双面", 4))["id"]
        self.start(job_id, "P1")
        code, body = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "sheet_mismatch")

    def test_blank_back_rejected(self):
        job_id = self.finalize(self.make_doc("奇数页", 3))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        code, body = self.print_side(job_id, "back", 2)
        self.assertEqual(code, 409, body)


class JamTests(BaseCase):
    def test_half_sheet_jam_and_switch(self):
        """半张卡纸：该张作废并重印两面，续单只派一份。"""
        job_id = self.finalize(self.make_doc("半张卡纸", 6))["id"]
        self.start(job_id, "P1")

        # 第 1 张完整出纸
        self.print_sheet(job_id, 1)

        # 第 2 张只出了正面就卡纸
        code, job = self.print_side(job_id, "front", 2)
        self.assertEqual(code, 200, job)
        code, job = self.srv.post(f"/api/jobs/{job_id}/jam")
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "jammed")
        self.assertEqual(job["printed_sheets"], 1)
        self.assertEqual(self.printer("P1")["state"], "jammed")
        self.assertEqual(len(job["segments"]), 1, "停稳前不得派续单")

        # 停稳前不能换机
        code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "not_stopped")

        # 半张作废记录保留、背面未出
        scrapped = [r for r in job["records"] if r["status"] == "scrapped"]
        self.assertEqual(len(scrapped), 1)
        self.assertEqual(scrapped[0]["sheet_no"], 2)
        self.assertTrue(scrapped[0]["front_printed"])
        self.assertFalse(scrapped[0]["back_printed"])

        # 确认停稳 → 换机
        code, job = self.srv.post(f"/api/jobs/{job_id}/stop")
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["printed_sheets"], 1)

        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "printing")
        self.assertEqual(job["current_sheet"], 2)
        self.assertEqual(job["printed_sheets"], 1)
        cont = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(cont), 1)
        self.assertEqual(cont[0]["printer_id"], "P2")
        self.assertEqual(cont[0]["start_sheet"], 2)

        # 重复换机只保留一份续单
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(len([s for s in job["segments"] if s["kind"] == "continuation"]), 1)

        # 备机从第 2 张起重印两面
        code, body = self.print_side(job_id, "back", 2)
        self.assertEqual(code, 409, f"续单必须先重印正面: {body}")
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

        records = self.state()["records"]
        sheets = [(r["sheet_no"], r["printer_id"], r["status"]) for r in records]
        # 第 1 张 P1 完整；第 2 张 P1 作废、P2 完整；第 3 张 P2 完整
        self.assertIn((1, "P1", "complete"), sheets)
        self.assertIn((2, "P1", "scrapped"), sheets)
        self.assertIn((2, "P2", "complete"), sheets)
        self.assertIn((3, "P2", "complete"), sheets)
        self.assertEqual(len([r for r in records if r["job_id"] == job_id and r["status"] == "complete"]), 3)

    def test_completed_before_stop_are_kept(self):
        """原机停稳前完整出纸的纸张都算数。"""
        job_id = self.finalize(self.make_doc("停稳前出纸", 8))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2):
            self.print_sheet(job_id, sheet)

        # 第 3 张正面卡纸，第 4 张不可能出
        self.print_side(job_id, "front", 3)
        self.srv.post(f"/api/jobs/{job_id}/jam")

        # 停稳前再尝试出纸一律拒绝，已出纸保持
        code, body = self.print_side(job_id, "front", 3)
        self.assertEqual(code, 409, body)
        job = self.job(job_id)
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(job["next_sheet"], 3)

        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["printed_sheets"], 2, "停稳前完整出纸的两张必须保留")
        self.assertEqual(job["current_sheet"], 3)

        for sheet in (3, 4):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 4)

    def test_jam_at_first_sheet_has_no_printed_sheets(self):
        job_id = self.finalize(self.make_doc("首张卡纸", 5))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.assertEqual(self.job(job_id)["printed_sheets"], 0)
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 1)
        job = self.print_sheet(job_id, 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")

    def test_switch_before_start_rejected(self):
        job_id = self.finalize(self.make_doc("未开始", 2))["id"]
        code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409, body)

    def test_jam_twice_and_switch_twice(self):
        """两台机各卡一次，每次停稳后只派一份续单。"""
        job_id = self.finalize(self.make_doc("两次换机", 8))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        self.srv.post(f"/api/jobs/{job_id}/switch", {})

        # 备机第 2 张正面后再次卡纸
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        conts = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(conts), 2)
        self.assertEqual([s["printer_id"] for s in conts], ["P2", "P1"])
        self.assertEqual([s["start_sheet"] for s in conts], [2, 2])
        self.assertEqual(job["current_sheet"], 2)
        self.assertEqual(job["printed_sheets"], 1)

        for sheet in (2, 3):
            job = self.print_sheet(job_id, sheet)
        # 托盘已满（首段的第 1 张 + 续印的第 2、3 张），先整叠取走再印第 4 张
        p1 = self.printer("P1")
        self.assertTrue(p1["tray_full"])
        self.assertEqual([t["sheet_no"] for t in p1["tray"]], [1, 2, 3])
        code, handover = self.collect("P1", "req-jam-twice", [t["attempt_id"] for t in p1["tray"]])
        self.assertEqual(code, 201, handover)
        self.assertEqual(handover["sheet_count"], 3)
        job = self.print_sheet(job_id, 4)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 4)

    def test_cannot_switch_to_same_printer_or_busy_printer(self):
        job1 = self.finalize(self.make_doc("作业一", 6))["id"]
        job2 = self.finalize(self.make_doc("作业二", 4))["id"]
        self.start(job1, "P1")
        self.start(job2, "P2")
        self.print_side(job1, "front", 1)
        self.srv.post(f"/api/jobs/{job1}/jam")
        self.srv.post(f"/api/jobs/{job1}/stop")

        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {"printer_id": "P1"})
        self.assertEqual(code, 400, body)
        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {"printer_id": "P2"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")


class EdgeCaseTests(BaseCase):
    def test_jam_before_last_sheet_of_odd_document(self):
        """奇数页末张（背面留白）在出纸前卡纸：续印只需重出正面。"""
        job_id = self.finalize(self.make_doc("末张卡纸", 5))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_sheet(job_id, 2)
        # 末张尚未完整出纸时卡住，半张作废，整张需重印
        self.srv.post(f"/api/jobs/{job_id}/jam")
        job = self.job(job_id)
        self.assertEqual(job["printed_sheets"], 2)
        self.assertEqual(job["status"], "jammed")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 3)
        code, job = self.print_side(job_id, "front", 3)
        self.assertEqual(code, 200, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)
        rec = job["records"][0]
        self.assertIsNone(rec["back_page"])
        self.assertFalse(rec["required_back"])

    def test_printing_blocked_on_both_printers_after_jam(self):
        job_id = self.finalize(self.make_doc("停稳前禁印", 6))["id"]
        self.start(job_id, "P1")
        self.print_side(job_id, "front", 1)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        for side in ("front", "back"):
            code, body = self.print_side(job_id, side, 1)
            self.assertEqual(code, 409, body)

    def test_collation_order_matches_original_pages(self):
        """出纸记录按张号给出正/背面页码，装订顺序即原页序。"""
        job_id = self.finalize(self.make_doc("装订核对", 5))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2, 3):
            self.print_sheet(job_id, sheet)
        job = self.job(job_id)
        collation = [(c["sheet_no"], c["front_page"], c["back_page"]) for c in job["collation"]]
        self.assertEqual(collation, [(1, 1, 2), (2, 3, 4), (3, 5, None)])


class TrayTests(BaseCase):
    """出纸托盘：满盘续印、整叠取走、交接单幂等。"""

    def test_full_tray_blocks_next_sheet_until_collected(self):
        """满盘先取纸再印下一张；取走的纸照常列入装订清单。"""
        job_id = self.finalize(self.make_doc("满盘续印", 8))["id"]
        self.start(job_id, "P1")
        job = None
        for sheet in (1, 2, 3):
            job = self.print_sheet(job_id, sheet)
        self.assertEqual(job["printed_sheets"], 3)

        p1 = self.printer("P1")
        self.assertTrue(p1["tray_full"])
        self.assertEqual(p1["tray_capacity"], 3)
        self.assertEqual([t["sheet_no"] for t in p1["tray"]], [1, 2, 3])
        self.assertTrue(all(t["job_id"] == job_id for t in p1["tray"]))

        # 盘满，第 4 张不能开印
        code, body = self.print_side(job_id, "front", 4)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "tray_full")

        # 整叠取走，交接单给出作业号和张号
        expected = [t["attempt_id"] for t in p1["tray"]]
        code, handover = self.collect("P1", "req-full-1", expected)
        self.assertEqual(code, 201, handover)
        self.assertEqual(handover["printer_id"], "P1")
        self.assertEqual(handover["sheet_count"], 3)
        self.assertEqual(
            [(s["job_id"], s["sheet_no"]) for s in handover["sheets"]],
            [(job_id, 1), (job_id, 2), (job_id, 3)],
        )
        self.assertEqual(self.tray("P1"), [])

        # 取纸后照常续印
        job = self.print_sheet(job_id, 4)
        self.assertEqual(job["status"], "completed")
        # 取走的 3 张照常列入装订清单
        self.assertEqual([c["sheet_no"] for c in job["collation"]], [1, 2, 3, 4])
        # 第 4 张完整出纸后入盘
        self.assertEqual([t["sheet_no"] for t in self.tray("P1")], [4])

    def test_collect_mismatch_keeps_tray(self):
        """提交清单与盘内不符：拒绝取纸，盘内记录保留。"""
        job_id = self.finalize(self.make_doc("核对不符", 4))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["status"], "completed")
        expected = [t["attempt_id"] for t in self.tray("P1")]
        self.assertEqual(len(expected), 2)

        # 少报一张、多报一张，都被拒绝
        code, body = self.collect("P1", "req-mm-1", expected[:1])
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "tray_mismatch")
        code, body = self.collect("P1", "req-mm-2", expected + [999999])
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "tray_mismatch")

        # 盘内记录保留，也没有生成交接单
        self.assertEqual(len(self.tray("P1")), 2)
        self.assertEqual(self.state()["handovers"], [])

        # 按页面所见重新核对后取纸成功
        code, handover = self.collect("P1", "req-mm-3", expected)
        self.assertEqual(code, 201, handover)
        self.assertEqual(handover["sheet_count"], 2)
        self.assertEqual(self.tray("P1"), [])

    def test_collect_retry_returns_original_handover(self):
        """同一笔取纸重试返回原交接单，不重复核销。"""
        job_id = self.finalize(self.make_doc("取纸重试", 4))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_sheet(job_id, 2)
        expected = [t["attempt_id"] for t in self.tray("P1")]

        code, first = self.collect("P1", "req-retry-1", expected)
        self.assertEqual(code, 201, first)
        code, second = self.collect("P1", "req-retry-1", expected)
        self.assertEqual(code, 200, second)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["sheet_count"], first["sheet_count"])
        self.assertEqual(len(self.state()["handovers"]), 1)
        self.assertEqual(self.tray("P1"), [])

        # 盘已空，换一个请求号也不能再取
        code, body = self.collect("P1", "req-retry-2", expected)
        self.assertEqual(code, 400, body)
        self.assertEqual(body["code"], "empty_tray")

    def test_empty_tray_collect_rejected(self):
        code, body = self.collect("P1", "req-empty-1", [])
        self.assertEqual(code, 400, body)
        self.assertEqual(body["code"], "empty_tray")

    def test_foreign_sheets_block_start_and_switch(self):
        """盘里有别单的纸：不能开打，也不能接续单；本单的纸不挡接续。"""
        job1 = self.finalize(self.make_doc("留纸作业", 6))["id"]
        job2 = self.finalize(self.make_doc("占位作业", 2))["id"]
        job3 = self.finalize(self.make_doc("后续作业", 2))["id"]

        self.start(job1, "P1")
        self.print_sheet(job1, 1)  # P1 盘内留下 job1 第 1 张
        self.print_side(job1, "front", 2)
        self.srv.post(f"/api/jobs/{job1}/jam")
        self.srv.post(f"/api/jobs/{job1}/stop")

        # job2 在 P2 打完，P2 盘内留下 job2 的纸
        self.start(job2, "P2")
        job = self.print_sheet(job2, 1)
        self.assertEqual(job["status"], "completed")

        # job1 换机只能去 P2，但 P2 盘内有别单的纸
        code, body = self.srv.post(f"/api/jobs/{job1}/switch", {})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "tray_occupied")

        # job3 也不能在 P1 开打（P1 盘内有 job1 的纸）
        code, body = self.srv.post(f"/api/jobs/{job3}/start", {"printer_id": "P1"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "tray_occupied")

        # 取走 P2 的纸后，job1 成功换机到 P2
        code, handover = self.collect(
            "P2", "req-foreign-p2", [t["attempt_id"] for t in self.tray("P2")]
        )
        self.assertEqual(code, 201, handover)
        self.assertEqual(
            [(s["job_id"], s["sheet_no"]) for s in handover["sheets"]], [(job2, 1)]
        )
        code, job = self.srv.post(f"/api/jobs/{job1}/switch", {})
        self.assertEqual(code, 200, job)

        # job1 在 P2 再次卡纸停稳；换回 P1 时盘内是本单自己的纸，允许接续
        self.print_side(job1, "front", 2)
        self.srv.post(f"/api/jobs/{job1}/jam")
        self.srv.post(f"/api/jobs/{job1}/stop")
        code, job = self.srv.post(f"/api/jobs/{job1}/switch", {})
        self.assertEqual(code, 200, job)
        cont = [s for s in job["segments"] if s["kind"] == "continuation"]
        self.assertEqual(cont[-1]["printer_id"], "P1")

        # job1 在 P1 续印完成（盘内累计 3 张，恰好满盘）
        job = self.print_sheet(job1, 2)
        job = self.print_sheet(job1, 3)
        self.assertEqual(job["status"], "completed")
        self.assertTrue(self.printer("P1")["tray_full"])

        # 取走 P1 的纸后，job3 可以开打
        code, handover = self.collect(
            "P1", "req-foreign-p1", [t["attempt_id"] for t in self.tray("P1")]
        )
        self.assertEqual(code, 201, handover)
        self.assertEqual(handover["sheet_count"], 3)
        code, job = self.srv.post(f"/api/jobs/{job3}/start", {"printer_id": "P1"})
        self.assertEqual(code, 200, job)

    def test_interleaved_print_collect_retry_and_restart(self):
        """出纸与取纸重试交错；重启后盘内纸和交接单都可查。"""
        job_id = self.finalize(self.make_doc("交错取纸", 8))["id"]
        self.start(job_id, "P1")
        for sheet in (1, 2, 3):
            self.print_sheet(job_id, sheet)
        expected1 = [t["attempt_id"] for t in self.tray("P1")]
        code, h1 = self.collect("P1", "req-mix-1", expected1)
        self.assertEqual(code, 201, h1)

        # 取纸后继续出第 4 张，作业完成，第 4 张入盘
        job = self.print_sheet(job_id, 4)
        self.assertEqual(job["status"], "completed")
        self.assertEqual([t["sheet_no"] for t in self.tray("P1")], [4])

        # 重启：盘内的第 4 张与交接单 h1 都在
        self.srv.close()
        self.srv = ServerFixture(self.db_path)
        self.assertEqual([t["sheet_no"] for t in self.tray("P1")], [4])
        self.assertEqual(len(self.state()["handovers"]), 1)

        # 重启后旧请求号重试仍返回原交接单，不吞掉盘内的第 4 张
        code, h1_again = self.collect("P1", "req-mix-1", expected1)
        self.assertEqual(code, 200, h1_again)
        self.assertEqual(h1_again["id"], h1["id"])
        self.assertEqual(h1_again["sheet_count"], 3)
        self.assertEqual([t["sheet_no"] for t in self.tray("P1")], [4])

        # 新请求号取走第 4 张
        code, h2 = self.collect(
            "P1", "req-mix-2", [t["attempt_id"] for t in self.tray("P1")]
        )
        self.assertEqual(code, 201, h2)
        self.assertEqual([(s["job_id"], s["sheet_no"]) for s in h2["sheets"]], [(job_id, 4)])

        # 再重启：盘空，两张交接单都可查，装订清单与出纸记录完整保留
        self.srv.close()
        self.srv = ServerFixture(self.db_path)
        state = self.state()
        self.assertEqual(self.tray("P1"), [])
        handovers = state["handovers"]
        self.assertEqual(len(handovers), 2)
        by_id = {h["id"]: h for h in handovers}
        self.assertEqual([s["sheet_no"] for s in by_id[h1["id"]]["sheets"]], [1, 2, 3])
        self.assertEqual([s["sheet_no"] for s in by_id[h2["id"]]["sheets"]], [4])
        job = self.job(job_id)
        self.assertEqual([c["sheet_no"] for c in job["collation"]], [1, 2, 3, 4])
        self.assertEqual(
            len([r for r in state["records"] if r["job_id"] == job_id and r["status"] == "complete"]),
            4,
        )

    def test_legacy_records_kept_out_of_tray(self):
        """启用托盘前的完整出纸：记录保留，但不计入盘内。"""
        job_id = self.finalize(self.make_doc("历史出纸", 2))["id"]
        self.start(job_id, "P1")
        job = self.print_sheet(job_id, 1)
        self.assertEqual(job["status"], "completed")
        # 模拟老库：这张纸没有托盘记录
        conn = dbmod.connect(self.db_path)
        try:
            conn.execute("DELETE FROM tray_items")
        finally:
            conn.close()

        state = self.state()
        self.assertEqual(self.tray("P1"), [])
        complete = [
            r for r in state["records"]
            if r["job_id"] == job_id and r["status"] == "complete"
        ]
        self.assertEqual(len(complete), 1, "出纸记录必须保留")
        self.assertEqual([c["sheet_no"] for c in self.job(job_id)["collation"]], [1])

        # 盘空，新作业照常开打
        job2 = self.finalize(self.make_doc("新作业", 2))["id"]
        code, _ = self.srv.post(f"/api/jobs/{job2}/start", {"printer_id": "P1"})
        self.assertEqual(code, 200)


class RestartTests(BaseCase):
    def test_progress_survives_restart(self):
        job_id = self.finalize(self.make_doc("重启续印", 6))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")
        code, job = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 200, job)
        self.assertEqual(job["current_sheet"], 2)

        # 关停服务再启动，数据仍来自同一个 SQLite 文件
        self.srv.close()
        self.srv = ServerFixture(self.db_path)

        state = self.state()
        restored = next(j for j in state["jobs"] if j["id"] == job_id)
        self.assertEqual(restored["status"], "printing")
        self.assertEqual(restored["printed_sheets"], 1)
        self.assertEqual(restored["current_sheet"], 2)
        self.assertEqual(len(restored["segments"]), 2)
        self.assertEqual(self.printer("P2")["job_id"], job_id)
        records = [r for r in state["records"] if r["job_id"] == job_id]
        self.assertTrue(any(r["status"] == "scrapped" for r in records))
        self.assertTrue(any(r["status"] == "complete" for r in records))

        # 重启后继续从第 2 张续印
        job = self.print_sheet(job_id, 2)
        self.assertEqual(job["printed_sheets"], 2)
        job = self.print_sheet(job_id, 3)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["printed_sheets"], 3)

        # 重启后不会重复派续单
        code, _ = self.srv.post(f"/api/jobs/{job_id}/switch", {})
        self.assertEqual(code, 409)


class ConcurrencyTests(BaseCase):
    def test_duplicate_switch_requests_create_one_continuation(self):
        job_id = self.finalize(self.make_doc("并发换机", 8))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_side(job_id, "front", 2)
        self.srv.post(f"/api/jobs/{job_id}/jam")
        self.srv.post(f"/api/jobs/{job_id}/stop")

        results = []
        lock = threading.Lock()

        def worker():
            code, body = self.srv.post(f"/api/jobs/{job_id}/switch", {})
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(code == 200 for code, _ in results), results)
        conts = [s for s in self.job(job_id)["segments"] if s["kind"] == "continuation"]
        self.assertEqual(len(conts), 1)

    def test_printer_cannot_take_two_active_jobs(self):
        job1 = self.finalize(self.make_doc("作业一", 2))["id"]
        job2 = self.finalize(self.make_doc("作业二", 2))["id"]
        self.start(job1, "P1")
        code, body = self.srv.post(f"/api/jobs/{job2}/start", {"printer_id": "P1"})
        self.assertEqual(code, 409, body)
        self.assertEqual(body["code"], "printer_busy")

    def test_concurrent_collect_same_request_returns_one_handover(self):
        """同一笔取纸并发重试：只开立一张交接单，都返回这张单。"""
        job_id = self.finalize(self.make_doc("并发取纸", 4))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_sheet(job_id, 2)
        expected = [t["attempt_id"] for t in self.tray("P1")]

        results = []
        lock = threading.Lock()

        def worker():
            code, body = self.collect("P1", "req-conc-same", expected)
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertTrue(all(code in (200, 201) for code, _ in results), results)
        self.assertEqual(len({body["id"] for _, body in results}), 1, results)
        self.assertEqual(len(self.state()["handovers"]), 1)
        self.assertEqual(self.tray("P1"), [])

    def test_concurrent_collect_different_requests_only_one_wins(self):
        """不同请求号同时取同一台机的盘：只有一笔成功，其余重新核对。"""
        job_id = self.finalize(self.make_doc("并发抢取", 4))["id"]
        self.start(job_id, "P1")
        self.print_sheet(job_id, 1)
        self.print_sheet(job_id, 2)
        expected = [t["attempt_id"] for t in self.tray("P1")]

        results = []
        lock = threading.Lock()

        def worker(i):
            code, body = self.collect("P1", f"req-conc-x{i}", expected)
            with lock:
                results.append((code, body))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        created = [body for code, body in results if code == 201]
        self.assertEqual(len(created), 1, results)
        others = [code for code, _ in results if code != 201]
        self.assertTrue(all(code in (400, 409) for code in others), results)
        self.assertEqual(len(self.state()["handovers"]), 1)
        self.assertEqual(self.tray("P1"), [])


class ServiceDirectTests(unittest.TestCase):
    """直接调用领域层，验证幂等与校验（绕过 HTTP）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "svc.db")
        from printroom import db as dbmod
        dbmod.init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _job(self, pages: int) -> int:
        doc = service.create_document(self.db, "直连")
        for i in range(pages):
            service.add_page(self.db, doc["id"], f"p{i}")
        return service.finalize_document(self.db, doc["id"])["id"]

    def test_jam_idempotent_and_stop_idempotent(self):
        job_id = self._job(4)
        service.start_job(self.db, job_id, "P1")
        service.print_side(self.db, job_id, "front")
        service.report_jam(self.db, job_id)
        service.report_jam(self.db, job_id)  # 重复报告不报错
        job = service.get_job(self.db, job_id)
        self.assertEqual(job["status"], "jammed")
        self.assertEqual(len([r for r in job["records"] if r["status"] == "scrapped"]), 1)

        service.confirm_stopped(self.db, job_id)
        service.confirm_stopped(self.db, job_id)
        job = service.get_job(self.db, job_id)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(len(job["segments"]), 1)

    def test_jam_requires_printing(self):
        job_id = self._job(2)
        with self.assertRaises(service.ServiceError):
            service.report_jam(self.db, job_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
