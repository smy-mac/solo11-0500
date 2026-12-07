# 市政污水生化运行、排泥与再生水供用台账

单厂离线模拟。人员、物料、地点与参数均为合成数据。使用 Python 3.11+ 标准库与 SQLite，从源码根目录启动。

```sh
plant_db=$(mktemp /tmp/reclaimplant.XXXXXX)
python3 -B -m reclaimplant --help
python3 -B -m reclaimplant --db "$plant_db" init
python3 -B -m reclaimplant --db "$plant_db" demo
python3 -B -m reclaimplant --db "$plant_db" process list
python3 -B -m reclaimplant --db "$plant_db" sludge list
python3 -B -m reclaimplant --db "$plant_db" reuse list --at 2026-01-01T01:38:00Z --seq 100
python3 -B -m reclaimplant --db "$plant_db" audit
python3 -B -m unittest
```

`demo --fixture fixtures/sludge-failure.json` 可在空库独跑一个交班场景。默认演示重放全部夹具，各场景使用独立业务身份，共用用途规则。夹具是有序 JSON 数组，每项的 `payload` 可单独保存后传给 `--file`。例如，在另一个空库登记一条带待核取样的来水：

```sh
request_file=$(mktemp /tmp/reclaim-request.XXXXXX)
cat > "$request_file" <<'JSON'
{"id":"来水甲","command_id":"值班甲-1","actor":"值班甲","expected_version":0,"at":"2026-01-01T00:10:00Z","source":"厂外来水口","start":"2026-01-01T00:00:00Z","end":"2026-01-01T00:10:00Z","material":{"water":60,"B":12,"I":3}}
JSON
python3 -B -m reclaimplant --db "$plant_db" process receive --file "$request_file"
```

## 写请求与读截止

公共字段为命令身份 `command_id`、业务身份 `id`、操作者 `actor`、预期版本 `expected_version`、业务时间 `at`、可选收到时间 `received_at`。版本从 1 开始，创建配置及登记期初用 0。当前版本可通过 `list` 查询。以 UTC 归一化时间，必须带时区。精确数量接受 JSON 整数和分数或小数字符串。回执包含 `status`、`code`、`seq`、`adopted_version` 和 `updates`。命令和实际身份幂等，异内容冲突。SQLite 写事务中验证当前资源与证据，保存版本和回执。`LOCK_BUSY` 可用原键重试。退出状态 0 表示写入或查询成功，1 表示拒绝，2 表示可重试或命令行语法错误。

`list` 与 `audit` 可同时使用 `--at` 和 `--seq`。前者限制业务适用时间，后者限制已知事实范围。证据更正可在更新的已知截止下影响旧采样时点的重演。取水凭证、历史复核和处置单各自独立。时间窗的结束时刻可取，超过即失效。没有业务时点的列表展示账面状态。

## 字段和单位

| 字段 | 单位与含义 |
| --- | --- |
| `water`, `capacity`, `V` | 升，水量、库存容量、池有效水容 |
| `D`, `B`, `I`, `M`, `H`, `U`, `W`, `L`, `R` | 克，干物质、可降解负荷、抑制性负荷、菌量、入沉、回流、排泥、流失与实际去除 |
| `O`, `oxygen`, `stock`, `allowance`, `dose` | 克，供氧、耗氧、药剂实存、药剂承诺和实耗 |
| `wet`, `max_wet` | 克，湿重按每升水 1000 克加干物质 |
| `k`, `q`, `f`, `y`, `A` | 单周期菌量去除系数、去除耗氧比、目标去除比、新菌产率和泥龄下限（日） |
| `min_dose`, `max_dose` | 克药剂每千克进料湿重 |
| `area`, `duration`, `max_flux` | 平方米、小时、克每平方米每小时 |
| `max_I`, `limits`, `values` | 毫克/升，物料账浓度为 `1000×质量/水量`，无水时未知 |
| `contact`, `valid` | 分钟，最短接触及样本有效时间 |
| `moisture` | 水质量占湿重的比例，空批次为未知 |

