# 试灯 API（FastAPI + SQLite）

灯光师分轮试灯、查明每盏灯所接通道的小服务。录入 2～8 个灯号和同数通道
（实接一灯一路，即排列问题），系统逐轮发试灯单；灯光师凭单号回填实际亮起的
灯号。服务在**至多一轮整份记录有误**的前提下给出推断：

- 接法唯一 → 交灯号↔通道对照表；
- 仍有多解 → 继续试灯；
- 无任何相容接法 → 报记录矛盾。

## 1. 原理

### 编码

每路通道分配一个二进制码字，码字第 r 位为 1 表示该通道在第 r 轮点亮。
灯在各轮“亮/灭”的观测序列就是它所接通道的码字（可能含错）。

码本由汉明 (7,4) 码**缩短**得到，任意两个码字的汉明距离 ≥ 3：

| 灯/通道数 n | 码本来源 | 轮数 |
|---|---|---|
| 2 | 3 位重复码 `{000,111}` | 3 |
| 3, 4 | 汉明 (7,4) 缩短 2 次 | 5 |
| 5, 6, 7, 8 | 汉明 (7,4) 缩短 1 次 | 6 |

最多 6 轮，满足“最多 7 轮查清”的约束。启动时会对所有 n 自检码距与码长。

### 容错证明（至多一轮整份记录有误）

设错误轮集合为 B，|B| ≤ 1，真实排列为 P*：

1. P* 与全部记录不一致的轮数恰为 |B| ≤ 1，必为候选；
2. 任意其他排列 P 至少把一盏灯接到不同通道；两通道码距 ≥ 3，即至少 3 轮的
   点亮集合不同，其中至多 |B| 轮是错误轮，因此 P 至少有 3−|B| ≥ 2 轮与
   记录不一致，不可能进入候选（候选门槛：不一致轮数 ≤ 1）。

故约定模型下推断永远唯一，且能指出疑似误记轮。若 ≥ 2 轮记录有问题，则可能
出现候选归零（报矛盾）或仍多解（在 7 轮上限内自动加试，仍不收敛则 409 提示
人工复核）。

### 推断实现

n ≤ 8 时全部排列仅 8! = 40320 个，直接枚举每个排列与已回填记录的不一致轮数，
保留 ≤ 1 的候选，简单、确定、可解释，无需近似。

## 2. 接口（启动后在 `/docs` 交互试用）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/sessions` | 录入灯号/通道号，生成整套试灯单 |
| POST | `/sessions/{id}/ticket` | 取当前未回填试灯单；未回填时重复取返回原单 |
| POST | `/sessions/{id}/rounds/{no}/result` | 回填该轮亮起的灯号 |
| GET  | `/sessions/{id}` | 查进度、候选数、对照表/矛盾状态 |
| GET  | `/health` | 健康检查 |

重传语义：

- 同一轮号、同一结果（按集合比较，顺序不限）重传 → 幂等，只算一次，200；
- 同一轮号、不同结果重传 → **409 退回**，原记录不覆盖，响应体带
  `existing` / `rejected` 便于核对。

任务状态：`open`（多解/进行中）、`unique`（对照表已确定）、
`contradiction`（记录矛盾）。

### 典型流程

```bash
# 1) 建任务
curl -X POST localhost:8000/sessions -H 'Content-Type: application/json' \
  -d '{"lights":["L1","L2","L3","L4"],"channels":[101,102,103,104]}'

# 2) 取单（返回 round_no 与本轮 lit_channels，其余通道关闭）
curl -X POST localhost:8000/sessions/<id>/ticket

# 3) 回填本轮亮起的灯号
curl -X POST localhost:8000/sessions/<id>/rounds/1/result \
  -H 'Content-Type: application/json' -d '{"lights_on":["L2","L4"]}'

# 4) 查结果
curl localhost:8000/sessions/<id>
```

## 3. 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

SQLite 数据存放在命名卷 `lighttest-data`（容器内 `/data/lighttest.db`），
容器重启后任务与回填记录都在，可继续取单/回填。

### 本地直接运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
LIGHTTEST_DB=data/lighttest.db uvicorn app.main:app --reload --port 8000
```

## 4. 自测

```bash
python tests/selftest.py        # 8 组用例，无需 pytest
```

覆盖：码本码距/轮数自检、n=8 全流程、一轮误记仍唯一且定位误记轮、两轮误记报
矛盾、同值重传幂等/异值重传 409、重复取单返回原单、SQLite 重启续做、入参
校验、收口后取单 409。

## 5. 目录

```
app/
  codes.py     # 汉明码码本构造与自检
  solver.py    # 排列枚举推断（不一致轮数 ≤ 1 为候选）
  db.py        # SQLite 持久化（sessions / rounds 两张表，WAL）
  schemas.py   # Pydantic 模型
  main.py      # FastAPI 路由与状态机
tests/selftest.py
Dockerfile, docker-compose.yml
```
