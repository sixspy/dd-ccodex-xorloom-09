# LOOM-OOB-9 / xorloom-09 验收报告

- 班次：`LOOM-OOB-9`　编号：`xorloom-09`　刀号：9 `tooth_oob`（齿号越界）
- 主链路（唯一结局）：**甲路径「齿号越界禁解析」**。不实现、不混用乙路径的「废块匣隔离 + 确认晋升」。
- 验证方式：真实启动 uvicorn 子进程走 HTTP、真实 SQLite、真实线程并发、真实墙钟测量；未仅凭静态阅读下结论。
- 终态结果：班次脚本 **64 项检查全部 PASS（退出码 0）**；`pytest -q` **51 passed**（原 26 + 新增 25）。

## 1. 修复前复现（红色证据）

用结构与异或校验均合法、仅齿号越界的 COMB+TOTH 流（头条 `9009`，电池 `513/1024/9009/65535`）
对未修改的基线代码运行 `scripts/loom_oob9_shift.py`，结论 **FAIL（10/64）**：

- `HEAD-9009:oob_absent_from_preview_teeth`：预览齿行为 `[9009]`（故障现象「那一齿还在闪」）。
- 电池四个越界号全部泄漏进预览 `teeth`；持久化到 `cut_traces.summary_json` 的 17 条迹均含越界齿（`DB-SOURCE` 检查失败）。
- 混合流 `合法齿3 → 越界9009 → 合法齿4` 解析出 `[3, 9009, 4]`：解析在越界后仍往下走（`GATE:mixed_stream_halts_at_oob` 失败）。
- 12 个双会话屏障并发请求，预览全部含 `9009`（`CONC:no_oob_tooth_in_any_preview` 失败）。
- 现有测试套件 26 项全绿——典型假绿：只断言 `parse_ok is False` / 原因码，却不检查越界齿是否仍在 `teeth`、预览与册门是否同源。

## 2. 三个假绿面的根因（边界不同源）

| 面 | 基线缺陷 |
| --- | --- |
| 齿号词典面 | `TOOTH_LABELS` 键域 1..512 与常量 `MAX_TOOTH_INDEX=512` 是两个独立来源；`label_for_tooth(9009)` 返回 `未建档齿9009`，为越界齿伪造齿名 |
| 解析放行面 | `parser.py` 对 `tooth_no > 512` 仅追加 `tooth_oob` 原因，**仍把该齿 append 进 `out.teeth` 并继续循环**；下游预览/响应直接消费 `parsed.teeth` |
| 册内齿行面 | `formal_book.propose_book` 只信 `cut_traces.preview_ok` 标志位，对摘要里的齿行没有任何同源边界复核；脏绿迹（`preview_ok=1` 但摘要含越界齿）可写成正式册草稿 |

另有两处健壮性缺口：投喂链对同一流解析两次（归档一次、建迹再解析一次），存在结果分叉可能；
SQLite 未设 `busy_timeout`/WAL，双会话并发写入依赖默认锁等待。

## 3. 修复：三面共用同一资格闸（同源一致）

新增 `backend/xorloom/comb/tooth_gate.py` 作为**唯一齿号边界来源**：

- 区间 `[TOOTH_NUMBER_MIN=1, TOOTH_NUMBER_MAX=MAX_TOOTH_INDEX=512]`；
- `is_registered_tooth_no()`（严格 int，排除 bool）、`tooth_oob_kind()`（`tooth_oob_above_upper` / `tooth_oob_below_lower` / `tooth_oob_invalid_type`，对外主原因仍为 `tooth_oob`）。

各面接线：

1. **词典面** `comb/tooth_dictionary.py`：导入期断言 `set(TOOTH_LABELS) == range(1,513)`，漂移即启动失败；新增 `resolve_tooth_label()`，越界返回 `None`；`label_for_tooth()` 对越界返回显式 `越界未建档齿N`，绝不冒充在册齿名。
2. **解析放行面** `comb/parser.py`：`ParseOutcome` 新增 `rejections`；每条 TOTH 在**接纳进 `teeth` 之前**过闸——越界即记录 `tooth_oob` + 结构化拒绝（`tooth_no/offset/index/lower/upper/kind`），不加入齿列表、不推进游标、`break` 停住；硬停时不再把停点处的定长记录误判为 `trailing_garbage`。
3. **预览面** `spindle/trace_service.py`：`build_trace_from_feed(feed_id, parsed=None)` 复用投喂服务的同一次 `ParseOutcome`；齿映射前用同一闸再过滤一次；摘要携带 `rejections`；返回 `trace_id`；`tooth_count` 按准入齿计数。
4. **投喂面** `loom/feed_service.py`：单次解析贯通废块归档与迹构造；`tooth_oob` 废块明细写入越界号、偏移与同源区间；响应新增 `rejections`。
5. **册内齿行面** `spindle/formal_book.py`：晋升前解析 `summary_json`，用同一 `is_registered_tooth_no` 复核每个齿行；含越界齿或摘要不可解析（fail-closed）一律返回 `{ok:false, error:"tooth_oob_blocked"}`，且该判断先于 `preview_ok`——标志被置绿也不能把越界齿晋升入册。合法绿迹的原有草稿提案路径保持可用。
6. **并发底座** `db.py`：连接 `timeout=10` + `PRAGMA busy_timeout=8000`；`init_schema` 设 `journal_mode=WAL`、`synchronous=NORMAL`。

