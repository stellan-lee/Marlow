# 在 Mac 或 Linux 上安装 Marlow Twin

只在运行机器人的电脑安装一次。同事用飞书或 Telegram 私聊机器人即可，无需接触私有引擎、API 密钥或服务器。

## 1　从源码安装到独立环境

在当前分支的 Marlow 源码目录运行。需要 Python 3.11 或更高版本、SQLite FTS5、`uv` 和由项目维护者提供的 **Marlow Memory Engine 0.3.0** 私有 wheel。把 wheel 放在仓库外的私有目录，先与提供者核对文件来源和 SHA-256。不要将文件、账号或凭证提交到公开仓库。

以下以飞书为例。将示例文件名换成实际路径。Telegram 将 `feishu` 改成 `telegram`。只在本机试用可以去掉整个 `--platform feishu` 选项。

```sh
MME_WHEEL="$HOME/Downloads/marlow_memory_engine-0.3.0-py3-none-any.whl"
python3 scripts/twin_install.py --engine-wheel "$MME_WHEEL" --platform feishu
```

如有提供者独立发来的摘要，可加 `--sha256 "$EXPECTED_SHA256"` 校验。第一次需要网络安装公开依赖。所有构建和运行依赖都已缓存在本机时可以加 `--offline`。私有引擎始终只从本机文件安装。

脚本按 `uv.lock` 安装当前源码和所选渠道依赖。它会新建 `.venv-twin`，用独立的临时档案执行本地记忆检查，成功后打印下一步命令。现有环境和工作档案保持原样。这个检查不会调用付费模型、启动网关或发消息。

### 使用中文菜单

在上一步安装成功后，可以直接运行菜单。后面的命令行步骤提供相同的功能。

```sh
.venv-twin/bin/python -I scripts/twin_console.py
```

- 新档案输入名称，本人代号、项目、模型和周报时区确认后创建。想先试本地记忆，保留模型名 `offline` 即可。这个设置会禁用内置模型请求，即使环境里已有 API 密钥。
- 有旧库先选 7。只想自己教和查，选 1，输入「教我 条件 | 做法 | 原因」。下次打开选同名档案核对。
- 要接入飞书，选 3 创建空的本机凭证模板并查看路径。已有文件保留原样。按下文设置，选 2 检查，选 4 依次配对本人和同事。需要对同事开放的判断，请在配对后再教。选 5 并输入 run 才会连接网关，开始接收和回复已绑定成员的需求。
- 已有飞书导出任务，选 6 按提示接入和同步，或按[索引指南](twin-index.md)手工配置。菜单的所有操作都使用同一个 Marlow 安装和选中的档案。只用命令行也可以。

## 2　创建专用档案

将 `MODEL_ID` 换成获准项目中支持结构化输出的实际模型，使用下面的独立入口。新档案示例名为 `review`，主人代号为 `me`，业务项目为 `pilot`。要导入已有记忆，主人和项目必须与旧库一致。

```sh
M="$PWD/.venv-twin/bin/marlow"
MODEL_ID='填入模型标识'
"$M" profile create review --no-alias --no-skills
"$M" -p review twin init --owner me --project pilot --model "$MODEL_ID" --timezone Asia/Shanghai
"$M" -p review twin doctor
```

若已有专用档案，跳过创建和初始化。终端里的 `-p review` 会选中这个档案，无需切换当前默认档案。时区影响每日回顾和周报，可根据工作地点修改。后面的操作都沿用 `M`，打开新终端要重新设置该变量。

**已有单项目旧库**可在首次聊天、同步或启动网关前做一次[本地导入](twin-memory.md)。新建空库的步骤会占用导入目的地。先运行 `doctor` 查看状态。

```sh
"$M" -p review twin import --from-db "$MME_SOURCE"
```

## 3　先绑定身份，再教它

在创建档案时终端显示的目录下设置私有 `.env` 文件，权限为 `0600`。也可向服务进程提供对应的环境变量。不要在命令行里直接输入密钥。初审使用独立的 `MARLOW_TWIN_API_KEY`，请先确认[可用模型、数据范围和费用](twin-provider.md)。

- 飞书需要 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。
- Telegram 需要 `TELEGRAM_BOT_TOKEN`。
- 只用本机可跳过配对。结构化教学与记忆查询可以离线运行。自然语言整理和初审需要可用的模型。

使用[专用机器人](twin-gateway.md)，停机时从本机交互终端分别绑定本人和拟邀请的同事。按提示传递一次性短码，并独立核对身份。本人权限可以读取私人资料。下面的 `pm` 是同事的示例代号。

```sh
"$M" -p review twin pair --platform feishu --member me
"$M" -p review twin pair --platform feishu --member pm
"$M" -p review twin doctor
```

新成员不能继承旧教学的分享范围。先完成配对，再教打算与这些同事分享的判断。原有的[飞书索引](twin-index.md)可单独接入。

## 4　验证重启与分享

```sh
"$M" -p review twin
```

1. 发送「教我 网关正常且单支探头独立离线 | 保留单独告警 | 值班员得知道是哪一支」。
2. 核对预览，按提示发送带本次短码的确认。记下它返回的编号。输入「退出」，重新运行上面的命令。
3. 输入「记忆」确认能找回，再用「依据 M1」核对原因。将 `M1` 换成本次编号。
4. 要让已绑定的同事使用，发送「发布 M1 pm 7 | 请保留这支探头的离线告警 | 网关还在线吗？」。核对会向同事展示的条件、例外、文案和期限，另行确认。

退出本机对话后，准备好让同事试用时再启动网关。保持主机在线，按 Ctrl+C 停止。

```sh
"$M" -p review gateway run
```

## 失败与升级

- 提示目录已存在时，不必覆盖。要安装新版本，给第一条安装命令加 `--env-dir "$PWD/.venv-twin-next"`，再将 `M` 指向该目录里的 `bin/marlow`。先用新入口执行原档案的 `doctor`，再停旧进程、开新进程。请保留旧环境和数据备份。
- 安装失败通常会移除本次新建的目录。强制关机留下的半成品可原地保留，换一个全新目录重试。确认安装环境、Python 和 wheel 版本，不要绕过摘要或依赖检查。
- 如果新进程报缺少引擎或渠道，请确认一直使用脚本打印的入口。不要在这个独立环境里运行普通的 `uv sync`，它可能移除单独安装的引擎。
- 本机请求中断可用 `"$M" -p review twin recover` 续办。对外发送结果不确定时，按[投递核对说明](twin-gateway.md)处理，避免重复发送。
