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
| `process` | `settle_open`, `settle_witness`, `settle_close`, `settle_advice` | 分段二沉：区间见证、收紧可行集、已确定实物提前交接、最后结账；`WITNESS_CONFLICT`、`READINGS_NOT_UNIQUE`、`SETTLEMENT_SEGMENT_OPEN`、`SETTLE_BATCH_EXISTS` |
| `sludge` | `configure`, `opening`, `start`, `confirm`, `pause`, `resume`, `close` | `running`、`paused`、重新授权、`closed`；`MATERIAL_BALANCE`、`DOSE_LIMIT`、`AUTHORIZATION_INACTIVE` |
| `sludge` | `book`, `load`, `arrive`, `accept`, `reject`, `relocate` | 预订、装运、待验、接收或拒收；实际异地搬运需要见证；`RECEIVER_CAPACITY`、`CATEGORY_BLOCKED`、`CUSTODY_STATE` |
| `reuse` | `configure`, `opening`, `fill`, `contact`, `sample`, `qualify`, `isolate` | 混入新世代、接触、采样、用途裁定、实物隔离；`SAMPLE_EXPIRED`、`QUALITY_LIMIT`、`RULE_SAMPLE_MISMATCH`、`CONFLICTING_SAMPLES` |
| `reuse` | `reserve`, `take`, `expire`, `correct`, `retest`, `resolve` | 承诺 `reserved`、兑现 `fulfilled` 或作废 `void`；更正按用途追溯，处置 `open` 到 `closed` |

普通拒绝包括 `INVALID_FIELDS`、`STALE_VERSION`、`IDENTITY_CONFLICT`、`NOT_CONFIGURED_OR_UNKNOWN` 和 `TIME_BACKWARD`。`audit` 展示库存与原始证据，并核对来水、调节、反应、二沉、原泥、脱水、缓冲、隔离和取水的分量。

三组各有正常与失败夹具。`plant-*` 串联排泥、出水、生产暂停与恢复；`sludge-failure` 中压滤停机留下的滤液改变后续受理；`reuse-failure` 中迟到更正定位取水责任并按复测结果恢复用途。具体写请求字段与次序可在相应夹具中查阅。

## 分段二沉：区间见证与提前交接

二沉结束、各出口水量抄完后，固体读数可以只先交闭区间。分段流程把一次二沉拆成「初次登记 → 多份见证收紧 → 最后结账」，已能唯一确定的实物不必等整张化验单即可交接，但整次二沉仍按最后核实的数据入账。离线回归见 `tests/test_segmented.py`（临时 SQLite，`python3 -m unittest tests.test_segmented`）。

读数槽 `H`、`U`、`W`、`L` 与差值 `HU`（H−U）都接受两种写法：数字（整数、分数字符串如 `"1/2"`）表示单点确数；两元素数组 `[lo, hi]` 表示闭区间，单点区间 `[3,3]` 等价于 `3`。所有见证在**同一个联合可行集**上同时成立，约束为

- 每条见证区间（含 `HU` 这类跨变量线性式）；
- 守恒恒等式 `H = U + W + L`；
- `H,U,W,L >= 0`；
- `H <= 反应后菌量`（`reaction.M + reaction.generated`）。

求解器（`reclaimplant/segment.py`）用精确有理数上的 Fourier–Motzkin 消元求各变量的联合投影，而不是逐列取交集——例如 `W=3` 且 `H-U=4` 时，即使 H、U 各自仍是区间，`L` 也被联合锁定为 1。

三个命令都在 `process` 组下，命令信封与其它命令一致（`expected_version` 对 `settle_open` 是池版本，对后续命令是 `settle_batch` 版本）：

