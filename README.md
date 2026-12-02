# 褐界 · 咖啡烘焙拼豆出炉校准

木埠咖啡的六人烘焙和品控组用褐界把拼豆配方、烘焙探针、独立杯测和出杯单串联起来。烘焙师登记时把称量账与滚筒探针 CSV 绑到同一炉次。品控人员拿到盲码后提交杯测，门店只在出杯清单中领取已放行炉次。

过去三类问题拖到班末才发现：同样的拼豆在不同滚筒上套用了同一参考曲线，同一天的重复样本被混进训练与验证，出杯单漏掉了杯测签名。褐界以配方和设备划分历史参考，对日期分组留出，并把独立杯测设置为签发前置条件。

## 一次交班

1. 08:10，操作员从拼豆目录确认 `BROWN-42` 配方为 65% 云南普洱日晒和 35% 危地马拉安提瓜水洗，登记 `BR-1129-01` 和 3600 克生豆。
2. 烘焙师登记 `br-1129-01-drum-a.csv`，标明一爆在第 534 秒、203°C 下豆在第 632 秒。系统封存采集值，计算 15.51% 发展占比。
3. 操作员发起评分。任务进程读取滚筒 A 的 45 个已杯测参考，模型证据返回独立验证日、特征与置信度。
4. 操作员凭密封样袋加发盲杯码。杯测用该码，记录平衡度和感官描述。
5. 管理员核对模型、杯测与校准阈值，为旗舰店午后手冲签发出杯单。
6. 门店读取出杯清单。另一炉 `BR-1129-02` 的探针以 221.5°C 下豆，模型报烘深。品控记录分歧后把该炉留样，清单里只出现已放行炉次。

种子内含上述两炉探针、滚筒 A 的历史参考和第二个未标定的配方 `DOCK-17`。

## 启动

```bash
cp .env.example .env
docker compose up --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://localhost:18422/health
docker compose down
```

网关 API 位于 `http://localhost:18422`，直连 API 位于 `http://localhost:19422`，OpenAPI 位于 `/openapi.json`。PostgreSQL 在本机端口 `17922`。运行 `docker compose ps` 可查看网关、API、评分进程、PostgreSQL 和 Redis。

| 登录账号 | 演示密码 | 主要权限 |
|---|---|---|
| `admin` | `admin-wangxu-demo` | 维护配方和历史参考，接独立杯测，签放行或留样单 |
| `operator` | `operator-wangxu-demo` | 登记炉次、录入探针、请求评分、配发盲码及独立杯测 |
| `viewer` | `viewer-wangxu-demo` | 核验炉次、评分、已签回执和门店清单 |

`POST /auth/login` 接收 `username` 和 `password`，返回后续请求所需的 `Authorization: Bearer <access_token>`。由同一用户登记炉次、录入探针或签发盲码时，该用户不得判定该份盲样。盲杯接口用盲码查验，响应不提供炉次和模型输出。

| 请求 | 业务动作 |
|---|---|
| `GET/POST /blends` | 查看拼豆配方或登记新配方 |
| `GET/POST /roasts` | 按滚筒查看炉次或登记一炉 |
| `GET/POST /roasts/{code}/trace` | 保存后查验不可覆写的探针轨迹 |
| `POST /calibration/references`、`GET /calibration/coverage` | 导入独立杯测历史曲线或查验校准覆盖 |
| `POST /calibration/model-candidates`、`GET /calibration/models`、`GET /calibration/models/active` | 按拼方+滚筒登记截止日候选模型，并用截止日后三类齐全的杯测日验收 |
| `POST /calibration/models/{version}/enable`、`POST /calibration/models/{version}/rollback`、`POST /calibration/models/rollback` | 过校准线的候选换版（启用）或回退到上一生效版本 |
| `POST /roasts/{code}/grade`、`GET /jobs/{id}`、`GET /roasts/{code}/score` | 异步评分、查看任务与校准证据（含实际使用的模型版本） |
| `POST /jobs/{id}/retry` | 评分失败后按接单时冻结的模型/参考选择重试 |
| `POST /roasts/{code}/panel-packet`、`GET /blind-panel/{code}`、`POST /blind-panel/{code}/result` | 用盲码派样、验样和回填感官结果 |
| `GET/POST /roasts/{code}/disposition`、`GET /service-loadout` | 签看处置单，读门店交接单 |

## 模型与放行口径

探针输入为从零起计的时间秒、豆温、排气温度和一爆时间。特征为下豆秒、下豆温、发展时间百分比、末段豆温升速（°C/min）和发展阶段的平均排气温。随机森林含 72 棵树，种子为 89，预测分类为欠熟、平衡与烘深。训练限同拼方同滚筒且早于当前上海当地烘焙日的参考，每个参与拟合的日期均包含三个杯测级别。至少需要三个完整日期及 18 条参考。三折 GroupKFold 按日期留组，记录每折平衡准确率及输入摘要 SHA-256。放行要求平均平衡准确率至少 0.70、平衡类置信度至少 0.65，且独立杯测判为平衡。无法满足放行条件时，可凭签署的杯测结果留样待查。合成参考用于复现流程，投产需要本地杯测档案和门店复审标准。

