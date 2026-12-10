"""正式切削册 — 默认只读晋升占位。"""

from __future__ import annotations

import json
from typing import Any

from xorloom import db
from xorloom.comb.tooth_gate import is_registered_tooth_no


def list_formal_books(limit: int = 40) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, trace_id, book_no, version, status, promoted_at FROM formal_cuts ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _oob_tooth_numbers_in_summary(summary_json: str | None) -> list[int]:
    """册内齿行面同源复核：迹摘要里任何齿号越界都不得晋升。

    摘要缺失或不可解析时按 fail-closed 处理（返回哨兵值 -1 触发拒绝），
    绝不能只凭 preview_ok 标志位把“没有合法齿名的切削”写进正式册。
    """
    if not summary_json:
        return [-1]
    try:
        summary = json.loads(summary_json)
    except (ValueError, TypeError):
        return [-1]
    bad: list[int] = []
    for tooth in summary.get("teeth") or []:
        try:
            tooth_no = tooth.get("tooth_no")
        except AttributeError:
            return [-1]
        if not is_registered_tooth_no(tooth_no):
            try:
                bad.append(int(tooth_no))
            except (TypeError, ValueError):
                bad.append(-1)
    return bad


def propose_book(trace_id: int, book_no: str, version: int) -> dict[str, Any]:
    """晋升正式册入口 — 当前母仓仅落草稿行，不切正式。

    甲路径（LOOM-OOB-9）：越界齿号在解析闸即无资格；此处再以同一
    tooth_gate 边界复核册内齿行，即使 preview_ok 被异常置绿也拒绝晋升。
    """
    conn = db.connect()
    try:
        trace = conn.execute(
            "SELECT id, preview_ok, summary_json FROM cut_traces WHERE id=?", (trace_id,)
        ).fetchone()
        if not trace:
            return {"ok": False, "error": "trace_missing"}
        bad_numbers = _oob_tooth_numbers_in_summary(trace["summary_json"])
        if bad_numbers:
            return {
                "ok": False,
                "error": "tooth_oob_blocked",
                "reason": "tooth_oob",
                "tooth_numbers": bad_numbers,
                "status": "rejected",
            }
        if not trace["preview_ok"]:
            return {"ok": False, "error": "preview_not_green", "status": "pending"}
        cur = conn.execute(
            "INSERT INTO formal_cuts(trace_id, book_no, version, status) VALUES (?,?,?, 'draft')",
            (trace_id, book_no, version),
        )
        conn.commit()
        return {"ok": True, "formal_id": cur.lastrowid, "status": "draft"}
    finally:
        conn.close()


def book_with_trace(formal_id: int) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT f.id, f.trace_id, f.book_no, f.version, f.status, f.promoted_at, t.summary_json "
            "FROM formal_cuts f LEFT JOIN cut_traces t ON t.id=f.trace_id WHERE f.id=?",
            (formal_id,),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        if row["summary_json"]:
            data["trace_summary"] = json.loads(row["summary_json"])
        data.pop("summary_json", None)
        return data
    finally:
        conn.close()