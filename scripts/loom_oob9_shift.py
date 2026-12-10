#!/usr/bin/env python3
"""LOOM-OOB-9 / xorloom-09 班次复现与终态验收（主链路甲：齿号越界禁解析）。

本脚本不做静态结论：它会
  1. 用全新临时 SQLite 库真实拉起 uvicorn 子进程（/workspace/backend）；
  2. 以两个独立登录会话（loom01 的两枚 token）走真实 HTTP；
  3. 分开核验五个页面/面：登录、正式切削册、梳状块投喂、废块匣、温升内存板；
  4. 用“远超词典上界 512”的齿号（头条 9009，电池 513/1024/9009/65535）构造
     校验带合法、结构合法的 COMB+TOTH 流并投喂；
  5. 双会话在屏障后并发解析同一越界齿号；
  6. 连续重放并测墙钟（门控级 + 全链路 HTTP 级），同时核对正式册零增；
  7. 直接打开 SQLite 文件做“册内齿行面”同源复核（不只信 API 标志位）。

甲路径契约（不得与乙路径混用）：
  - 齿号越界 -> 解析在该齿处停住，越界齿不进入 parsed.teeth；
  - 预览迹摘要的 teeth 中不存在任何越界齿；trace preview_ok=0；
  - 正式切削册行数在整个班次中零增长，越界迹提案入册一律被拒；
  - 废块匣留有 tooth_oob 拒绝条（拒绝审计，不是乙路径的隔离晋升）；
  - 并发双会话同号解析不得产生任何正式册行。

退出码：0 = 全部契约成立；1 = 存在失败现象（脚本会逐项打印 FAIL）。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

SHIFT = "LOOM-OOB-9"
CASE_ID = "xorloom-09"
APP_DIR = Path(os.environ.get("LOOM_OOB9_APP_DIR", "/workspace/backend")).resolve()
PORT = int(os.environ.get("LOOM_OOB9_PORT", "14921"))
HOST = "127.0.0.1"
BASE = f"http://{HOST}:{PORT}"

DICT_UPPER = 512  # xorloom.comb.constants.MAX_TOOTH_INDEX / 词典 TOOTH_LABELS 上界
OOB_HEAD = 9009          # 远超上界，且呼应 xorloom-09 / LOOM-OOB-9
OOB_BATTERY = [513, 1024, OOB_HEAD, 65535]
CONCURRENCY = 12
PARSE_REPLAY_N = 2000
HTTP_REPLAY_N = 200
BUDGET_PARSE_MS = 2000.0   # 2000 次门控解析总墙钟预算
BUDGET_HTTP_MS = 15000.0   # 200 次真实 HTTP 投喂总墙钟预算

sys.path.insert(0, str(APP_DIR))
from xorloom.comb.parser import build_header_bytes, build_tooth_record, parse_comb_buffer  # noqa: E402


def oob_stream(tooth_no: int, block_width: int = 48, spindle_id: int = 9011) -> bytes:
    """结构/异或校验全部合法、仅齿号越界的单齿 COMB 流。"""
    header = build_header_bytes(version=2, block_width=block_width, spindle_id=spindle_id)
    tooth = build_tooth_record(block_width, cut_seq=1, tooth_no=tooth_no, payload=b"LOOM-OOB-9")
    return header + tooth


def mixed_stream(head_oob: int) -> bytes:
    """合法齿 3 -> 越界齿 -> 合法齿 4：验证解析在越界齿处停住，其后记录不被解析。"""
    bw = 48
    return (
        build_header_bytes(2, bw, 9011)
        + build_tooth_record(bw, 1, 3, b"BEFORE-OOB")
        + build_tooth_record(bw, 2, head_oob, b"OOB-TOOTH")
        + build_tooth_record(bw, 3, 4, b"AFTER-OOB")
    )


class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.notes: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    def note(self, msg: str) -> None:
        self.notes.append(msg)
        print(f"[NOTE] {msg}")


def wait_health(timeout: float = 40.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            r = httpx.get(f"{BASE}/health", timeout=2.0)
            if r.status_code == 200 and r.json().get("status") == "ok":
                return True
        except Exception:
            time.sleep(0.25)
    return False


def db_counts(db_path: Path) -> dict:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        tables = [r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )]
        out: dict[str, int] = {}
        for t in ["users", "comb_feeds", "cut_traces", "formal_cuts", "scrap_blocks", "thermal_samples"]:
            if t in tables:
                out[t] = int(cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
        return out
    finally:
        con.close()


def trace_teeth_from_db(db_path: Path, trace_ids: list[int]) -> dict[int, list[int]]:
    if not trace_ids:
        return {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        qmarks = ",".join("?" * len(trace_ids))
        rows = con.execute(
            f"SELECT id, summary_json FROM cut_traces WHERE id IN ({qmarks})", trace_ids
        ).fetchall()
        out: dict[int, list[int]] = {}
        for tid, summary_json in rows:
            try:
                summary = json.loads(summary_json)
            except Exception:
                summary = {}
            out[int(tid)] = [int(t.get("tooth_no", -1)) for t in summary.get("teeth", [])]
        return out
    finally:
        con.close()


def trace_id_from_feed_db(db_path: Path, feed_id: int) -> int | None:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT id FROM cut_traces WHERE feed_id=? ORDER BY id DESC LIMIT 1", (feed_id,)
        ).fetchone()
        return int(row[0]) if row else None
    finally:
        con.close()


def scrap_oob_for_feed(db_path: Path, feed_id: int) -> list[dict]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id, reason_code, detail FROM scrap_blocks WHERE feed_id=? AND reason_code='tooth_oob' "
            "ORDER BY id",
            (feed_id,),
        ).fetchall()
        return [{"id": r[0], "reason_code": r[1], "detail": r[2]} for r in rows]
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default="")
    ap.add_argument("--keep-dir", action="store_true", help="保留临时班次目录")
    args = ap.parse_args()

    rep = Report()
    workdir = Path(tempfile.mkdtemp(prefix="loom-oob9-"))
    db_path = workdir / "xorloom.sqlite"
    server_log = workdir / "uvicorn.log"
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    t_wall0 = time.monotonic()

    print(f"=== {SHIFT} / {CASE_ID} 班次复现（甲路径：齿号越界禁解析）===")
    print(f"workdir={workdir} db={db_path} app_dir={APP_DIR} base={BASE}")

    logf = open(server_log, "wb")
    env = os.environ.copy()
    env["XORLOOM_DB"] = str(db_path)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "xorloom.app:app",
            "--host", HOST, "--port", str(PORT), "--app-dir", str(APP_DIR),
        ],
        cwd=str(workdir), env=env, stdout=logf, stderr=subprocess.STDOUT,
    )

    report: dict = {
        "shift": SHIFT, "case_id": CASE_ID, "path": "A_tooth_oob_forbidden_to_parse",
        "started_at": started, "workdir": str(workdir), "db": str(db_path),
        "app_dir": str(APP_DIR), "base": BASE, "oob_head": OOB_HEAD,
        "oob_battery": OOB_BATTERY, "checks": [], "timing": {}, "concurrency": {},
        "pages": {}, "verdict": "FAIL",
    }

    try:
        if not wait_health():
            rep.check("server_health", False, f"uvicorn 未就绪，见 {server_log}")
            print(server_log.read_text(errors="replace")[-4000:])
            return _finish(rep, report, args, t_wall0, proc, logf, workdir, keep=True)

        with httpx.Client(base_url=BASE, timeout=20.0) as http:
            # ---------- 第 1 页：登录（双会话 + 负例 + 鉴权） ----------
            r = http.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
            rep.check("login_A_ok", r.status_code == 200 and bool(r.json().get("token")),
                      f"status={r.status_code}")
            token_a = r.json().get("token", "")

            r = http.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
            rep.check("login_B_second_session_ok", r.status_code == 200 and bool(r.json().get("token")),
                      f"status={r.status_code}")
            token_b = r.json().get("token", "")
            rep.check("dual_session_tokens_distinct", bool(token_a) and token_a != token_b,
                      "两枚独立会话 token")

            r = http.post("/api/auth/login", json={"username": "loom01", "password": "wrong-pass"})
            rep.check("login_wrong_password_rejected", r.status_code == 403, f"status={r.status_code}")

            r = http.get("/api/auth/me", headers={"X-Xorloom-Token": token_a})
            rep.check("auth_me_ok", r.status_code == 200 and r.json().get("username") == "loom01",
                      f"status={r.status_code}")

            r = http.get("/api/spindle/formal")
            rep.check("formal_requires_token", r.status_code == 401, f"status={r.status_code}")

            ha = {"X-Xorloom-Token": token_a}
            hb = {"X-Xorloom-Token": token_b}

            # ---------- 五页解析前快照（册内齿行已知） ----------
            pre = db_counts(db_path)
            formal_pre_api = len(http.get("/api/spindle/formal", headers=ha).json())
            traces_pre_api = len(http.get("/api/spindle/traces", headers=ha).json())
            feeds_pre_api = len(http.get("/api/loom/feeds", headers=ha).json())
            scrap_pre_api = len(http.get("/api/scrap/box", headers=ha).json())
            heat_pre_api = len(http.get("/api/heat/board", headers=ha).json())
            report["pages"]["pre_snapshot"] = {
                "formal_api": formal_pre_api, "traces_api": traces_pre_api,
                "feeds_api": feeds_pre_api, "scrap_api": scrap_pre_api,
                "heat_api": heat_pre_api, "db": pre,
            }
            rep.check("page_login_available", True, "登录/鉴权面已核")
            rep.check("page_formal_readable", http.get("/api/spindle/formal", headers=ha).status_code == 200)
            rep.check("page_feed_readable", http.get("/api/loom/feeds", headers=ha).status_code == 200)
            rep.check("page_scrap_readable", http.get("/api/scrap/box", headers=ha).status_code == 200)
            rep.check("page_heat_readable", http.get("/api/heat/board", headers=ha).status_code == 200)
            rep.note(f"解析前正式册 API 行数={formal_pre_api} DB formal_cuts={pre.get('formal_cuts', 0)}")

            def post_oob(token: str, tooth: int, label: str | None = None):
                stream = oob_stream(tooth)
                return http.post(
                    "/api/loom/feed", headers={"X-Xorloom-Token": token},
                    json={"label": label or f"{SHIFT}/tooth-{tooth}", "raw_hex": stream.hex()},
                )

            def assert_oob_contract(prefix: str, resp: httpx.Response, tooth: int) -> dict:
                ok_http = resp.status_code == 200
                body = resp.json() if ok_http else {}
                rep.check(f"{prefix}:http_200", ok_http, f"status={resp.status_code} body={resp.text[:200]}")
                rep.check(f"{prefix}:parse_ok_false", body.get("parse_ok") is False,
                          f"parse_ok={body.get('parse_ok')}")
                reasons = body.get("scrap_reasons") or []
                rep.check(f"{prefix}:reason_tooth_oob", "tooth_oob" in reasons, f"reasons={reasons}")
                summary = (body.get("trace") or {}).get("summary") or {}
                teeth = summary.get("teeth") or []
                leaked = [t for t in teeth if int(t.get("tooth_no", -1)) > DICT_UPPER
                          or int(t.get("tooth_no", -1)) == tooth]
                rep.check(f"{prefix}:oob_absent_from_preview_teeth", not leaked,
                          f"teeth={[t.get('tooth_no') for t in teeth]} leaked={[t.get('tooth_no') for t in leaked]}")
                rep.check(f"{prefix}:preview_flag_red", summary.get("parse_ok") is False
                          or body.get("trace", {}).get("summary", {}).get("parse_ok") is False,
                          f"summary.parse_ok={summary.get('parse_ok')}")
                tid = (body.get("trace") or {}).get("trace_id")
                fid = body.get("feed_id")
                if tid is None and fid is not None:
                    tid = trace_id_from_feed_db(db_path, int(fid))
                return {"body": body, "trace_id": tid, "feed_id": fid, "teeth": teeth}

            # ---------- 头条复现：9009 ----------
            r = post_oob(token_a, OOB_HEAD, label=f"{SHIFT}-HEAD-{OOB_HEAD}")
            head = assert_oob_contract("HEAD-9009", r, OOB_HEAD)
            head_fid = head["feed_id"]
            head_tid = head["trace_id"]
            rep.check("HEAD:single_oob_yields_zero_preview_teeth", head["teeth"] == [],
                      f"teeth={[t.get('tooth_no') for t in head['teeth']]}")
            if head_fid is not None:
                scrap_rows = scrap_oob_for_feed(db_path, int(head_fid))
                rep.check("HEAD:scrap_box_has_tooth_oob_entry", len(scrap_rows) >= 1,
                          f"scrap={scrap_rows}")
                # 废块匣 API 面当场可见（此时列表尚未被重放刷掉）
                box = http.get("/api/scrap/box", headers=ha).json()
                hit = [s for s in box if s.get("feed_id") == head_fid and s.get("reason_code") == "tooth_oob"]
                rep.check("HEAD:scrap_api_surfaces_oob", bool(hit),
                          f"api_hit={[{k: s.get(k) for k in ('id','reason_code','reason_label','detail')} for s in hit]}")

            # 预览列表页面对该迹的呈现
            if head_tid is not None:
                tr = http.get(f"/api/spindle/traces", headers=ha).json()
                row = next((t for t in tr if t["id"] == head_tid), None)
                if row is None:
                    # 列表只回最新 50 条；头条在并发/重放之前，此刻应在
                    rep.check("HEAD:trace_list_row_red", False, f"trace_id={head_tid} 未在最新列表")
                else:
                    rep.check("HEAD:trace_list_preview_ok_false", row.get("preview_ok") is False,
                              f"preview_ok={row.get('preview_ok')} tooth_count={row.get('tooth_count')}")
                    nums = [t.get("tooth_no") for t in row["summary"].get("teeth", [])]
                    rep.check("HEAD:trace_list_summary_oob_free",
                              all(n <= DICT_UPPER for n in nums) and OOB_HEAD not in nums, f"nums={nums}")

            # 册内齿行面：对越界迹提案入册必须被拒（API + 双会话各一次）
            if head_tid is not None:
                rp = http.post("/api/spindle/formal/propose", headers=ha,
                               json={"trace_id": head_tid, "book_no": f"{SHIFT}-BOOK-A", "version": 2})
                pb = rp.json()
                rep.check("HEAD:propose_refused_sessionA", rp.status_code == 200 and pb.get("ok") is False,
                          f"status={rp.status_code} body={pb}")
                rp2 = http.post("/api/spindle/formal/propose", headers=hb,
                                json={"trace_id": head_tid, "book_no": f"{SHIFT}-BOOK-B", "version": 2})
                pb2 = rp2.json()
                rep.check("HEAD:propose_refused_sessionB", rp2.status_code == 200 and pb2.get("ok") is False,
                          f"status={rp2.status_code} body={pb2}")

            formal_after_head = len(http.get("/api/spindle/formal", headers=ha).json())
            rep.check("FORMAL:zero_growth_after_head", formal_after_head == formal_pre_api,
                      f"before={formal_pre_api} after={formal_after_head}")

            # ---------- 越界电池：边界值与极值全部同契约 ----------
            battery_summary = []
            for i, tooth in enumerate(OOB_BATTERY):
                tok = token_a if i % 2 == 0 else token_b
                rr = post_oob(tok, tooth, label=f"{SHIFT}-BAT{i}-{tooth}")
                info = assert_oob_contract(f"BAT-{tooth}", rr, tooth)
                battery_summary.append({"tooth": tooth, "feed_id": info["feed_id"], "trace_id": info["trace_id"]})
                fm = len(http.get("/api/spindle/formal", headers=ha).json())
                rep.check(f"FORMAL:zero_growth_after_battery_{tooth}", fm == formal_pre_api,
                          f"formal={fm} before={formal_pre_api}")

            # 边界内侧 512 必须仍是合法齿（同源上界的另一侧）
            r512 = http.post("/api/loom/feed", headers=ha, json={
                "label": f"{SHIFT}-BOUNDARY-512",
                "raw_hex": oob_stream(512).hex(),
            })
            b512 = r512.json()
            rep.check("BOUNDARY:tooth_512_accepted", r512.status_code == 200 and b512.get("parse_ok") is True
                      and [t["tooth_no"] for t in b512["trace"]["summary"]["teeth"]] == [512],
                      f"parse_ok={b512.get('parse_ok')} teeth={[t.get('tooth_no') for t in (b512.get('trace') or {}).get('summary', {}).get('teeth', [])]}")

            # 混合流：越界齿之后的记录不得被继续解析
            ms = mixed_stream(OOB_HEAD)
            parsed_mix = parse_comb_buffer(ms)  # 门控级同源直测
            mix_nums = [t.tooth_no for t in parsed_mix.teeth]
            rep.check("GATE:mixed_stream_halts_at_oob",
                      "tooth_oob" in parsed_mix.scrap_reasons and mix_nums == [3],
                      f"teeth={mix_nums} reasons={parsed_mix.scrap_reasons}")

            # ---------- 并发双会话：同一越界齿号，屏障齐发 ----------
            barrier = threading.Barrier(CONCURRENCY)
            conc_results: list[dict] = []

            def conc_worker(i: int) -> dict:
                tok = token_a if i % 2 == 0 else token_b
                barrier.wait()
                t0 = time.monotonic()
                rr = http.post(
                    "/api/loom/feed", headers={"X-Xorloom-Token": tok},
                    json={"label": f"{SHIFT}-CONC-{i}-{OOB_HEAD}", "raw_hex": oob_stream(OOB_HEAD).hex()},
                )
                dt = time.monotonic() - t0
                bj = rr.json() if rr.status_code == 200 else {}
                teeth = (bj.get("trace") or {}).get("summary", {}).get("teeth", [])
                return {
                    "i": i, "session": "A" if i % 2 == 0 else "B",
                    "status": rr.status_code, "elapsed_ms": round(dt * 1000, 2),
                    "parse_ok": bj.get("parse_ok"), "reasons": bj.get("scrap_reasons"),
                    "feed_id": bj.get("feed_id"),
                    "trace_id": (bj.get("trace") or {}).get("trace_id"),
                    "teeth": [t.get("tooth_no") for t in teeth],
                    "leaked": [t.get("tooth_no") for t in teeth if int(t.get("tooth_no", 0)) > DICT_UPPER],
                    "error": rr.text[:300] if rr.status_code != 200 else "",
                }

            t_conc0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                conc_results = list(pool.map(conc_worker, range(CONCURRENCY)))
            conc_wall = time.monotonic() - t_conc0
            report["concurrency"] = {
                "n": CONCURRENCY, "same_tooth": OOB_HEAD, "wall_ms": round(conc_wall * 1000, 1),
                "results": conc_results,
            }
            all_http = all(c["status"] == 200 for c in conc_results)
            all_rejected = all(c["parse_ok"] is False and "tooth_oob" in (c["reasons"] or []) for c in conc_results)
            no_leak = all(not c["leaked"] for c in conc_results)
            rep.check("CONC:all_requests_200", all_http,
                      f"statuses={[c['status'] for c in conc_results]}")
            rep.check("CONC:all_oob_rejected_at_gate", all_rejected,
                      f"parse_ok={[c['parse_ok'] for c in conc_results]} reasons={[c['reasons'] for c in conc_results]}")
            rep.check("CONC:no_oob_tooth_in_any_preview", no_leak,
                      f"leaks={[c['leaked'] for c in conc_results if c['leaked']]}")

            # 并发后册内行数（争用失败现象：册内两行 -> 必须零增量）
            formal_conc_api = len(http.get("/api/spindle/formal", headers=ha).json())
            db_after_conc = db_counts(db_path)
            rep.check("CONC:formal_book_zero_rows_after_dual_session_race",
                      formal_conc_api == formal_pre_api and db_after_conc.get("formal_cuts", 0) == pre.get("formal_cuts", 0),
                      f"api={formal_conc_api} pre_api={formal_pre_api} db_formal={db_after_conc.get('formal_cuts')} pre_db={pre.get('formal_cuts', 0)}")

            # 对并发产生的越界迹并发提案入册，双会话全部被拒
            conc_tids = []
            for c in conc_results:
                tid = c["trace_id"]
                if tid is None and c["feed_id"] is not None:
                    tid = trace_id_from_feed_db(db_path, int(c["feed_id"]))
                if tid is not None:
                    conc_tids.append(tid)

            def propose_worker(item: tuple[int, int]) -> dict:
                idx, tid = item
                tok = token_a if idx % 2 == 0 else token_b
                rr = http.post("/api/spindle/formal/propose", headers={"X-Xorloom-Token": tok},
                               json={"trace_id": tid, "book_no": f"{SHIFT}-CONC-BOOK-{idx}", "version": 2})
                try:
                    pj = rr.json()
                except Exception:
                    pj = {}
                return {"idx": idx, "tid": tid, "status": rr.status_code, "ok": pj.get("ok"), "body": pj}

            with ThreadPoolExecutor(max_workers=max(1, len(conc_tids))) as pool:
                prop_results = list(pool.map(propose_worker, list(enumerate(conc_tids))))
            report["concurrency"]["propose_results"] = prop_results
            rep.check("CONC:all_concurrent_proposals_refused",
                      all(p["status"] == 200 and p["ok"] is False for p in prop_results),
                      f"results={[(p['tid'], p['ok'], p['body']) for p in prop_results]}")
            formal_after_conc_propose = len(http.get("/api/spindle/formal", headers=ha).json())
            rep.check("CONC:formal_still_zero_after_racing_proposals",
                      formal_after_conc_propose == formal_pre_api,
                      f"before={formal_pre_api} after={formal_after_conc_propose}")

            # DB 同源复核：本班次所有新迹的 teeth 均无越界齿
            shift_feed_ids = [head_fid] + [b["feed_id"] for b in battery_summary] + [c["feed_id"] for c in conc_results]
            shift_feed_ids = [int(f) for f in shift_feed_ids if f is not None]
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                qmarks = ",".join("?" * len(shift_feed_ids))
                trows = con.execute(
                    f"SELECT id, summary_json FROM cut_traces WHERE feed_id IN ({qmarks})", shift_feed_ids
                ).fetchall()
            finally:
                con.close()
            db_leaks: list = []
            for tid, sj in trows:
                summ = json.loads(sj)
                for t in summ.get("teeth", []):
                    if int(t.get("tooth_no", -1)) > DICT_UPPER:
                        db_leaks.append({"trace_id": tid, "tooth_no": t.get("tooth_no")})
            rep.check("DB-SOURCE:every_shift_trace_summary_oob_free", not db_leaks, f"db_leaks={db_leaks}")

            # ---------- 温升内存板：越界链路不得污染该页；其自身采样面仍可用 ----------
            heat_after_oob = len(http.get("/api/heat/board", headers=ha).json())
            rep.check("HEAT:board_unchanged_by_oob_replay", heat_after_oob == heat_pre_api,
                      f"before={heat_pre_api} after={heat_after_oob}")
            rh = http.post("/api/heat/sample", headers=ha, json={
                "loom_id": 9, "mem_kb": 700, "threshold_kb": 1024,
                "chunk_hex": [oob_stream(OOB_HEAD)[:16].hex()],
            })
            hj = rh.json()
            rep.check("HEAT:sample_write_path_green", rh.status_code == 200 and hj.get("kit_green") is True,
                      f"status={rh.status_code} body={hj}")
            heat_rows = http.get("/api/heat/board", headers=ha).json()
            rep.check("HEAT:board_shows_new_sample", any(h.get("id") == hj.get("id") for h in heat_rows),
                      f"new_id={hj.get('id')}")
            report["pages"]["heat"] = {"before": heat_pre_api, "after_oob": heat_after_oob,
                                        "after_sample": len(heat_rows)}

            # ---------- 并列目标 1：越界齿号连续重放墙钟预算 ----------
            gate_stream = oob_stream(OOB_HEAD)
            for _ in range(100):
                parse_comb_buffer(gate_stream)
            t0 = time.monotonic()
            for _ in range(PARSE_REPLAY_N):
                parse_comb_buffer(gate_stream)
            parse_total_ms = (time.monotonic() - t0) * 1000.0
            report["timing"]["parse_gate"] = {
                "n": PARSE_REPLAY_N, "total_ms": round(parse_total_ms, 2),
                "avg_us": round(parse_total_ms * 1000 / PARSE_REPLAY_N, 2),
                "budget_ms": BUDGET_PARSE_MS,
            }
            rep.check("PERF:parse_replay_within_budget", parse_total_ms <= BUDGET_PARSE_MS,
                      f"{PARSE_REPLAY_N} 次门控解析 {parse_total_ms:.1f}ms / 预算 {BUDGET_PARSE_MS:.0f}ms")

            # 全链路 HTTP 连续重放（轮换越界号），结束后正式册必须仍零增
            http_nums = [OOB_BATTERY[i % len(OOB_BATTERY)] for i in range(HTTP_REPLAY_N)]
            t0 = time.monotonic()
            http_fail = 0
            for i, tooth in enumerate(http_nums):
                rr = post_oob(token_a if i % 2 == 0 else token_b, tooth, label=f"{SHIFT}-REPLAY-{i}")
                if rr.status_code != 200 or rr.json().get("parse_ok") is not False \
                        or "tooth_oob" not in (rr.json().get("scrap_reasons") or []):
                    http_fail += 1
            http_total_ms = (time.monotonic() - t0) * 1000.0
            formal_after_replay = len(http.get("/api/spindle/formal", headers=ha).json())
            db_final = db_counts(db_path)
            report["timing"]["http_chain"] = {
                "n": HTTP_REPLAY_N, "total_ms": round(http_total_ms, 2),
                "avg_ms": round(http_total_ms / HTTP_REPLAY_N, 3),
                "budget_ms": BUDGET_HTTP_MS, "failures": http_fail,
            }
            rep.check("PERF:http_replay_within_budget", http_total_ms <= BUDGET_HTTP_MS,
                      f"{HTTP_REPLAY_N} 次真实投喂 {http_total_ms:.1f}ms / 预算 {BUDGET_HTTP_MS:.0f}ms")
            rep.check("PERF:http_replay_all_rejected", http_fail == 0, f"failures={http_fail}")
            rep.check("FORMAL:zero_growth_after_continuous_replay",
                      formal_after_replay == formal_pre_api and db_final.get("formal_cuts", 0) == pre.get("formal_cuts", 0),
                      f"api_before={formal_pre_api} api_after={formal_after_replay} db_formal={db_final.get('formal_cuts')}")

            report["pages"]["final"] = {
                "formal_api": formal_after_replay,
                "feeds_api_latest": len(http.get("/api/loom/feeds", headers=ha).json()),
                "scrap_api_latest": len(http.get("/api/scrap/box", headers=ha).json()),
                "heat_api": len(http.get("/api/heat/board", headers=ha).json()),
                "db": db_final,
            }

        failed = [c for c in rep.checks if not c["ok"]]
        report["checks"] = rep.checks
        report["verdict"] = "PASS" if not failed else "FAIL"
        report["duration_s"] = round(time.monotonic() - t_wall0, 2)
        return _finish(rep, report, args, t_wall0, proc, logf, workdir, keep=args.keep_dir or bool(failed))

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        rep.check("shift_exception", False, repr(exc))
        report["checks"] = rep.checks
        report["verdict"] = "ERROR"
        report["duration_s"] = round(time.monotonic() - t_wall0, 2)
        return _finish(rep, report, args, t_wall0, proc, logf, workdir, keep=True)


def _finish(rep: Report, report: dict, args: argparse.Namespace, t0: float,
            proc: subprocess.Popen, logf, workdir: Path, keep: bool) -> int:
    try:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    finally:
        logf.close()
    report.setdefault("checks", rep.checks)
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[REPORT] {args.report}")
    print(f"=== 班次结论：{report['verdict']} （{sum(1 for c in rep.checks if c['ok'])} passed / "
          f"{sum(1 for c in rep.checks if not c['ok'])} failed，耗时 {report.get('duration_s')}s）===")
    print(f"=== 服务器日志：{report.get('workdir', workdir)}/uvicorn.log ===")
    if not keep:
        import shutil
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print(f"=== 保留班次目录：{workdir} ===")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
