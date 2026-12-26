# AGENTS.md — Paper Gate（白纸门禁总控）开发准则

本文件是 `astrbot_plugin_paper_gate` 插件仓库的最高开发约定，适用于所有参与本项目的开发者与 AI Agent。若其他说明文件与本文件冲突，**以本文件为准**（仓库外的 AstrBot 主仓库 `AGENTS.md` 约束主仓库本身，不覆盖本插件仓库）。

> 框架基线：**AstrBot 4.30+**（`metadata.yaml` 已声明 `astrbot_version: ">=4.30.0,<5.0.0"`，本机实测 4.30.5；方案 C 大脑依赖 4.30 的显式 `ProviderRequest` 语义）。
> 架构方案：**方案 C —— 受控上下文复用原生 Agent 引擎 + 插件自持人设/记忆 + 四层第三方门禁 + 附属模块数据总线**。
> 详细设计文档位于本地 `plans/`（`plans/` 被 `.gitignore` 忽略，绝不提交 Git）。

---

## 1. 项目定位与不可违背的原则

Paper Gate 同时是：

1. **门禁总控**：对第三方独立插件在源头拦截（handler 查询、LLM 工具、`SessionWaiter`），对自有「附属模块」（`modules/` 下）做纯总控裁决分发。
2. **统一 AI 大脑底座**：人设（`brain.system_prompt`）、短期对话历史与摘要、长期向量记忆由本插件维护，**不使用 AstrBot 原生 persona 与会话历史库**。
3. **自研插件统一底座**：自研功能优先作为 `modules/` 附属模块开发，通过 `ModuleContext`（含 `ctx.brain`）共享大脑与统一记忆库；外部自研 Star 插件可通过 `brain_api.get_brain_service()` 接入。

### 红线原则

- **绝不改 AstrBot 核心源码**：所有拦截通过运行时可卸载、可还原的包装实现。
- **对内纯总控**：附属模块**绝不**使用 `@filter.command` / `@filter.event_message_type` 等框架装饰器，**绝不**向 `star_handlers_registry` 注册 handler，**绝不**作为独立插件出现在 WebUI 插件列表中。SDK 装饰器只往函数对象打标记。
- **原生 Agent 引擎复用，不重写 tool loop**：大脑对话通过构造受控 `ProviderRequest` 交给 AstrBot 原生 Agent runtime 执行工具循环。**禁止**用 `context.llm_generate()`（不执行工具、不触发 `on_llm_request` 钩子）或 `context.tool_loop_agent()`（不触发第三方 `on_llm_request` 钩子、绑框架上下文管理器）冒充大脑主对话引擎。
- **人设与记忆自持，不污染原生会话库**：大脑请求必须显式设置 `conversation=None` 并传入我们自己的 `contexts` 与 `system_prompt`（详见 4.1 节源码依据）。**禁止**直接增删改框架 `conversation_manager` 里的会话历史表。
- **记忆动态注入用 `mark_as_temp()`**：召回的长期记忆、自研插件的动态上下文块，在 `on_llm_request` 中通过 `req.extra_user_content_parts.append(TextPart(text=...).mark_as_temp())` 注入，**不要直接往 `req.system_prompt` 追加动态记忆**（会击穿前缀缓存且部分路径忽略 `system_prompt` 修改）。
- **不读旧库、不碰旧插件**：不依赖、不读取、不修改旧插件 `astrbot_plugin_paperwhiteconsole` 与 `astrbot_plugin_paperplugin`。
- **防自锁**：`paper_gate` 在代码与过滤层硬编码保护，任何模式（含白名单）都不可被禁用。`self.reserved = True` 对框架无效（框架只认 `StarMetadata.reserved`），不要写它自我安慰。
- **KISS 与 YAGNI**：不抽取单次调用的小辅助函数；不预加没人用的配置开关；复用框架已有的原生 KV、`astrbot.api.web`、Agent runtime 与工具执行器。

---

## 2. 运行环境与技术栈

### 2.1 技术栈

