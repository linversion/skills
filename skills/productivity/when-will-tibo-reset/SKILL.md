---
name: when-will-tibo-reset
description: 在 macOS 上安装、配置和管理 AIHot Codex 重置动态监控。默认每小时压缩轮询 aihot.news v1 最近动态接口，识别新增事件和已有事件的状态更新，用 macOS 系统通知提醒，并可选转发到飞书、钉钉或企业微信机器人 webhook。用户提到 AIHot、Codex 重置动态、额度重置提醒、定时监控、系统通知、飞书/钉钉/企业微信 webhook 通知，或希望查看、测试、停止这项监控时，都应使用此 skill。
---

# When will Tibo reset

## 首次使用引导

先从本次加载的 `SKILL.md` 文件绝对路径确定其父目录，并将它作为 `SKILL_DIR`；每次调用都应使用当前安装位置展开后的绝对脚本路径，不要假设当前工作目录，也不要把某位用户的路径写死。首次安装前运行 `python3 "$SKILL_DIR/scripts/manage.py" status` 查看是否已有初始化配置。

该技能需要 macOS 11 或更新版本和 Python 3；其余 Python 代码只使用标准库。通用版通知辅助 App 已随 skill 放在 `assets/When will Tibo reset.app`，安装时会复制到用户的 `~/Library/Application Support/AIHot Codex Reset Monitor/runtime/`，因此用户不需要安装 Xcode 或 Command Line Tools。通知来源的显示名固定为 `When will Tibo reset`。首次安装前确认这个内置 App 存在且完整；若资源缺失，提示用户重新获取完整 skill，不要改为在用户机器上编译。

向其他用户分发或检查可移植性时，明确说明应将完整 skill 目录放入新用户的 Codex skills 搜索目录，并说明 macOS 11 或更新版本和 Python 3 是运行前提，Xcode 与 Command Line Tools 均非必需。新用户使用自己生成的 actor UUID，不复制作者的运行配置。

此 App 当前使用 ad-hoc 签名且尚未公证。若 macOS 在首次运行时通过 Gatekeeper 拦截，说明来源并引导用户自行确认后，在“系统设置 → 隐私与安全性”中选择“仍要打开”；不要静默绕过系统安全检查。首次发送通知时还需用户单独允许通知。

若没有已初始化的基线，用一条简短提示询问用户尚未说明的首次使用偏好：

1. 通知语言：中文或 English。macOS 通知和 webhook 正文都会使用所选语言；动态原文来自接口的 `text` / `originalText` 字段。
2. 是否启用 webhook：若用户选择启用，询问要连接飞书、钉钉、企业微信中的哪些渠道；请求用户提供url，说明默认方式是关键词Tibo。
3. 是否启用 macOS「日历」同步：向用户明确说明，启用后会创建专用的 `Codex 重置`日历，同步有日期的未来预告和当前数据中有可用日期的已确认事件，**不会自动补录已不在当前数据中的历史事件**；日历默认关闭，启用时可能需要允许系统自动化访问。

拿到选择后再配置并安装。通过 `configure --language zh` 或 `configure --language en` 保存语言；选择启用日历时，在 `install` 前运行 `configure --enable-calendar`，让首次基线检查同步日历。选择不启用时保持默认关闭。不要在公开回复或日志里回显 webhook URL。用户已经明确提供偏好时直接使用，不要重复询问。已有监控配置时保留已保存的语言、webhook、关键词和日历开关，日常查看、测试或停止时不要重新展示首次使用引导。

首次配置会生成一个随机 actor UUID，保存在该用户的本地配置中并用于 API 请求头；它不依赖 Codex 账号，也不应复用技能作者的 actor UUID。该值不需要向用户展示。

配置并安装后：

1. 请求最新的数据，测试一次用户的通知渠道是否正常，如不正常则帮用户适配，直到测试通过才停止，必要时可通过电脑操作验证结果。
2. 提醒用户：需要通知一直保留到用户关闭时，在“系统设置 → 通知 → When will Tibo reset”中选择“持久”通知样式并开启声音。
3. 拉取一次数据建立基线，并通知最新一条让用户看到效果。

## 操作入口

先定位本 skill 目录，再运行：

```bash
python3 "$SKILL_DIR/scripts/manage.py" <command>
```

监控默认读取 `https://aihot.news/api/v1/codex-resets/recent`。请求必须带 `Accept-Encoding: gzip`，并在同一 URL 上保存和发送 ETag；遇到 429 或 503 时遵守 `Retry-After`。不要改回已停用的 `/api/public/*` 接口，也不要高于每 10 分钟一次的频率读取重置动态接口。

若已有配置仍指向 AIHot 已停用的 `/api/public/*`，监控会报告旧接口故障而不请求它。使用 `install` 切换到当前默认接口，保留事件基线，且不向新 URL 发送旧 ETag；已有的其他自定义服务地址会在重装时保留，只有明确传入 `--url` 才会替换。

### 升级现有监控

