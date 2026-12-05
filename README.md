# 留糕 · 社区糕点模具同轮发粘复测

桥南共享糕房的 4 名带教和压模手每周对新模片做脱模复核。纸表曾丢掉不同克重的同面团对照，换团后数据继续累计，模型低缺陷与实际上模条件也经常分别登记。留糕把两枚模片、原面团封签、质量分组和现场脱模见证连到同一放行卡。

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://127.0.0.1:18631/health
```

网关 18631，API 19631，数据库 18131。参数在 `GET /openapi.json`，登录入口 `POST /auth/login`。主管 `admin/admin-wangxu-demo` 登模片和试验设计、签放行。值班 `operator/operator-wangxu-demo` 登面团、逐盘观测、实际脱模见证。审核 `viewer/viewer-wangxu-demo` 查读数及卡号。

1. 07:35 核对 `STUDY-Q2`，其中 `PRESS-A` 作对照，`PRESS-B` 作待测，目标脱模时点是压后 18 秒。
2. 开同一团封 `DOUGH-18` 的新轮，按 36–40 g 和 41–45 g 称面剂，每组用对照与待测模片各至少八件。
3. 每盘登记真实克重、样件号和是否黏脱。把另批面团或错区克重放错盘会拒绝。
4. worker 按每组统计。若任组无对照，则不能计算。候选发粘率比对照低 10 个百分点以上的概率须达到 .80。
5. 现场拍 `FACE-18`，核对原封签、干净模片及真实脱模 18 秒。主管见结果和见证后签模片卡。
6. 若复测中途用 `DOUGH-19` 添料，登记实际换团使完整轮次失效。历史统计仍可见，不能再用于签片。

在每个克重区，两组各用独立 Beta(1,1) 先验和发粘/干净计数更新，数值积分得到提升超过门限的后验概率。用候选后验 Beta-binomial 估算下一盘 12 件零粘的概率。演示结果独立于任何食用许可。

## 同封余料配盘与两桌领料单

在试压读数之上新增配盘/领料层（迁移 `040_allocation_requisitions.sql`，计算在 `domain/allocation.py`，事务与并发在 `domain/requisition.py`，路由在 `domain/allocation_routes.py`）：

1. `POST /allocation/stock`（operator/admin）按 `(dough, study, band)` 登记同封余料各克重组件数；`GET /allocation/stock` 查询。
2. `POST /allocation/tasks` 登记指定盘位 `tray_positions`、指定干净糕数 `required_clean`、带教把握门槛 `confidence_threshold`，绑定试压轮次。
3. `POST /allocation/plan`（登录即可）用该轮**待测模片 candidate 臂**的逐组读数，以 Beta(1+发粘, 1+干净) 后验和 Beta-binomial 预测把发粘率误差积进去：枚举所有恰好配满盘位且不超过余料的各组取件数；返回每种配法的
   - `confidence`：各组干净计数后验预测卷积后，总干净糕数 ≥ 指定数量的把握；
   - `expected_sticky_groups`：Σ 各组本盘至少一件发粘的预测概率（预计会粘组数）。
   两项都严格低于另一配法的配法标 `dominated` 并从 `frontier` 剔除；`recommended` 为过门槛的前沿中预计粘组最高者；无过门槛配法时 `can_requisition=false`。也可用请求体 `stock` 内联余料做试算。
4. `POST /requisitions`（operator/admin）提交领料单：`idempotency_key` + `table_code` + `task_code` + 各组 `lines`。服务端重算指标并复检门槛（不足返回 409，不建单不扣料）；单事务内按克重组锁定库存并做条件扣减 `pieces_total - pieces_issued >= n`，两桌并发也不会超领，失败整单回滚。相同 `idempotency_key` 重试（或 `POST /requisitions/{code}/retry`）返回原配法冻结结果（200 `replayed=true`），不重复扣料。`GET /requisitions`、`GET /requisitions/{code}` 查单。
5. 标准客户端 `backend/scripts/run_allocation.py` 读 JSON spec，完成登记→配盘→两桌并发提交→同键重试→写 `artifacts/allocation_result.json`：
   `python -m scripts.run_allocation --spec spec.json --output artifacts/allocation_result.json`（在 `backend/` 下，环境变量 `API_BASE/OPERATOR_USERNAME/OPERATOR_PASSWORD` 可覆盖）。纯算例测试见 `backend/tests/test_allocation.py`，带 `DATABASE_URL` 时另跑 `test_requisition_db.py` 的并发/幂等集成测试。

五容器为 Python 3.11/FastAPI、PostgreSQL、Redis、计算 worker、Nginx。源码在 `backend/domain`，库约束在 `backend/migrations`，幂等种子在 `backend/scripts/seed_demo.py`。角色和试验枚举见 `001_core.sql`、`020_same_dough_trials.sql`、`round_book.py` 和 `tray_samples.py`。本地安装 `backend/requirements.txt`，配置数据库、Redis、JWT 后于 `backend` 启动 `uvicorn main:app` 和 `python -m core.queue_worker`。许可证见 [LICENSE](LICENSE)。