| 层面 | 选型 | 说明 |
| --- | --- | --- |
| 语言 | Python **3.12+**（pixi 环境 3.12.16） | 使用现代类型注解（`dict \| None` 等），兼容 3.12 |
| 宿主框架 | AstrBot **4.30.5** | `from astrbot.api.star import Context, Star`（继承 `Star` 自动注册，**禁用已废弃的 `@register`**） |
| 大脑执行引擎 | AstrBot 原生 Agent runtime（默认 `"astrbot"`） | 构造 `ProviderRequest(..., conversation=None)` 交给 `ProcessStage` → `agent_sub_stage` 执行完整工具循环 |
| 记忆向量库 | FAISS `IndexFlatIP` + JSON 元数据 | `faiss.serialize_index` / `deserialize_index` 通过 bytes 读写，规避 Windows 中文路径 `fopen` ANSI 编码坑；无 embedding 时降级纯 Python 检索 |
| 门禁持久化 | AstrBot 原生 KV（`put_kv_data` / `get_kv_data`） | 存 `data/data_v4.db` 的 `preferences` 表，key 固定 `"gate_rules"`；不用 `aiosqlite` 自建表 |
| 大脑/记忆/模块配置 | `_conf_schema.json` + 插件数据目录 JSON | 门禁规则存 KV；`_conf_schema.json` 对应配置存 `self.config`（改配置可调 `self.config.save_config()`） |
| 数据存储目录 | `StarTools.get_data_dir("paper_gate")` | 即 `data/plugin_data/paper_gate/`（记忆在其 `brain_memory/` 子目录，附属模块数据在其 `modules/<name>/` 子目录） |
| HTTP / Web API | `astrbot.api.web`（`request`、`json_response`、`error_response`、`bind_request_context`） | 不在业务层直接用 FastAPI/Quart 原始 request |
| 可选前端面板 | `views/<name>/index.html` + `metadata.yaml` 的 `views:` | **4.30 已用 `views` 取代旧 `pages`**，当前版本暂未做前端面板 |
| 日志 | `self.logger`（`Star` 基类提供的独立 logger） | 禁止用 `print()` 打印运行日志 |
| Lint / Format | Ruff **0.15.22** | 见本目录 `pyproject.toml` |
| 测试 | `pytest` + `pytest-asyncio` | 全部放在插件自己的 `tests/` 目录 |

### 2.2 本机环境事实（避坑必读）

1. **项目运行与测试环境**：`D:\Paper-white\Bot\AstrBot\.pixi\envs\default\python.exe`（Python 3.12.16），已装 `pytest`、`pytest-asyncio`、`ruff`、`faiss` 及全部 AstrBot 依赖。**无需往 `%TEMP%` 临时 pip 装依赖**。
2. **默认 `PATH` 陷阱**：PowerShell 裸敲 `python` 仍指向系统 `C:\Python313\python.exe`（3.13.1，缺 `sqlmodel`/`pytest`/`ruff`）。执行测试与 lint **必须用 pixi 环境的绝对路径 `python.exe`**（或 `pixi run`）。
3. **沙箱目录权限事实**（在受限模式下运行时曾遇到，放开权限后也应保持好习惯）：
   - 测试 `ASTRBOT_ROOT` 放到插件目录下 `.pytest_tmp/run_<pid>/`（`tests/conftest.py` 自动设置并在结束后清理），**不要放到系统 `%TEMP%` 的 `TemporaryDirectory`**（0700 目录在 DSH 沙箱下可能报 `WinError 5` 拒绝写子目录）。
   - 测试命令带 `-p no:cacheprovider`（`pyproject.toml` 已默认加），避免 `.pytest_cache` 权限告警。

---

## 3. 目录结构与文件职责

### 3.1 目标目录结构