仅更新技能目录可能不会更新已经复制到本机的后台脚本。先用 `status` 核对运行状态和原轮询间隔。已安装且运行中的监控，如用户要求四色日历，执行 `configure --enable-calendar --calendar-colors` 后执行 `check`，这会同步新版脚本。仅要求升级且维持原设置时，执行 `install --interval <原间隔秒数>`。已停用的监控未经要求不要重新启用。最后用 `status` 核对状态和待处理数量，保留已有通知语言、渠道和事件基线。

### 安装或重新启用

```bash
python3 "$SKILL_DIR/scripts/manage.py" install
python3 "$SKILL_DIR/scripts/manage.py" install --language en
```

安装会先访问一次压缩接口建立或更新基线，再注册默认每 3600 秒执行一次的 LaunchAgent。`RunAtLoad` 保持关闭，避免和安装时的首次请求重复读取；每次实际请求至少间隔 600 秒。可用 `install --interval <秒数>` 调整频率，但不能快于接口允许的 10 分钟间隔。成功后告诉用户：基线是否已更新、定时任务是否已加载、Webhook 当前是否启用。

本地开发时，可将安装目录的 `runtime/monitor.py` 链接到本 skill 的 `scripts/monitor.py`，将 `runtime/When will Tibo reset.app` 链接到 `assets/When will Tibo reset.app`。切换前备份原文件，并保留配置中的通知助手路径。安装脚本会保留这两个指向当前源文件的符号链接。源目录需保持可访问；脚本修改会在下次轮询生效，Swift 源码修改需先重新构建通知助手 App。

通知使用近期接口的 `historyFrom` 判断消息时效。历史事件因编辑重新出现时，只更新基线和已有日历记录。发生日期、下发进展、部分到账证据、确认、有效预告改期和明确撤回可触发提醒。仅改写文案、编辑或核实时间不单独推送。区分部分到账、大部分下发和已完成，同轮补充不算新一轮，方式未说明时不推断为自动重置。AIHOT 实测时间只代表观测账户。若同一事件的旧预告尚未发送成功，后续更新会替换它，并保留同批其他事件的待发渠道。

动态通知点击后会通过默认浏览器打开正文中的来源页面。优先选与进展或确认时间匹配的帖子，无匹配时选最新帖。若该帖没有有效链接则使用事件链接。合并多项动态时，标题、原文和点击链接指向正文展示的最后一项。此行为仅适用于新版助手发送的通知；升级前已送达的通知没有点击链接数据。修改 `NativeNotifier.swift` 后，在有 Xcode Command Line Tools 的开发机器运行 `bash "$SKILL_DIR/scripts/build_notifier.sh"` 重建随包分发的通用 App。

### 查看状态

```bash
python3 "$SKILL_DIR/scripts/manage.py" status
```

状态输出包含 `status`、最近尝试和成功时间、连续失败次数、最近错误、各渠道最近发送结果与待发送数量；不会显示 webhook URL。`healthy` 表示最近成功且无待发送消息，`degraded` 表示检查失败、发送失败或仍有消息待发送，`stale` 表示最近成功时间过久，`not_loaded` 表示任务未加载。任务已加载不等于接口或通知正常；判断时结合这些字段。当用户问监控是否正常时，分别说明接口最近是否检查成功、通知是否已提交，以及用户是否实际看到；状态无法证明的部分要明确说无法确认。

接口返回 4xx（429 除外）或响应格式无法解析时立即提醒；网络错误或服务端错误连续两次才提醒。429 遵守 `Retry-After`，持续 3 小时后提醒。同一故障每个渠道最多每天提醒一次；只有曾提交故障提醒的渠道会收到恢复提醒。任务运行时会重试待发送消息，即使接口返回 304 或本次检查因间隔限制而跳过。通知提交成功不代表用户已经看到；本机通知被禁用时，需在状态输出或其他已配置的渠道查看问题。

### 同步到 macOS 日历

默认使用一个日历。用户选择按网站分色时，使用 `configure --enable-calendar --calendar-colors` 配置，再执行 `check`。此选择会保留到后续轮询和重装。macOS 通过所属日历显示事件颜色，原专用日历用于绿色「已确认重置」，另外创建蓝色「重置卡」、黄色「重置预告」、灰色「方式未说明」三个日历。撤回记录归入灰色并保留撤回标记。分色模式下可通过 `status` 的 `calendar.color_by_type` 和 `category_counts` 核对配置与台账数量。

分类变化时只处理本实例拥有的事件。先在新日历中复制并核对日期、备注、标题和链接，再移除原记录并保存新 UID。遇到手动添加的提醒、重复规则或受邀人时停止自动搬迁，保留原记录。迁移后核对四个日历实际条数及个人备注。停用同步会保留所有分类日历。

仅在用户明确要求时启用日历同步。默认日历名为 `Codex 重置`。按北京时间显示全天事件，保留用户附加备注。

