"""CustomSkinLoader 皮肤日志解析附属模块（迁移自 PaperBot 的 paperbot_csl 插件）。

由 Paper Gate 总控加载与分发，不向 AstrBot 注册独立 handler。
支持 /csl（别名 /皮肤日志）手动解析、回复日志文件消息解析，
以及群文件上传通知 / 文件消息段的自动解析。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any

import httpx
from astrbot.api.message_components import File as CompFile
from astrbot.api.message_components import Reply as CompReply

from ...module_config import validate_values
from ...sdk import CONTINUE, STOP, ModuleContext, command, on_message

logger = logging.getLogger("paper_gate.csl_log")

META = {
    "name": "csl_log",
    "display_name": "CSL 皮肤日志解析",
    "version": "1.0.0",
    "description": "解析 CustomSkinLoader 皮肤加载日志（版本/时间/玩家/皮肤与披风来源/兼容性提示）",
}

HELP = {
    "aliases": ["csl", "皮肤日志"],
    "summary": "解析 CustomSkinLoader 日志，查看皮肤和披风来源及兼容性提示。",
    "usage": {
        "csl": "/csl（或 /皮肤日志）—— 随指令附上日志文件，或回复含 CustomSkinLoader.log 的消息发送 /csl。",
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "filename_pattern": r"CustomSkinLoader.*\.log$",
    "max_size_mb": 2,
    "show_loadlist": True,
    "max_listed_sites": 15,
    "stale_days": 3,
    "auto_analyze": True,
}

CONFIG_SCHEMA = {
    "filename_pattern": {
        "type": "string",
        "label": "日志文件名正则",
        "default": DEFAULT_CONFIG["filename_pattern"],
    },
    "max_size_mb": {
        "type": "number",
        "label": "文件大小上限（MB）",
        "default": 2,
        "min": 0.001,
        "max": 100,
    },
    "show_loadlist": {
        "type": "boolean",
        "label": "显示皮肤站加载列表",
        "default": True,
    },
    "max_listed_sites": {
        "type": "integer",
        "label": "最多显示站点数",
        "default": 15,
        "min": 1,
    },
    "stale_days": {"type": "integer", "label": "日志过期天数", "default": 3, "min": 0},
    "auto_analyze": {"type": "boolean", "label": "自动解析群文件", "default": True},
}

_DEFAULT_PATTERN = DEFAULT_CONFIG["filename_pattern"]
_TOO_LARGE_TEXT = (
    "文件太大啦（＞{max_mb}MB）～ 这么大的日志一般是累积太久导致的，"
    "建议：先关闭游戏 → 删除旧的日志文件 → 重新启动游戏 → "
    "进入一次世界、等待大约 30 秒后退出游戏 → "
    "随后把新生成的日志发出来，这样就能解析啦～"
)
_HELP_TEXT = (
    "请直接发送 CustomSkinLoader 日志文件，或「回复」一条带日志文件的消息后发送 /csl～"
)

# 14.6a 及更早没有 [CustomSkinLoader X] logger 标记，且 LEVEL 分隔有空格式与斜杠两种写法
_HDR = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
    r"\[([^\[\]]+?)\] "
    r"(?:\[CustomSkinLoader [A-Za-z]+\]: )?"
    r"(.*)$"
)
_HASH_URL = re.compile(r"/(?:texture|textures)/([0-9a-f]{32,64})")
_HEX = re.compile(r"([0-9a-f]{32,64})")
_LEVEL_SUFFIX = re.compile(r"[\s/](?:INFO|DEBUG|WARN|WARNING|ERROR|TRACE)\s*$")
# 14.6a 有 ElytraUrl 字段，14.15+ 没有
_FINAL = re.compile(
    r"\(SkinUrl: (\S+)\s*, Model: (\S+)\s*, CapeUrl: (\S+)"
    r"\s*(?:, ElytraUrl: \S+)?\s*, Expiry"
)

_TEXTURE_CDN_SITES = {
    "textures.minecraft.net": "Mojang",
    "littleskin.cn": "LittleSkin",
}

_DEFAULT_14_6A_LOADLIST: list[dict] = [
    {"name": "Mojang", "type": "MojangAPI"},
    {
        "name": "BlessingSkin",
        "type": "CustomSkinAPI",
        "root": "http://skin.prinzeugen.net/",
    },
    {
        "name": "OneSkin",
        "type": "CustomSkinAPI",
        "root": "http://fleey.org/skin/skin_user/skin_json.php/",
    },
    {
        "name": "SkinMe",
        "type": "UniSkinAPI",
        "root": "http://www.skinme.cc/uniskin/",
    },
    {
        "name": "LocalSkin",
        "type": "Legacy",
        "checkPNG": "false",
        "skin": "LocalSkin/skins/{USERNAME}.png",
        "model": "default",
        "cape": "LocalSkin/capes/{USERNAME}.png",
        "elytra": "LocalSkin/elytras/{USERNAME}.png",
    },
]

# 模块级配置缓存（on_load 或 handler 首次调用时填充）
_CONFIG: dict[str, Any] = {}


# ----------------------------------------------------------------------
# 纯 Python CSL 日志解析核心（来自 paperbot_csl，仅替换 now_local 依赖）
# ----------------------------------------------------------------------
def _iter_messages(text: str) -> list[list[str]]:
    out: list[list[str]] = []
    for raw in text.splitlines():
        m = _HDR.match(raw)
        if m:
            out.append([m.group(1), m.group(2), m.group(3)])
        elif out:
            out[-1][2] += "\n" + raw
    return out


def _thread_source(thread: str) -> str | None:
    t = _LEVEL_SUFFIX.sub("", thread)
    m = re.search(r"\(([A-Za-z0-9_]+)\)\s*$", t)
    if m:
        return m.group(1)
    return None


def _thread_player(thread: str, known: set[str]) -> str | None:
    t = _LEVEL_SUFFIX.sub("", thread)
    t = re.sub(r"\s*\([A-Za-z0-9_]+\)\s*$", "", t).strip()
    if t in known:
        return t
    if t.endswith("'s skull"):
        base = t[: -len("'s skull")]
        if base in known:
            return base
    m = re.match(r"^(.*?)\s*<[0-9a-fA-F-]+>$", t)
    if m and m.group(1).strip() in known:
        return m.group(1).strip()
    return None


def _legacy_template_source(
    final_url: str, kind: str, player: str, full: list[dict]
) -> str | None:
    if kind == "skin":
        if not final_url.startswith("(LOCAL_LEGACY)"):
            return None
        body = final_url[len("(LOCAL_LEGACY)") :]
        path = body.split(",", 1)[1] if "," in body else ""
        for item in full:
            tmpl = item.get("skin")
            if tmpl and path and tmpl.replace("{USERNAME}", player) == path:
                return item.get("name")
        return None
    if kind == "cape":
        if not final_url.startswith("(LEGACY)"):
            return None
        url = final_url[len("(LEGACY)") :]
        for item in full:
            tmpl = item.get("cape")
            if tmpl and url and tmpl.replace("{USERNAME}", player) == url:
                return item.get("name")
        return None
    return None


def _version_tuple(ver: str) -> tuple:
    parts: list = []
    for p in re.split(r"([a-zA-Z]+)", ver):
        if not p:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)*", p):
            parts.extend(int(x) for x in p.split("."))
        else:
            parts.append(p)
    return tuple(parts)


def _version_le(ver: str, target: str) -> bool:
    return _version_tuple(ver) <= _version_tuple(target)


def _is_1_7_10_forced_default(game_version: str, csl_version: str, model: str) -> bool:
    return (
        game_version == "1.7.10"
        and _version_le(csl_version, "14.6a")
        and model == "default"
    )


def _unproxy_url(url: str) -> str:
    m = re.match(r"https?://127\.0\.0\.1:\d+/(https?)/(.+)", url)
    if m:
        return f"{m.group(1)}://{m.group(2)}"
    return url


def _fallback_source_by_url(url: str) -> str | None:
    if not url or url in ("null", "(null)"):
        return None
    if url.startswith("(LOCAL_LEGACY)") or url.startswith("(LEGACY)"):
        return None
    return _TEXTURE_CDN_SITES.get(_host(url))


def _has_clfcsl(text: str) -> bool:
    return (
        re.search(r"CompatibilityLayerForCustomSkinLoader", text) is not None
        or re.search(r"Successfully transformed method", text) is not None
    )


def _suggest_clfcsl_version(
    game_version: str, version: str, build: str, text: str
) -> bool:
    if not game_version.startswith("1.7"):
        return False
    if not _has_clfcsl(text):
        return False
    if version == "14.15" and build == "348":
        return False
    return True


def _hash_from_url(url: str) -> str | None:
    if not url or url in ("null", "(null)"):
        return None
    m = _HASH_URL.search(url)
    if m:
        return m.group(1)
    m = _HEX.search(url)
    return m.group(1) if m else None


def _host(url: str) -> str:
    if not url:
        return ""
    url = _unproxy_url(url)
    m = re.match(r"^[a-zA-Z]+://([^/]+)", url)
    return (m.group(1) if m else url).lower()


def _site_for_url(url: str, order: list[str], full: list[dict]) -> str | None:
    h = _host(url)
    if h:
        for item in full:
            for key in ("root", "apiRoot", "sessionRoot", "cape", "skin"):
                cand = item.get(key) or ""
                cand = cand.split("{")[0]
                if cand and _host(cand) == h:
                    return item.get("name")
    low = url.lower()
    for name in order:
        if name and name.lower() in low:
            return name
    return None


def _try_json(content: str) -> Any:
    try:
        return json.loads(content)
    except Exception:
        return None


def _produce(
    name: str, typ: str, content: str, requests: list[str]
) -> tuple[str | None, Any]:
    obj = _try_json(content) if content else None

    if typ == "CustomSkinAPI":
        if isinstance(obj, dict):
            skin = None
            skins = obj.get("skins")
            if isinstance(skins, dict):
                for v in skins.values():
                    if v:
                        skin = v if isinstance(v, str) else None
                        if skin:
                            break
            cape = obj.get("cape") or None
            skin = _hash_from_url(skin) if skin else None
            cape = _hash_from_url(cape) if cape else None
            return skin, cape
        return None, None

    if typ in ("ElyByAPI", "UniSkinAPI", "GlitchlessAPI"):
        if isinstance(obj, dict):
            skin = cape = None
            s = obj.get("SKIN")
            if isinstance(s, dict) and s.get("url"):
                skin = _hash_from_url(s["url"])
            c = obj.get("CAPE")
            if isinstance(c, dict) and c.get("url"):
                cape = _hash_from_url(c["url"])
            return skin, cape
        return None, None

    if typ == "MojangAPI":
        if isinstance(obj, dict):
            skin = cape = None
            for prop in obj.get("properties", []) or []:
                val = prop.get("value") if isinstance(prop, dict) else None
                if not val:
                    continue
                try:
                    raw = base64.b64decode(val).decode("utf-8", "replace")
                    tex = (json.loads(raw) or {}).get("textures", {})
                    if isinstance(tex, dict):
                        s = tex.get("SKIN") or {}
                        c = tex.get("CAPE") or {}
                        if isinstance(s, dict) and s.get("url"):
                            skin = skin or _hash_from_url(s["url"])
                        if isinstance(c, dict) and c.get("url"):
                            cape = cape or _hash_from_url(c["url"])
                except Exception:
                    continue
            return skin, cape
        return None, None

    if typ == "MinecraftCapesAPI":
        cape = None
        if isinstance(obj, dict):
            url = obj.get("cape_url")
            if not url and isinstance(obj.get("textures"), dict):
                url = obj["textures"].get("cape")
            if url:
                cape = _hash_from_url(url)
        return None, cape

    if typ == "Legacy":
        if requests:
            return None, ("legacy", requests[-1])
        return None, None

    return None, None


def parse_csl_log(text: str) -> dict:
    """解析 CustomSkinLoader 日志文本，返回版本、玩家与皮肤/披风来源结果。

    Args:
        text: 日志全文。

    Returns:
        含 status（ok / incomplete / not_csl）、version、game_version、players 等字段的字典。
    """
    msgs = _iter_messages(text)

    ver_m = re.search(r"CustomSkinLoader ([\d.]+[a-zA-Z]?)", text)
    if not ver_m:
        ver_m = re.search(r"version : ([\d.]+[a-zA-Z]?)", text)
    version = ver_m.group(1) if ver_m else ""

    game_ver_m = re.search(r"Minecraft:\s*([\d.]+)", text)
    game_version = game_ver_m.group(1) if game_ver_m else ""

    build_m = re.search(r"buildNumber : (\d+)", text)
    build = build_m.group(1) if build_m else ""

    last_time = msgs[-1][0] if msgs else ""

    full_loadlist: list[dict] = []
    ll_m = re.search(r"loadlist : (\[.*\])\s*$", text, re.M)
    if ll_m:
        parsed = _try_json(ll_m.group(1))
        if isinstance(parsed, list):
            full_loadlist = [x for x in parsed if isinstance(x, dict)]

    if not full_loadlist and game_version and _version_le(version, "14.6a"):
        full_loadlist = list(_DEFAULT_14_6A_LOADLIST)

    order = [x.get("name", "") for x in full_loadlist]

    player_order: list[str] = []
    ev_by_player: dict[str, dict[str, dict]] = {}
    final_by_player: dict[str, tuple] = {}

    def _ensure(p: str) -> None:
        if p not in ev_by_player:
            ev_by_player[p] = {}
            player_order.append(p)

    for _ts, _thread, msg in msgs:
        if msg.startswith("Loading ") and msg.rstrip().endswith("'s profile."):
            _ensure(msg[len("Loading") : msg.rindex("'s profile.")].strip())

    known = set(player_order)
    pending_by_player: dict[str, str | None] = dict.fromkeys(player_order)
    for _ts, thread, msg in msgs:
        player = _thread_player(thread, known)
        if player is None:
            continue
        _ensure(player)
        ev = ev_by_player[player]
        src = _thread_source(thread)
        if msg.startswith("Try to request '"):
            url = msg.split("'", 2)[1]
            if src is None:
                src = _site_for_url(url, order, full_loadlist)
                pending_by_player[player] = src
            if src is not None:
                ev.setdefault(src, {}).setdefault("requests", []).append(url)
        eff = src or pending_by_player.get(player)
        if eff and "Content:" in msg:
            ev.setdefault(eff, {})["content"] = msg.split("Content:", 1)[1].strip()
        fm = _FINAL.search(msg)
        if fm:
            final_by_player[player] = fm.groups()

    def _type_of(name: str) -> str:
        return next(
            (x.get("type", "") for x in full_loadlist if x.get("name") == name), ""
        )

    results: list[dict] = []
    for player in player_order:
        ev = ev_by_player.get(player, {})
        final = final_by_player.get(player)
        info = {
            "player": player,
            "skin_source": None,
            "cape_source": None,
            "loaded": False,
        }
        if final:
            skin_url, model, cape_url = final[0], final[1], final[2]
            fskin = _hash_from_url(skin_url)
            fcape = _hash_from_url(cape_url)
            _player = player
            info["model"] = model
            info["model_forced"] = _is_1_7_10_forced_default(
                game_version, version, model
            )

            def produced(target: str) -> str | None:
                if target == "skin" and skin_url.startswith("(LOCAL_LEGACY)"):
                    return _legacy_template_source(
                        skin_url, "skin", _player, full_loadlist
                    )
                if target == "cape" and cape_url.startswith("(LEGACY)"):
                    hit = _legacy_template_source(
                        cape_url, "cape", _player, full_loadlist
                    )
                    if hit:
                        return hit
                for name in order:
                    e = ev.get(name)
                    if not e:
                        continue
                    sk, cp = _produce(
                        name,
                        _type_of(name),
                        e.get("content", ""),
                        e.get("requests", []),
                    )
                    if target == "skin" and sk and sk == fskin:
                        return name
                    if target == "cape" and cp:
                        if isinstance(cp, tuple) and cp[0] == "legacy":
                            if cape_url.replace("(LEGACY)", "") == cp[1]:
                                return name
                            continue
                        if cp == fcape:
                            return name
                return None

            info["skin_source"] = produced("skin")
            info["cape_source"] = produced("cape")
            if _version_le(version, "14.6a"):
                if not info["skin_source"]:
                    info["skin_source"] = _fallback_source_by_url(skin_url)
                if not info["cape_source"]:
                    info["cape_source"] = _fallback_source_by_url(cape_url)
            info["loaded"] = bool(fskin) or bool(fcape)

        results.append(info)

    players = results
    main_player = player_order[0] if player_order else ""

    is_csl = re.search(r"\[CustomSkinLoader [A-Za-z]+\]", text) is not None or bool(
        version
    )
    if order or any(final_by_player.values()):
        status = "ok"
    elif is_csl:
        status = "incomplete"
    else:
        status = "not_csl"

    return {
        "ok": status == "ok",
        "status": status,
        "is_csl": is_csl,
        "version": version,
        "build": build,
        "game_version": game_version,
        "last_time": last_time,
        "loadlist": order,
        "main_player": main_player,
        "players": players,
        "has_clfcsl": _has_clfcsl(text),
        "suggest_clfcsl": _suggest_clfcsl_version(game_version, version, build, text),
    }


def _log_age_days(last_time: str, now: datetime | None = None) -> float | None:
    if not last_time:
        return None
    try:
        dt = datetime.strptime(last_time, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    ref = now or datetime.now()
    if ref.tzinfo is not None:
        ref = ref.replace(tzinfo=None)
    return (ref - dt).total_seconds() / 86400.0


def format_result(
    res: dict,
    *,
    show_loadlist: bool = True,
    max_sites: int = 15,
    stale_days: int = 3,
    now: datetime | None = None,
) -> str:
    """将 parse_csl_log 结果格式化为群聊可读文本。

    Args:
        res: parse_csl_log 的返回字典。
        show_loadlist: 是否展示加载站点列表。
        max_sites: 站点列表最多显示数量。
        stale_days: 超过该天数提示日志过旧。
        now: 参考当前时间（测试用），默认本地当前时间。

    Returns:
        格式化后的报告文本。
    """
    status = res.get("status") or ("ok" if res.get("ok") else "not_csl")

    if status == "not_csl":
        return "这不像是CustomSkinLoader的日志，或异常加载的日志，请等待人工处理"

    if status == "incomplete":
        lines = ["📋 CustomSkinLoader 日志解析"]
        lines.append(f"生成时间：{res.get('last_time') or '未知'}")
        lines.append("")
        lines.append("⚠️ 日志不完整：没有皮肤加载记录，可能是启动阶段或模组加载出错。")
        lines.append("建议重新启动游戏、完整加载皮肤后再上传日志～")
        return "\n".join(lines)

    lines = ["📋 CustomSkinLoader 日志解析"]
    ver = res.get("version") or "未知"
    if res.get("build"):
        ver += f" (build {res['build']})"
    lines.append(f"CSL版本：{ver}")
    if res.get("game_version"):
        lines.append(f"游戏版本：{res['game_version']}")
    lines.append(f"生成时间：{res.get('last_time') or '未知'}")

    main_player = res.get("main_player") or "未知"
    main_info = next(
        (p for p in res.get("players", []) if p["player"] == main_player), None
    )
    genuine = bool(main_info and main_info.get("skin_source") == "Mojang")
    lines.append(f"主玩家：{main_player}" + ("（命中正版）" if genuine else ""))
    if main_info:
        skin_src = _src_text(main_info.get("skin_source"))
        cape_src = _src_text(main_info.get("cape_source"))
        model = main_info.get("model")
        if model and main_info.get("skin_source"):
            skin_src = f"{skin_src}（{model}模型）"
        lines.append(f"皮肤来源：{skin_src}")
        lines.append(f"披风来源：{cape_src}")
        if main_info.get("model_forced") and main_info.get("skin_source"):
            lines.append("⚠️ 1.7.10 的 14.6a 不支持纤细模型，实际按默认模型加载")
        if (
            main_info.get("skin_source")
            and main_info.get("cape_source")
            and main_info.get("skin_source") != main_info.get("cape_source")
        ):
            lines.append("⚠️ ！皮肤和披风来源不一致")

    if res.get("suggest_clfcsl"):
        lines.append("")
        lines.append("🔧 检测到 CLFCSL 兼容层，但 CSL 版本不是最佳搭配。")
        lines.append(
            "   1.7.10 下 CLFCSL 建议配合 14.15-SNAPSHOT-348 版本使用，效果更稳定。"
        )

    if show_loadlist and res.get("loadlist"):
        sites = res["loadlist"]
        if len(sites) > max_sites:
            shown = " › ".join(sites[:max_sites])
            lines.append("")
            lines.append(f"加载站点（{len(sites)}）：{shown} …（共 {len(sites)} 个）")
        else:
            lines.append("")
            lines.append(f"加载站点（{len(sites)}）：" + " › ".join(sites))

    age = _log_age_days(res.get("last_time", ""), now)
    if age is not None and age > stale_days:
        lines.append("")
        lines.append(
            f"⏰【新生成提示】这份日志是 {int(age)} 天前的啦，可能已过时～ "
            "建议重新启动游戏、进入一次世界后再上传最新日志，结果会更准哦。"
        )

    return "\n".join(lines)


def _src_text(src: str | None) -> str:
    return src if src else "无"


# ----------------------------------------------------------------------
# 配置与日志
# ----------------------------------------------------------------------
def _log(ctx: ModuleContext | None = None) -> Any:
    lg = getattr(getattr(ctx, "master", None), "logger", None) if ctx else None
    return lg if lg is not None else logger


def _load_cfg(ctx: ModuleContext) -> dict[str, Any]:
    """合并默认配置与模块持久化配置，并校验正则合法性。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        saved = ctx.load_config() or {}
        if isinstance(saved, dict):
            cfg.update(saved)
    except Exception as exc:
        _log(ctx).warning("csl_log 读取模块配置失败，使用默认配置: %s", exc)
    pattern = str(cfg.get("filename_pattern") or _DEFAULT_PATTERN)
    try:
        re.compile(pattern)
    except re.error:
        _log(ctx).warning(
            "csl_log filename_pattern 正则无效（%s），已回退默认规则", pattern
        )
        cfg["filename_pattern"] = _DEFAULT_PATTERN
    _CONFIG.clear()
    _CONFIG.update(cfg)
    return dict(_CONFIG)