```text
astrbot_plugin_paper_gate/
├── metadata.yaml            # 元数据（name: paper_gate, author: Paper-White, version, astrbot_version）
├── _conf_schema.json        # WebUI 配置 Schema（门禁 5 开关 + brain + memory 分组）
├── README.md                # 用户文档：安装、/gate 指令表、大脑/记忆、附属模块开发、Web API 示例
├── AGENTS.md                # 本开发准则
├── pyproject.toml           # 本插件 Ruff / pytest 配置（使插件成为独立 pytest rootdir）
├── main.py                  # 入口：PaperGate(Star)、生命周期、/gate 子命令、总路由 handler、大脑钩子、Web API 注册
├── gate_engine.py           # 纯同步规则引擎 GateEngine、名称规范化与目标解析；零 IO
├── guards.py                # 第三方硬拦截层：多层运行时包装与干净卸载
├── module_loader.py         # 附属模块发现、导入、校验、热重载、别名映射与指令索引
├── sdk.py                   # 附属模块 SDK：@command、@on_message、ModuleContext（含 brain 门面）、CONTINUE/STOP
├── brain_api.py             # 供外部自研 Star 插件获取大脑服务的公开入口 get_brain_service()
├── web_api.py               # GateWebAPI 类：/paper_gate/... REST 接口
├── brain/                   # 自研大脑子包（受控上下文 + 记忆库 + 工具桥）
│   ├── __init__.py
│   ├── service.py           # BrainService：构造受控 ProviderRequest、回合生命周期、钩子注入与历史回写
│   ├── memory.py            # MemoryStore：短期上下文/滚动摘要、长期 FAISS 向量库与降级检索
│   └── tools.py             # ToolBridge：门禁过滤后的工具收集、内置 save_memory / search_memory 工具
├── modules/                 # 附属模块目录（不被 AstrBot 当作独立插件加载）
│   ├── __init__.py
│   ├── echo_demo.py         # 官方示例模块
│   └── air_reader.py        # （M5 新增）读空气附属模块
├── tests/                   # 自动化测试（随插件仓库提交）
│   ├── conftest.py          # 在任何 astrbot 导入前设置插件内 .pytest_tmp 作为 ASTRBOT_ROOT；FakeEvent
│   └── test_*.py
└── plans/                   # 本地计划文档（.gitignore 忽略，严禁提交）
```

### 3.2 核心文件职责边界

- **`main.py`**：只做编排与接线（实例化 `GateEngine`、`ModuleLoader`、`BrainService`、`GateWebAPI`，注册指令和路由、调用生命周期、规则加锁落盘）。**不在 `main.py` 里写规则匹配算法或工具循环逻辑**。
- **`gate_engine.py`**：**纯同步、零 IO**，只做 dict 规范化、原子替换、深拷贝返回与布尔判定。返回给外部的 dict 一律 `copy.deepcopy`。
- **`guards.py`**：集中管理全部 monkey patch。用 `_PATCHED` 标记、`_ORIG_*` 原始引用与解包保护保证幂等；持有当前 engine 引用与 `flags_getter`（每次动态读 `self.config` 开关，改配置即生效）；卸载时**100% 还原原函数引用**。
- **`module_loader.py`**：模块导入用 `f"{__package__}.modules.{stem}"` 或自定义 `package_root`；收集 handler 按 `id(fn)` 去重；卸载清理 `sys.modules`；单模块失败记入 `failed_modules` 不影响其他模块；`list_modules_info()` 只返回可 JSON 序列化字段。
- **`sdk.py`**：面向附属模块作者的稳定 API。`ModuleContext` 持有 `master`、`module_name`、`data_dir`、`brain`（总控大脑服务门面），提供 `load_config()` / `save_config()`。
- **`brain/`**：封装受控请求构造、自维护历史与摘要、长期向量记忆库、工具收集与过滤。
- **`web_api.py`**：薄控制器层，解析参数、加锁调引擎/服务、返回标准响应信封。

---

## 4. 方案 C 核心机制：受控大脑与统一数据设计

### 4.1 为什么不污染原生会话库却能用原生工具循环（4.30.5 源码已核实）

构造 `ProviderRequest` 时传入：
```python
ProviderRequest(
    prompt=prompt,                  # 当前用户输入（或插话指令）
    system_prompt=self_system_prompt, # 插件自己的人设
    contexts=self_short_history,    # 插件自己维护的该 UMO 短期上下文（纯 user/assistant dict）
    func_tool=filtered_tool_set,    # 工具桥按当前作用域门禁过滤后的工具集
    conversation=None,              # 关键：不绑定框架会话库
)
```
并在 handler 中 `yield req`（`ProcessStage` 第 126-135 行识别 `ProviderRequest` 并进入 `agent_sub_stage`），框架会发生：

1. `main_session.py:120`：`explicit=True` 且 `req.conversation is None` → **保留我们的 `contexts` 不被原生历史覆盖**。
2. `persona.py:109`：`if not req.conversation: return` → **跳过框架原生 Persona 与 begin_dialogs 注入**。
3. `builder.py:226` 与 `history.py:81`：`req.conversation is None` → 不创建会话 writer，且 `save_agent_history` 直接 `return False` → **绝不写入 AstrBot 原生会话数据库**。
4. 原生 `ToolLoopAgentRunner`、MCP、`@llm_tool`、第三方 `on_llm_request` / `on_llm_response` / `on_agent_done` 钩子、结果装饰、跨平台发送全部照常生效。