- 参照 AIHOT 日历标记区分「已确认重置」「重置卡」「重置预告」和「已确认重置（方式未说明）」。有 `counted` 时优先使用，否则依据 `presentation.phase`、下发启动时间和到账证据判断。大部分下发和已核实部分到账不表示全员已完成，进度、范围、例外和来源见备注。方式未明的事件不计入自动重置或发卡。
- 预告只标开始日，完整时间范围写入备注。到账或确认后重新确定日期，优先使用 `occurredOn` 和 `presentation.receipt.day`，其次使用确认日期或下发启动日期。缺少这些日期的已核实事件可按最早消息日期展示，并注明日期依据。记录编辑时间和核实时间不能当作到账时间。
- 以 `presentation.roundId` 或事件 ID 区分轮次。一轮只用一个日历事件，后续消息收进备注。相同日期的不同轮次独立保留。正常轮询依据接口的 `historyFrom` 跳过已结束的旧事件补录，仍可纠正已有记录。
- 全面修正时先备份台账和系统日历。用 `plan_feed(..., existing_only=True)` 对已有事件做预演，先处理遗留队列，写入时核对 UID、来源和备注，找不到原事件不创建替代项。合并前核实同轮关系和需保留的内容，写入后回读并重放核验。不把完整历史用作新通知。

```bash
python3 "$SKILL_DIR/scripts/manage.py" configure --enable-calendar
python3 "$SKILL_DIR/scripts/manage.py" check
python3 "$SKILL_DIR/scripts/manage.py" status
```

查看 `status` 中 `calendar.initialized`、`ready`、`pending_count` 和 `last_error` 来确认是否已同步；如果刚成功请求过接口，检查可能因十分钟频率限制跳过，下一次轮询会完成首次同步。日历操作失败会保留待同步内容并提醒用户，恢复后继续处理。如系统拒绝自动化访问，引导用户在「系统设置 → 隐私与安全性 → 自动化」中允许访问「日历」，不要绕过权限。停止日历同步可执行 `configure --disable-calendar`；已创建的日历和事件保留。

### 立即检查

```bash
python3 "$SKILL_DIR/scripts/manage.py" check
```

### 测试通知渠道

```bash
python3 "$SKILL_DIR/scripts/manage.py" test-notification
python3 "$SKILL_DIR/scripts/manage.py" test-notification --channel feishu
```

不指定 `--channel` 时，会向所有已启用渠道发送一条明确标注为“测试”的消息；指定后只测试该渠道。测试不修改事件基线。

### 配置 webhook

Webhook URL 属于敏感信息。优先让用户把地址放入临时环境变量，再执行配置；不要在最终回复、状态输出或日志中回显完整 URL。

```bash
python3 "$SKILL_DIR/scripts/manage.py" configure --language zh
python3 "$SKILL_DIR/scripts/manage.py" configure --language en
AIHOT_FEISHU_WEBHOOK='https://...' python3 "$SKILL_DIR/scripts/manage.py" configure
AIHOT_DINGTALK_WEBHOOK='https://...' python3 "$SKILL_DIR/scripts/manage.py" configure
AIHOT_WECOM_WEBHOOK='https://...' python3 "$SKILL_DIR/scripts/manage.py" configure
```

```bash
AIHOT_FEISHU_WEBHOOK='https://...' AIHOT_FEISHU_KEYWORD='Tibo' python3 "$SKILL_DIR/scripts/manage.py" configure
```

也支持显式参数 `--feishu-webhook`、`--dingtalk-webhook`、`--wecom-webhook`，关键词参数 `--feishu-keyword`、`--dingtalk-keyword`、`--wecom-keyword`，以及清除参数 `--clear-feishu`、`--clear-dingtalk`、`--clear-wecom`。只有用户明确提供或要求启用某渠道时才配置它。

关闭或重新开启系统通知：

```bash
python3 "$SKILL_DIR/scripts/manage.py" configure --disable-macos
python3 "$SKILL_DIR/scripts/manage.py" configure --enable-macos
```

配置后建议运行 `test-notification`。第一次发送时 macOS 可能请求通知权限；应让用户允许“When will Tibo reset”。如果没有显示通知，提醒用户在“系统设置 → 通知”中检查该应用，并查看 `monitor.stderr.log`。


### 停止与卸载

```bash
python3 "$SKILL_DIR/scripts/manage.py" stop
python3 "$SKILL_DIR/scripts/manage.py" install
python3 "$SKILL_DIR/scripts/manage.py" uninstall
```

`stop` 卸载正在运行的 LaunchAgent，保留任务文件、配置、事件基线和日历事件。结果汇报中给出通过 `python3 "$SKILL_DIR/scripts/manage.py" install` 恢复监控的命令；如果原间隔不是默认值，恢复时使用 `install --interval <原间隔秒数>` 保持原间隔。早期版本若设置了少于 600 秒的间隔，恢复时改为至少 600 秒。

`uninstall` 只移除 LaunchAgent，保留配置和状态，便于恢复。只有用户明确要求清除本地数据时才使用：

```bash
python3 "$SKILL_DIR/scripts/manage.py" uninstall --purge
```

## 结果汇报

用简短的“已完成 / 尚未启用或需用户处理”汇报。区分以下证据：

- 脚本和配置已生成；
- 接口基线已成功获取；
- LaunchAgent 已加载；
- 测试消息已由脚本提交；
- 用户是否实际在通知中心或群聊中看到消息。

脚本返回成功只证明系统或 webhook 接受了发送请求，不能声称用户已经看到通知。