def validate_config(config: dict[str, Any]) -> None:
    """按文件匹配时使用的相同标记检查正则，避免保存后静默回退。"""
    validate_values(CONFIG_SCHEMA, config)
    pattern = config.get("filename_pattern", _DEFAULT_PATTERN)
    if not pattern.strip():
        raise ValueError("日志文件名正则不能为空")
    try:
        re.compile(pattern, re.IGNORECASE)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError("日志文件名正则无效") from exc


def apply_config(ctx: ModuleContext, config: dict[str, Any]) -> None:
    """替换配置快照，已开始解析的文件仍沿用原有大小限制。"""
    global _CONFIG
    _CONFIG = DEFAULT_CONFIG | config


def on_load(ctx: ModuleContext) -> None:
    """模块加载钩子：预加载配置。"""
    _load_cfg(ctx)
    _log(ctx).info("csl_log 模块已加载（监听群文件上传 / 文件消息，支持 /csl）")


def _cfg(ctx: ModuleContext) -> dict[str, Any]:
    if not _CONFIG:
        return _load_cfg(ctx)
    return _CONFIG


def _filename_ok(name: str, pattern: str) -> bool:
    if not name:
        return False
    pat = pattern or _DEFAULT_PATTERN
    try:
        return re.search(pat, name, re.IGNORECASE) is not None
    except re.error:
        logger.warning("filename_pattern 正则无效，已按默认规则匹配：%s", pat)
        return re.search(_DEFAULT_PATTERN, name, re.IGNORECASE) is not None