### 4.2 大脑回合识别与自维护历史回写

- **回合标记**：`BrainService.build_request()` 在 `event.set_extra("_paper_gate_brain_turn", turn_id)` 写入唯一标记并在内存 `_pending_turns` 记录 `{umo, user_prompt, last_text, created_at}`。
- **钩子只处理标记回合**：
  - `on_llm_request(event, req)`：`event.get_extra("_paper_gate_brain_turn")` 为空时直接 return，不干扰第三方插件发起的普通 LLM 请求。
  - 大脑回合中：召回长期记忆 → 包 `<paper_gate_memory>` 定界标签 + 归属说明 + `max_inject_chars` 硬顶 → `TextPart(text=...).mark_as_temp()` 追加到 `req.extra_user_content_parts`。加 `asyncio.wait_for` 超时预算，失败/超时降级跳过注入。
  - `on_llm_response(event, response)`：跳过工具中间轮（`response.tools_call_name` 非空或 `response.role == "tool"`），把最终 `completion_text` 暂存到对应回合 `last_text`。
- **回写自研短期历史**：总路由在 `yield req` **返回后**（原生管道已执行完）调用 `await brain.finalize_turn(event, ...)` 把本轮 `(user_prompt, assistant_text)` 追加到 `MemoryStore` 并落盘、触发超阈值摘要；清理 `_pending_turns`。不要在钩子顺序上猜测谁先谁后。
- **关闭流式输出**：大脑回合设置 `event.set_extra("enable_streaming", False)`，以便稳定拿到完整文本、支持 `[不回]`/`<refuse/>` 标签拦截和准确入库。

### 4.3 记忆存储规范（`brain/memory.py`）

- 目录：默认 `StarTools.get_data_dir("paper_gate") / "brain_memory"`（支持构造参数覆盖供测试 `tmp_path` 使用）。
- 短期：`short_term.json` 按 `umo` 存 `{summary, messages}`；超 `summary_trigger_turns` 用对话 provider 异步压缩旧消息进 `summary`，保留最近 `short_term_turns` 轮；压缩失败降级截断，不抛错。不同 UMO 短期记忆永远隔离。
- 长期：`long_term.json` + `long_term.faiss`：
  - 范围 key（带平台前缀防撞号）：
    - `per_session` → `umo:{event.unified_msg_origin}`
    - `per_group`（默认）→ 群聊 `group:{platform}:{group_id}`，私聊 `private:{platform}:{sender_id}`
    - `global` → `"global"`（检索时 `global` 对所有会话可见，同时合并召回当前会话对应 scope 的记忆）
  - FAISS 用 L2 归一化内积（余弦相似度），**索引读写必须 `faiss.serialize_index` → `write_bytes` / `read_bytes` → `deserialize_index`**，不要直接把中文路径字符串传给 C++ `fopen`。
  - 维度不符或文件损坏自动重建索引；无 embedding / 超时 / 异常降级为字符重合度 + 重要度 + 新近度打分；空库直接短路返回 `[]`。
- 自动反思：默认 `memory.auto_reflect=False`（省 token 且可控），优先提供 `save_memory` / `search_memory` 内置工具让模型主动记，加上 `/gate memory reflect` 和 Web API 手动触发反思；开启 `auto_reflect=True` 时后台限并发（Semaphore(2)）批量异步提炼，模块卸载时取消任务。

### 4.4 工具桥与工具门禁（`brain/tools.py`）

- `ToolBridge.collect_allowed_tools(event)`：
  - 从 `context.get_llm_tool_manager().get_registered_tools()` 获取已注册插件工具，用 `resolve_tool_target(tool)` 查来源并经 `engine.is_plugin_allowed` 过滤。
  - 加入当前 `event` 绑定的内置记忆工具（`save_memory`、`search_memory`，继承 `FunctionTool` 覆写 `call(self, context, ...)` 返回 `str`；**每次构造请求新建绑定当前 event 的工具闭包，不在多轮/多群间共享携带 event 状态的实例**）。
  - 放入新建的 `ToolSet` 赋给 `req.func_tool`，**绝不修改全局 `tool.active` 状态**。
