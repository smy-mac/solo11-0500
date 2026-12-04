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
| `sludge` | `configure`, `opening`, `start`, `confirm`, `pause`, `resume`, `close` | `running`、`paused`、重新授权、`closed`；`MATERIAL_BALANCE`、`DOSE_LIMIT`、`AUTHORIZATION_INACTIVE` |
| `sludge` | `book`, `load`, `arrive`, `accept`, `reject`, `relocate` | 预订、装运、待验、接收或拒收；实际异地搬运需要见证；带封包清单的泥饼到站按封签逐包签收，余包交承运人隔离并可逐包再预订改位；`RECEIVER_CAPACITY`、`CATEGORY_BLOCKED`、`CUSTODY_STATE`、`SEAL_SELECTION` |
| `reuse` | `configure`, `opening`, `fill`, `contact`, `sample`, `qualify`, `isolate` | 混入新世代、接触、采样、用途裁定、实物隔离；`SAMPLE_EXPIRED`、`QUALITY_LIMIT`、`RULE_SAMPLE_MISMATCH`、`CONFLICTING_SAMPLES` |
| `reuse` | `reserve`, `take`, `expire`, `correct`, `retest`, `resolve` | 承诺 `reserved`、兑现 `fulfilled` 或作废 `void`；更正按用途追溯，处置 `open` 到 `closed` |

普通拒绝包括 `INVALID_FIELDS`、`STALE_VERSION`、`IDENTITY_CONFLICT`、`NOT_CONFIGURED_OR_UNKNOWN` 和 `TIME_BACKWARD`。`audit` 展示库存与原始证据，并核对来水、调节、反应、二沉、原泥、脱水、封包、缓冲、隔离和取水的分量。

## 逐包签收

`sludge confirm` 可随实做确认提交 `packages` 封包清单：每包有独立 `seal` 封签与实测的四项物料量，包内 `D` 须为正，全部封包的 `water`、`D`、`B`、`I` 各自加总须等于该段申报的泥饼，否则整段拒绝（`MATERIAL_BALANCE` 或 `INVALID_PACKAGE`），原泥余量、药剂库存与工单承诺均不变。带清单的泥饼仍整批 `book`、`load`、`arrive`，封包随批同行；收货端不能为凑额度重分包内物料。

`accept` 须提交与签认见证对应的 `seals`。系统按站方当前允许的类别和当天干固体余额（站点额度扣去其他运输单仍占用的量，本单原预订的整批额度由本次实际签收量替代）在合格封包中选定整包组合：默认目标为可交接干固体最多，其次签收件数最多，再按封签字典序取定；签收后剩余空间必然放不下任何尚未接收的合格封包。提交的封签集合与选定不一致即 `SEAL_SELECTION` 退回重核，运输单与封包保留待验状态。签收后余包留在承运人隔离账上，可逐包 `book` 并凭搬运见证 `relocate` 改位启运；已签收封包由原站保管，原运输单与已签收封包不能再出运，重送签认只得到原回执。没有封包清单的旧泥饼仍按原方式整批签收或拒收。

三组各有正常与失败夹具。`plant-*` 串联排泥、出水、生产暂停与恢复；`sludge-failure` 中压滤停机留下的滤液改变后续受理；`reuse-failure` 中迟到更正定位取水责任并按复测结果恢复用途。具体写请求字段与次序可在相应夹具中查阅。
