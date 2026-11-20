# 文印室双面打印队列

按页录入文档，操作两台模拟打印机逐面出纸；卡纸后原机确认停稳，再把续单派给另一台打印机，从首张未完整出纸处重印两面。奇数页文档末张背面留白。每台打印机有最多放 3 张的出纸托盘，完整出纸自动入盘，文印员核对后整叠取走并生成交接单。所有出纸、托盘与交接单记录写入 SQLite，网页可核对装订页序，重启容器后进度不丢。

## 启动

```bash
docker compose up --build
```

浏览器打开 <http://localhost:8000/>。

停止：`docker compose down`；数据在命名卷 `printroom-data` 中，`docker compose down -v` 会连同数据一起删除。

## 操作流程

1. **录入文档**：填标题新建 → 按顺序逐页添加内容（可留空表示空白页）→ “提交入队”。
   入队后页面锁定；同一文档重复提交只产生一个作业。
2. **开始打印**：在空闲打印机上选择排队作业 → 开始。托盘内有别单的纸时不能开打，需先整叠取走。
3. **逐面出纸**：每张纸先“出正面”，再“出背面”。双面都出完（或奇数页末张的正面出完）才算**完整出纸**，自动进入下一张。
4. **出纸托盘**：完整出纸的纸自动放入本机托盘（最多 3 张），打印机卡片实时显示盘内纸张的作业号与张号。
   **满盘时先取纸再印下一张**；盘内还有别单的纸时，这台机不能开打或接续单。
5. **整叠取走**：核对盘内纸张后点“确认整叠取走”，系统开立**交接单**（作业号 + 张号清单）。
   提交时若盘内纸张与页面所见不同，取纸被拒绝、盘内记录保留，刷新核对后再取；
   同一笔取纸重试返回原交接单，不会重复核销。取走的纸照常列入装订清单。
6. **卡纸**：点“报告卡纸”。当前半张立即作废（不入盘）；原机停在“卡纸待停稳”，此时**不能**派续单，也不能继续出纸。
7. **确认停稳**：原机点“确认原机停稳”。停稳前已完整出纸的纸张全部保留，只有作废的半张需要重印。
8. **换机**：对已停稳的作业点“换机派续单”，系统派给另一台打印机，从首张未完整出纸的那张开始**重印两面**。重复点击不会重复派单。备机托盘内有别单的纸时不能接续单。
9. **核对**：页面底部“出纸记录”按次列出每张纸的正/背面页码与状态；作业卡片里的“装订核对”只列完整出纸的纸张并按张号排序，按此顺序叠放即为原页序；“交接单”区可回查每次整叠取走的明细。

页序规则：第 s 张纸正面印第 `2s-1` 页，背面印第 `2s` 页；`2s` 超过总页数时背面留白。

## 本地运行（不装 Docker）

只依赖 Python 3.11+ 标准库：

```bash
python3 -m printroom          # 默认 0.0.0.0:8000，数据库 data/printroom.db
```

环境变量：`PRINTROOM_HOST`、`PRINTROOM_PORT`、`PRINTROOM_DB`。

## 测试与自检

```bash
python3 -m unittest tests.test_printroom -v   # 33 个端到端用例
python3 scripts/check_ui.py                   # 静态页面与脚本引用一致性
python3 scripts/demo.py                       # 跑通“半张卡纸”“停稳前出纸”“托盘满取纸”三条验收路径
```

测试使用临时 SQLite 数据库和随机端口，不会污染 `data/`。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 文档、作业、打印机（含托盘）、交接单、出纸记录全量快照 |
| GET | `/api/jobs/{id}` | 单个作业（含 `collation` 装订视图） |
| GET | `/api/documents/{id}` | 文档及页面 |
| POST | `/api/documents` | 新建文档 `{title}` |
| POST | `/api/documents/{id}/pages` | 追加一页 `{content}` |
| POST | `/api/documents/{id}/pages/last` | 删除末页 |
| POST | `/api/documents/{id}/finalize` | 提交入队（幂等） |
| POST | `/api/jobs/{id}/start` | 开始打印 `{printer_id}` |
| POST | `/api/jobs/{id}/print` | 出一面 `{side: front\|back, sheet_no?}` |
| POST | `/api/jobs/{id}/jam` | 报告卡纸（幂等） |
| POST | `/api/jobs/{id}/stop` | 原机确认停稳（幂等） |
| POST | `/api/jobs/{id}/switch` | 换机派续单 `{printer_id?}`（每个停稳段最多一份） |
| POST | `/api/printers/{id}/collect` | 整叠取走托盘 `{request_id, expected: [attempt_id…]}`（幂等） |

错误返回 `{error, code}`，常见 `code`：`printer_busy`、`not_stopped`、`sheet_mismatch`、`empty_document`、`tray_full`（满盘先取纸）、`tray_occupied`（盘内有别单的纸）、`tray_mismatch`（盘内与页面所见不符）、`empty_tray`、`request_conflict`。

## 数据一致性

- 写操作走 `BEGIN IMMEDIATE` 事务，`print_segments` 上有“每台打印机最多一个活动/卡纸段”的部分唯一索引。
- `sheet_attempts(job_id, sheet_no) WHERE status='complete'` 唯一，保证同一张纸不会被计为两次完整出纸。
- `print_segments.continued_from` 唯一，保证一个停稳段最多派生一份续单；并发重复请求返回同一份。
- 完整出纸与入盘在同一事务生效；`tray_items.attempt_id` 唯一，一张完整出纸只入盘一次；容量触发器兜底每台机盘内最多 3 张。
- 取纸时核销盘内纸张与开立交接单在同一事务生效；`handovers.request_id` 唯一，同一笔取纸重试返回原交接单，不重复核销。
- 托盘与交接单全部落在 SQLite（`data/` 命名卷），重启后可查盘内纸和历史交接单；启用托盘前的出纸记录保留在出纸记录中，但不计入盘内。
- 进度全部落在 SQLite（`data/` 命名卷），服务重启后继续从数据库状态续印。
