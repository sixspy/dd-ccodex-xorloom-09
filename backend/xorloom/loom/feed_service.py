"""梳状块投喂服务。"""

from __future__ import annotations

from typing import Any

from xorloom.comb.parser import ParseOutcome, parse_comb_buffer
from xorloom.scrap.box_service import box_scrap
from xorloom.spindle.trace_service import build_trace_from_feed, hex_to_bytes, store_feed


def _scrap_detail(reason: str, label: str, parsed: ParseOutcome) -> str:
    """废块明细：tooth_oob 带上越界齿号/偏移/同源边界，便于废块匣逐条核。"""
    if reason == "tooth_oob":
        rej = next((r for r in parsed.rejections if r.get("code") == "tooth_oob"), None)
        if rej is not None:
            return (
                f"{label} | tooth_oob: tooth_no={rej.get('tooth_no')} "
                f"offset={rej.get('offset')} range=[{rej.get('lower')},{rej.get('upper')}] "
                f"kind={rej.get('kind')} -> 解析停住，越界齿无解析资格"
            )
    return label


def ingest_hex_label(label: str, raw_hex: str) -> dict[str, Any]:
    raw = hex_to_bytes(raw_hex)
    feed_id = store_feed(label, raw)
    # 全链路只解析一次：废块归档、预览迹、HTTP 响应共用同一 ParseOutcome（同源）。
    parsed = parse_comb_buffer(raw)
    if parsed.scrap_reasons:
        for reason in dict.fromkeys(parsed.scrap_reasons):
            box_scrap(feed_id, reason, detail=_scrap_detail(reason, label, parsed))
    trace = build_trace_from_feed(feed_id, parsed=parsed)
    return {
        "feed_id": feed_id,
        "bytes": len(raw),
        "parse_ok": parsed.ok,
        "scrap_reasons": parsed.scrap_reasons,
        "rejections": parsed.rejections,
        "trace": trace,
    }


def list_feeds(limit: int = 40) -> list[dict[str, Any]]:
    from xorloom import db

    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, label, byte_len, created_at FROM comb_feeds ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()