# 主动跟进工程与客户交付

在已有 Twin 的 Python 3.11+ 环境中，从仓库根目录运行。支持本地 macOS 与 Linux。这个服务独立于初审，不启动 Codex，不使用访客的私聊。启动 Watch 默认使用 Live。升级时请同时检查旧的启动脚本和生产者，无参数的 run 和 submit 现在会使用线上队列。线上出口仅有该档案绑定的 Telegram 本人私聊。普通进展静音，只有正在缩短的行动窗口会响铃，设备设置仍可能屏蔽声音。

## 先跑离线验收

```sh
PYTHONPATH=. python tests/test_watch.py
python -m unittest discover -s tests -p test_watch.py
python -m marlow_twin.watch replay --until 7000 <<'EOF'
{"at":100,"item":"双设备实测","rev":1,"state":"partial","summary":"代码已合并，尚缺双接验证","evidence":"PR-1","until":8000,"window":4000,"action":"撤机前保留样机补测"}
{"at":2300,"item":"双设备实测","rev":2,"state":"passed","summary":"共享测试台双接通过","evidence":"QA-2","until":8000}
EOF
```

输出顺序为虚拟秒、I/L/S、判断依据、事项、候选文案。上例应依次出现进展、2200 秒决策前核查、实测通过。把 2300 改成 2200，验证通过和唤醒同秒时应撤掉提醒。回放只接受按首次可见时间排序的完整快照。相同时间的事件先一起处理。回放衡量候选时机，不模拟 Telegram 送达。

30 题包括 10 个上下文对照和 20 个回归情境。默认比较人工结构化观测经策略判断后的等级和理由，另测虚拟时钟、过期、重投、改绑、撤回与收件链路。安装 messaging extra 才会执行官方 SDK 离线序列化测试。

可选的 `PYTHONPATH=. python tests/test_watch.py --model MODEL_ID` 会通过 MARLOW_TWIN_API_KEY 将合成观测发给配置的模型，产生费用。该路径不给模型状态或正确答案，仍提供宿主确认的时钟、已知状态、可见性和行动信息。记录每题差异。不要将默认回放成绩当作文本理解能力或真人认可率。

## 本地测试（显式选择 --shadow）

显式设置 MARLOW_HOME 指向包含 twin.json 的档案，在各终端使用同一环境。权限为 0600，配置 timezone 为项目使用的 IANA 时区。未设置时继承 Twin 的 UTC。以下命令均为前台进程。

```sh
python -m marlow_twin.watch run --shadow
```

在另一终端提交已经核对的交付事实。这也可以接在授权的导出或业务事件处理程序之后。示例约两分钟后只回看一次，期间没有新输入也会唤醒。

```sh
now=$(date +%s)
printf '{"item":"样品验收","rev":%s,"state":"waiting","summary":"仍等第二组弱信号记录","evidence":"QA-42","review":%s,"until":%s}\n' "$now" "$((now+120))" "$((now+86400))" | python -m marlow_twin.watch submit --shadow
python -m marlow_twin.watch history --shadow
```

history 展示最近 100 次判断。进程休眠时输入落盘，恢复后先吃完积压快照，再执行到期复核和通知。使用私有目录、原子文件、命名管道和 SQLite，进程等待新事件或最近的一个复核时间。没有循环的模型调用。submit 只表示入队，不代表已经处理或送达。

## GitHub 自动接入（可选）

安装 messaging extra 和已授权只读查询目标仓库的 gh CLI。档案目录新建 watch-github.json 并 chmod 600。每项只追踪一个 PR 的合并条件，仓库名大小写按 GitHub full_name 填写。

```json
{"example/repo#42":{"goal":"现场安装包所需变更"}}
```

通过环境注入 MARLOW_WATCH_SECRET，至少 32 字节。启动 `python -m marlow_twin.watch_github`。把已有 HTTPS 反向代理的指定路径转到 127.0.0.1:8971/watch/github，在 GitHub 配置相同 secret、application/json 和 pull_request、pull_request_review 两类事件。不要把 secret 提交进仓库。前台服务启动时读取一次当前状态，之后只在收到签名有效、列入关注清单的事件时重读。GitHub 的标题、描述和评论不会直接成为通知正文。修改清单后重启来源服务。网络不可达或投递失败后要重新同步，可重启来源进程。签名接入没有部署到本机之外。

草稿与普通未合并默认静默，合并冲突可轻报，已合并仅报告代码进展。可给规则增加 window、action、lead、review、due。每次读取的观察有效期为七天，更远的复核需新鲜输入。发出 GitHub 消息前再次执行 gh 查询，若新结果不同则旧消息不发送。无法核验时保留 unverified。无签名入口时仍可通过 submit 接本地事件。此适配器没有自动发现全公司项目或读取 Teams、飞书内容。

