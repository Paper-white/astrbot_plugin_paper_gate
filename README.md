# Paper Gate — 白纸门禁总控与统一大脑

> **当前开发状态**：核心规则引擎 `GateEngine`、附属模块 SDK 与加载器主体已实现；自研大脑（方案 C）、第三方拦截层、主路由与 Web API 正在按里程碑推进中。完整开发计划见本地 `plans/`（不纳入 Git）。

## 定位

1. **对内（附属模块纯总控）**：自研插件放在本插件的 `modules/` 下作为附属模块，由总控统一加载、按分群规则裁决与分发，不注册进 AstrBot 独立插件列表；通过 `ModuleContext` 共享大脑与统一记忆数据。
2. **对外（第三方硬拦截）**：对市场上的第三方插件，在 handler 源头、LLM 工具集与 `SessionWaiter` 多层按分群/用户黑白名单拦截。
3. **自持人设与记忆的统一大脑（方案 C）**：通过构造显式受控的 `ProviderRequest`（自带 `system_prompt`、自维护的短期上下文与 `conversation=None`）复用 AstrBot 原生 Agent 引擎执行工具循环，**不写 AstrBot 原生会话历史库、不拼接原生 persona**；长期记忆通过 `mark_as_temp()` 临时片段注入。
4. **多平台兼容**：主力支持 QQ 三方协议 **SnowLuma**（OneBot v11 / `aiocqhttp`），兼容 **Telegram** 及其他 AstrBot 平台。

## 目录结构

- `main.py`：插件入口 `PaperGate`，生命周期、`/gate` 管理指令、总路由与 Web API 注册。
- `gate_engine.py`：纯同步规则引擎与插件目标规范化。
- `guards.py`：第三方插件运行时拦截包装（实现中）。
- `module_loader.py`：附属模块扫描、加载、分发索引与热重载。
- `sdk.py`：附属模块开发装饰器（`@command`、`@on_message`）与 `ModuleContext`。
- `brain/`：自研大脑（受控请求构造、独立短期/长期记忆库、工具桥）。
- `brain_api.py`：供外部自研插件获取大脑服务的公开入口。
- `web_api.py`：REST Web API。
- `modules/`：附属模块目录（示例 `echo_demo.py`、规划中的读空气模块 `air_reader.py`）。
- `_conf_schema.json`：WebUI 基础门禁开关与大脑/记忆配置 Schema。

## 与旧插件的关系

本插件不依赖旧版 `paperwhite_console`，也不修改 AstrBot 核心源码。
