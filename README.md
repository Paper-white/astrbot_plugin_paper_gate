# Paper Gate — 白纸门禁总控与统一大脑

`paper_gate` 是一个面向 **AstrBot 4.30+** 的总控型门禁与统一 AI 大脑插件，适用于 **QQ 三方协议 SnowLuma**（OneBot v11 / `aiocqhttp` 适配器），同时兼容 **Telegram** 及其他 AstrBot 消息平台。

## 一、核心能力

1. **第三方插件硬门禁（源头拦截）**
   - 在 AstrBot 查询 handler 时按会话/用户规则直接裁剪（被禁插件的 `CustomFilter` 和 handler 不会执行）。
   - 双层工具过滤：同时覆盖 AstrBot 4.30 主 Agent 工具构建入口 `agent_capabilities.filter_tools` 与旧接口 `get_full_tool_set`（不修改全局工具的激活状态，只影响当前会话）。
   - 被禁插件的 `SessionWaiter` 会被关闭，不执行原回调。AstrBot 4.30 匹配等待器后仍会结束该条消息的分发；若指令没响应，请再发一次。
   - 卸载时只还原仍由 Paper Gate 持有的包装，不覆盖其他插件后来安装的包装。
2. **附属模块统一总控（方案 A）**
   - `modules/` 下放置你的自研 Python 附属模块子包（`modules/<模块名>/__init__.py`）。它们**不会**出现在 AstrBot 的独立插件列表里，也不会向 `star_handlers_registry` 注册 handler。
   - 由总控统一加载、按分群黑白名单和用户黑名单裁决后分发；支持热加载、卸载、重载、故障隔离与生命周期钩子（`on_load` / `on_unload`）。
3. **自研 LLM 大脑（方案 C：复用原生 Agent 引擎，自持人设与记忆）**
   - **不使用 AstrBot 原生 persona 与会话历史库**：大脑请求显式携带自研 `system_prompt`、自维护的短期历史 `contexts`，并设置 `conversation=None`（框架因此跳过原生 persona 注入与原生会话库写入）。
   - **复用原生工具循环**：直接走 AstrBot 原生 Agent runtime，MCP 工具、第三方 `@llm_tool` 工具都能正常调用；工具返回结果由大脑用**统一人设**总结回复。
   - **独立记忆库**：短期上下文（支持超阈值滚动摘要压缩）+ 长期 FAISS 向量记忆库（存在 `data/plugin_data/paper_gate/brain_memory/`，不碰框架数据库）。
   - **临时记忆注入**：召回片段使用 `mark_as_temp()`，不直接写入对话历史或系统提示。分层记忆由对话模型按当前范围维护，管理员通过 WebUI 纠正，旧记忆工具不能修改分层档案。
4. **自带读空气附属模块 `air_reader`**
   - 旁路记录群聊上下文缓冲（过滤机器人自己的消息防自回环、跳过 `/` 指令）。
   - 采用「静默窗口攒批防抖 → 节奏门禁（最小间隔/小时配额/静默期）→ 小模型 `REPLY/SKIP` 判定 → 原生大脑生成插话并支持 `[不回]` 二次沉默」的四层机制。
   - **安全默认**：安装后 `allowed_groups` 默认为空列表（只旁听记录、**绝不在任何群主动插话**），需管理员显式开启。

## 二、目录结构

- `main.py`：插件入口 `PaperGate`，生命周期、`/gate` 管理指令、总路由 handler、大脑钩子与 Web API 注册。
- `gate_engine.py`：纯同步内存规则引擎 `GateEngine` 与插件来源解析。
- `guards.py`：第三方插件运行时拦截包装（`install_guards` / `uninstall_guards`）。
- `module_loader.py`：附属模块扫描、导入、热重载与指令索引。
- `sdk.py`：附属模块开发 SDK（`@command`、`@on_message`、`ModuleContext`、`CONTINUE`、`STOP`）。
- `brain/`：自研大脑包（`service.py` 受控请求与回合管理、`memory.py` 记忆库、`tools.py` 工具桥）。
- `brain_api.py`：供外部自研 Star 插件获取大脑服务的公开入口 `get_brain_service()`。
- `web_api.py`：REST Web API 处理类 `GateWebAPI`。
- `views/dashboard/`：WebUI 可视化面板（AstrBot 4.30 `views` 规范：`index.html` + `style.css` + `app.js`）。
- `modules/`：附属模块目录（回声示例、读空气、CSL 皮肤日志解析、魔兽世界拍卖行及 `layered_memory` 分层记忆）。
- `tests/`：自动化测试套件。

## 三、`/gate` 管理指令（管理员指令均需框架管理员身份）

| 指令 | 功能 | 权限 |
|---|---|---|
| `/gate help` | 查看帮助与规则优先级说明 | 所有人 |
| `/gate sid` | 查询发送者 ID（含跨平台精确写法 `平台:ID`）、群号、UMO 与当前生效作用域（内置 `/sid` 被关闭时也能用） | 所有人 |
| `/gate list [群号]` | 查看当前/指定群/全局的规则与启用模块 | 群管理员（本群）/ 全局管理员 |
| `/gate mode <blacklist\|whitelist> [群号/global/UMO]` | 设置作用域黑白名单模式 | 群管理员（仅本群，不可设 global/UMO）/ 全局管理员 |
| `/gate allow <插件或模块名> [群号]` | 在目标作用域启用插件或附属模块 | 群管理员（仅本群且**不可启用全局禁用的插件**）/ 全局管理员 |
| `/gate deny <插件或模块名> [群号]` | 在目标作用域禁用插件或附属模块 | 群管理员（仅本群）/ 全局管理员 |
| `/gate gadmin <add\|del\|list> [用户ID] [群号]` | 设置、撤销、查询指定群的群管理员（L0.5）；支持 `list all` 查看全部群的管理员分配 | 仅全局管理员（L1） |
| `/gate reset [群号/global]` | 重置指定群规则（传 `global` 才重置全局，防止私聊误操作） | 管理员 |
| `/gate user <deny\|allow> <用户ID> [群号/global]` | 设置/解除用户黑名单（支持 `telegram:123` 平台前缀防撞号） | 管理员 |
| `/gate modules` | 查看已加载与加载失败的附属模块列表 | 管理员 |
| `/gate load <名称>` / `/gate unload <名称>` | 加载/卸载附属模块 | 管理员 |
| `/gate reload [名称]` | 重载指定附属模块；不填则重载全部并扫描新模块 | 管理员 |
| `/gate brain <on\|off>` | 开关**全局**自研大脑接管对话（同时保存到插件配置） | 管理员 |
| `/gate brain <on\|off> <群号>` | 单独开启/关闭**指定群**的大脑回复（**不影响该群的 `/gate` 指令和附属模块**；填 `global` + `on` 可清除所有单群关闭记录） | 管理员 |
| `/gate memory <stats\|clear_short\|reflect>` | 查看记忆统计 / 清空当前会话短期历史 / 手动反思提炼长期记忆 | 管理员 |

