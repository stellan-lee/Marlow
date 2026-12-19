# 让 Marlow 从已有飞书索引取证

运行飞书索引的原任务继续负责取数和权限核验。Twin 读取该任务完成后的本地导出。同步、查词和预览均无需模型。只有本人知道某段材料能够交给已配置的模型，并在预览中明确确认后，才把这一段交给模型整理。保存判断还需要第二次确认。来自索引的判断只供本人使用。

## 第一次接入

在已安装 [Marlow Memory Engine](twin-memory.md) 的环境里操作。以下命令使用当前档案。示例的档案所有者为 `owner`，项目为 `pilot`。如需导入旧记忆库，请在首次同步或聊天之前完成。

**中文菜单**　第一次选 6 可以接入标准 JSONL 或 SQLite 导出。输入本机路径。SQLite 会列出普通表及缺失字段，不读取正文。在屏幕上核对所选表、映射、导出模式、租户及获准 ID 后，输入 `sync` 才保存并同步。已有配置会直接复用。字段冲突、嵌套结构或非标准导出请按以下步骤手工核对。

1. 若已有 SQLite 索引，先运行 `marlow -p review twin inspect-index /absolute/path/to/export.sqlite3`。它只检查指定文件的表名和列名，返回 `fields` 建议及 `missing` 提示，不读取业务记录，不改配置。只支持已完成的普通表快照。若有活动 WAL，请从上游应用导出一致性备份，保留日志文件。
2. 在当前档案的 `twin.json` 旁创建 `twin-index.json`。在 macOS 或 Linux 上用 `chmod 600` 保护配置。文件的 `owner`、`project` 必须和档案一致。显式指定允许读取的会话和文档 ID，至少一项。不要使用通配符。
3. 在导出任务成功结束后运行 `marlow -p review twin sync`。接到每日任务的最后一步即可。`sync --check` 只尝试读本机缓存，最多统计最近 5 条。
4. 本机运行 `marlow -p review twin ask '飞书 网关'`，或者在已绑定的本人私聊里发「飞书 网关」。搜索结果中「提炼」一行可以原样复制，末尾数字是从 0 起算的字符位置。一次最多预览 1,200 字，确认码只对这次预览生效。核对失败时发「取消」。私聊预览也会经过对应聊天平台，敏感材料请在本地终端核对。

### 让网关自动跟进

建议把同步命令放在每日导出成功后的最后一步。若无法修改旧任务，新建档案时可加 `--sync-seconds 900`，已有档案可在 `twin.json` 增加 `"sync_seconds": 900` 并重启网关。只有设置非零间隔才会随网关启动检查本地文件。间隔最短 60 秒，最长一天，设为 0 关闭。不会重复登录飞书，不会自动把正文发给模型或同事。

运行中的同步会核对引用版本。旧文编辑、撤回或读者权限变化后，先前提炼的私人判断会退出可用范围。来源文件过期、缺失或损坏时，读取会暂停，等新快照校验通过后才对账。请把导出放在私有、独立的目录，避免存放在旧记忆迁移路径、可共享工作区和源码内。

### SQLite 示例

表名、字段、租户和 ID 都是假设值。先核对实际导出契约，尤其是撤回标记和版本。只用上游已按本人权限过滤的数据。

```json
{
  "owner": "owner",
  "project": "pilot",
  "tenant": "example_tenant",
  "path": "/absolute/path/to/export.sqlite3",
  "format": "sqlite",
  "mode": "snapshot",
  "table": "messages",
  "chats": ["oc_example"],
  "fields": {
    "tenant": "tenant_id",
    "chat_id": "open_chat_id",
    "message_id": "msg_id",
    "author": "sender_open_id",
    "text": "body_text",
    "revision": "revision_id",
    "deleted": "is_deleted"
  }
}
```

`fields` 左边是 Twin 字段，右边是源列名。支持 `"text": "payload.body"` 这种对象路径，SQLite 列可以存 JSON 对象。表名只接受字母、数字和下划线，不能以数字开头。字段映射只读数据，不接受 SQL。检查建议不推测 `id` 指什么，不能替代对权限和版本语义的核对。探测最多列出 100 张普通表，跳过视图、虚拟表、影子表及无法安全显示的标识符。列名本身也可能敏感，请留在本地。

### JSONL 示例

若原任务输出形态不同，可以让它原子替换一份 UTF-8 文件，每行一个对象。以下配置和示例数据可配套使用。相对路径按当前档案目录解析。

```json
{
  "owner": "owner",
  "project": "pilot",
  "tenant": "example_tenant",
  "path": "feishu.jsonl",
  "format": "jsonl",
  "mode": "snapshot",
  "chats": ["oc_example"],
  "documents": ["doc_example"],
  "max_age_seconds": 129600
}
```

保存为同目录的 `feishu.jsonl`，实际运行时替换为上游过滤过的记录。

```jsonl
{"tenant":"example_tenant","message_id":"om_a","chat_id":"oc_example","author":"ou_a","revision":1,"create_time":1780101000000,"text":"网关失联时，先核对网关心跳。整组停更无法证明所有探头独立损坏。"}
{"tenant":"example_tenant","document_id":"doc_example","revision_id":7,"title":"告警处理","raw_content":"网关正常时单支探头独立超时，需要保留那一支的故障提示。"}
```