- 来源识别与第三方指令包装：
  - 第三方插件标准 `@llm_tool` 与 MCP 工具优先收编；`brain.wrap_plugin_commands`（默认 False）开启时，将当前作用域允许、非管理员限制的第三方普通 `CommandFilter` 指令包装为 `FunctionTool`（用对应 `CommandFilter.validate_and_convert_params` 解析参数并捕获该 filter 实例调用，避免跨插件同名指令串用）。

---

## 5. 框架避坑红线（源码已核实，违反必出 Bug）

### 5.1 指令注册与参数类型

- `/gate` 子命令：模块级 `@filter.command_group("gate")` 装饰空类，在**类定义外部**用 `@GateGroup.command("xxx")` 注册子函数（签名为 `(self, event, param: str = "", ...)`）。
- **严禁叠加 `@filter.permission_type`**：权限判断写在函数体第一行。
- **不要用 `str | None = None` 接收 ID/群号参数**：`CommandFilter`（`command.py:147-180`）会把纯数字字符串转 `int`（`params[i].isdigit()`）。参数默认用 `str = ""`，且函数第一行仍统一 `str(x or "").strip()` 双保险。
- 引擎内 `scope_id`、`user_id`、`plugin_name` 规范化后为空字符串时抛 `ValueError`。

### 5.2 发送与停止时序（`should_call_llm` 真相）

- **源码真相**：`should_call_llm(x)` 执行的是 `self.call_llm = x`（`astr_message_event.py:505`），而 `ProcessStage` 第 148 行是 `and not event.call_llm` 才跑默认 LLM（`call_llm` 初始为 `False`）。
  - 所以 **`should_call_llm(False)` 不能阻止默认 LLM**（反而保持 `call_llm=False` 允许默认 LLM）！
  - 若需要用标志位阻止默认 LLM 但不停止消息，必须调 **`event.should_call_llm(True)`**。
- **本项目统一发送模式**：在异步生成器 handler 中：
  1. 先 `yield event.plain_result(...)`（此时 `is_stopped()` 必须为 False，让调度器进入 `ResultDecorateStage` / `RespondStage` 把消息发出）。
  2. **紧跟着的下一行**执行 `event.stop_event()`（控制权回到 handler 后设置停止，调度器恢复时立即终止后续 handler 与原生默认 LLM）。
  - 若不需要发消息直接静默拦截（如命中黑名单且 `block_llm_when_blocked=True`），直接 `event.stop_event()`（可加 `should_call_llm(True)` 兜底）。
- **`on_llm_request` 钩子内禁止 `yield` / `yield request_llm`**：钩子由 `call_event_hook` 用 `await` 调用，yield 会抛 `TypeError`。`yield event.request_llm(...)` 或 `yield ProviderRequest(...)` 只能在**普通消息 handler** 或总控迭代附属模块 handler 并向上 `yield` 的场景使用（`StarRequestSubStage:86` 与 `ProcessStage:126` 均识别 `ProviderRequest`）。

### 5.3 总路由优先级与让路规则

- 总路由：`@filter.event_message_type(filter.EventMessageType.ALL, priority=10000)`。
- `event.message_str` 已被 `WakingCheckStage` 剥掉 `/` 前缀。
- 遇到 `"gate"` / `"gate ..."` / `"gate@..."`（取空格或 `@` 前 token 判断是否为 `gate`）立即 `return`，交给原生 `/gate` 子命令组，不 yield、不 stop。
- 附属模块指令首 token 兼容 Telegram 后缀（`cmd@BotName` → 取 `cmd` 转小写）。`args` 保持 `list[str]`。
- 挂载 `event_message_type(ALL)` 会让群消息通过 `WakingCheckStage` 的 `is_wake` 判断；无附属模块响应、大脑未接管时**原样放行、不 stop_event**，不误伤普通聊天和其他插件。
- **附属模块指令与监听器返回值区别**：
  - 模块**指令**消费：产出 `str`/`MessageEventResult` 时由总控 `yield` 发送后执行 `event.stop_event()`；模块返回 `CONTINUE` 才继续传播；返回 `STOP` 直接 `stop_event()` 不发消息。
  - 模块**监听器**默认是旁听：返回 `CONTINUE` 或 `None` 继续后续监听器；产出 `str`/`MessageEventResult` 时由总控 `yield` 发送但默认不阻断后续其他插件（除非模块显式返回 `STOP`）；监听器 `yield` 出的 `ProviderRequest` 由总控原样向上 `yield` 交给原生 Agent 管道（并配合 brain 回合标记由总控收尾历史）。
  - 对未使用框架命令过滤器，模块 `args` 解析不做 int 强转，始终为字符串。