### 捂嘴词「咕咕闭嘴」（群内即时禁言 10 分钟）

群里任何人（含普通成员）发送 **`咕咕闭嘴`**（支持带 `/` 前缀或后缀说明），机器人会：

1. **立即中断当前会话正在生成的 LLM 回复**（调用 AstrBot 原生 `active_event_registry.stop_all` 终止正在运行的工具循环）；
2. 回一句简短确认后，将**当前群 / 当前私聊**（按 UMO 精确隔离，不影响其他群）置入 **10 分钟禁言期**：
   - 禁言期内大脑闲聊、读空气插话、AstrBot 原生默认 LLM 一律静默；
   - **`/gate` 管理指令、附属模块功能指令（如 `/gate_echo`）及第三方功能指令照常可用**；
   - 10 分钟后自动恢复（重载插件也会清空该临时状态）；默认全群静默的未授权群内同样识别该词并停止 LLM 调用。

### 白名单模式（whitelist）——「专用群只放行指定功能」的铁桶语义

当某个群/UMO 的规则被设为 **`whitelist`**（例如 `/gate mode whitelist <群号>`）时，对普通成员自动开启严格门禁：

- **只放行白名单 `plugins` 里明确列出的第三方插件、附属模块**：未在名单中的第三方插件 handler、`CustomFilter`、LLM 工具、被动监听器和 `SessionWaiter` 会被门禁全部裁剪或拦截。
- **默认 LLM 闲聊一律拦截**：由排在所有 handler 之后的低优先级守卫（`whitelist_last_guard`）兜底——白名单内的插件指令已经正常执行完毕后，如果这条消息仍是未消费的闲聊或触发路径，直接阻断 AstrBot 默认 LLM 与后续传播（如果白名单插件已经产出了回复，则让它正常发出去，只阻止额外 LLM 补答）。
- **大脑（`brain`）默认不在白名单内**：白名单群想让大脑说话，必须额外执行 `/gate allow brain <群号>`；也可以用 `/gate deny brain <群号>` 在普通黑名单群里只关闲聊大脑而保留其他插件。
- **管理员豁免规则（`admin_bypass`）**：默认 `admin_bypass=true`（宽松模式），普通群友受白名单铁桶约束，而**你（管理员）**在该群测试消息时不受白名单限制；若想让管理员也一起受白名单约束，可在 WebUI 插件配置把 `admin_bypass` 关闭。
- **门禁管理通道永不锁死**：`/gate` 指令本身（非管理员只能 `help`/`sid`）始终可用，管理员随时能加白名单。

**典型用法（技术群只留专用插件 `tech_plugin`，其他全禁）：**
1. `/gate mode whitelist <技术群群号>` —— 设白名单模式，普通成员的非名单功能与闲聊立即全静默；
2. `/gate allow tech_plugin <技术群群号>` —— 只放行你的专用插件（不要 allow `brain`，群成员 @机器人闲聊也不会被回复）。

**规则匹配优先级与作用域参数说明：**
- 优先级：`umo_rules`（精确会话 UMO）> `group_rules`（群号）> `global_rule`（全局）。
- 子命令中的可选 `群号` 参数支持三种填法：
  - 省略：群聊中默认当前群，私聊中默认全局；
  - 填 `global`：强制操作全局规则；
  - 填完整 UMO（如 `aiocqhttp:GroupMessage:123456`，或 `umo:...`）：设置精确的 UMO 规则（适合不同平台区分同名群号时使用）。

**特殊内置项说明：**
- `group_context` 指 AstrBot 内置的群聊上下文与主动回复功能（对应框架保留插件 `astrbot`）。在 `group_context` 被禁用时，门禁只拦截它的 `on_message`、`decorate_llm_req`、`after_message_sent` 三个处理逻辑，**保留** `handle_session_control_agent`（多轮会话等待器分发）和 `handle_empty_mention`（空 @ 引导），不会破坏多轮会话。
- 门禁的 `protect_builtin_commands=True` 只表示不拦截内置指令插件 `builtin_commands`，不会替你在 WebUI 里开启它；如果它在插件管理里被停用了，请用 `/gate sid` 替代查询。

### 外部人设卡文件（`persona/persona.md`）

如果你通过 OC 项目制作了独立的人设卡文件 `persona.md`（委托制作说明见根目录 `PERSONA_PLAN.md`），只需把它放到插件根目录下的 **`persona/persona.md`** 路径即可：

- 只要该文件存在且非空，`BrainService` 就会**优先使用文件内容作为核心人设**，不再使用 `brain.system_prompt` 文本框；
- 插件会自动在文件内容后固定追加**身份与输出保护规则**（防止 Bot 自称“小助手/语言模型”或主动暴露底层模型厂商、思考草稿）；
- 修改或替换 `persona/persona.md` 后**无需重启 AstrBot 本体**，下一次对话会自动按最新文件内容生效（插件按文件修改时间自动重读）。
- 想换回文本框配置？把 `brain.persona_file` 配置清空或删掉 `persona/persona.md` 文件即可。

### 权限分级说明（L1 / L0.5 / L0）

- **L1 全局管理员**（`admins_id` 中的账号）：拥有最高权限。只有 L1 能执行 `gadmin` 任免群管理员，以及修改全局/其他群规则、用户黑名单、`reset`、`brain` 开关、`load`/`unload`/`reload` 模块、记忆库管理等。
- **L0.5 群管理员**（由 L1 用 `/gate gadmin add <用户ID> [群号]` 任命，存在门禁 KV 规则里）：
  - 只能在**自己所管辖的那个群的群聊里**使用 `/gate list`、`/gate mode`、`/gate allow`、`/gate deny`；
  - **禁止开启全局禁用的插件**（无论全局是黑名单禁了它，还是全局白名单没放它）；可以正常在本群禁用插件或收紧白名单；
  - **不能**操作全局规则、UMO 规则、其他群的规则；**不能**在私聊里执行；**不能**任免其他群管理员；
  - 群管理员身份只是「管理本群规则的权限」，**不附带发言豁免权**——他自己在这个群发言时依然受该群黑白名单和 `admin_bypass` 规则约束。
- **L0 普通成员**：只能使用 `/gate help`、`/gate sid` 以及当前作用域允许的非 `admin_only` 功能。

## 四、自研大脑与记忆使用指南