结局边界：废块匣中的 `tooth_oob` 行是**解析拒绝审计**（系统既有「解析失败即归档」行为，明细可追溯到具体越界号与偏移）；
越界齿本身不获得解析资格、不出现在预览齿行、不进入正式册。未新增任何「暂存越界齿待确认晋升」的乙路径机制。

## 4. 五页分开核验（终态 `shift-final.json`，64/64 PASS）

| 页面/面 | 核验内容与终态证据 |
| --- | --- |
| 登录 | `loom01/loom01` 两次登录得到两枚不同 token（双会话）；错误口令 `403`；`/api/auth/me` 200；无 token 访问正式册 `401` |
| 正式切削册 | 班前 API 与 SQLite 直查 `formal_cuts=0`；头条/电池/边界/12 并发/200 次重放后始终 `0` 增；对越界迹的单会话与并发提案全部 `ok:false`（`preview_not_green`）；脏绿摘要由 `tooth_oob_blocked` 拦截 |
| 梳状块投喂 | 每个越界提交 HTTP 200、`parse_ok=false`、`scrap_reasons=["tooth_oob"]`、响应 `teeth=[]`；边界齿 `512` 正常 `parse_ok=true` 且齿行 `[512]`；混合流只接纳越界前的合法齿 `[3]` |
| 废块匣 | 每个越界 feed 均有 `reason_code=tooth_oob` 条，明细含 `tooth_no/offset=32/range=[1,512]`；`/api/scrap/box` 返回 `reason_label=齿号越界` |
| 温升内存板 | 全部越界重放前后 `thermal_samples` 计数不变（1→1）；`POST /api/heat/sample`（700KB/1024 阈）返回 `kit_green=true`，板上可见新行（2） |

数据库同源复核：班次产生的全部 `cut_traces.summary_json` 逐条解析，`teeth` 中无任何 `tooth_no > 512`（`DB-SOURCE` 检查 `db_leaks=[]`）。

## 5. 并发双会话与并列性能目标

- 并发：`Barrier(12)` 后两个会话 token 轮换、同时 POST 同一 `9009` 流——12/12 HTTP 200、12/12 门控拒绝、预览零泄漏；随后对 12 条越界迹并发提案入册，12/12 被拒；`formal_cuts` 零增。班次并发段墙钟 429ms。
  另有 `tests/test_loom_oob9.py::test_concurrent_dual_sessions_same_oob_number_zero_book_rows` 以 8 线程直调服务层 + 并发提案覆盖同一争用面。
- 墙钟预算（脚本内置阈值，实测远低于预算）：
  - 门控级连续重放 **2000 次** `parse_comb_buffer(9009流)`：总 **10.56ms**，均 **5.28µs/次**（预算 2000ms；基线对照 33.78ms）。
  - 全链路 HTTP 连续重放 **200 次**（轮换 513/1024/9009/65535，每次含投喂落库+解析+废块+建迹）：总 **5.71s**，均 **28.55ms/次**，0 次放行，结束后正式册仍零增（预算 15s；基线对照 9.73s）。

## 6. 反假绿与复现命令

- 新增 `tests/test_loom_oob9.py`（25 项）：词典同源/边界参数化、解析硬停与结构化拒绝、混合流截断、HTTP 端到端、401、**脏绿迹册门拦截**、合法绿迹可提案（用例后自清正式行）、8 线程并发、两级墙钟预算。
- 红→绿证据：新套件在修复前的代码树上运行 `10 failed, 15 passed`（失败正落在解析泄漏、HTTP 预览、脏绿入册、并发、重放泄漏）；修复后 `25 passed`；全量 `51 passed`。
- 册门变异验证：仅把 `formal_book.py` 回退为基线版本，`test_book_gate_blocks_tainted_green_trace_containing_oob` 立即 FAILED；恢复修复版后 PASSED。
- 启动形态验证：按 `Dockerfile` 的 CMD 以 `cwd=/workspace`、`uvicorn xorloom.app:app --host 0.0.0.0 --port 14911 --app-dir backend` 实启，`GET /` 200（含页面标题）、登录与 9009 投喂契约全部通过。

```bash
# 1) 全量测试（含 LOOM-OOB-9 回归）
python -m pytest -q

# 2) 真实服务班次复现/验收（自动起 uvicorn 子进程、临时库、双会话、并发、性能）
python scripts/loom_oob9_shift.py --report shift-final.json
#   退出码 0 = 甲路径全部契约成立；1 = 存在失败现象
```

本环境使用的解释器/依赖：`/home/node/.venvs/xorloom`（按 `requirements.txt` 锁定版本安装：fastapi 0.115.6、pytest 8.3.4、httpx 0.28.1 等）。
基线与终态原始报告：`/home/node/loom_oob9/shift-baseline.json`（FAIL）、`shift-final.json`（PASS）。