### 5.4 第三方硬拦截必须覆盖的层（4.30 工具链已核实）

1. **`get_handlers_by_event_type` 实例包装**：裁剪返回子集。保留 `paper_gate`；`group_context`（内置 `astrbot`）只裁 `{"on_message", "decorate_llm_req", "after_message_sent"}`，保留 `handle_session_control_agent` 与 `handle_empty_mention`。卸载用 `__dict__.pop` 删除实例属性还原类方法。
2. **`agent_capabilities.filter_tools` 包装（关键）**：
   - 4.30 主 Agent 工具来自 `get_registered_tools()` + `agent_capabilities.filter_tools(event, tools)`，**不走 `get_full_tool_set()`**；且 `admit_agent_input` 会重算覆盖 `event.plugins_name`。
   - 因此我们包装 `astrbot.core.star.agent_capabilities.filter_tools`：先调原函数，再按 `_CURRENT_EVENT`（无则传入 event）与 `engine.is_plugin_allowed` 对返回结果做来源子集裁剪（`resolve_tool_target` 检查 `handler_module_path`）。**不改原 ToolSet 与全局 `tool.active`**。这使其天然不受 `event.plugins_name` 被框架重算的影响。
3. **`FunctionToolManager.get_full_tool_set` 包装**：作为使用旧接口插件的兜底过滤（同样只改新返回对象）。
4. **`SessionWaiter.trigger` 包装（`@classmethod` 必须 `classmethod(...)` 包装）**：用户黑名单（含平台前缀匹配）或来源插件被禁时，关闭并清理 `USER_SESSIONS` 中对应 session 且不调用原回调；拦截时**不要 `event.stop_event()`**，让消息继续交给其他允许的插件。
5. **`PipelineScheduler.execute` 包装**：绑定 `_CURRENT_EVENT` ContextVar（`try/finally` reset）；为 None 的后台场景不误伤普通 handler。

### 5.5 Web API 与配置

- 路由前缀 `/paper_gate/...`（与 `metadata.yaml` 的 `name` 一致），在 `__init__` 中用 `self.web_api` 的 bound method 注册（框架按 `(route, methods)` 去重替换，不泄漏旧实例）。
- 新访问前缀 `/api/v1/plugins/extensions/paper_gate/...`（旧 `/api/plug/...` 兼容），框架自带 `require_plugin_scope` 鉴权，**严禁硬编码 token**。
- 响应信封统一：成功 `json_response({"status": "ok", "data": ...})`；失败 `error_response(msg, status_code=400)`（返回体为 `{"status": "error", "message": ..., "data": ...}`）；未预期异常记堆栈并返回 500 JSON。参数非 dict、非法 mode/scope/action、`allowed` 非 bool 一律返回 400，不抛 HTML 错误页。
- `_conf_schema.json` 中**每一个配置项都必须在代码中被真实读取**，默认值与 Schema 一致（`self.config.get("brain", {}).get(key, default)`）。门禁规则存 KV；`brain`/`memory` 开关配置存 `self.config`（用 `/gate brain on|off` 等修改时调用 `self.config.save_config()`）。

### 5.6 多平台约定（SnowLuma 主力，兼容 Telegram 等）

- **SnowLuma 接入认知**：SnowLuma 是面向 QQNT 的 OneBot v11 互操作运行时，在 AstrBot 中通过 OneBot v11（`aiocqhttp`）适配器接入。代码**不硬编码平台名**，平台标识统一取 `event.get_platform_name()`。
- **跨平台 ID**：Telegram 群号常为负数（`-100...`），QQ 群号纯数字，一律 `str()` 字符串处理；用户黑名单支持 `platform:uid` 前缀写法避免 QQ 与 Telegram 数字 ID 撞号。
- **ID 去重与自回过滤**：监听所有群消息（读空气）时必须过滤 `str(event.get_sender_id()) == str(event.get_self_id())`，避免把自己的消息当用户新消息循环触发。
- **非文本组件**：非文本消息（图片、戳一戳、转发等）在无指令匹配时原样放行，不随意 `stop_event()`；大脑接管时可将消息中的 `Comp.Image` 解析路径传给 `image_urls`。