1. **前置条件**：在 AstrBot WebUI 的「服务提供商」中配置至少一个对话模型（LLM）。长期记忆向量检索建议额外配置一个 Embedding 模型；未配置 Embedding 时记忆库会自动降级为关键词/时间相关性检索，不会报错。
2. **开启大脑**：在插件配置中把 `brain.enable` 设为开启，或在群里发 `/gate brain on`。
   - 开启后，被 `@` 或带唤醒前缀的消息如果未被 `/gate` 或附属模块指令消费，将由 Paper Gate 的大脑接管：使用 `brain.system_prompt` 人设 + 自研短期记忆调用模型，并允许调用工具（第三方 `@llm_tool`、MCP、内置记忆工具）。
   - 建议 AstrBot 的 Agent runtime 保持默认的 `astrbot`。
   - `brain.turn_timeout` 默认 120 秒，最低 5 秒。超时只向当前回合请求停止，丢弃迟到结果，不把未完成的回复写入历史。外部服务是否立即停止生成取决于服务商，已经送达的消息无法撤回。
   - 普通问答超时或模型最终不可用时，只提示一次「请联系白纸姐姐尝试修复，或稍后重试」，不把报错或提示写入对话历史。读空气插话、主动取消和捂嘴期间不发送故障提示。
3. **旧库记忆范围（`memory.shared_scope`）**：
   - `per_group`（默认）：按平台实例和群号共享，私聊按实例和发送者独立。原来只带适配器类型的旧键不再自动召回。
   - `per_session`：按精确 UMO 隔离。
   - `global`：旧库只自动召回手动确认的全局身份锚点。其他模式也可召回该锚点；普通旧全局记录在所有模式下均不再自动召回。管理员仍可查看、删除这些记录。
   - 短期对话上下文始终按 UMO 严格隔离，避免串话。
4. **写入与反思**：只在能确认归属的 `per_group`、`per_session` 会话提供旧库读写工具和反思；`global` 不提供旧库记忆工具，不通过反思新增全局事实。分层档案独立于这个共享范围设置。
5. **身份锚点**：在「大脑与人设」点击「写入身份锚点记忆」并确认，才会补建一条全局、重要度 5 的内置身份摘要。不会提交人设编辑草稿，也不会重复添加或覆盖已有锚点。该记录不参与记忆整理，可在记忆库手动删除。它与普通记忆一样需要被召回，不替代权限校验。

### 分层记忆：印象档案与群事件

先在目标会话放行 `layered_memory`，用 `/help mem` 查看可用指令。发送 **`/档案 印象`** 可查看自己的称呼、喜欢的事物和简短印象。私聊只查本人私聊档案；群内只查自己在这个群的资料，**回复对全群可见**。不同机器人实例、不同群之间不共享。没有资料时不编造印象。

正常对话中可以说「我叫小禾，我喜欢绿茶」，或在群里说「周六晚上八点大家一起开团」。在开启长期记忆和记忆工具的情况下，由支持工具调用的模型决定是否记录，不是逐条采集，也不保证每句话都入库。本人资料只来自当前发言，群事件只允许追加当前群的公共活动；模型不能代写其他人档案、删除记录或修改群规。读空气合成事件不开放写入。启用前请向群成员说明使用方式与可见范围。

旧手动写入和删除指令已移除。管理员在 WebUI 分层记忆管理页按平台实例、群、用户或关键词查找私聊印象、群成员印象、群档案和群事件，支持新增、编辑和删除。变更冲突时请刷新后再操作。WebUI 管理权限不等同于聊天群管理员权限，持有插件管理权限的账号可查看这些资料，请限制授权。

每份档案最多 20 条偏好，称呼和每条偏好各限 32 字，印象最多 160 字；内容合计按 UTF-8 计算，私聊最多 2048 字节，群内最多 512 字节。每群最多 50 个群档主题、300 条非置顶事件和 30 条置顶事件。默认不自动清理；启用保留策略后，普通事件默认 90 天、小事 7 天，置顶免于过期，个人偏好超期仅提示复核。开启前请先预览范围并备份。

独立数据库位于 `data/plugin_data/paper_gate/modules/layered_memory/layered_memory.db`。删除档案不会撤回已发消息，也不会抹除已有会话历史。备份 SQLite 时请用一致性备份，不要只备份旧记忆 JSON。

### 动态印象（默认关闭）

「附属模块 → 分层记忆 → 配置」中可启用动态印象。请先向用户说明并取得同意。它根据当前范围内已有的称呼、偏好和本人自述作一句话归纳，不抓取群聊原文或其他成员档案。归纳单独保存在 `dynamic_impression`，不是用户确认过的事实。`/档案 印象` 将其与本人自述分开显示；管理员可在分层记忆页面纠正或清空。关闭不删除数据。

默认累计 12 轮有效对话，冷却 24 小时。资料不变且已有摘要时不重复请求；资料更新后旧归纳失效。仅在启用且满足条件时使用后台对话模型，可能产生费用，统计来源为 `impression`。首次访问会将分层库升级到 v3，升级前请做 SQLite 一致性备份；若需回退代码，也应恢复对应备份。

### 分层召回与模型诊断

在「附属模块 → 分层记忆 → 配置」管理召回。使用时需要开启长期记忆并在目标会话放行模块。普通聊天按当前发送者匹配称呼与偏好，群聊只用本群成员补充，不回退到私聊档案。读空气不读取成员档案。召回的内容会随本轮请求发给对话模型；不希望这样使用时关闭分层召回。

默认使用本地 SQLite 与关键词检索。语义检索和重排序默认关闭。启用前先确认模型服务适合处理当前群的内容：语义检索会向嵌入服务发送查询和本群资料，重排序会将查询和候选文本发给重排服务。个人档案不参与这些检索。模块配置由所有放行该模块的会话共享，不是单群授权开关。

- `/记忆诊断`：框架管理员查看配置及加载状态，不发起模型请求。已加载不等于服务可正常返回结果。
- `/记忆诊断 测试`：使用固定样本检查嵌入和重排服务；可能产生模型用量。建议管理员在私聊中使用。

### 长期记忆备份与恢复

备份 `brain_memory/long_term.json` 可保留旧库长期记忆正文，不包含 SQLite 档案。写入失败时仍使用原记录；JSON 已保存但 FAISS 缓存更新失败时，保留新记录并降级到文本检索。不要用旧索引覆盖新数据。

升级后，无校验信息的旧索引、与正文不匹配的索引都会被忽略。启用长期记忆且 Embedding 可用时，后续新增记忆会尝试重建索引，首次写入可能较慢。

### 用量统计（框架管理员）

