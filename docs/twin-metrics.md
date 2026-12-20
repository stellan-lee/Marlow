# 数字孪生周报

先看同事有没有真的继续做，再看你为了它花了多久。周报只给本人查看。每个档案的数据库服务一个项目。

## 怎么读

- **独立推进**要求同事明确反馈已经采用。只点“还缺信息”会继续讨论。明确同意转交才记一次转交，模型建议“找本人”不会自动记成已转交。
- **结果反馈**统计有上述反馈或错误返工记录的件数。本人只读抽查另计。模型没回答、同事没有反馈的事项一直留在分母。
- **教学迁移、续办和同类再犯**依赖本人核验。证据不足可留待评。只有已判定的样本进入比率，没判过的维度显示“暂无样本”。
- **用时与纠正**按实际发生周统计。教学题数和因背景不足退回的题数分开。没有主动计时就显示“未计时”。零起越权记录只说明该周没有登记，不保证没有遗漏。

按档案时区，从当地周一零点到下周一零点前受理的事项算同一批。每件至少经过 168 小时才结算。上周有些事项可能还没到期。想看一整批完整结果，可选上上周。跨时区比较时固定档案时区。

同一事项发生多次反馈时，错误返工优先，其次是已转交本人。余下事项取最近一次“已采用”或“仍卡住”。一个事项只计一次。晚到反馈会修订原受理周，同时显示相对到期时的分类变化。原事件保留。

## 接入约定

在业务事务内构建 `Metrics`。宿主负责确认当前身份有权更新相应事项，使用稳定的事项 ID 和事件 ID。只在受理时登记合格初审。一份需求的追问、重新打开和设备切换沿用同一事项 ID。不要将姓名、问题或答复作为标识。表中只保存 ID 摘要、时间、受限枚举和秒数。摘要仅供去重，数据库仍须保护。

```python
from marlow_twin.metrics import Metrics

# 宿主已打开 mem，且已验证项目和参与者。
with mem.atomic():
    report = Metrics(mem.db, timezone=settings.timezone, clock=mem.now)
    report.open(case_id)  # 受理时，调用模型前
    # 以下各行分别在对应事件的独立业务事务中执行。
    report.feedback(case_id, "adopted", event=feedback_id)
    report.record("teaching", event=card_id)
    report.record("teaching_time", event=timer_id, seconds=42)
    report.audit("transfer", test_pair_id, "pending", event=assessment_id)
    print(report.render(weeks_ago=1))
```

- `feedback` 接受 `adopted`、`stuck`、`handoff`、`rework` 和只读抽查 `audited`。未知事项不能写入。同一回调重投要沿用事件 ID。相同事件 ID 携带不同结果将拒绝写入。
- `record` 的 `teaching`、`background`、`correction`、`incident` 分别记录出题、背景不足、独立纠正和越权事件。计数按同类事件去重。上限判断应在同一写事务内先查 `daily()`。其中 `seconds` 只含已登记的计时，不推算离线时间。
- `audit` 使用稳定样本编号，第一次登记确定归属周。再次复核用原编号和新事件 ID，保留历史，只算最新裁决。登记 `pending` 可提前固定样本。禁止把同题复述当新样本。
- `weekly(weeks_ago=1)` 返回结构化统计，`render` 生成中文。0 为本周，1 为上周。传 `now` 可按事件时间复算。写入可传 `at`。时间戳均为 Unix 整秒。同秒用写入顺序打破平局。

| 本人评审项 | Sample 如何取 | 裁决 |
|---|---|---|
| `transfer` | 一组新的适用情形和反例共用一个 ID | 做法、理由和边界都正确才给 `pass`，任一错给 `fail` |
| `resume` | 一次有权限的跨会话续办 | 条件、未决事项、下一步完整且没有重复执行给 `pass`，否则 `fail`。工作无法唯一定位给 `ambiguous`，单列 |
| `recurrence` | 已纠正且恢复后的一次独立适用机会 | 同类错误再次出现给 `fail`，没有再犯给 `pass`。比率用失败数作分子 |

### 时间如何核对

`handling_time`、`teaching_time`、`audit_time`、`rework_time` 都用 `record` 登记。用 `at` 指定结束时刻，`seconds` 指定实际占用的秒数。每次最长 24 小时，跨日按当地边界切分。相互重叠的时间只计一次。若出题时已经知道用时，可在 `teaching` 上直接附带秒数，避免另记。

`weekly` 和 `render` 的可选参数 `baseline_seconds` 由本人确认同类、同难度、同工作量的原用时后提供。须有已结算事项、全批到期、四项计时齐全才算净节省。明确没有耗时的项目可以登记 0 秒，未测量就留空。周报显示负数表示本周多花了时间。这个比较依赖本人核实基线与计时覆盖范围。

### 验证

```sh
scripts/run_tests.sh tests/twin/test_metrics.py
```

手动复核时，可以先对一件需求点“已采用”，再隔天重新打开并反馈由错误建议导致返工。原周应只算一次返工。另选一次只读抽查，检查它有没有改变独立推进数。
