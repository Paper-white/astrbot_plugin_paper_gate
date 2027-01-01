"""附属模块的发现、加载、校验、分发索引与热重载管理器。

附属模块仅由 ModuleLoader 持有并通过总控路由调用，绝不进入 AstrBot 的
star_handlers_registry，也不会作为独立插件出现在 WebUI 插件列表中。
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import logging
import re
import sys
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gate_engine import normalize_plugin_name
from .module_config import config_view, register_schema, validate_values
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
    help_aliases: tuple[str, ...] = ()
    help_summary: str = ""
    help_usage: dict[str, str | Callable[[], str]] = field(default_factory=dict)
    config_schema: dict[str, dict] = field(default_factory=dict)

    def register_help(self, declaration: object) -> None:
        """校验入口 HELP，在候选实例上保存独立副本，不执行动态用法函数。

        Raises:
            ValueError: 声明不合法或未完整覆盖本模块的标准指令。
        """
        prefix = f"模块 {self.name} ({self.stem}) 的 HELP"
        expected = {cmd["name"] for cmd in self.commands}
        required = ", ".join(sorted(expected)) or "无指令，请提供 {}"
        if not isinstance(declaration, dict):
            raise ValueError(f"{prefix} 缺失或不是字典，usage 需覆盖: {required}")
        summary = declaration.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError(f"{prefix}.summary 必须是非空字符串")
        aliases = declaration.get("aliases", ())
        if not isinstance(aliases, (list, tuple)):
            raise ValueError(f"{prefix}.aliases 必须是列表或元组")
        normalized: list[str] = []
        for alias in aliases:
            if not isinstance(alias, str) or not re.fullmatch(r"[\w-]+", alias.strip()):
                raise ValueError(f"{prefix}.aliases 含非法别名: {alias!r}")
            normalized.append(alias.strip().lower())

        usage = declaration.get("usage")
        if not isinstance(usage, dict):
            raise ValueError(f"{prefix}.usage 必须是字典，需覆盖: {required}")
        entries: dict[str, str | Callable[[], str]] = {}
        for key, value in usage.items():
            name = key.strip().lower() if isinstance(key, str) else ""
            if name not in expected:
                raise ValueError(
                    f"{prefix}.usage 含未知指令 {key!r}，需覆盖: {required}"
                )
            if name in entries:
                raise ValueError(f"{prefix}.usage 重复声明指令 {name}")
            if isinstance(value, str) and value.strip():
                entries[name] = value.strip()
                continue
            error = f"{prefix}.usage[{name!r}] 必须是非空文本或无参同步函数"
            if not callable(value) or any(
                inspect.iscoroutinefunction(fn)
                or inspect.isasyncgenfunction(fn)
                or inspect.isgeneratorfunction(fn)
                for fn in (value, value.__call__)
            ):
                raise ValueError(error)
            try:
                inspect.signature(value).bind()
            except (TypeError, ValueError) as exc:
                raise ValueError(error) from exc
            entries[name] = value
        missing = expected - entries.keys()
        if missing:
            raise ValueError(f"{prefix}.usage 缺少指令: {', '.join(sorted(missing))}")
        self.help_aliases = tuple(dict.fromkeys(normalized))
        self.help_summary = summary.strip()
        self.help_usage = entries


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
        self._help_aliases: dict[str, list[str]] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._config_lock = getattr(self.master, "_rule_lock", None) or asyncio.Lock()
        self._pending_views: dict[str, dict] = {}
        self._render_flags: dict[str, bool] = {}

    def _build_context(self, module_name: str) -> ModuleContext:
        data_dir = (self.data_base_dir / module_name).resolve()
        if (
            data_dir != self.data_base_dir / module_name
            or data_dir.parent != self.data_base_dir
        ):
            raise ValueError("拒绝访问模块目录之外的配置")
        brain = getattr(self.master, "brain", None)
        return ModuleContext(
            self.master,
            module_name,
            data_dir,
            brain=brain,
            render_flags=self._render_flags,
        )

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
        if lower_key in self.stem_to_name:
            return self.modules[self.stem_to_name[lower_key]].stem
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

    @staticmethod
    def _detach_package(full_name: str) -> dict[str, Any]:
        """移出入口及全部子模块，保留对象引用以便失败时原样恢复。"""
        return {
            key: sys.modules.pop(key)
            for key in list(sys.modules)
            if key == full_name or key.startswith(full_name + ".")
        }

    @staticmethod
    def _clear_package_bytecode(package: Path) -> None:
        """仅失效本包子模块当前解释器会读取的缓存；无法安全清理则拒绝重载。"""
        pending = [package]
        while pending:
            directory = pending.pop()
            cache_dir = directory / "__pycache__"
            if cache_dir.is_symlink() or cache_dir.is_junction():
                raise ImportError(f"不允许清理链接缓存目录: {cache_dir}")
            for source in directory.iterdir():
                if source == cache_dir:
                    continue
                if source.is_symlink() or source.is_junction():
                    raise ImportError(f"不允许沿链接重载子包: {source}")
                if source.is_dir():
                    pending.append(source)
                    continue
                if source.suffix != ".py" or source == package / "__init__.py":
                    continue
                # -B 只禁止写缓存，并不禁止从时间戳和大小均匹配的缓存读取。
                cache = Path(importlib.util.cache_from_source(str(source)))
                if cache.parent != cache_dir:
                    raise ImportError(f"拒绝清理包外字节码缓存: {cache}")
                if cache.is_symlink() or cache.is_junction():
                    raise ImportError(f"不允许清理链接缓存: {cache}")
                cache.unlink(missing_ok=True)

    def _import_fresh(self, stem: str, full_name: str) -> Any:
        """在已腾空的包命名空间中导入候选模块。"""
        package = self.modules_dir / stem
        if (
            package.parent != self.modules_dir
            or self.modules_dir.is_symlink()
            or self.modules_dir.is_junction()
            or package.is_symlink()
            or package.is_junction()
        ):
            raise ImportError(f"不允许沿链接导入附属模块: {package}")
        file_path, is_pkg = self._module_location(stem)
        if file_path.is_symlink() or file_path.is_junction():
            raise ImportError(f"不允许沿链接导入模块入口: {file_path}")
        if is_pkg and stem.lower() in self.stem_to_name:
            self._clear_package_bytecode(package)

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
        # 同秒等长编辑也必须读取最新入口源码，不使用时间戳校验的 pyc。
        code = compile(
            file_path.read_bytes(), str(file_path), "exec", dont_inherit=True
        )
        exec(code, mod.__dict__)  # noqa: S102 - 模块加载器核心职责
        return mod

    async def load_module(self, name_or_stem: str) -> LoadedModule:
        """候选模块通过校验和初始化后才替换同一 stem 的旧实例。

        Raises:
            ValueError: 模块不存在、META 或 HELP 缺失或非法。
            Exception: 模块执行导入错误或 on_load 钩子失败（同时记入 failed_modules）。
        """
        async with self._lifecycle_lock:
            return await self._load_module(name_or_stem)

    async def _load_module(
        self, name_or_stem: str, *, expected: LoadedModule | None = None
    ) -> LoadedModule:
        stem = self._find_stem_for_identifier(name_or_stem)
        if not stem:
            message = f"未找到附属模块: {name_or_stem}"
            self.failed_modules[name_or_stem] = f"ValueError: {message}"
            self.logger.error(message)
            raise ValueError(message)

        full_name = f"{self.package_root}.modules.{stem}"
        ctx: ModuleContext | None = None
        previous = self.modules.get(self.stem_to_name.get(stem.lower(), ""))
        old_package = self._detach_package(full_name)
        try:
            mod = self._import_fresh(stem, full_name)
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

            existing = self.modules.get(std_name)
            if existing is not None and existing.stem != stem:
                raise ValueError(
                    f"附属模块名 {std_name} 与已加载模块 {existing.stem} "
                    "冲突，请修改 META['name'] 避免重名"
                )

            commands: list[dict[str, Any]] = []
            listeners: list[dict[str, Any]] = []
            seen_fn_ids: set[int] = set()
            for value in list(vars(mod).values()):
                if not callable(value) or id(value) in seen_fn_ids:
                    continue
                cmd_meta = getattr(value, "_gate_command", None)
                lis_meta = getattr(value, "_gate_listener", None)
                if isinstance(cmd_meta, dict):
                    aliases = set(cmd_meta["alias"])
                    if not all(
                        isinstance(token, str) and token.strip()
                        for token in (cmd_meta["name"], *aliases)
                    ):
                        raise ValueError(f"模块 {stem} 的指令名或别名非法")
                    seen_fn_ids.add(id(value))
                    commands.append(
                        {
                            "handler": value,
                            "name": cmd_meta["name"],
                            "alias": aliases,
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
            loaded.register_help(getattr(mod, "HELP", None))
            loaded.config_schema = register_schema(mod)
            if expected is not None and (
                loaded.name != expected.name
                or loaded.config_schema != expected.config_schema
            ):
                raise ValueError("模块声明已改变，请重新加载模块并刷新")
            ctx = self._build_context(std_name)
            await self._run_hook(mod, "on_load", ctx)
        except BaseException as exc:
            # on_load 可能已分配部分资源；取消时也必须恢复原包，再传播取消信号。
            self.failed_modules[stem] = f"{type(exc).__name__}: {exc}"
            try:
                self.logger.exception("加载附属模块 %s 失败", stem)
                if ctx is not None:
                    await self._run_unload(loaded, ctx)
            finally:
                self._detach_package(full_name)
                sys.modules.update(old_package)
            raise

        if previous is not None:
            self.modules.pop(previous.name)
        self.modules[std_name] = loaded
        self._render_flags.pop(std_name, None)
        self.stem_to_name[stem.lower()] = std_name
        self.failed_modules.pop(stem, None)
        self._rebuild_indexes()
        if previous is not None:
            # 同名 sys.modules 与索引现在属于新实例，仅释放旧实例的资源。
            await self._run_unload(previous)
        self.logger.info("附属模块已加载: %s (%s)", std_name, stem)
        return loaded

    async def _run_unload(
        self, loaded: LoadedModule, ctx: ModuleContext | None = None
    ) -> None:
        """仅调用指定实例的卸载钩子，不操作包缓存或路由。"""
        try:
            if ctx is None:
                ctx = self._build_context(loaded.name)
            await self._run_hook(loaded.module_obj, "on_unload", ctx)
        except Exception:
            self.logger.exception("附属模块 %s 的 on_unload 钩子执行出错", loaded.name)

    async def unload_module(self, name_or_stem: str) -> bool:
        """卸载已加载的附属模块。

        Returns:
            True 表示找到并卸载了模块；False 表示该模块未在已加载列表中。
        """
        async with self._lifecycle_lock:
            return await self._unload_module(name_or_stem)

    async def _unload_module(self, name_or_stem: str) -> bool:
        std_name = self.resolve_module_target(name_or_stem)
        loaded = self.modules.get(std_name)
        if loaded is None:
            return False
        await self._run_unload(loaded)
        if sys.modules.get(loaded.module_path) is loaded.module_obj:
            self._detach_package(loaded.module_path)
        if self.modules.get(loaded.name) is loaded:
            self.modules.pop(loaded.name)
            self._render_flags.pop(loaded.name, None)
            self.stem_to_name.pop(loaded.stem.lower(), None)
            self._rebuild_indexes()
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
            # 先在已加载中找 stem，再重新从磁盘导入
            loaded = self.modules.get(self.resolve_module_target(target))
            stem = loaded.stem if loaded is not None else target
            stems = [stem]
        else:
            stems = [m.stem for m in self.modules.values()]
            stems.extend(
                s for s in self.scan_available() if s.lower() not in self.stem_to_name
            )
        for stem in stems:
            try:
                mod = await self.load_module(stem)
            except Exception:
                continue  # load_module 已记录具体失败原因
            succeeded.append(mod.name)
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

    def _rebuild_indexes(self) -> None:
        """按标准名字典序分别构建指令和帮助索引，帮助别名不参与分发或门禁。"""
        index: dict[str, tuple[str, dict[str, Any]]] = {}
        aliases: dict[str, list[str]] = {}
        for mod_name in sorted(self.modules.keys()):
            mod = self.modules[mod_name]
            for alias in mod.help_aliases:
                owners = aliases.setdefault(alias, [])
                owners.append(mod_name)
                winner = (
                    alias
                    if alias in self.modules
                    else self.stem_to_name.get(alias, owners[0])
                )
                if winner != mod_name:
                    self.logger.warning(
                        "附属模块帮助别名冲突: %s 声明的 '%s' 优先指向 %s",
                        mod_name,
                        alias,
                        winner,
                    )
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
        self._help_aliases = aliases

    def find_help_module(self, token: str) -> LoadedModule | None:
        """仅在帮助菜单中依次按标准名、stem、帮助别名查找已加载模块。"""
        key = token.strip().lower()
        if key in self.modules:
            return self.modules[key]
        if key in self.stem_to_name:
            return self.modules[self.stem_to_name[key]]
        owners = self._help_aliases.get(key)
        return self.modules[owners[0]] if owners else None

    def help_key(self, mod: LoadedModule) -> str:
        """返回菜单中首个无歧义且能定位此实例的别名，兜底使用标准名。"""
        for alias in mod.help_aliases:
            if (
                self._help_aliases.get(alias) == [mod.name]
                and self.find_help_module(alias) is mod
            ):
                return alias
        return mod.name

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

    def list_module_configs(self) -> list[dict[str, Any]]:
        """列出已加载模块的公开配置，不向读取者发布未完成热应用的值。"""
        result = []
        for name in sorted(self.modules):
            loaded = self.modules[name]
            if not loaded.config_schema:
                continue
            if name in self._pending_views:
                result.append(deepcopy(self._pending_views[name]))
                continue
            try:
                _, stored = self._build_context(name)._config_snapshot()
                result.append(config_view(loaded, stored))
            except Exception:
                self.logger.exception("无法读取附属模块 %s 的配置", name)
        return result

    async def update_module_config(
        self, name: str, values: dict, revision: str
    ) -> dict[str, Any]:
        """按版本合并公开字段，保存并热应用；无应用钩子时安全替换实例。

        Raises:
            ValueError: 未声明配置、输入非法或版本冲突。
            RuntimeError: 模块应用配置失败。
        """
        if not isinstance(name, str) or not isinstance(values, dict) or not values:
            raise ValueError("模块名或配置参数非法")
        # 旧读空气表单仅持有规则锁；内部加载方法不再次获取生命周期锁。
        async with self._lifecycle_lock, self._config_lock:
            loaded = self.modules.get(name)
            if not loaded or not loaded.config_schema:
                raise ValueError("模块未加载或未声明配置")
            if values.keys() - loaded.config_schema.keys():
                raise ValueError("配置含未声明字段")
            ctx = self._build_context(loaded.name)
            raw, stored = ctx._config_snapshot()
            current = config_view(loaded, stored)
            if not isinstance(revision, str) or revision != current["revision"]:
                raise ValueError("模块配置已改变，请刷新后再保存")
            before = stored | current["values"]
            candidate = before | deepcopy(values)
            validate_values(loaded.config_schema, candidate)
            declared = getattr(loaded.module_obj, "CONFIG_SCHEMA", {})
            validate = (
                getattr(loaded.module_obj, "validate_config", None)
                if declared
                else None
            )
            if validate is not None and validate(deepcopy(candidate)) is not None:
                raise ValueError("validate_config 必须返回 None")
            apply = (
                getattr(loaded.module_obj, "apply_config", None) if declared else None
            )
            # 面板可能提交整份表单；仅改主控开关不重启无热应用钩子的模块。
            # 有钩子仍需同步运行时快照，避免模块后续自行保存时覆盖新开关。
            render_only = "render_markdown" in values and all(
                key == "render_markdown" or candidate[key] == before[key]
                for key in values
            )

            async def run_apply(config: dict) -> None:
                result = apply(ctx, deepcopy(config))
                if inspect.isawaitable(result):
                    await result

            ctx.save_config(candidate)
            self._render_flags[name] = before["render_markdown"]
            self._pending_views[name] = current
            try:
                if apply is not None:
                    await run_apply(candidate)
                elif not render_only:
                    loaded = await self._load_module(loaded.stem, expected=loaded)
            except BaseException as exc:
                # 安全重载在发布新实例后才释放旧资源；此时若取消，必须保留新文件。
                if self.modules.get(name) is loaded:
                    try:
                        ctx._restore_config(raw)
                    finally:
                        if apply is not None:
                            try:
                                await run_apply(before)
                            except Exception:
                                self.logger.exception(
                                    "附属模块 %s 恢复运行时配置失败，尝试从原文件重载",
                                    name,
                                )
                                await self._load_module(loaded.stem, expected=loaded)
                if not isinstance(exc, Exception):
                    raise
                self.logger.exception("附属模块 %s 应用配置失败", name)
                raise RuntimeError("应用模块配置失败") from exc
            finally:
                self._pending_views.pop(name, None)
                self._render_flags.pop(name, None)
            self._render_flags[name] = candidate["render_markdown"]
            return config_view(loaded, candidate, legacy=False)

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