`/stats` 查询今日全局用量，`/stats 7d` 看近七天。可在时间前加 `token`（用量）、`model`（模型）、`tools`（工具）或 `group`（当前平台的当前群）。例如 `/stats group 7d`、`/stats tools 30d`。时间支持 `1d`、`7d`、`30d`。指令本身不调用模型。全局统计建议在私聊查询，群里发出的回复群成员也能看到。

从启用新版插件后开始记录，按本机自然日保留最近 30 天的聚合值。回合、模型请求、工具调用是不同指标；已知的 Token 只合计有用量的记录，缓存命中不重复计入总数。未提供的指标显示为未知，部分上报时合计不是完整账单。统计不保存聊天正文、工具参数或私聊用户号；群统计含平台和群号。

统计保存在插件数据目录的 `usage_stats.json`，通常每 5 秒合并写入，卸载时再保存。异常退出可能丢失尚未落盘的增量。每日详细维度超出 512 组后按来源合并，每组超过 32 种工具的新增工具归入 `other`。后台摘要、反思、整理、读空气判定和 Embedding 各自计量；多模型回合按最后可观察的模型归组，不代表逐模型计费。没有明确重试信息时不会从工具轮数推算重试次数。

## 附属模块帮助菜单

发送 `/help` 或 `/帮助` 查看当前会话已加载且获准使用的模块。菜单不调用模型。发送 `/help <模块名或别名>` 查看具体用法：

- `/help wow`（也可用 `/help wow_market`、`/help 交易行`）：查价、制作利润、走势和批量比价。
- `/help air`：读空气状态；管理员还可查看开关指令。
- `/help csl`：如何提交皮肤日志。
- `/help echo`：回声测试示例。
- `/help mem`（或 `/help 记忆`）：个人档案和群事件簿。

隐式静默群不回应 `/help`。管理员请用 `/gate help` 查看门禁管理指令。帮助别名不改变模块名，例如放行交易行仍用 `/gate allow wow_market`。

### Markdown 单图输出（默认关闭）

- 只按固定功能开关决定发图或文本，不根据字数、行数、内容或模型判断。插件配置 `render_help` 控制 `/help`、`/帮助` 和模块详情，`render_stats` 控制 `/stats`，`render_gate` 控制由插件生成的 `/gate` 子命令回复。宿主在分发前生成的提示不受本插件控制。
- WebUI「附属模块」里每个已加载模块都有独立的图片开关 `render_markdown`，保存后生效，作用于该模块的命令、别名、用法和错误提示。比如只开启 `render_help` 时，`/help wow` 发图，`/ah help` 仍由交易行自己的开关决定。两者共用分组排版。普通对话、LLM 工具返回值、非命令监听文本和原有图文混合链不做全局转换。
- 本地使用 Pillow 与 markdown-it-py，需安装可用中文字体。关闭时不绘图；缺依赖、队列满、文档超限或渲染失败时退回原文。已经交给平台的图片不会因为送达状态不明再补发一次。
- `render_markdown` 由加载器自动提供，无须重复声明。所有注册命令的文本分支均须提供可格式化输出：通用回复用 `yield ctx.command_result(event, plain_text, title="功能名")`；自定义报告可传 `markdown=...` 或使用 `ctx.markdown(markdown_text, fallback=plain_text)`。保留可复制原文，外部内容按字面转义，不读取正文指定的文件和网络资源。

## 五、读空气模块 `air_reader` 使用指南

- 前提：先开启自研大脑（`/gate brain on`）并配置好对话模型。
- 插话判定与生成是两次不同的调用。进入生成阶段后，最近的群聊记录仅随用户提示传入一次，不再重复写入系统提示。
- **默认安全行为**：模块加载后只记录群聊缓冲，**不会在群里主动说话**（`allowed_groups` 默认为空，且未建桶默认全群静默群一律不插话）。「咕咕闭嘴」禁言期内也会跳过模型判定、不消耗 token。
- **开启某个群的读空气**：在目标群以管理员身份发送 `/air_on`（会**同时**开启门禁的 `air_reader` 模块开关并加入插话白名单 `allowed_groups`），关闭用 `/air_off`（同时关闭两者）。如果已经在 WebUI 面板给某群建桶并打开了「读空气」模块开关，无需再把群号加进 `allowed_groups` 即可插话；一旦门禁关闭该群的 `air_reader` 模块，任何配置都不会触发插话或后台判定。查看状态用 `/air_status`（展示门禁开关、白名单、综合插话状态、小时配额与冷却剩余）。
- 可以在 `data/plugin_data/paper_gate/modules/air_reader/module_config.json` 中调整参数（修改后在 WebUI 或群内用 `/gate reload air_reader` 热重载模块生效）：
  - `quiet_seconds`（默认 6）：群聊静默多少秒后再做判定（避免每条消息都调模型）。
  - `max_batch_size`（默认 12）：最多攒多少条新消息就触发一次判定。
  - `min_reply_interval`（默认 60）：同一群两次 Bot 插话的最小间隔秒数。
  - `max_replies_per_hour`（默认 15）：每群每小时最大插话次数。
  - `allowed_groups`：允许插话的群号列表，也可设为 `["*"]` 对所有群开启（请谨慎）。

### CSL 皮肤日志解析模块 `csl_log`

解析 Minecraft CustomSkinLoader 日志，输出 CSL/游戏版本、生成时间、主玩家与皮肤/披风来源、加载站点列表，以及 1.7.10 纤细模型强制默认、皮肤与披风来源不一致、CLFCSL 兼容层版本搭配、日志过旧等提示。

- **门禁放行**：需先在目标作用域放行 `csl_log` 模块（如 WebUI 面板打开该模块开关，或 `/gate allow csl_log [群号]`）。隐式静默群中的日志文件/群文件上传消息会被放行进入总路由，未放行 `csl_log` 时仍由兜底守卫静默拦截。
- **手动指令**：`/csl` 或别名 `/皮肤日志`（无需管理员权限）。可直接在带日志文件的消息中使用，或「回复」一条带日志文件的消息后发送 `/csl`；没有检测到文件时会提示发送方式。手动指令不限制文件名匹配规则。
- **自动解析**：默认 `auto_analyze=true`，收到匹配 `filename_pattern`（默认 `CustomSkinLoader.*\.log$`，忽略大小写，兼容 `CustomSkinLoader (1).log`）的群文件上传通知或文件消息段时自动解析；若内容并非 CSL 日志则静默跳过不刷屏。设为 `false` 可关闭自动解析、仅保留手动指令。
- **配置**：位于 `data/plugin_data/paper_gate/modules/csl_log/module_config.json`（修改后执行 `/gate reload csl_log` 生效）：`filename_pattern`（文件名正则）、`max_size_mb`（最大下载大小 MB，默认 2，超限拒绝下载并建议清理旧日志重生成）、`show_loadlist`（是否展示加载站点列表）、`max_listed_sites`（站点最多展示数，默认 15）、`stale_days`（日志过旧阈值天数，默认 3）、`auto_analyze`（自动监听开关）。

