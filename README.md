# wangxu-0005 绳时 · 流动攀岩墙绳套洗检到量

东湾青训巡演组带两张洗检工位随攀岩墙转场。团队用纸质日账统计当天回收到洗间的外护套件数，再由排班员按筐分到两张工位。休息日和零到量常被写成同一个数字，缺页会被当作无人来，工位最后十几分钟却可能放不下一整筐。系统把这些约束放进同一份洗检水班排程。记录只计算清洗工作量和预约容量。

## 运行

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://127.0.0.1:18424/health
curl -fsS http://127.0.0.1:18424/openapi.json
```

网关在本地 `18424`，直连 FastAPI 端口为 `19424`，PostgreSQL 端口为 `17924`。Nginx 转发 JSON 请求，FastAPI 维护日历、日账和预约，Python worker 计算需求，PostgreSQL 持久化原始数据及任务，Redis 用于服务心跳。数据库和 Redis 分别挂持久卷。

`.env.example` 包含 `GATEWAY_PORT`、`BACKEND_PORT`、`DB_PORT`、`DB_PASSWORD`、`JWT_SECRET` 和 `SEED_DEMO`。首次建号可通过 `DEMO_ADMIN_PASSWORD`、`DEMO_OPERATOR_PASSWORD`、`DEMO_VIEWER_PASSWORD` 设置密码。修改代码后可运行 `docker compose up -d --build --wait backend worker gateway`，停止服务用 `docker compose down`。依赖和迁移位于 `backend/requirements.txt` 与 `backend/migrations/`，领域代码在 `backend/domain/`。源代码按 MIT 许可提供。

| 账号 | 演示密码 | 职责 |
|---|---|---|
| `operator` | `operator-wangxu-demo` | 登当天日历及到量，提交预测，填写工位份额 |
| `admin` | `admin-wangxu-demo` | 配工位，确认配额，查审计 |
| `viewer` | `viewer-wangxu-demo` | 查场次、日账、预测、工位和配额 |

向 `POST /auth/login` 提交 JSON 字段 `username` 与 `password`，后续请求使用 `Authorization: Bearer <access_token>`。角色枚举见 `001_core.sql`、`core/access.py` 与领域路由。计划状态见 `030_station_quotas.sql` 与 `bookings.py`，开放与关闭规则见 `010_tour_calendar.sql`、`contracts.py`、`demand_series.py`。

## 11 月 17 日排班

1. 15:10 在 `GET /stops` 选择慈溪东港青少年体育节场次 `CX-HARBOR-NOV`。
2. 15:15 查 `GET /stops/{id}/wash-days`，看到 11 月 1 日实收 0 件、4 日因转场关闭、8 日未登记、11 日开放但未填件数。
3. 15:30 按纸质账补 8 日开放与实收 37 件、11 日 35 件。日期从场次首日连续到目标日之前。计划关闭与实测 0 件分别登记。
4. 15:40 向 `POST /stops/{id}/estimates` 提交 11 月 18 日，异步任务产生 44.63 件预测和 5 件预留，整数预约量为 50 件。
5. 15:50 根据 `GET /stops/{id}/stations` 查看蓝工位可洗 32 件、绿工位可洗 36 件。通过 `POST /quota-plans` 开计划，给蓝工位预约 26 件、绿工位预约 24 件。
6. 16:20 班长确认。次日收洗 47 件时登记真实件数，已确认的配额保留原值供班后对账。

## 班中盘点后补排

开洗后到量突增时，班长得用当前盘点补排工位。补排只填估值超出已确认配额的缺口，按整筐占用工位剩余班时。

1. `POST /stops/{id}/stocktakes`（或 `POST /stops/{id}/supplements`，两者都会写入盘点）登记 `work_on`、`minutes_into_shift`（开班第几分钟）和 `counted_sleeves`（已收件数）。同一开放日、同一分钟只能有一个盘点，重报相同件数原样返回，不同件数拒绝。
2. 估值沿用本站已收班日同一开班分钟的盘点和实收：先对各样本求 `实收 ÷ 盘点` 的完成比，再按样本件数加权合并，乘本班已收数后向上取整。无可用样本时沿用班前预测（`GET /estimates` 的 `recommended_sleeves`）；连预测也没有就用已收数。任何情况下估值不低于本班已收数。
3. `POST /stops/{id}/supplements` 把盘点与补排一起提交。请求体含盘点字段和 `allocations`（工位与件数）；补排件数不得超过估值减已确认配额的缺口。每个工位按整筐校验剩余班时，`reserved_minutes = ceil(件数 / 每筐件数) × 每筐分钟`。
4. `POST /supplement-plans/{id}/confirm` 由班长确认。确认时以当时最新盘点的估值为准，重新计算缺口和剩余班时；已确认的补排计入后续覆盖，原配额不改。对同一盘点重试提交返回同一计划，不重复占用班时。
5. `GET /stops/{id}/supplements/{work_on}` 返回盘点、估值依据（`projection.basis`，含每个样本日期与完成比）、已确认配额、已确认补排、剩余缺口和各工位剩余整筐能力。

当天登记实收后停止补排，但允许补登不超过实收数的历史盘点，供以后同日分钟参照。演示数据在第 75 分钟留了 12 个已收班日的盘点：18 日盘点 38 件时，估值按 1.54 的完成比抬到 59 件，缺口 9 件，绿工位剩余 54 分钟正好放两筐 8 件。

## 预测和容量

模型按营业日推进 Holt 水平和阻尼趋势。每天先预测下一开放日，再用实测到量更新水平与趋势。留最新 3 个开放日做逐日前推检验。早期数据用扩展窗口单步平均绝对误差选参数，近 3 日最大正向误差向上取整作为件数预留。计划需要的件数等于预测向上取整加预留。每个工位只允许完整的运行批次，容量为 `floor(班次可用分钟 / 每筐分钟) × 每筐件数`，预约的预占分钟按整筐向上取整。班中补排沿用同一条整筐规则，只是可用分钟要先扣掉已确认配额与已确认补排占用的班时。

历史卡采用确定性演示数据，两个明确关闭日不进入序列，实测零计入序列。缺日、缺到量和已统计的目标日拒绝新建预测。拟合数据快照随任务持久化，记录原始日期和件数。配额总数要覆盖 50 件且不得超过工位能力，确认后保留只读结论。补排要求当天先有已确认配额，并保留自己独立的估值依据快照，不修改原配额。