## 模型版本、换版与回退

补录杯测后，下一炉所用模型可能变化。模型版本按 `(拼方, 滚筒)` 独立管理，表 `model_versions` 记录候选、生效、退役与回退状态，迁移 `040_model_versions.sql` 同时给炉次和评分结果加上版本溯源。

- **候选训练与验收**：`POST /calibration/model-candidates` 接收 `blend_code`、`roaster`、`cutoff_day`（截止日）。候选用截止日及以前的同拼方同滚筒参考拟合（仍执行“每个拟合日三类齐全、至少三个完整日 18 条”的既有口径），再取截止日之后所有三类齐全的杯测日做时间外验收，报告平衡准确率、逐日指标与参考指纹。验收平衡准确率达到现有校准线 `0.70` 才标记 `passed`；没有后续完整杯测日或未过线的候选不能启用。
- **换版与回退**：`POST /calibration/models/{version}/enable`（别名 `/activate`）把过线候选置为该拼方滚筒的唯一生效版本，原生效版本转 `retired` 并记录 `replaces_id` 链；`POST /calibration/models/rollback` 不带目标时沿链回退到上一生效版本，也可用 `POST /calibration/models/{version}/rollback` 回退到指定版本。另有 `/calibration/models/...` 与 `/calibration/model-versions/...` 两套等价路径及 `POST /calibration/switch`、`POST /calibration/rollback` 便捷入口。这些写操作仅 `admin` 可执行。
- **炉次认接单时版本**：`POST /roasts` 登记炉次（接单）时，把当时该拼方滚筒的生效版本固化到 `roast_batches.pinned_model_version_id`；炉次详情与列表返回 `pinned_model_version_code`。之后再换版或回退都不影响已登记炉次。
- **照原办法评分的两种情形**：该拼方滚筒没有生效版本（登记时无 pin），或该炉上海当地烘焙日不晚于所钉版本训练参考的最后一个杯测日（`training_last_day`），评分仍走原有滚动窗口 `roast_day < 烘焙日` 与 `train_and_grade`，评分证据里 `model_version.source="legacy"` 并给出原因。
- **提交即冻结、失败可重试**：`POST /roasts/{code}/grade` 接受可选 JSON `{"model_version": "<id或版本码>", "action": "activate"|"rollback"}`，可把换版/回退与评分在同一事务提交；普通请求在入队时把解析出的选择（版本 id 与参考码快照，或原窗口参考码）写入 `jobs.payload.selection`。评分进程只按载荷选择取数训练，因此评分失败后无论用 `POST /jobs/{id}/retry` 还是再次 `POST /roasts/{code}/grade` 重试，都仍用接单时的模型版本或参考快照；已失败任务的重试会复用其原始选择。
- **结果可查版本**：`roast_scores` 新增 `model_version_id`、`model_version_code`，`GET /roasts/{code}/score` 顶层返回，`evidence.model_version` 记录来源（`version`/`legacy`）、选择原因、截止日、最后杯测日、参考指纹和验收指标；`GET /jobs/{id}` 的任务结果同样带 `model_version_code`。

## 技术与目录

- Python 3.11、FastAPI 和 Uvicorn 提供 JSON API。PostgreSQL 保存实体和持久任务队列，Redis 支持进程心跳，Nginx 转发 HTTP。
- `backend/domain` 内持有领域入参、炉次、轨迹、参考、模型与版本注册（`model_versions.py`）、盲样、签单和种子。 `backend/migrations` 负责表与键约束（`040_model_versions.sql` 为按拼方滚筒的版本表、接单钉版与评分版本溯源）。`backend/core` 提供 JWT、审计、事务、错误和运行状态。`backend/scripts/seed_demo.py` 支持按自然键增补演示数据。
- 杯测枚举 `underdeveloped`、`balanced`、`overdeveloped` 与处置枚举 `release`、`hold` 分别出现在 `domain/contracts.py` 和对应 SQL 检查约束。
- 本地开发可先启动 `db`、`redis`，在 `backend` 的 Python 虚拟环境安装 `requirements.txt`，设置 `PROJECT_ID=wangxu-0003`、`DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 与 `SEED_DEMO`，分别运行 `uvicorn main:app` 和 `python -m core.queue_worker`。数据库和 Redis 可用容器内网络地址或配置为本地实例；Compose 写法见 `docker-compose.yml`。
- 环境变量清单见 `.env.example`。数据库密码和签名密钥在定制部署前改为专用随机值。

MIT 许可，详见 `LICENSE`。