## 快照与模型边界

每行一个完整 JSON 对象，单批最多 100 行和 512000 字节。只接受受信任的本机发布者。外部消息不得直接透传。按一个站点、版本、验收条件分配稳定 item，保留 gh: 前缀给 GitHub。不要将不同客户、站点或独立订单复用为同一事项。

| 字段 | 语义 |
| --- | --- |
| item, rev | 事项名称与正整数版本。旧版本忽略，同版冲突拒绝整批 |
| summary, evidence | 可直接给本人展示的事实和依据编号。尽量使用不会随转发变化的描述 |
| until | 可采信至何时，Unix 秒。到期不能推送，需要新的版本 |
| state | waiting 等待，pending 待决定，missing 缺验收证据，failed 确认必要步骤失败，partial 实质进展，passed 当前条件已过，changed 已改方案 |
| 其他状态 | request 询问，unclear 归属不明，unrelated 异站，deferred 后续阶段，cancelled 取消。均静默。revoked 删除本地该项历史并替换原快照，请将 summary 和 evidence 都设为 -，item 不应包含敏感正文 |
| window, lead, action | 最后行动时刻、提前量秒数（默认 1800）、本人仍能做的事。有窗口必填行动。窗口已过停发该提醒 |
| due, review | 确认承诺点、单次回看时间，均为 Unix 秒。缺回执不等于延期。无日期时可单独安排 review |
| known, alternate, gap | 本人已知当前影响、存在已核验可行替代、无法观测。新后果需要重新判断。缺可见性时只能在决策前提示无法核验 |

已知和替代条件需由上游针对当前后果核实。提案已延期但订单仍生效时，分别更新两个 item。重复修订不会把同一候选推迟。普通消息等待十分钟，若落在 20:00–08:30 则顺延至当地早上 08:30。紧急提醒跳过此限制。没有代办、催人或自动授权。

如需模型提炼，显式执行以下命令。仅提交允许发给模型的片段，保留正反证和决策上下文，不要传凭据。输入以 sources 替代 state、summary、evidence。输出只能作为候选。宿主校验逐字片段，不能保证语义正确。核对后再提交，不要把任意聊天直接接入实时出口。

```sh
echo '{"item":"现场实测","rev":1,"until":1900000000,"sources":{"QA-7":"共享现场仅完成一台，双接待验证"}}' | python -m marlow_twin.watch analyze --allow-model
```

## 启动 Telegram（默认 Live）

使用已配对的 [Telegram Twin 档案](twin-gateway.md)，显式向进程环境提供 TELEGRAM_BOT_TOKEN。服务复用绑定与 SDK 发送，不启动第二个 getUpdates 消费者。测试与线上队列独立，线上不会重发影子历史。逐个前台进程使用相同档案。仍兼容 --live。测试时 run、submit、watch_github、history、rate 和 report 都要显式使用 --shadow。replay 始终离线，analyze 只输出候选。

```sh
python -m marlow_twin.watch run
# 另一终端，按需启用 GitHub 来源
python -m marlow_twin.watch_github
# 已核实的客户交付快照
python -m marlow_twin.watch submit < verified.jsonl
python -m marlow_twin.watch history
```

同一模式只开一个 worker。送达前再次校验本人绑定、版本和有效时间。uncertain 表示可能已经发出，请查私聊再处理，不会自动重试。过时或撤回会作废待发内容，已发出的私聊无法追回。绑定改变后停进程并隔离原档案数据，使用新档案重新授权，不能修改旧库的身份。配置变化时未处理的旧指纹批次会阻止消费，需在本人私有目录检查并隔离相应 inbox 文件后重新提交。数据库及导出文件应保存在本机私有目录，历史记录未自动轮转。

## 复盘有效性

用 history 的 id 标记一条候选。rate、history 和 report 默认使用线上库，测试记录另加 --shadow。已撤回的事项不保留评分。

```sh
python -m marlow_twin.watch history
python -m marlow_twin.watch rate 2 useful
python -m marlow_twin.watch rate 1 missed
python -m marlow_twin.watch report
```

拟发或已发用 useful / early / late / known / wrong，静默用 missed / correct-silence。report 分列未评分项。完全没进入系统的事项需要从外部验收记录独立抽样，不可只从已评分记录计算召回率。评分仅用于复盘，不能自动变成授权或长期偏好。

可选 observed 字段是最近一次实际核验时间，不能晚于入库时间。只有在承诺点之后再次核验仍为 failed，才报仍受阻。旧观测跨过承诺点只报缺失完成证据。

较长的离线测试可执行 `PYTHONPATH=. python scripts/watch_soak.py`，约 17 分钟，两个重启、一个无日期复核、延迟进展、撤销和重复事件。它使用临时档案、虚构编号和内存出口，不会访问 Telegram。