## 公开业务命令和状态

| 组 | 命令 | 业务状态及主要拒绝码 |
| --- | --- | --- |
| `process` | `configure`, `receive`, `verify`, `blend` | 来水 `pending` 到 `verified`；`MISSING_EVIDENCE`、`SAMPLE_SCOPE`、`CAPACITY_EXCEEDED` |
| `process` | `plan`, `react`, `settle`, `review` | 单池 `SINGLE`、均分 `SPLIT` 或 `HELD`；调节变化转 `recheck`；反应执行后实测二沉；`FLUX_LIMIT` 或 `SOLIDS_LOSS_LIMIT` 保存实物并暂停来源 |
| `sludge` | `configure`, `opening`, `start`, `confirm`, `count`, `pause`, `resume`, `close` | `running`、`paused`、盘点重新核量、重新授权、`closed`；`MATERIAL_BALANCE`、`DOSE_LIMIT`、`AUTHORIZATION_INACTIVE`、`COMMITMENT_SHORTAGE`、`DRUG_COUNT_MANAGED` |
| `sludge` | `book`, `load`, `arrive`, `accept`, `reject`, `relocate` | 预订、装运、待验、接收或拒收；实际异地搬运需要见证；`RECEIVER_CAPACITY`、`CATEGORY_BLOCKED`、`CUSTODY_STATE` |
| `reuse` | `configure`, `opening`, `fill`, `contact`, `sample`, `qualify`, `isolate` | 混入新世代、接触、采样、用途裁定、实物隔离；`SAMPLE_EXPIRED`、`QUALITY_LIMIT`、`RULE_SAMPLE_MISMATCH`、`CONFLICTING_SAMPLES` |
| `reuse` | `reserve`, `take`, `expire`, `correct`, `retest`, `resolve` | 承诺 `reserved`、兑现 `fulfilled` 或作废 `void`；更正按用途追溯，处置 `open` 到 `closed` |

普通拒绝包括 `INVALID_FIELDS`、`STALE_VERSION`、`IDENTITY_CONFLICT`、`NOT_CONFIGURED_OR_UNKNOWN` 和 `TIME_BACKWARD`。`audit` 展示库存与原始证据，并核对来水、调节、反应、二沉、原泥、脱水、缓冲、隔离和取水的分量。

三组各有正常与失败夹具。`plant-*` 串联排泥、出水、生产暂停与恢复；`sludge-failure` 中压滤停机留下的滤液改变后续受理；`reuse-failure` 中迟到更正定位取水责任并按复测结果恢复用途。具体写请求字段与次序可在相应夹具中查阅。

## 盘点见证核量（`sludge count`）

药剂盘亏后，`sludge count` 把“当前药剂版本的实存”与“在手工单的重新核量”在一个 SQLite 写事务里整笔入账。请求仍走公共信封，`expected_version` 是现场读到的**药剂实体版本**（药剂每次扣药也会升版），版本过期返回 `STALE_VERSION`，必须用当前版本重新盘点；`witness` 为盘点见证，缺失返回 `MISSING_EVIDENCE`。

```json
{
  "id": "shift/count-1",
  "command_id": "shift/count-1",
  "actor": "脱水班",
  "at": "2026-01-01T02:00:00+00:00",
  "expected_version": 2,
  "drug": "plant/drug",
  "witness": "双人复盘与桶封核对",
  "stock": 9000,
  "cuts": [
    {"job": "plant/job-a", "keep": 3000000},
    {"job": "plant/job-b", "keep": 2000000}
  ]
}
```