### 魔兽世界拍卖行模块 `wow_market`

基于千岛拍卖行公开行情 API（`https://qiandao.com/wow-auction-web/v1`，使用数据声明出处：千岛拍卖行）的附属子包模块，提供确定性查价指令和统一大脑的 LLM 工具问答。**默认查询市场为 PvP·联盟（`pvp-alliance`）**，内部可并行的上游查询均并发执行（受客户端节流与缓存保护）。

- **门禁放行**：需先在目标作用域放行 `wow_market`（如 WebUI 面板打开模块开关，或 `/gate allow wow_market [群号]`）。自然语言由大脑自动查价还需该作用域放行并开启 `brain`（以及模型支持工具调用）。
- **确定性指令**（不消耗 LLM token，输出带快照年龄与出处）：
  - `/ah 物品名 [批次]`（或 `/ah now` / `/ah_now` / `/ahq`）：**一次并行查出「现价 + 自己做利润/材料成本」**，日常直接问这个最方便。
  - `/ah price <物品名> [市场]`（快捷 `/ah_price`）：只查现价、24h 涨跌与跨市场参考。
  - `/ah profit <名称> [批次] [市场]`（快捷 `/ah_profit`，别名 `/配方利润`）：详细材料树、底层材料汇总与净利精算。
  - `/ah mprice <物品1,物品2> [市场]`（快捷 `/ah_cmp 物品1,物品2`）：多物品并行批量比价（最多 8 个，支持逗号/顿号分隔）。
  - `/ah trend`（7 天走势）、`/ah deals`（捡漏参考）、`/ah markets`（12 个市场新鲜度）。
  - 指令与大脑工具共用市场别名，支持 `marketKey`、`联盟`、`普通部落`、`RP中立`、`RP-PvP·联盟` 等。省略时使用配置的默认市场（初始为 PvP·联盟）。物品名含空格时可用 `/ah price 黑莲花 市场=部落` 明确分隔。显式指定的市场无效时会报错，不会改查默认市场；无法识别的普通尾词仍视为物品名的一部分。
- **LLM 工具（6 个）**：`wow_ah_overview`（价格+利润并行综合查询）、`wow_ah_compare`（多物品并行比价）、`wow_ah_price`（价格与跨市场比价）、`wow_ah_craft_calc`（配方精算与材料树展开）、`wow_ah_history`（走势统计）、`wow_ah_opportunities`（捡漏/过滤异常后的涨幅榜/制造利润）。工具直接给模型预格式化的金银文本并要求引用接口 `netPerUnit`（含拍卖行扣税，禁止用售价减材料成本重算），对 `priceGuard=capped` 或暴涨暴跌给出风险提示。
- **节流与缓存**：上游行情快照约 10~20 分钟一轮全扫，模块内置 5~10 分钟分级内存缓存、单飞并发去重、最大并发 2 与最小请求间隔 0.8s；默认直连不走环境代理（可在配置 `trust_env_proxy` 修改）。
- **配置**：`data/plugin_data/paper_gate/modules/wow_market/module_config.json`（修改后执行 `/gate reload wow_market` 生效）：`default_market`（默认 `pvp-alliance`）、`timeout`（15.0 秒）、`min_interval_sec`（0.8）、`max_concurrency`（2）、`default_cache_ttl_sec`（300）、`trust_env_proxy`（`false`）。
- **静默群提示**：群聊默认开启隐式静默，隐式静默群会在管道最前端拦截除 `/gate` 外的消息；需先通过 WebUI 面板或管理员执行 `/gate allow wow_market <群号>` 给该群建桶放行后，`/ah` 与大脑工具才会生效。

## 知识库绑定（桥接 AstrBot 原生知识库）

**检索调试**：在「知识库」页面输入问题，群号留空按全局绑定检索，指定群号时使用该群的有效绑定。返回的是原生检索片段，不是模型回答。可以检查来源、分块编号、耗时及服务返回的相关度分数；缺少分数不代表零分。不会向群里发消息，也不请求聊天模型，但知识库配置的嵌入和重排可能产生费用。请勿将带私密内容的检索结果公开转发。

**建库与绑定是两步。** 上传文档并确认有分块后，还要在 Paper Gate 的「知识库」页面选择全局或目标群。全局绑定会面向私聊及继承全局的群，含私密资料的库不要设为全局。`agentic` 由模型决定是否调用 `paper_gate_kb_search`；从工具记录核实是否实际查库。本次没检索到某个链接不代表全库没有，超时或服务异常也不算未命中。工具执行前和返回前都会复查授权。

Paper Gate 大脑可直接桥接 AstrBot 原生知识库（`context.kb_manager`）进行事实检索，**不依赖、也不修改 AstrBot 原生会话的 `kb_names` 配置**，同时支持全局默认绑定与按群覆盖：

- **绑定规则**（持久化在门禁 KV `gate_rules` 的 `kb_bindings` 字段）：
  - `global`：全局默认知识库名称列表（字符串数组，私聊与未单独配置的群默认继承它）。
  - `groups`：按群号覆盖，例如 `{"123456": ["库B"], "789012": []}`。群绑定空列表 `[]` 表示**该群明确禁用知识库、不继承全局**；清除该群自定义记录（`inherit=true`）后恢复继承全局。执行 `reset_scope` 重置群规则也会一并清除该群的知识库覆盖。
- **配置项**（位于插件配置 `brain` 分组）：
  - `kb_enabled`（默认 `true`）：知识库检索总开关。
  - `kb_mode`（默认 `"agentic"`）：
    - `"agentic"`（推荐）：向当前会话的大脑注入 `paper_gate_kb_search(query)` 工具（仅在生效绑定库列表非空时挂载），让模型按需查询，节省 token；工具超时 25 秒，检索失败或无结果返回友好提示。
    - `"auto_inject"`：大脑每轮请求（仅限带 `_paper_gate_brain_turn` 标记的大脑回合）自动用 `req.prompt` 检索，将结果包在 `<paper_gate_knowledge_base>` 标签内以 `TextPart.mark_as_temp()` 临时注入（硬顶 2500 字符，不落盘持久化历史，且不受 `enable_long_term` 开关影响）。
  - `kb_top_k`（默认 `5`，范围 1~10）：知识库检索最终返回的最大片段数。
- **底层调用**：直接调用 `kb_manager.retrieve(query=..., kb_names=..., top_k_fusion=20, top_m_final=...)`（15 秒超时保护），未使用框架内置 `KnowledgeBaseQueryTool`。