## 每天如何更新

| 方式 | 上游要保证什么 | 同步怎样处理 |
| --- | --- | --- |
| `snapshot` | 每次给出完整且已核验权限的当前范围，写完后再替换。 | 缺失记录视为撤销。完整的空快照会撤下这个范围内的所有记录。不能只给今天新增的几条。 |
| `delta` + JSONL | 从完整基线开始，只追加，逐行以换行结束，显式传递编辑和撤回。 | 同步会校验已读前缀的 SHA-256 摘要，只有新行会被解析。截断或重写会失败。 |
| `delta` + SQLite | 保留完整的增量日志，不能通过物理删行传达撤回。 | 源文件有变化时扫描整张表，仅更新变化项。正常增量不会因为缺行而撤下旧记录。 |

- **版本。** 每条消息需要 `message_id` 和 `chat_id`，每份文档需要 `document_id`。依次取 `revision`、`revision_id`、`update_time`、`create_time` 中首个可用正整数作为修订号。同一来源保持一种单位，变更时递增。低版本不会覆盖高版本。同一版本出现不同内容时，隐藏该记录直到更高版本解决冲突。
- **撤回。** 永久撤回用 `deleted: true`，可省略旧正文。例如 `{"tenant":"example_tenant","chat_id":"oc_example","message_id":"om_a","deleted":true}`。授权收紧可发 `revoked: true` 或 `visible: false`，务必给出新的递增版本。没有顺序信息的撤权按最终撤回处理。仅允许本来就在白名单内的记录，恢复访问需要新版本。不要给一个已删除的来源 ID 复用其他内容。
- **身份。** 行内需要 `tenant`、`tenant_key` 或发送者的 `tenant_key`。只有在文件本身已严格按单租户隔离、且确实没有租户字段时，才能显式设置 `"tenant_scoped": true`。存在的租户标识仍须匹配。上游提供 `project` 时也须匹配。聊天成员说过的话、引用、转述和机器人消息没有自动教学权限。
- **兼容。** 支持 [飞书会话消息列表](https://open.feishu.cn/document/server-docs/im-v1/message/intro) 的单条文本或富文本记录、[接收消息事件](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive)、[撤回事件](https://open.feishu.cn/document/server-docs/im-v1/message/events/recalled)。文档由上游合并 [文档版本](https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document/get) 和 [纯文本](https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document/raw_content)，确保对应同一版本。附件、图片、链接目标和合并转发不会被展开。单行最多 2 MiB，正文最多 100,000 字。
- **时效。** 默认 36 小时。超过 `max_age_seconds`、配置或输入文件变化、同步未完成、来源损坏时拒绝再用旧证据。该检查无法代替在线权限校验。源同步任务要及时反映撤回和权限变化。不能只刷新文件时间让旧数据继续可用。

## 如何排查

`sync` 会返回 `seen`（本次处理的行数）、`changed`（新增或更新）、`withdrawn`（撤下记录）、`ignored`（重复、未授权或不支持）、`active`（当前可用）和 `lessons_withdrawn`（旧依据失效后撤掉的关联判断）。源文件没变时 `seen` 可以是 0。配置变化会重读本地历史。更换租户、项目、文件路径或源表可能令现有来源编号全部失效，请先在单独的档案验证。

- **文件一直变化。** 将任务接在上游成功导出之后，用 SQLite 备份或完整快照。读取 SQLite 时会在当前档案私有目录暂存主文件和 WAL 的副本，只在临时副本上核验日志。空间不足、活跃事务、未核实的日志尾部都会让同步失败。
- **查不到旧材料。** 先看 `sync --check`，再检查白名单、字段映射、撤回和版本。输入异常会回滚本次更新，修复后重跑。用短关键词查。检索是本地全文匹配，标题和正文参与排序，不调用外部模型。
- **需要停用。** 先在可信上游撤回，再同步核对。新编辑、撤权或永久撤回会让旧版关联判断失效。禁用索引不会收回以前发出的聊天内容。按需清理源导出、缓存、事务日志和备份，不能据此保证物理擦除。

索引缓存位于当前档案的 `twin-feishu/index.sqlite3`，与引擎主库分开。SQLite 需要 FTS5，表结构探测需要 SQLite 3.37 或更新版本。工程验证运行 `scripts/run_tests.sh tests/twin/test_index*.py`。测试数据均为虚构记录。安装真实引擎后还会检验提炼前、提炼期间和确认前的撤回。

## 回顾、修订与中断

- 发送「回顾」会选取最近至多 1,000 条长度合适的材料，每批 50 条，优先选择有判断和原因的文字。已问过的同一版本会跳过。没有合适材料时可以直接搜关键词。同步任务本身不会调用模型。
- 同步发现来源被修改或失去授权时，会清除相关未确认草稿、待投递的旧原文和已关联的旧判断。新版本要重新核对。对其他同事仍有效的独立建议可以继续送达。
- 读不到源文件时，「记忆」会标出隐藏的条数，仍可查看自己单独教过的判断。本人初审会等到索引恢复后再给完整建议。错误表结构不能当成有效的空白快照。请在上游导出成功后才替换文件，符合格式的空快照会撤下所有对应材料。