# ----------------------------------------------------------------------
# 文件候选提取（File 组件 / Reply 引用 / 原始 OneBot 段 / group_upload 通知）
# ----------------------------------------------------------------------
def _component_list(event: Any) -> list[Any]:
    msg_obj = getattr(event, "message_obj", None)
    get_msgs = getattr(event, "get_messages", None)
    if callable(get_msgs):
        try:
            chain = get_msgs()
            if isinstance(chain, list):
                return chain
        except Exception:
            pass
    chain = getattr(msg_obj, "message", None)
    return list(chain) if isinstance(chain, list) else []


def _comp_file_info(comp: Any) -> dict[str, Any] | None:
    if not isinstance(comp, CompFile) and type(comp).__name__ != "File":
        return None
    name = str(getattr(comp, "name", "") or "")
    # 注意：CompFile.file 是带同步下载副作用的 property，异步上下文只读 file_
    file_val = getattr(comp, "file_", "") or ""
    if not file_val:
        raw_file = getattr(type(comp), "file", None)
        if raw_file is not None and not isinstance(raw_file, property):
            file_val = getattr(comp, "file", "") or ""
    url = str(getattr(comp, "url", "") or "") or None
    if not name and file_val and not file_val.startswith(("http://", "https://")):
        base = file_val.replace("\\", "/").rsplit("/", 1)[-1]
        if base.lower().endswith(".log"):
            name = base
    file_id = str(getattr(comp, "file_id", "") or getattr(comp, "id", "") or "")
    if not url and file_val.startswith(("http://", "https://")):
        url = file_val
    return {
        "filename": name,
        "url": url,
        "file_id": file_id or file_val,
        "busid": getattr(comp, "busid", None),
        "size": getattr(comp, "size", None),
    }