## 六、附属模块开发指南

`/gate reload <模块名>` 会先检查并初始化新版本，成功后才释放旧实例。加载失败时沿用原实例，不会覆写磁盘源码；修正文件后再重试。模块应在卸载时只释放本实例的资源，避免覆盖新版配置。

重载已加载的子包时会清理本包内当前解释器的子模块字节码，避免同秒等长修改后仍用旧代码。若目录含链接、缓存无法清理或缓存重定向至包外，会拒绝切换。面板保存全局门禁开关失败时，会恢复本次修改前的运行值。

本仓库正式附属模块统一采用「一模块一目录」子包结构：在 `modules/` 下新建 `modules/<模块名>/__init__.py`（例如 `modules/my_tool/__init__.py`），不再在 `modules/` 根下直接堆模块 `.py` 文件；需要拆分的客户端、规则、工具等放在同目录的 `.py` 文件中。`modules/__init__.py` 仅作包说明，不写业务代码。

**升级注意：所有附属模块必须在入口注册 `HELP`，旧模块也需要补齐。** `summary` 为非空简介，`aliases` 是可选的帮助别名列表。`usage` 必须逐条对应 `@command` 的主指令名，值为非空说明或无参同步函数返回的说明。没有指令的模块使用空字典。遗漏或多写条目会导致加载失败，管理员用法请独立登记。

在包入口 `__init__.py` 中用**相对导入** `from ...sdk import ...`（三个点，往上两层回到插件根包；不要硬编码插件目录名）引入 SDK：

```python
from ...sdk import CONTINUE, STOP, ModuleContext, command, on_message

META = {
    "name": "my_tool",            # 必填：唯一标识（字母/数字/下划线/连字符），黑白名单里用这个名字控制
    "display_name": "我的工具",
    "version": "1.0.0",
    "description": "示例附属模块",
}

HELP = {
    "summary": "回显一段文字。",
    "aliases": ["mytool", "我的工具"],
    "usage": {"mycmd": "/mycmd [文字] —— 例如 /mycmd 你好"},
}


# 可选：加载/卸载时执行（支持同步或 async）
async def on_load(ctx: ModuleContext) -> None:
    pass


async def on_unload(ctx: ModuleContext) -> None:
    pass


@command("mycmd", alias={"我的指令"}, desc="示例指令", admin_only=False)
async def my_cmd(ctx: ModuleContext, event, args: list[str]):
    # args 全部是字符串；ctx.data_dir 为本模块专属数据目录（自动创建）
    # ctx.load_config() / ctx.save_config(dict) 可读写本模块配置
    text = " ".join(args) or "你好"
    return f"[my_tool] {text}"  # 也可以 yield event.plain_result(...)


@on_message(priority=0, regex=r"天气")
async def on_weather(ctx: ModuleContext, event):
    # 被动监听器：默认旁听性质。返回 None / CONTINUE 继续后续处理；返回文本/yield 结果会发送
    return CONTINUE
```

模块内部子模块之间用 `from .client import ...` 等同级导入；子模块若需导入 SDK，同样使用 `from ...sdk import ...`。

- **handler 与钩子必须暴露在入口顶层**：指令与监听器 handler 必须定义在或显式导入导出到包入口 `__init__.py` 的顶层命名空间，因为 `ModuleLoader` 通过扫描入口模块 `vars(mod)` 收集带 `_gate_command` / `_gate_listener` 标记的函数（子文件里未被导入的装饰函数不会被收集）；`on_load` / `on_unload` / `get_llm_tools` 同理放在入口顶层。

### 在附属模块中使用统一大脑与记忆（`ctx.brain`）

`ModuleContext` 上的 `ctx.brain` 指向总控 `BrainService`：
- **触发带完整工具循环的大脑回复（推荐在模块里插话/接管时用）**：构造受控 `ProviderRequest` 并 `yield`（总控会透传给原生管道）：
  ```python
  req = ctx.brain.build_request(event, prompt="请结合群聊上下文回答这个问题", extra_system_prompt="额外风格要求")
  yield req
  ```
- **后台直接获取文本回复（不走工具循环）**：适合分析、分类或读空气判断：
  ```python
  answer = await ctx.brain.chat(event, "把这段话总结成一句话：" + text, persist=False)
  ```
- **在可核实的范围内读写旧长期记忆**（不是 SQLite 档案，不要让模型指定 scope）：
  ```python
  items = await ctx.brain.memory.search("用户喜欢什么", event=event, top_k=5)
  if scope := ctx.brain.memory.model_scope(event):
      await ctx.brain.memory.add("已确认的当前会话事实", event=event, scope_key=scope, importance=3)
  ```

### 在附属模块中声明面板配置

`HELP` 仍是必填项，`CONFIG_SCHEMA` 可选。在模块入口导出需要管理员调整的字段，不要声明密钥、内部状态或只读数据。例如给已有的限量查询功能配置条数上限：

```python
CONFIG_SCHEMA = {
    "limit": {"type": "integer", "label": "返回条数", "default": 5, "min": 1, "max": 20},
}
```

声明支持 `string`、`integer`、`number`、`boolean`、`string_list`、`select`。每项需要 `label`、`type`、`default`，可加 `description`。数值支持 `min`、`max`；选择项需提供 `options`，例如 `[{"value": "short", "label": "简短"}]`。模块仍要自行读取配置，并确保使用的默认值与声明一致。

已有配置沿用各模块自己的 `module_config.json`。未声明的旧字段保留在文件中，不返回面板。可选的 `normalize_config(config)` 仅规整旧文件读入值；`validate_config(config)` 同步检查业务约束，非法时抛 `ValueError`；`apply_config(ctx, config)` 同步或异步更新运行时，不要在钩子里重复写盘或重入加载器。未提供应用钩子时由总控重载该模块。

### 外部独立自研 Star 插件接入

如果你有一个独立安装在 `data/plugins/` 下的自研插件，想共享 Paper Gate 的长期记忆或大脑，可以直接 import 公开入口：

```python
from data.plugins.astrbot_plugin_paper_gate.brain_api import get_brain_service

brain = get_brain_service()
if brain is not None:
    memories = await brain.memory.search("查询词", event=event)
```

返回 `None` 表示 Paper Gate 未加载或未初始化完成，做好 None 判断即可，不会抛异常。

## 七、WebUI 可视化面板与 REST Web API

### 可视化面板（`views/dashboard/`）

插件已在 `metadata.yaml` 声明 AstrBot 4.30 `views` 独立视图。安装或重载插件后，AstrBot WebUI 左侧边栏「扩展页面 / 插件视图」下会出现 **「门禁与大脑面板」**（路由 `/plugin-view/paper_gate/dashboard`），无需重启 AstrBot 本体即可通过单插件热重载启用。

