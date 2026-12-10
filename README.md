# Xorloom（45）— 数控主轴黑匣

**所属领域**：系统与存储  
**子方向**：畸形字节流对抗编解码（定长梳状块 COMB + 异或校验带）

## 启动

```bash
docker compose up -d --build
```

浏览器访问 [http://127.0.0.1:14919](http://127.0.0.1:14919)  
默认账号：`loom01` / `loom01`

本地开发（免容器）：

```bash
pip install -r requirements.txt
set XORLOOM_DB=data/xorloom.sqlite
uvicorn xorloom.app:app --app-dir backend --reload --port 14911
```

## 页面

登录、梳状块投喂、切削迹预览、正式切削册、废块匣、温升内存板

## 测试

```bash
pytest -q
```

### LOOM-OOB-9 / xorloom-09（齿号越界禁解析 · 甲路径）

越界齿号（词典上界 512，如 9009/65535）在齿号资格闸 `xorloom.comb.tooth_gate`
处即被截停：不进入解析齿列表、不出现在切削迹预览、不能晋升正式切削册；
词典面、解析放行面、册内齿行面共用同一边界。详见 `LOOM-OOB-9-REPORT.md`。

```bash
pytest -q tests/test_loom_oob9.py          # 三面对源 + 并发 + 墙钟回归（25 项）
python scripts/loom_oob9_shift.py          # 真实起 uvicorn 的班次复现/验收（退出码 0=通过）
```

## 帧机理

固定宽度 COMB 头（32 字节）+ 定宽 TOTH 齿记录；末字节为异或校验带。  
非 TLV、非 SLIP/COBS、非分片位图。十五刀见 `CUTS.md`。