---

## 6. 编码规范

- **格式化与 Lint**：Ruff `0.15.22`，`line-length = 88`，`target-version = "py312"`。启用 `F, W, E, ASYNC, C4, Q, I, UP`；忽略 `F403, F405, E501, ASYNC109, ASYNC230, ASYNC240, UP040, UP042, UP046`（与主仓库一致，见 `pyproject.toml`）。提交前必须通过 `ruff format --check` 和 `ruff check`。
- **命名与类型**：模块/函数 `snake_case`，类 `PascalCase`，常量 `UPPER_SNAKE_CASE`，私有成员单下划线前缀。公开函数、方法、类方法必须有完整参数与返回类型注解（避免裸 `Any` 或省略返回类型）。文件头统一 `from __future__ import annotations`。
- **Docstring 与注释语言**：公开类/函数写 **Google 风格 docstring**（`Args:`、`Returns:`、`Raises:`），**docstring、注释、README、`/gate` 提示文案优先中文**（标识符英文）。注释重点写“为什么”和框架时序/兼容原因，不写废话，不复述代码。
- **日志**：用 `self.logger` 或 loader 传入的 logger，中文简述 + 关键英文标识符（模块名/插件名/UMO），不打印 Token/Cookie 等敏感凭据。
- **异常处理**：
  - 禁止裸 `except:` 和静默吞异常 `except Exception: pass`。
  - 模块加载、`on_load`/`on_unload`、模块 handler 执行等用户代码隔离边界可 `except Exception`，但必须 `logger.exception` / `logger.error(..., exc_info=True)` 记录并保证主控与其他模块不崩。
  - 业务参数错误用 `ValueError` 显式抛出，上层转友好文案或 HTTP 400。

---

## 7. 测试要求

### 7.1 隔离与全局清理

- 测试全部放在本插件 `tests/` 目录（随本仓库 Git 管理），**绝不写进或修改 AstrBot 主仓库 `tests/`、`pyproject.toml` 或 `pixi.toml`**。
- `tests/conftest.py` 必须在任何 `astrbot` 导入**之前**把 `ASTRBOT_ROOT` 指向插件目录下 `.pytest_tmp/run_<pid>/`（已被 `.gitignore` 忽略），测试结束清理该临时目录。
- 测试统一用完整包路径导入被测模块：`from data.plugins.astrbot_plugin_paper_gate.xxx import ...`（与 AstrBot 运行时包路径一致，保证相对导入 `__package__` 行为一致）。`pyproject.toml` 已设 `pythonpath = ["../../.."]` 与独立 `rootdir`，不会加载主仓库 `tests/conftest.py`。
- **全局状态清理**：测试往 `star_map`、`star_registry`、`star_handlers_registry`、`USER_SESSIONS` 写假数据时，必须在 fixture `yield` 后 `finally` 清理；每个涉及 `guards` 的测试结束后在 fixture 中兜底调用 `uninstall_guards()`。
- **Mock 纪律**：用轻量 `FakeEvent` 和假 `Provider`（返回预设 `LLMResponse`）测行为，断言输入输出与副作用，少写断言私有方法调用次数的重度 mock。

### 7.2 必测高风险点

