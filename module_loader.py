"""附属模块的发现、加载、校验、分发索引与热重载管理器。

附属模块仅由 ModuleLoader 持有并通过总控路由调用，绝不进入 AstrBot 的
star_handlers_registry，也不会作为独立插件出现在 WebUI 插件列表中。
"""

from __future__ import annotations

import importlib.util
import inspect
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gate_engine import normalize_plugin_name
from .sdk import ModuleContext

_META_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


@dataclass
class LoadedModule:
    """已加载附属模块的内部记录。"""

    name: str  # META["name"] 规范化小写
    stem: str  # 文件 stem 或子包目录名
    display_name: str
    version: str
    description: str
    module_obj: Any
    module_path: str  # 完整 import 模块路径
    commands: list[dict[str, Any]] = field(default_factory=list)
    listeners: list[dict[str, Any]] = field(default_factory=list)
    loaded_at: float = field(default_factory=time.time)


class ModuleLoader:
    """附属模块加载器。

    Args:
        plugin_dir: 插件根目录路径（内含 modules/ 子目录）。
        star_instance: 总控实例引用（传给 ModuleContext.master）。
        logger: 日志对象（标准 logging.Logger 兼容接口）。
        modules_dir: 可选的附属模块目录覆盖（测试或自定义目录用）。
        data_base_dir: 可选的模块数据根目录覆盖；默认放在
            data/plugin_data/paper_gate/modules/<module_name>。
        package_root: 模块所属的包根名称；默认使用本模块所在插件包名。
    """

    def __init__(
        self,
        plugin_dir: Path | str,
        star_instance: Any,
        logger: logging.Logger | Any,
        *,
        modules_dir: Path | str | None = None,
        data_base_dir: Path | str | None = None,
        package_root: str | None = None,
    ) -> None:
        self.plugin_dir = Path(plugin_dir).resolve()
        self.modules_dir = (
            Path(modules_dir).resolve()
            if modules_dir is not None
            else self.plugin_dir / "modules"
        )
        self.master = star_instance
        self.logger = logger
        self.package_root = package_root or (__package__ or "paper_gate")

        if data_base_dir is not None:
            self.data_base_dir = Path(data_base_dir).resolve()
        else:
            from astrbot.core.star.star_tools import StarTools

            self.data_base_dir = (
                StarTools.get_data_dir("paper_gate") / "modules"
            ).resolve()

        self.modules: dict[str, LoadedModule] = {}
        self.stem_to_name: dict[str, str] = {}
        self.failed_modules: dict[str, str] = {}
        # 指令名/别名（小写） -> (所属模块标准名, 指令字典)
        self.command_index: dict[str, tuple[str, dict[str, Any]]] = {}

    def _build_context(self, module_name: str) -> ModuleContext:
        data_dir = (self.data_base_dir / module_name).resolve()
        brain = getattr(self.master, "brain", None)
        return ModuleContext(self.master, module_name, data_dir, brain=brain)

    async def _run_hook(
        self, module_obj: Any, hook_name: str, ctx: ModuleContext
    ) -> None:
        """执行模块可选的 on_load / on_unload 钩子（支持同步或协程）。"""
        hook = getattr(module_obj, hook_name, None)
        if hook is None or not callable(hook):
            return
        result = hook(ctx)
        if inspect.isawaitable(result):
            await result

    def scan_available(self) -> list[str]:
        """扫描 modules 目录下可加载的单文件模块与子包名称列表。"""
        if not self.modules_dir.is_dir():
            return []
        stems: list[str] = []
        for entry in self.modules_dir.iterdir():
            if entry.name.startswith("_") or entry.name.startswith("."):
                continue
            if entry.is_file() and entry.suffix == ".py":
                stems.append(entry.stem)
            elif entry.is_dir() and (entry / "__init__.py").is_file():
                if _META_NAME_PATTERN.match(entry.name):
                    stems.append(entry.name)
        return sorted(set(stems))

    def _find_stem_for_identifier(self, name_or_stem: str) -> str | None:
        """把用户输入的文件 stem 或 META 名解析为磁盘上的文件/目录 stem。"""
        key = str(name_or_stem).strip()
        if not key or "/" in key or "\\" in key or key in ("..", "."):
            return None
        lower_key = key.lower()
        for real_stem in self.scan_available():
            if real_stem.lower() == lower_key:
                return real_stem
        if lower_key in self.modules:
            return self.modules[lower_key].stem
        return key if self._file_exists_for_stem(key) else None

    def _file_exists_for_stem(self, stem: str) -> bool:
        return (self.modules_dir / f"{stem}.py").is_file() or (
            self.modules_dir / stem / "__init__.py"
        ).is_file()

    def _module_location(self, stem: str) -> tuple[Path, bool]:
        """返回模块文件路径和是否为子包。"""
        pkg_init = self.modules_dir / stem / "__init__.py"
        if pkg_init.is_file():
            return pkg_init, True
        return self.modules_dir / f"{stem}.py", False

    def _import_fresh(self, stem: str) -> tuple[Any, str]:
        """从磁盘全新导入模块（先清理 sys.modules 旧缓存），失败不留半初始化缓存。"""
        file_path, is_pkg = self._module_location(stem)
        full_name = f"{self.package_root}.modules.{stem}"

        # 清理该模块本身及其子模块缓存，确保重载时读取最新代码
        to_remove = [
            k
            for k in list(sys.modules.keys())
            if k == full_name or k.startswith(full_name + ".")
        ]
        for k in to_remove:
            sys.modules.pop(k, None)

        # 确保父包 data.plugins.<plugin>.modules 可导入（namespace package 或含 __init__.py）
        parent_pkg = f"{self.package_root}.modules"
        if (
            parent_pkg not in sys.modules
            and not (self.modules_dir / "__init__.py").exists()
        ):
            # 自定义临时测试目录没有 __init__.py 时，注册一个最小包壳承载子模块
            import types

            pkg_mod = types.ModuleType(parent_pkg)
            pkg_mod.__path__ = [str(self.modules_dir)]  # type: ignore[attr-defined]
            pkg_mod.__package__ = parent_pkg
            sys.modules[parent_pkg] = pkg_mod

        search_locations = [str(file_path.parent)] if is_pkg else None
        spec = importlib.util.spec_from_file_location(
            full_name,
            file_path,
            submodule_search_locations=search_locations,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"无法为模块 {stem} 创建导入 spec")

        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        try:
            # 直接读取磁盘源码编译执行，绕过 .pyc 字节码缓存：
            # 防止同秒内修改同长度代码时 SourceFileLoader 误判 mtime/size 未变而返回旧代码。
            source_bytes = file_path.read_bytes()
            code = compile(source_bytes, str(file_path), "exec", dont_inherit=True)
            exec(code, mod.__dict__)  # noqa: S102 - 模块加载器核心职责
        except Exception:
            sys.modules.pop(full_name, None)
            raise
        return mod, full_name

    async def load_module(self, name_or_stem: str) -> LoadedModule:
        """加载单个附属模块；若已存在同名模块则先卸载旧实例再加载。

        Raises:
            ValueError: 模块不存在、META 缺失或非法。
            Exception: 模块执行导入错误或 on_load 钩子失败（同时记入 failed_modules）。
        """
        stem = self._find_stem_for_identifier(name_or_stem)
        if not stem:
            raise ValueError(f"未找到附属模块: {name_or_stem}")

        try:
            mod, full_name = self._import_fresh(stem)
            meta = getattr(mod, "META", None)
            if not isinstance(meta, dict) or not meta.get("name"):
                raise ValueError(f"模块 {stem} 缺少合法的 META['name'] 声明")
            meta_name_raw = str(meta["name"]).strip()
            if not _META_NAME_PATTERN.match(meta_name_raw):
                raise ValueError(
                    f"模块 {stem} 的 META['name']={meta_name_raw!r} 非法，"
                    "只能包含字母、数字、下划线或连字符"
                )
            std_name = meta_name_raw.lower()

            # 若同名（META 名）模块已由另一个文件加载，先清理旧的
            existing = self.modules.get(std_name)
            if existing is not None:
                await self._teardown_loaded(existing, remove_entry=False)

            ctx = self._build_context(std_name)
            await self._run_hook(mod, "on_load", ctx)

            commands: list[dict[str, Any]] = []
            listeners: list[dict[str, Any]] = []
            seen_fn_ids: set[int] = set()
            for value in list(vars(mod).values()):
                if not callable(value) or id(value) in seen_fn_ids:
                    continue
                cmd_meta = getattr(value, "_gate_command", None)
                lis_meta = getattr(value, "_gate_listener", None)
                if isinstance(cmd_meta, dict):
                    seen_fn_ids.add(id(value))
                    commands.append(
                        {
                            "handler": value,
                            "name": cmd_meta["name"],
                            "alias": set(cmd_meta["alias"]),
                            "desc": cmd_meta.get("desc", ""),
                            "admin_only": bool(cmd_meta.get("admin_only", False)),
                        }
                    )
                elif isinstance(lis_meta, dict):
                    seen_fn_ids.add(id(value))
                    listeners.append(
                        {
                            "handler": value,
                            "priority": int(lis_meta["priority"]),
                            "regex": lis_meta["regex"],
                            "regex_raw": lis_meta.get("regex_raw"),
                        }
                    )

            listeners.sort(key=lambda item: -item["priority"])
            loaded = LoadedModule(
                name=std_name,
                stem=stem,
                display_name=str(meta.get("display_name") or std_name),
                version=str(meta.get("version") or "0.0.0"),
                description=str(meta.get("description") or ""),
                module_obj=mod,
                module_path=full_name,
                commands=commands,
                listeners=listeners,
            )
            self.modules[std_name] = loaded
            self.stem_to_name[stem.lower()] = std_name
            self.failed_modules.pop(stem, None)
            self.failed_modules.pop(std_name, None)
            self._rebuild_command_index()
            self.logger.info("附属模块已加载: %s (%s)", std_name, stem)
            return loaded
        except Exception as exc:
            self.failed_modules[stem] = f"{type(exc).__name__}: {exc}"
            self.logger.error(
                "加载附属模块 %s 失败: %s\n%s",
                stem,
                exc,
                getattr(__import__("traceback"), "format_exc")(),
            )
            raise

    async def _teardown_loaded(
        self, loaded: LoadedModule, *, remove_entry: bool
    ) -> None:
        """执行模块卸载钩子、清理 sys.modules 与内部索引。"""
        ctx = self._build_context(loaded.name)
        try:
            await self._run_hook(loaded.module_obj, "on_unload", ctx)
        except Exception as exc:
            self.logger.warning(
                "附属模块 %s 的 on_unload 钩子执行出错: %s", loaded.name, exc
            )

        full_name = loaded.module_path
        for key in list(sys.modules.keys()):
            if key == full_name or key.startswith(full_name + "."):
                sys.modules.pop(key, None)

        if remove_entry:
            self.modules.pop(loaded.name, None)
        for stem_key in [s for s, n in self.stem_to_name.items() if n == loaded.name]:
            self.stem_to_name.pop(stem_key, None)
        self._rebuild_command_index()

    async def unload_module(self, name_or_stem: str) -> bool:
        """卸载已加载的附属模块。

        Returns:
            True 表示找到并卸载了模块；False 表示该模块未在已加载列表中。
        """
        std_name = self.resolve_module_target(name_or_stem)
        loaded = self.modules.get(std_name)
        if loaded is None:
            # 若处于失败状态也允许清除失败记录
            return False
        await self._teardown_loaded(loaded, remove_entry=True)
        self.logger.info("附属模块已卸载: %s", loaded.name)
        return True

    async def reload_module(self, name_or_stem: str | None = None) -> list[str]:
        """重载指定模块；不传参数则重载所有当前已加载模块并加载新出现的模块。

        Returns:
            本次成功加载/重载的模块标准名列表。
        """
        succeeded: list[str] = []
        if name_or_stem is not None and str(name_or_stem).strip():
            target = str(name_or_stem).strip()
            # 先在已加载中找 stem，再卸载后重新从磁盘导入
            loaded = self.modules.get(self.resolve_module_target(target))
            stem = loaded.stem if loaded is not None else target
            if loaded is not None:
                await self.unload_module(loaded.name)
            try:
                mod = await self.load_module(stem)
                succeeded.append(mod.name)
            except Exception:
                # 失败信息已记入 failed_modules
                pass
            return succeeded

        existing_stems = [m.stem for m in self.modules.values()]
        for stem in existing_stems:
            if await self.unload_module(stem):
                try:
                    mod = await self.load_module(stem)
                    succeeded.append(mod.name)
                except Exception:
                    pass
        for stem in self.scan_available():
            if self.resolve_module_target(stem) not in self.modules:
                try:
                    mod = await self.load_module(stem)
                    if mod.name not in succeeded:
                        succeeded.append(mod.name)
                except Exception:
                    pass
        return succeeded

    async def load_all(self) -> None:
        """扫描并加载所有可用附属模块，单个失败不影响其他模块。"""
        for stem in self.scan_available():
            try:
                await self.load_module(stem)
            except Exception:
                continue  # 错误已在 load_module 中记录并写入 failed_modules

    async def unload_all(self) -> None:
        """卸载全部附属模块并清理引用。"""
        for name in list(self.modules.keys()):
            await self.unload_module(name)
        self.command_index.clear()

    def _rebuild_command_index(self) -> None:
        """按模块标准名字典序构建指令/别名索引；同名冲突只保留第一个生效。"""
        index: dict[str, tuple[str, dict[str, Any]]] = {}
        for mod_name in sorted(self.modules.keys()):
            mod = self.modules[mod_name]
            for cmd in mod.commands:
                tokens = [cmd["name"], *sorted(cmd["alias"])]
                for token in tokens:
                    t = token.lower()
                    if t in index:
                        owner = index[t][0]
                        if owner != mod_name:
                            self.logger.warning(
                                "附属模块指令冲突: '%s' 同时声明于 %s 与 %s，"
                                "仅分发先排序的模块 %s",
                                t,
                                owner,
                                mod_name,
                                owner,
                            )
                        continue
                    index[t] = (mod_name, cmd)
        self.command_index = index

    def resolve_module_target(self, raw_name: str) -> str:
        """把文件名 stem 或 META 名映射为标准 META 名（小写）。

        非附属模块（如第三方插件名）原样返回规范化后的名称，方便统一传给规则引擎。
        """
        key = normalize_plugin_name(raw_name)
        if key in self.modules:
            return key
        if key in self.stem_to_name:
            return self.stem_to_name[key]
        return key

    def find_command(
        self, cmd_token: str
    ) -> tuple[LoadedModule, dict[str, Any]] | None:
        """按指令名或别名（不区分大小写）查找对应的模块与指令信息。

        注意：这里只查索引，不负责检查模块是否在当前作用域被启用
        （由总控结合 GateEngine 与 resolve_module_target 裁决）。
        """
        hit = self.command_index.get(cmd_token.strip().lower())
        if not hit:
            return None
        mod_name, cmd = hit
        mod = self.modules.get(mod_name)
        if mod is None:
            return None
        return mod, cmd

    def list_modules_info(self) -> list[dict[str, Any]]:
        """返回所有已加载模块的可 JSON 序列化摘要信息（不包含函数对象）。"""
        result: list[dict[str, Any]] = []
        for name in sorted(self.modules.keys()):
            m = self.modules[name]
            result.append(
                {
                    "name": m.name,
                    "stem": m.stem,
                    "display_name": m.display_name,
                    "version": m.version,
                    "description": m.description,
                    "commands": [
                        {
                            "name": c["name"],
                            "alias": sorted(c["alias"]),
                            "desc": c["desc"],
                            "admin_only": c["admin_only"],
                        }
                        for c in m.commands
                    ],
                    "listener_count": len(m.listeners),
                    "loaded_at": m.loaded_at,
                    "listeners": [
                        {
                            "priority": listener["priority"],
                            "regex": listener["regex_raw"],
                        }
                        for listener in m.listeners
                    ],
                }
            )
        return result


__all__ = ["LoadedModule", "ModuleLoader"]