面板通过框架注入的 Bridge SDK（`window.AstrBotPluginView` 的 `apiGet` / `apiPost`）调用下表接口，自动携带登录鉴权并适配 AstrBot 深/浅色主题，主要功能如下：

1. **总览**：大脑/门禁/模块/记忆核心指标卡，按全局、群号或 UMO 预览生效规则与第三方插件放行情况。
2. **门禁与群规则**：按全局/群/UMO 切换黑白名单、单独开关大脑、任免群管理员（L0.5）、重置规则、插件与附属模块放行矩阵（明确区分「本群设置 / 继承全局」与「放行 / 禁用」）、全局与分群用户黑名单。
3. **附属模块**：查看模块状态、重载、卸载或扫描新模块。读空气、CSL 皮肤日志、魔兽拍卖行支持按模块编辑配置。配置由所有使用该模块的会话共享，不改变群门禁。若其他管理员先保存或模块已重载，请刷新后重新编辑。回声示例没有可编辑参数。
4. **大脑与人设**：全局大脑开关、按群关闭大脑名单管理、门禁 5 个全局开关，以及在线编辑 `persona/persona.md`（保存自动备份为 `persona.md.bak`、下轮对话自动生效）。
5. **记忆库**：查看统计与长期/短期记忆，按 scope 筛选、手动添加/删除长期记忆、查看指定 UMO 的短期对话时间线并支持清空或触发反思。
6. **读空气**：管理允许插话的群白名单（含 `allowed_groups` 为空的安全旁听提示与 `*` 全局开放警告）、调节防抖/冷却/配额参数、查看各群缓冲与最近判定状态。

7. **知识库**：配置检索模式与知识库绑定。
8. **统计中心**：查看用量趋势和分布，按时间、平台群组、模型或来源筛选。

### REST Web API