1. **规则引擎**：黑白名单/`*`/优先级/跨作用域隔离/管理员豁免开关/`paper_gate` 硬保护/`builtin_commands` 开关/用户黑名单平台前缀防撞号/纯数字与 Telegram 负数群 ID/空 ID 抛 `ValueError`/`is_blocked_from_all_non_protected` 空候选只看用户黑名单。
2. **SDK 与加载器**：示例模块加载且别名可查；不进 `star_handlers_registry`；热重载读新代码并调 `on_load`/`on_unload`、清 `sys.modules`；语法错误模块记入 `failed_modules` 不影响其他模块；指令冲突按字典序取第一个并 warning；`list_modules_info()` 可 `json.dumps`。
3. **大脑与记忆**：
   - `build_request` 的 `conversation is None`、`contexts` 来自自研历史、`system_prompt` 为自研人设、`func_tool` 已过滤被禁插件工具。
   - `on_llm_request` 只在有 `_paper_gate_brain_turn` 标记的回合注入，注入 `TextPart` 带 `_no_save=True`（`mark_as_temp()`），长度不超 `max_inject_chars`；普通请求不注入。
   - 跳过工具中间轮（`tools_call_name` 非空）不记为助手回复；`finalize_turn` 正确追加 `(user, assistant)` 到对应 UMO 并落盘。
   - 长期记忆 FAISS bytes 持久化重载后仍能命中（用假 Embedding 输出固定向量）；无 embedding/报错时降级检索正常；`shared_scope` 三种范围隔离与平台前缀不串号；空库短路。
4. **拦截层**：被禁插件 handler 与 `filter_tools` 中的工具被剔除；`paper_gate` 保留；`group_context` 只裁 3 个指定 handler；`filter_tools` 不改原 ToolSet；`SessionWaiter` 拦截不 `stop_event()` 且清理 `USER_SESSIONS`；安装幂等、卸载后 5 处引用全部还原。
5. **总路由与时序**：数字参数不崩；`/gate` 前缀让路；`args` 全为 `str` 且兼容 `@Bot` 后缀；`admin_only` 拦截；**所有管理指令与模块指令在第一次 `yield` 时 `is_stopped()==False`、耗尽后 `is_stopped()==True`**；大脑回合 yield `ProviderRequest` 后触发 `finalize_turn` 与 `stop_event()`；模块返回 `ProviderRequest` 能透传。
6. **Web API**：用 `bind_request_context(PluginRequest(fake_request))` 测试 200 正常信封与各类 400 错误信封，无未捕获异常。
7. **读空气（M5）**：自身消息不触发；防抖攒批而非逐条调模型；冷却/配额门禁拦截；判定模型超时/异常返回 SKIP 不惩罚；`[不回]` 标记被拦截不发送。

### 7.3 本机执行命令

PowerShell 下在插件目录执行：

```powershell
$pluginDir = "D:\Paper-white\Bot\AstrBot\data\plugins\astrbot_plugin_paper_gate"
$py = "D:\Paper-white\Bot\AstrBot\.pixi\envs\default\python.exe"
Set-Location $pluginDir

& $py -m pytest tests --confcutdir=$pluginDir -q
& $py -m ruff format .
& $py -m ruff check .
& $py -m ruff format --check .
```

---

## 8. Git、文件卫生与协作铁律

- **只操作本插件仓库**（`.git` 在本目录）：**严禁**替外层 AstrBot 主仓库执行 `git add`/`commit`/`push`，严禁修改主仓库任何文件。
- **`plans/` 永不入库**：提交前确认 `git status --short` 无 `plans/`、`git ls-files` 不含 `plans/`。不强制 `git add -f` 任何被忽略文件（`__pycache__`、`.pytest_tmp`、`.ruff_cache` 等）。
- **Conventional Commits 与节点提交**：使用规范前缀（`feat:`、`fix:`、`docs:`、`test:`、`chore:`）。**用户已明确要求：在每个关键里程碑/节点完成且测试全绿后，主动保存工作区并做一次 Git 提交记录**（提交前必须确认 `pytest` 与 `ruff check` 通过，`plans/` 与缓存未被跟踪）。
- **不提交临时产物**：不提交 `*_SUMMARY.md`、`REPORT.md`、临时脚本、测试依赖目录。
- **同步文档**：新增正式模块或变更接口行为时，同步更新 `AGENTS.md` 与 `README.md`。
- **严禁擅自重启 AstrBot 本体（最高优先级协作纪律）**：
  - 调试期间保持 AstrBot 本体后台持续运行。**未经白纸姐姐明确允许，绝不执行 `Stop-Process` / `kill` / 重启 `main.py` 等操作。**
  - 代码改完需要生效时：先在本地跑通测试，然后**告诉用户“需要重载插件了”**；优先在用户同意后走 WebUI 单插件热重载（如 `context.reload_star("paper_gate")` 对应的接口），或用模块自己的 `/gate reload`。遇到非重启本体不可解决的问题，**停下来告知用户，由用户决定是否重启**。
