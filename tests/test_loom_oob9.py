"""LOOM-OOB-9 / xorloom-09 回归套件 — 甲路径「齿号越界禁解析」三面对源一致。

覆盖任务要求的三个假绿面，并全部走真实代码路径（真实解析器、真实 SQLite、
真实 FastAPI ASGI 链路、真实线程并发），不允许只断言标志位：

  1. 齿号词典面：词典键域 == tooth_gate 区间 == MAX_TOOTH_INDEX；
  2. 解析放行面：越界齿在接纳前被闸停，不进 teeth、不继续解析后续记录；
  3. 册内齿行面：迹摘要含越界齿时，即使 preview_ok 被置绿也禁止晋升正式册；
  另含 HTTP 端到端、双会话同号线程并发、连续重放墙钟预算。

这些用例在修复前的基线上会真实失败（解析泄漏 / 脏绿迹可入册）。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from xorloom import db
from xorloom.app import create_app
from xorloom.comb.constants import MAX_TOOTH_INDEX
from xorloom.comb.parser import (
    build_header_bytes,
    build_tooth_record,
    parse_comb_buffer,
)
from xorloom.comb.tooth_dictionary import TOOTH_LABELS, label_for_tooth, resolve_tooth_label
from xorloom.comb.tooth_gate import (
    TOOTH_NUMBER_MAX,
    TOOTH_NUMBER_MIN,
    is_registered_tooth_no,
    tooth_oob_kind,
)
from xorloom.loom import feed_service
from xorloom.spindle import formal_book

OOB_HEAD = 9009
OOB_VALUES = [513, 1024, OOB_HEAD, 65535]
BUDGET_PARSE_2000_S = 2.0
BUDGET_SERVICE_REPLAY_50_S = 10.0


def _oob_stream(tooth_no: int, block_width: int = 48) -> bytes:
    return build_header_bytes(2, block_width, 9011) + build_tooth_record(
        block_width, 1, tooth_no, b"LOOM-OOB-9"
    )


def _count_formal() -> int:
    conn = db.connect()
    try:
        return int(conn.execute("SELECT COUNT(*) AS c FROM formal_cuts").fetchone()["c"])
    finally:
        conn.close()


def _login(client: TestClient) -> str:
    r = client.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


# ---------------------------------------------------------------------------
# 面 1：齿号词典面 —— 唯一边界来源，三面同源
# ---------------------------------------------------------------------------


def test_dictionary_boundary_is_single_source():
    assert TOOTH_NUMBER_MIN == 1
    assert TOOTH_NUMBER_MAX == MAX_TOOTH_INDEX == 512
    assert set(TOOTH_LABELS) == set(range(TOOTH_NUMBER_MIN, TOOTH_NUMBER_MAX + 1))
    assert len(TOOTH_LABELS) == 512


@pytest.mark.parametrize("tooth_no,expected", [(1, True), (512, True), (3, True)])
def test_registered_tooth_inside_boundary(tooth_no: int, expected: bool):
    assert is_registered_tooth_no(tooth_no) is expected
    assert tooth_oob_kind(tooth_no) is None
    assert resolve_tooth_label(tooth_no) == TOOTH_LABELS[tooth_no]
    assert label_for_tooth(tooth_no) == TOOTH_LABELS[tooth_no]


@pytest.mark.parametrize("tooth_no", [0, -1, 513, 1024, OOB_HEAD, 65535])
def test_oob_numbers_have_no_registered_label(tooth_no: int):
    assert is_registered_tooth_no(tooth_no) is False
    assert tooth_oob_kind(tooth_no) is not None
    assert resolve_tooth_label(tooth_no) is None
    # 兜底标签必须显式标明越界，不得伪装成在册齿名
    assert "越界" in label_for_tooth(tooth_no)
    assert label_for_tooth(tooth_no) != TOOTH_LABELS.get(tooth_no, "")


def test_bool_is_not_a_tooth_number():
    assert is_registered_tooth_no(True) is False  # type: ignore[arg-type]
    assert is_registered_tooth_no(False) is False  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 面 2：解析放行面 —— 越界齿连解析资格都没有，当场停住
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tooth_no", OOB_VALUES)
def test_parser_halts_and_excludes_oob_tooth(tooth_no: int):
    parsed = parse_comb_buffer(_oob_stream(tooth_no))
    assert parsed.ok is False
    assert "tooth_oob" in parsed.scrap_reasons
    # 越界齿不得出现在解析齿列表中
    assert parsed.teeth == []
    assert [t.tooth_no for t in parsed.teeth] == []
    # 结构化拒绝记录带同源边界与偏移
    assert len(parsed.rejections) == 1
    rej = parsed.rejections[0]
    assert rej["code"] == "tooth_oob"
    assert rej["tooth_no"] == tooth_no
    assert rej["offset"] == 32  # 32 字节 COMB 头之后
    assert rej["lower"] == 1 and rej["upper"] == 512
    # 停在越界记录上，不得把该定长记录误判成尾随垃圾
    assert "trailing_garbage" not in parsed.scrap_reasons


def test_parser_accepts_upper_boundary_512():
    parsed = parse_comb_buffer(_oob_stream(512))
    assert parsed.ok is True
    assert len(parsed.teeth) == 1
    assert parsed.teeth[0].tooth_no == 512
    assert parsed.teeth[0].parity_ok is True


def test_parser_mixed_stream_stops_at_oob_and_skips_following_records():
    bw = 48
    stream = (
        build_header_bytes(2, bw, 9011)
        + build_tooth_record(bw, 1, 3, b"BEFORE")
        + build_tooth_record(bw, 2, OOB_HEAD, b"OOB")
        + build_tooth_record(bw, 3, 4, b"AFTER")
    )
    parsed = parse_comb_buffer(stream)
    assert "tooth_oob" in parsed.scrap_reasons
    # 只有越界点之前的合法齿 3 被接纳；越界齿 9009 与其后的齿 4 均不得出现
    assert [t.tooth_no for t in parsed.teeth] == [3]
    assert all(t.tooth_no <= MAX_TOOTH_INDEX for t in parsed.teeth)


def test_parser_boundary_tracks_shared_gate_constant():
    # 闸上界 +1 必拒；上界本身必纳 —— 解析面与词典面共用同一常量
    assert "tooth_oob" in parse_comb_buffer(_oob_stream(TOOTH_NUMBER_MAX + 1)).scrap_reasons
    assert parse_comb_buffer(_oob_stream(TOOTH_NUMBER_MAX)).ok is True


# ---------------------------------------------------------------------------
# 面 3 + HTTP 端到端：预览缺席、正式册零增、废块匣有条目、鉴权
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def client():
    return TestClient(create_app())


def test_http_oob_feed_preview_absent_and_book_zero(client: TestClient):
    token = _login(client)
    formal_before = _count_formal()

    r = client.post(
        "/api/loom/feed",
        headers={"X-Xorloom-Token": token},
        json={"label": f"LOOM-OOB-9-HTTP-{OOB_HEAD}", "raw_hex": _oob_stream(OOB_HEAD).hex()},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["parse_ok"] is False
    assert "tooth_oob" in body["scrap_reasons"]
    summary = body["trace"]["summary"]
    assert summary["teeth"] == []
    assert all(t["tooth_no"] <= 512 for t in summary["teeth"])
    assert body["trace"].get("trace_id") is not None
    trace_id = body["trace"]["trace_id"]
    feed_id = body["feed_id"]

    # 预览列表/详情面：迹为红，摘要无越界齿
    traces = client.get("/api/spindle/traces", headers={"X-Xorloom-Token": token}).json()
    row = next(t for t in traces if t["id"] == trace_id)
    assert row["preview_ok"] is False
    assert row["tooth_count"] == 0
    assert [t["tooth_no"] for t in row["summary"]["teeth"]] == []

    # 册内齿行面：越界迹提案入册被拒，正式册零增
    pr = client.post(
        "/api/spindle/formal/propose",
        headers={"X-Xorloom-Token": token},
        json={"trace_id": trace_id, "book_no": "LOOM-OOB-9-HTTP-BOOK", "version": 2},
    )
    assert pr.status_code == 200
    assert pr.json()["ok"] is False
    assert _count_formal() == formal_before

    # 废块匣面：同一投喂留有 tooth_oob 拒绝条
    box = client.get("/api/scrap/box", headers={"X-Xorloom-Token": token}).json()
    assert any(s["feed_id"] == feed_id and s["reason_code"] == "tooth_oob" for s in box)

    # 正式册 API 行数同样零增
    formal_rows = client.get("/api/spindle/formal", headers={"X-Xorloom-Token": token}).json()
    assert all(f["book_no"] != "LOOM-OOB-9-HTTP-BOOK" for f in formal_rows)


def test_feed_endpoint_requires_login(client: TestClient):
    r = client.post("/api/loom/feed", json={"label": "x", "raw_hex": _oob_stream(OOB_HEAD).hex()})
    assert r.status_code == 401


def test_book_gate_blocks_tainted_green_trace_containing_oob():
    """册内齿行面同源复核：即便 preview_ok 被写成 1，摘要含越界齿也禁止入册。

    这是基线假绿的核心：旧 propose_book 只信 preview_ok 标志位，
    脏绿迹（摘要里带着没有齿名的越界切削）会被写成正式册草稿行。
    """
    formal_before = _count_formal()
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO cut_traces(feed_id, tooth_count, spindle_id, summary_json, preview_ok) "
            "VALUES (NULL, 1, 9011, ?, 1)",
            (
                json_dumps(
                    {
                        "teeth": [
                            {
                                "index": 0,
                                "tooth_no": OOB_HEAD,
                                "tooth_label": f"未建档齿{OOB_HEAD}",
                                "parity_ok": True,
                            }
                        ],
                        "parse_ok": True,
                        "scrap_reasons": [],
                    }
                ),
            ),
        )
        tainted_tid = int(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()

    result = formal_book.propose_book(tainted_tid, "LOOM-OOB-9-TAINTED-GREEN", 2)
    assert result["ok"] is False
    assert result["error"] == "tooth_oob_blocked"
    assert OOB_HEAD in result.get("tooth_numbers", [])
    assert _count_formal() == formal_before

    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM formal_cuts WHERE book_no=?",
            ("LOOM-OOB-9-TAINTED-GREEN",),
        ).fetchone()
        assert int(row["c"]) == 0
    finally:
        conn.close()


def test_legitimate_green_trace_still_can_propose_draft():
    """同源闸不得误伤合法齿链路：干净绿迹仍可走原有草稿提案。"""
    formal_before = _count_formal()
    stream = build_header_bytes(2, 48, 9011) + build_tooth_record(48, 1, 7, b"OK")
    res = feed_service.ingest_hex_label("LOOM-OOB-9-VALID", stream.hex())
    assert res["parse_ok"] is True
    tid = res["trace"]["trace_id"]
    out = formal_book.propose_book(tid, "LOOM-OOB-9-VALID-BOOK", 2)
    assert out["ok"] is True, out
    assert _count_formal() == formal_before + 1
    # 测试卫生：删除本用例产生的唯一草稿行，使测试模块对共享库的正式册净增量为 0
    conn = db.connect()
    try:
        conn.execute("DELETE FROM formal_cuts WHERE id=?", (out["formal_id"],))
        conn.commit()
    finally:
        conn.close()
    assert _count_formal() == formal_before


# ---------------------------------------------------------------------------
# 并发双会话同号解析 —— 争用失败现象「册内两行」必须不可能发生
# ---------------------------------------------------------------------------


def test_concurrent_dual_sessions_same_oob_number_zero_book_rows():
    formal_before = _count_formal()
    stream_hex = _oob_stream(OOB_HEAD).hex()

    def worker(i: int) -> dict:
        return feed_service.ingest_hex_label(f"LOOM-OOB-9-CONC-{i}", stream_hex)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert len(results) == 8
    for r in results:
        assert r["parse_ok"] is False
        assert "tooth_oob" in r["scrap_reasons"]
        assert r["trace"]["summary"]["teeth"] == []
        assert r["trace"]["trace_id"] is not None

    assert _count_formal() == formal_before

    tids = [r["trace"]["trace_id"] for r in results]

    def propose(tid: int) -> dict:
        return formal_book.propose_book(tid, f"LOOM-OOB-9-RACE-{tid}", 2)

    with ThreadPoolExecutor(max_workers=8) as pool:
        props = list(pool.map(propose, tids))
    assert all(p["ok"] is False for p in props), props
    assert _count_formal() == formal_before


# ---------------------------------------------------------------------------
# 并列目标：越界齿号连续重放墙钟预算 + 功能侧正式册零增
# ---------------------------------------------------------------------------


def test_oob_gate_replay_wallclock_budget():
    stream = _oob_stream(OOB_HEAD)
    for _ in range(100):
        parse_comb_buffer(stream)
    t0 = time.perf_counter()
    for _ in range(PARSE_REPLAY_N := 2000):
        parse_comb_buffer(stream)
    elapsed = time.perf_counter() - t0
    assert elapsed < BUDGET_PARSE_2000_S, f"2000 次越界解析耗时 {elapsed:.3f}s 超预算"


def test_oob_service_replay_keeps_book_zero_and_budget():
    formal_before = _count_formal()
    t0 = time.perf_counter()
    for i in range(50):
        tooth = OOB_VALUES[i % len(OOB_VALUES)]
        r = feed_service.ingest_hex_label(f"LOOM-OOB-9-REPLAY-{i}", _oob_stream(tooth).hex())
        assert r["parse_ok"] is False
        assert "tooth_oob" in r["scrap_reasons"]
        assert r["trace"]["summary"]["teeth"] == []
    elapsed = time.perf_counter() - t0
    assert elapsed < BUDGET_SERVICE_REPLAY_50_S, f"50 次全链路重放 {elapsed:.3f}s 超预算"
    assert _count_formal() == formal_before


def json_dumps(obj) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False)
