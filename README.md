# 夜校调课到课指引服务

夜校换教室或改上课日时，前台按**新课表**给学员发到课指引。本服务用 FastAPI 接收
课表和指引表，SQLite 只保存当前**生效的一套**；整表核对通过才一起生效，不通过则
指出一场有问题的课及命中的指引编号，库内原版保持不变。

## 业务规则

- 课表按**校区 + 课程**填写：起止日期（含首尾）、每周上课日（1=周一 … 7=周日）、停课日。
- 指引写明：适用校区、课程、日期段（**含首尾**）和到课说明；可带编号 `no`，
  不带时按提交顺序自动生成 `G1、G2 …`。
- 系统把课表展开为一场场**实际开课**（落在每周上课日、不在停课日、在起止段内）。
- 每场实际开课必须**恰好命中一条**指引（同校区、同课程、日期落在指引日期段内）：
  - 一条都没命中 → `guidance_missed`，指出该场课，命中编号列表为空；
  - 命中多条 → `guidance_ambiguous`，指出该场课及全部命中的指引编号；
  - 同一天被多条课表条目重复排课 → `duplicate_session`，同样拒绝生效。
- 核对未通过时**不写库**，课表和指引都沿用原版；核对通过后在**一个 SQLite 事务**里
  整组替换生效数据（任一步失败自动回滚）。
- 前台按校区、课程、日期取指引：该日期没有实际开课（非上课日 / 停课日 / 超出日期段 /
  校区课程不存在）一律返回 `404 no_class`，不给单。

## 并发与一致性

- **查单读一套已提交的快照**：版本号、课表、指引在同一个 SQLite 读事务里读完；
  发布提交不会插在三次读取中间。查单的“是否开课”判断和“发哪张指引单”都来自
  同一套数据，不会出现查周一的课却拿到周六补课指引的情况。
- **发布串行化且版本号在事务内计算**：`BEGIN IMMEDIATE` 先拿写锁，再读旧版本号、
  写下新一套、最后更新 `meta.active_version`。库可正常写入时，并发提交的每一笔
  核对通过的发布都会成功，各自版本号 +1，最后提交的一套生效（后续查单按它）。
- **失败不占版本号**：事务中途写入失败整笔回滚，`/health` 版本号不变、原生效数据
  不被替换；接口返回 `503 storage_unavailable`，落库后重试即可拿到下一个版本号。
- **读写互不阻塞**：库文件使用 WAL 模式，发布不必等正在进行的查单结束，查单也不必
  等发布提交（两者看到的都是各自事务开始时的已提交快照）。`journal_mode` 持久化在
  数据库文件里：服务启动时会把旧库切到 WAL，之后任何连接都按 WAL 工作。


## 目录结构

```
app/
  models.py     # Pydantic 请求/响应模型
  services.py   # 领域逻辑：结构校验、场次展开、指引匹配、整表核对
  database.py   # SQLite 存储：事务化整组替换、前台查询
  main.py       # FastAPI 路由与启动
tests/          # pytest 套件 + 端到端 HTTP 脚本
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档演示：
#   http://localhost:8000/docs
#   http://localhost:8000/redoc
```

SQLite 库文件位于容器内 `/data/app.db`，通过命名卷 `guidance-data` 持久化，
容器重建不丢数据。可用环境变量 `APP_DB_PATH` 覆盖库路径。

## 本地直接运行（不用 Docker）

```bash
pip install -r requirements.txt
APP_DB_PATH=./data/app.db uvicorn app.main:app --reload --port 8000
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/publish` | 提交整套课表+指引，核对通过才生效；失败返回 422 和问题场次；写库失败返回 503。响应带 `applied_version`（本次提交后的生效版本号） |
| POST | `/api/validate` | 只预演核对、返回展开的场次，不写库 |
| GET | `/api/guidance?campus=&course=&date=` | 前台取指引；没开课返回 404 |
| GET | `/health` | 健康检查与当前生效版本号（每成功提交一套 +1） |

### 示例：发布一套课表与指引

```bash
curl -X POST http://localhost:8000/api/publish \
  -H 'Content-Type: application/json' \
  -d '{
    "schedules": [{
      "campus": "朝阳校区",
      "course": "成人英语",
      "start_date": "2026-12-07",
      "end_date": "2026-12-13",
      "weekdays": [1, 3, 6],
      "suspended_dates": ["2026-12-09"]
    }],
    "guidance": [{
      "campus": "朝阳校区",
      "course": "成人英语",
      "start_date": "2026-12-07",
      "end_date": "2026-12-13",
      "instruction": "调课后到 3 号教学楼 302，提前 10 分钟签到。"
    }]
  }'
```

实际开课为 2026-12-07（周一）与 2026-12-12（周六）两场；12-09 周三停课、
12-08 周二非上课日。

### 前台取单 / 没开课不给单

```bash
curl 'http://localhost:8000/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-07'
# 200：返回 guidance_no 与 instruction

curl 'http://localhost:8000/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-09'
# 404：{"detail": {"code": "no_class", "message": "..."}}
```

### 核对失败响应（422，原版保留）

```json
{
  "detail": {
    "code": "guidance_ambiguous",
    "message": "朝阳校区 校区 成人英语 2026-12-07 的课同时命中 2 条指引：A1, A2",
    "problem": {
      "campus": "朝阳校区",
      "course": "成人英语",
      "date": "2026-12-07",
      "conflict": "guidance_ambiguous",
      "matched_guidance_no": ["A1", "A2"],
      "message": "..."
    }
  }
}
```

## 自测

```bash
pip install pytest httpx
python -m pytest tests/ -q          # 19 个用例：发布/查询/两类核对失败/首尾边界/
                                    # 多校区隔离/原子替换/回滚，以及并发发布、
                                    # 发布与查单交错、写失败回滚、读写不阻塞
python tests/e2e_http.py            # 对运行中的服务做端到端 HTTP 验证（含并发发布
                                    # 与调课期间查单的实测）
```

## 设计说明与边界

- 每次发布都是**整组替换**：库里只保留最新一套生效数据，历史版本不保留
  （仅以 `meta.active_version` 记录版本号，成功提交一次 +1）。
- 错误分三层：请求结构/取值问题（空表、星期越界、日期倒置、编号重复等）返回
  `422 + 业务 code`；业务核对失败同样为 `422`，并带完整问题场次；没开课/无生效数据
  返回 `404`；生效库写不进去返回 `503 storage_unavailable`（已整笔回滚，可重试）。
- 指引允许比实际开课范围大（一条指引覆盖整个日期段、段内多场课都命中它），
  但同一场课不允许有两条指引的日期段同时覆盖。
- 并发写入以 SQLite 单写锁串行化：多进程/多实例共享同一库文件时版本号也不会重复；
  单机部署无需额外协调，横向扩展到多主机时库文件不能共享（SQLite 的固有边界）。
- 当前未做鉴权，假定部署在内网/由前台可信调用；如需公网暴露应在网关层加认证。