所有接口已在 `PaperGate.__init__` 中通过 `context.register_web_api` 真实注册，前缀 `/paper_gate/...`，由 AstrBot Dashboard 统一完成登录鉴权（新接口路径 `/api/v1/plugins/extensions/paper_gate/...`，旧 `/api/plug/...` 兼容）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/paper_gate/overview` | 概览（支持 query `group_id` / `umo` 预览生效规则；返回门禁配置、`policy` 默认策略、`known_groups` 活跃群、大脑开关与 provider_id、记忆统计、模块与第三方插件清单；`modules[i].allowed` 为当前预览作用域下该附属模块是否放行，`active_scope` 含 `is_implicit_silent`、`brain_allowed`（普通成员视角，不受管理员豁免影响）、`brain_admin_bypass: false` 与 `capabilities`） |
| GET | `/paper_gate/rules` | 获取完整门禁规则 JSON |
| GET | `/paper_gate/stats` | 可选 `days`（1–30）、`platform`、`group_id`、`model`、`source`，返回汇总、分布与筛选项。 |
| GET | `/paper_gate/modules/config` | 返回已加载且声明配置的模块、公开字段、当前值和 `revision`。 |
| POST | `/paper_gate/modules/config` | 提交 `name`、`values`（仅修改项）与读取时的 `revision`，成功返回更新后的模块配置。 |
| POST | `/paper_gate/rules/update` | 更新规则，body `{"action": "set_mode"\|"set_plugin"\|"reset_scope"\|"user_blacklist"\|"brain_scope"\|"gadmin"\|"set_global_brain"\|"set_default_policy"\|"set_group_capability"\|"set_scope_item", ...}` |
| POST | `/paper_gate/modules/control` | 模块控制，body `{"action": "load"\|"unload"\|"reload"\|"load_all", "module": "名称"}` |
| GET | `/paper_gate/memory` | 查询长期记忆列表（query `scope`/`limit`）与指定 `umo` 的短期历史 |
| POST | `/paper_gate/memory/update` | 记忆操作：`add`、`delete`、`clear_short`、`reflect`、`organize`。手动补建身份锚点只接受 `{"action":"ensure_identity_anchor"}`，不能自定义正文。 |
| POST | `/paper_gate/memory/layered` | 分层管理：`list`、`create`、`update`、`delete`、`preview`、`cleanup`。写操作须 `confirm: true`；编辑和删除校验原记录版本，清理校验预览版本。 |
| GET | `/paper_gate/memory/scopes` | 获取长期记忆去重 scope 列表与短期历史 UMO 列表 |
| POST | `/paper_gate/gate/config` | 更新门禁 5 个全局开关，body `{"flags": {"admin_bypass": true, ...}}` |
| GET / POST | `/paper_gate/persona` | 读取或保存人设文件（POST body `{"content": "..."}`，自动备份 `.bak` 并防路径穿越） |
| GET | `/paper_gate/air_reader` | 获取读空气配置、群缓冲状态及增强群状态 `group_states` / 策略说明 `policy_note` |
| POST | `/paper_gate/air_reader/update` | 读空气控制，`action` 为 `set_group`（`group_id` + `enabled`）、`toggle_group`（门禁+白名单联动开关）或 `save_config`（`config`） |
| GET | `/paper_gate/kb` | 获取知识库列表与全局/按群绑定配置，返回 `{kbs: [{kb_id, name, description, doc_count, chunk_count}], bindings: {global, groups}, config: {kb_enabled, kb_mode, kb_top_k}}` |
| POST | `/paper_gate/kb/debug` | 管理端只读预览，提交 `query`（1–300 字）和可选 `group_id`。查看 `data.status` 区分命中、无结果、未绑定、已关闭、超时及服务异常。每条片段最多预览 2000 字。 |
| POST | `/paper_gate/kb/update` | 更新知识库绑定与检索模式配置：`action="set_bindings"`（`scope_type` 为 `global`/`group`，群传 `group_id`，`inherit=true` 恢复继承全局，`inherit=false` 传 `kb_names` 字符串数组）或 `action="set_config"`（可选 `kb_enabled`/`kb_mode`/`kb_top_k`，至少传一个） |

**响应信封：**
- 成功（HTTP 200）：`{"status": "ok", "data": ..., "message": "..."}`
- 参数或业务错误（HTTP 400）：`{"status": "error", "message": "具体原因", "data": null}`

**默认全群静默策略与按群能力开关：**

- 插件 `initialize()` 首次从 KV 读取 `gate_rules` 时，若其中**不含 `default_group_mode` 键**，会自动写入 `"silent"` 并落盘。此后未在 `group_rules` / `umo_rules` 中显式建桶的群进入**隐式静默**（`group_default_silent:<gid>`，等价于白名单空列表）：禁止大脑、第三方插件 handler/工具、附属模块指令与监听器，**连 L1 全局管理员与 `protected_plugins` 也不豁免**（仅 `paper_gate` 自身 `/gate` 防自锁指令可用）。私聊不受影响，默认开启大脑（受 `private_default_brain` 控制，默认 `true`）。
- 直接 `GateEngine()` / `load({})` 时 `default_group_mode` 默认为 `"normal"`（保持纯引擎单测与普通实例化的旧行为）。
- **脱离静默**：给某群显式建桶（`/gate mode ...`、`/gate allow ...` 或 `set_scope_item` / `set_group_capability`）后该群按自己的桶规则走；`/gate reset <群号>` 或 `reset_scope` 会删除桶并**回落到默认全群静默**。所有能力开关、规则矩阵与 `/gate allow` 统一读写同一作用域黑白名单桶（`group_capabilities` 仅作遗留兼容字段保留在文档中，不再参与规则短路）。
- `set_scope_item`（单项开关，推荐）：body `{"action": "set_scope_item", "scope_type": "group"|"umo", "scope_id": "123456", "item": "brain"|"echo_demo"|"air_reader"|"<第三方插件名>", "enabled": true|false}`。目标桶不存在时自动建白名单桶；若原本是黑名单桶则先等价迁移为白名单（把当前放行的候选模块/第三方插件/brain 写入新白名单，原本被禁的保持禁止）再加减 `item`。`item="brain"` 时同步更新 `brain_disabled_scopes`。禁止传 `"*"` 通配符。
- `set_group_capability`（兼容旧调用）：body `{"action": "set_group_capability", "group_id": "123456", "capability": "<模块/插件名或 brain>", "enabled": true|false}`，内部走同一 `set_scope_item` 逻辑。
- `set_default_policy`：body `{"action": "set_default_policy", "default_group_mode": "silent"|"normal", "private_default_brain": true|false}`（两参数至少传一个），返回最新完整规则文档（`engine.to_dict()`）。

**长期记忆整理（去重与冲突合并）与读空气开关联动：**

- **记忆整理 `memory/update` `action="organize"`**：body 可选 `scope_key`（字符串或 `null`，默认全部 scope；**只在同一 `scope_key` 内合并，绝不跨 scope 合并**）、`similarity_threshold`（0.5~1.0 浮点数，默认 `0.86`）、`dry_run`（布尔，默认 `false`，`true` 时只返回预览报告不改动数据）、`use_llm`（布尔，默认 `true`）。
  - 第一阶段为本地高相似去重（有 Embedding 时用向量余弦相似度，无向量时降级归一化相等 + 编辑距离/Jaccard 重合度），优先保留 `importance` 高、`created_at` 新的条目并吸收更完整的代表文本。
  - 第二阶段在配置了可用对话模型且 `use_llm=true` 时按每批最多 30 条调用 LLM 做语义去重与矛盾消解（60s 超时保护；JSON 损坏、超时或无 Provider 时安全跳过，保留本地去重结果）。
  - 全部计算成功后一次性重建向量索引并原子落盘，Web API 侧加 `asyncio.Lock` 防并发重复整理。返回 `{dry_run, before_count, after_count, removed_count, merged_groups, llm_used, llm_skipped_reason}`。
- **读空气开关联动 `air_reader/update` `action="toggle_group"`**：body `{"action": "toggle_group", "group_id": "123", "enabled": true}`（`enabled` 非 bool 或 `group_id` 为空返回 400）。同时更新门禁群桶 `air_reader` 名单项（脱离隐式静默并 `save_rules()` 持久化）与读空气模块 `allowed_groups`（`rt.set_group_air_enabled` + 模块配置文件落盘），返回最新 `_air_reader_payload()`，message 为 `"读空气开关已更新"`。
- **`GET /paper_gate/air_reader` 新增字段**：保留原 `config`（7 个键）与 `groups`，新增 `policy_note`（说明「已建门禁桶的群以门禁模块开关为准，未建桶群受 `allowed_groups` 约束」）与 `group_states`（优先调 `rt.get_group_dashboard_info(gid)` 获取 `air_enabled`、`module_allowed`、`cooldown_remaining`、`replies_this_hour` 等状态，运行时无该方法时自动 fallback 组装）。原 `set_group` / `save_config` 保持兼容。

**PowerShell 调用示例（带登录 JWT）：**

```powershell
$login = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:6185/api/v1/auth/login" -ContentType "application/json" -Body '{"username":"你的用户名","password":"你的密码"}'
$token = $login.data.token
$headers = @{ Authorization = "Bearer $token" }
Invoke-RestMethod -Uri "http://127.0.0.1:6185/api/v1/plugins/extensions/paper_gate/overview" -Headers $headers
```

## 八、跨平台说明（SnowLuma / Telegram）与已知边界

- **SnowLuma 接入**：SnowLuma 作为 OneBot v11 协议端，在 AstrBot 中通过 OneBot v11（`aiocqhttp`）适配器接入。门禁与读空气不硬编码平台名，通用适配各平台事件。
- **Telegram 特殊处理**：
  - 群号常为负数（如 `-100123456789`），门禁内部统一按字符串处理，请放心使用 `/gate deny ... -100123456789`。
  - 指令支持 `/gate_echo@你的机器人用户名` 后缀识别。
  - 跨平台防止 QQ 数字 ID 与 Telegram 数字 ID 撞号：用户黑名单支持写 `telegram:123456` 或 `aiocqhttp:10001` 这种带平台前缀的形式（`/gate sid` 会同时显示这两种写法）。
- **第三方插件后台守护任务边界（诚实说明）**：门禁拦截的是 AstrBot 的消息管道、工具调用与 `SessionWaiter`；如果某个第三方插件在启动时自己开了独立的后台轮询或定时发消息任务（不经过 AstrBot 消息分发），门禁无法阻止它后台自发运行，这类插件请配合 AstrBot WebUI 原生「停用插件」使用。
- **MCP 与框架内置工具**：不属于特定第三方插件的工具（如 MCP 工具）默认保留在工具集中，受 AstrBot 原生 MCP 开关管理。

## 九、回滚与故障恢复

- **秒级软回滚**：在 WebUI 插件配置中把 `enable_third_party_guard` 关闭，第三方拦截立即透传；把 `brain.enable` 关闭，对话立即交还 AstrBot 原生 AI；卸载或清空读空气 `allowed_groups` 即可停止所有自动插话。
- **彻底回滚**：禁用或卸载 `paper_gate` 插件时，`terminate()` 会自动执行 `uninstall_guards()` 把框架全部包装还原到原始函数引用，并卸载所有附属模块、取消大脑后台任务。门禁规则与记忆文件均存放在插件自己的 KV/数据目录中，**绝不会改动 AstrBot 原生会话数据库**。