数量单位与既有字段一致：湿泥 `keep` 为克（1 吨 = 1,000,000 克），`stock` 为克药（1 千克 = 1,000 克）；投药率仍是克药剂/千克湿泥，所以“每吨 3 千克”就是 `min_dose=3`。每张受影响的未结工单（`running` 与 `paused` 都算）给出班组按可停机位置确定的切点留做量 `keep`，它不得超过该单尚未实做的 `wet_left`；每张单的可选组合恒为“留零”或“保留该切点”。处理器按该单**已授权的最低投药率**把留做量折算成保底药量（`keep/1000*min_dose`），逐单不得超过本单尚可用的 `drug_left`，所有选中组合的折算合计不得超过盘到的 `stock`。在此约束下用精确分组背包（有理数量按公分母放大后动态规划）求保住湿泥总量最大的组合；先留最长单的贪心可能次优（甲 3t@3kg/t 用掉 9kg 只保 3t，乙丙各 2t@2kg/t 可保 4t 仅用 8kg）。

入账内容包括：药剂新实存与 `count_managed` 标记、每张工单的 `wet_left`（缩到保留量）、盘点单 `count` 实体（含逐单 `kept`/`cancelled`/`drug_cost`/分配明细与优化结果）。留零的工单置为 `closed` 并记录撤销量与释放余额，再用原 `authorization` 报实做会得到 `AUTHORIZATION_INACTIVE`，且不会产生段、泥饼或滤液。盘点单也可经 `sludge stocktake`、`sludge inventory` 等兼容动作名调用。

**浮动余量的默认做法（`shared` 公用余量）**：最低承诺合计之外多出的药不预先钉给某张单，而是留在公用实存里，由先收到合格实做回执的工单使用。盘点后的实做仍走 `sludge confirm`：一段回执同时扣湿泥与实耗药，原有三道校验继续有效——本段剂量在机台 `[min_dose, max_dose]` 内、不超过本单 `drug_left` 与当前实存、四分量守恒；新增的全局核对在**扣减之后**计算每张未结工单（含暂停单）剩余湿泥按各自授权最低率所需的药量，合计不得超过扣后实存，否则整笔退回（`COMMITMENT_SHORTAGE`，回执 `details` 给出 `stock`、`required` 与逐单明细），药量、原泥、工单余额和产物均不变。因此“本段自己达到最低率”不足以让加药入账。

与其余命令的衔接：

- `sludge start`：对已盘点药剂改用保底口径，新单最低用量加上既有留做工单的最低承诺必须 ≤ 当前实存（`INSUFFICIENT_DRUG`）；未盘点药剂仍按 `allowance + 各单 drug_left ≤ stock` 的原承诺合计办理。
- `sludge resume`：暂停单复工若携带新机台版本，用新 `min_dose` 对全部剩余承诺重算保底；药不够返回 `RESUME_GATE` 且事务回滚，工单保持 `paused`。
- `sludge close`：结单把该单剩余 `wet_left`/`drug_left` 记入 `released_*` 并移出全局保底核对，释放的保障可被其他工单的后续合格回执使用。
- `sludge configure` 改 `drug` 实存只适用于**未纳入盘点管理**的旧药剂；一旦某药剂经过 `count`，后续任何实存变动（盘盈盘亏、补货登记）都必须再走带见证的 `count` 重新核量，直接 configure 返回 `DRUG_COUNT_MANAGED`。未盘点过的旧药剂与工单保持原流程不变。
- 盘点请求携带的药剂版本过期（例如实做确认先提交并推进了药剂版本）时返回 `STALE_VERSION`，迟到盘点不会覆盖已扣药的库存；用当前版本重新盘点即可，此前已确认的实耗、泥饼和滤液继续有效。成功回执按命令身份与业务身份幂等，重送只返回原回执。

离线回归用例在 `tests/test_count.py`，全部使用 `tempfile` 临时 SQLite 台账，覆盖题给三台机器优化、9kg 公用余量完整脚本（含关库重开、退回不扣减、无第二套产物、盘点前段可追溯与回执重放）、暂停单保底与结单释放、新单留药、复工新率、额度上限、configure 封锁、旧流程兼容以及确认与盘点的旧版本竞争（顺序与多线程两种）。运行：

```sh
python3 -B -m unittest
python3 -B -m unittest tests.test_count -v
```