1. `process settle_open`：初次登记。锁定 `reaction`（同一反应工次）、`separator` + `separator_version`（分离器配置版，结账用登记时冻结的快照）、`effluent`/`return_water`/`sludge_water` 三个出口水量（沿用 `sum(水量)=reaction.output.water` 守恒）、`category`（污泥类别）以及预定身份 `product`（产水）和 `raw`（原泥）；并随首份见证提交至少一个读数槽。回执含当前各量可行区间 `ranges`、两门状态 `gates` 和一项默认复测建议 `advice`。
2. `process settle_witness`：对 `batch` 补交一份见证（`id` 为本见证记录号）。新证据先与全部已收见证合并求解；无解则整笔拒绝（`WITNESS_CONFLICT`），本笔不写任何实体，先前见证与已完成的实物交接继续有效。接受后重新评估交接门并更新批次。
3. `process settle_close`：补交终核读数（可只交尚缺的 H/U 等）并整次结账。结账要求 H/U/W/L 在全部见证下联合唯一（否则 `READINGS_NOT_UNIQUE`），随后复用与普通 `settle` 完全相同的入账规则：计算 L、flux、末菌量与各出口 B/I/D 比例份额，写 `settlement`/`return`、更新池的 `M`/`previous`/`unsettled`/暂停与 `pause_basis`，并沿用 `FLUX_LIMIT`、`SOLIDS_LOSS_LIMIT` 的异常判定、实物保存与来源暂停。`settle_advice` 为只读查询，返回同一套区间、门状态与建议。

提前交接规则（只登记一次，结账只核对不补发）：

- **原泥**：只要所有仍可能的读数给出同一个正 `W`，立即按冻结的 `sludge_water` 与该 `W` 登记 `raw`（物料的水/B/I 按现有出口水量比例，D=W）。此后 `sludge start`、`sludge confirm` 就能用这批泥；在这之前用预定 `raw` 身份申请脱水只会得到 `NOT_CONFIGURED_OR_UNKNOWN`。
- **产水**：要等 `L` 联合唯一，并且所有仍可能的 `H` 都满足 `H/(area*duration) <= max_flux`（即 `max H <= max_flux*area*duration`）、该唯一 `L <= max_loss`，才提前登记为 `abnormal=false` 的正常产水（非恢复工次 `released=true`，位于 `buffer`）。之后 `reuse fill` 仍走 `reservoir.source_gate` 的原有来源门禁（异常、池暂停、未放行都拒绝）；恢复生产工次（plan 带 `recovery` 名）的提前产水 `released=false`，仍须 `process review` 解除池暂停并放行后才能入罐。
- 两股物料的 B、I 始终按现有出口水量比例从 `reaction.output` 记账；回流水量与回流固体 U、末菌量、池的待二沉状态一律留到 `settle_close`。

默认复测建议是工作台的提示而非测量结果，不进入约束、也不限制操作员提交哪项证据。在两股都还不能交接时，默认建议先**复称 W**（`advice.target="W"`，`SLUDGE_FIRST`）：W 唯一为正即可无附加上限地登记原泥并开脱水工单。以题面普通工次（反应后菌量 12、`area*duration=1`、`max_flux=10`、`max_loss=2`、出水 1、排泥水 `1/10`、无回流；初报 H[8,10]、U[2,5]、W[2,5]）核对：

- 复称 `W=3`（单点）→ W 恒为 3，原泥可办脱水（回归中完成了一段半量实做脱水）；此时 L 仍在 [0,5]，产水不能入罐。
- 复测 `L=1`（单点）→ L 恒为 1、最大可能 H=10 恰等于通量上限、1≤流失上限，缓冲产水可经正常来源条件入罐；W 仍在 [2,5]，原泥不能开工单。
- 沿 W 分支继续：已完成 W=3 的一段脱水后补交 `HU=4` → 联合约束给出 L≡1、H∈[8,9]，产水即放行入罐（只逐列交集会漏掉这次放行）。重开台账后补交 `L=2` 与全部见证矛盾，整笔拒绝；再交 `H=9、U=5` 结账得 `end_M=8`。`audit` 中原泥历史入账湿重为 `1000*(1/10)+3=103`（题述 103 千克核对点），余额为扣除已做脱水后的余额，罐中只有先前那次入罐的水与来源份额；结账不产生第二笔原泥/产水，原 `sludge confirm` 与结账请求重送均返回各自原回执。

尚未结账的分段工次若改调普通 `process settle`（同 reaction），会被 `SETTLEMENT_SEGMENT_OPEN` 拒绝；没有分段批次的工次仍按原来一次交齐确数的方式直接 `process settle`。