def _file_info_from_seg(data: dict[str, Any]) -> dict[str, Any]:
    raw_file = str(data.get("file") or "")
    filename = str(data.get("name") or data.get("file_name") or "")
    if not filename and raw_file:
        base = raw_file.replace("\\", "/").rsplit("/", 1)[-1]
        if base.lower().endswith(".log") or "customskinloader" in base.lower():
            filename = base
    file_id = str(data.get("file_id") or data.get("id") or "")
    if not file_id and raw_file and not raw_file.lower().endswith(".log"):
        # 部分协议端把 file_id 放在 file 字段里
        file_id = raw_file
    url = data.get("url") or None
    if not url and raw_file.startswith(("http://", "https://")):
        url = raw_file
    return {
        "filename": filename,
        "url": str(url) if url else None,
        "file_id": file_id,
        "busid": data.get("busid"),
        "size": data.get("size"),
    }


def _candidates_from_raw_message(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        return []
    if raw.get("notice_type") == "group_upload":
        info = raw.get("file") or {}
        if not isinstance(info, dict):
            return []
        return [
            {
                "filename": str(info.get("name") or ""),
                "url": None,
                "file_id": str(info.get("id") or ""),
                "busid": info.get("busid"),
                "size": info.get("size"),
            }
        ]
    segs = raw.get("message")
    out: list[dict[str, Any]] = []
    if isinstance(segs, list):
        for seg in segs:
            if isinstance(seg, dict) and seg.get("type") == "file":
                data = seg.get("data") or {}
                if isinstance(data, dict):
                    out.append(_file_info_from_seg(data))
    return out


def _extract_file_candidates(event: Any) -> list[dict[str, Any]]:
    """同步提取当前消息（含引用 chain、原始消息段、群文件通知）中的文件候选。

    Args:
        event: AstrBot 消息事件。

    Returns:
        候选 dict 列表，含 filename / url / file_id / busid / size。
    """
    msg_obj = getattr(event, "message_obj", None)
    raw = getattr(msg_obj, "raw_message", None)
    # group_upload 通知优先按原始通知处理
    if isinstance(raw, dict) and raw.get("notice_type") == "group_upload":
        return _candidates_from_raw_message(raw)

    chain = _component_list(event)
    out: list[dict[str, Any]] = []
    reply_ids: list[str] = []
    for comp in chain:
        info = _comp_file_info(comp)
        if info is not None:
            out.append(info)
            continue
        if isinstance(comp, CompReply) or type(comp).__name__ == "Reply":
            rchain = getattr(comp, "chain", None) or []
            for sub in rchain:
                sub_info = _comp_file_info(sub)
                if sub_info is not None:
                    out.append(sub_info)
            rid = getattr(comp, "id", None)
            if rid is not None and str(rid).strip():
                reply_ids.append(str(rid).strip())

    out.extend(_candidates_from_raw_message(raw))

    # 去重（同一文件段可能同时出现在组件与 raw_message 中）
    dedup: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in out:
        key = (
            str(item.get("filename") or ""),
            str(item.get("file_id") or ""),
            str(item.get("url") or ""),
        )
        if key not in seen:
            seen.add(key)
            dedup.append(item)
    if reply_ids and not dedup:
        # 把 reply id 暂存在候选元数据里供异步拉取使用（不混入常规候选列表）
        event.set_extra("_csl_reply_ids", reply_ids)
    return dedup


async def _fetch_reply_candidates(
    ctx: ModuleContext, event: Any
) -> list[dict[str, Any]]:
    """当 Reply 组件只有 id 没有 chain 时，通过 OneBot get_msg 拉取被回复消息的文件段。"""
    get_extra = getattr(event, "get_extra", None)
    reply_ids = (
        list(get_extra("_csl_reply_ids", []) or []) if callable(get_extra) else []
    )
    if not reply_ids:
        return []
    call_action = await _find_call_action(ctx, event)
    if call_action is None:
        return []
    out: list[dict[str, Any]] = []
    for rid in reply_ids[:2]:
        try:
            ret = await asyncio.wait_for(
                call_action(
                    "get_msg",
                    message_id=int(rid) if str(rid).lstrip("-").isdigit() else rid,
                ),
                timeout=10.0,
            )
        except Exception as exc:
            _log(ctx).debug("csl_log get_msg 拉取引用消息失败（%s）: %s", rid, exc)
            continue
        if isinstance(ret, dict) and isinstance(ret.get("data"), dict):
            ret = ret["data"]
        for item in _candidates_from_raw_message(ret):
            if item.get("filename") or item.get("file_id"):
                out.append(item)
    return out


async def _find_call_action(ctx: ModuleContext, event: Any) -> Any | None:
    """优先取当前事件绑定的 OneBot bot 客户端，否则遍历平台实例查找。"""
    bot = getattr(event, "bot", None)
    call_action = getattr(bot, "call_action", None)
    if not callable(call_action):
        call_action = getattr(getattr(bot, "api", None), "call_action", None)
    if callable(call_action):
        return call_action
    master = getattr(ctx, "master", None)
    platform_mgr = getattr(getattr(master, "context", None), "platform_manager", None)
    insts = getattr(platform_mgr, "platform_insts", None) or []
    for inst in insts:
        ca = getattr(getattr(inst, "bot", None), "call_action", None)
        if callable(ca):
            return ca
    return None


async def _resolve_url(
    ctx: ModuleContext,
    event: Any,
    cand: dict[str, Any],
) -> str | None:
    """按直接 url → get_group_file_url 的顺序解析文件下载地址。"""
    direct = cand.get("url")
    if isinstance(direct, str) and direct.startswith(("http://", "https://")):
        return direct
    file_id = str(cand.get("file_id") or "")
    if not file_id:
        return None
    call_action = await _find_call_action(ctx, event)
    if call_action is None:
        return None
    gid = str(event.get_group_id() or "")
    group_id: Any = int(gid) if gid.lstrip("-").isdigit() else gid
    busid = cand.get("busid")
    base_params: dict[str, Any] = {
        "group_id": group_id,
        "file_id": file_id,
        "busid": busid if busid is not None else 0,
    }
    for params in (
        base_params,
        {k: v for k, v in base_params.items() if k != "busid"},
        {**base_params, "busid": 0},
    ):
        try:
            resp = await asyncio.wait_for(
                call_action("get_group_file_url", **params), timeout=10.0
            )
            if isinstance(resp, dict) and isinstance(resp.get("data"), dict):
                resp = resp["data"]
            url = (resp or {}).get("url") if isinstance(resp, dict) else None
            if url:
                return str(url)
        except Exception as exc:
            _log(ctx).debug("csl_log get_group_file_url 尝试失败: %s", exc)
    return None


async def _download_bytes(url: str) -> bytes:
    """下载文件内容（仅允许 http/https，防 SSRF file:// 等协议）。"""
    if not str(url).startswith(("http://", "https://")):
        raise ValueError("不支持的文件下载地址协议")
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.content


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _max_bytes(cfg: dict[str, Any]) -> int:
    try:
        mb = float(cfg.get("max_size_mb") or DEFAULT_CONFIG["max_size_mb"])
    except (TypeError, ValueError):
        mb = float(DEFAULT_CONFIG["max_size_mb"])
    return max(1, int(mb * 1024 * 1024))


def _format_parsed(res: dict, cfg: dict[str, Any]) -> str:
    try:
        max_sites = int(cfg.get("max_listed_sites") or 15)
    except (TypeError, ValueError):
        max_sites = 15
    try:
        stale_days = int(
            cfg.get("stale_days") if cfg.get("stale_days") is not None else 3
        )
    except (TypeError, ValueError):
        stale_days = 3
    return format_result(
        res,
        show_loadlist=bool(cfg.get("show_loadlist", True)),
        max_sites=max_sites,
        stale_days=stale_days,
    )


async def _process_candidate(
    ctx: ModuleContext, event: Any, cand: dict[str, Any], cfg: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """下载并解析单个候选文件。

    Returns:
        (解析结果 res 或 None, 回复文本或 None)。若返回 (None, 文本) 表示前置拒绝原因。
    """
    max_bytes = _max_bytes(cfg)
    mb_label = cfg.get("max_size_mb") or DEFAULT_CONFIG["max_size_mb"]
    size = cand.get("size")
    if isinstance(size, (int, float)) and size > max_bytes:
        return None, _TOO_LARGE_TEXT.format(max_mb=mb_label)

    url = await _resolve_url(ctx, event, cand)
    if not url:
        return (
            None,
            "没能拿到这个日志文件的下载地址（协议端可能不支持 get_group_file_url），可以换个方式直接发文件链接或重试一下～",
        )
    data = await _download_bytes(url)
    if len(data) > max_bytes:
        return None, _TOO_LARGE_TEXT.format(max_mb=mb_label)

    res = parse_csl_log(_decode_bytes(data))
    return res, _format_parsed(res, cfg)


# ----------------------------------------------------------------------
# 监听器与指令
# ----------------------------------------------------------------------
@on_message(priority=30)
async def on_log_file(ctx: ModuleContext, event: Any) -> AsyncGenerator[Any, None]:
    """自动监听群文件上传通知与日志文件消息段。"""
    cfg = _cfg(ctx)
    if not cfg.get("auto_analyze", True):
        yield CONTINUE
        return

    cands = _extract_file_candidates(event)
    pattern = str(cfg.get("filename_pattern") or _DEFAULT_PATTERN)
    matched = [c for c in cands if _filename_ok(str(c.get("filename") or ""), pattern)]
    if not matched:
        yield CONTINUE
        return

    cand = matched[0]
    try:
        res, reply_text = await _process_candidate(ctx, event, cand, cfg)
        if res is not None and res.get("status") == "not_csl":
            _log(ctx).debug(
                "csl_log 自动监听跳过非 CSL 日志文件：%s", cand.get("filename")
            )
            yield CONTINUE
            return
        if reply_text:
            yield event.plain_result(reply_text)
            yield STOP
    except Exception as exc:
        _log(ctx).exception("csl_log 自动解析日志文件失败：%s", cand.get("filename"))
        yield event.plain_result(f"解析日志时出错了：{exc}")
        yield STOP


@command(
    "csl",
    alias={"皮肤日志"},
    desc="解析 CustomSkinLoader 日志文件（可回复日志文件消息使用，或直接带文件）",
    admin_only=False,
)
async def csl_cmd(
    ctx: ModuleContext, event: Any, args: list[str]
) -> AsyncGenerator[Any, None]:
    """手动解析日志文件指令（不限文件名 pattern，只要是日志文件或用户显式触发即可）。"""
    cfg = _load_cfg(ctx)
    cands = _extract_file_candidates(event)
    if not cands:
        cands = await _fetch_reply_candidates(ctx, event)
    # 手动模式优先匹配文件名 pattern 的候选，其次任意 .log 文件，最后兜底第一个文件
    pattern = str(cfg.get("filename_pattern") or _DEFAULT_PATTERN)
    preferred = [
        c for c in cands if _filename_ok(str(c.get("filename") or ""), pattern)
    ]
    log_files = [
        c for c in cands if str(c.get("filename") or "").lower().endswith(".log")
    ]
    ordered = preferred or log_files or cands
    if not ordered:
        yield ctx.command_result(event, _HELP_TEXT, title="皮肤日志解析用法")
        yield STOP
        return

    cand = ordered[0]
    try:
        res, reply_text = await _process_candidate(ctx, event, cand, cfg)
        if reply_text:
            markdown = None
            if res and res.get("status") in {"ok", "incomplete"}:
                from ...command_format import format_command_markdown

                # format_result 固定首行为标题，首段是日志与玩家资料，后续段为补充说明。
                _, _, body = reply_text.partition("\n")
                summary, _, notes = body.partition("\n\n")
                markdown = "# CustomSkinLoader 日志解析\n\n## 日志概览\n\n"
                markdown += format_command_markdown(summary)
                if notes:
                    markdown += "\n\n## 加载详情与提示\n\n" + format_command_markdown(
                        notes
                    )
            yield ctx.command_result(
                event, reply_text, title="皮肤日志解析", markdown=markdown
            )
            yield STOP
            return
        yield ctx.command_result(
            event, "解析失败，请稍后重试。", title="皮肤日志解析失败"
        )
        yield STOP
    except Exception as exc:
        _log(ctx).exception("csl_log 手动解析日志文件失败：%s", cand.get("filename"))
        yield ctx.command_result(
            event, f"解析日志时出错了：{exc}", title="皮肤日志解析失败"
        )
        yield STOP
