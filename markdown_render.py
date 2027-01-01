"""Paper Gate 的本地 Markdown 卡片。只读取固定字体与随包 OC。"""

from __future__ import annotations

import os
import re
from io import BytesIO
from pathlib import Path

MAX_CHARS = 20_000
MAX_PIXELS = 12_000_000
_WIDTH = 1080
_LEFT, _RIGHT = 86, 994
_PINK, _SKY, _BG = "#ff79c6", "#8be9fd", "#e1e5fb"
_TITLE, _INK, _BOLD = "#d6336c", "#3a3a4a", "#c2255c"
_OC = Path(__file__).parent / "assets" / "Q-OC.png"
_WINDOWS = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"


def help_markdown(text: str) -> str:
    """把帮助目录的指令、模块名和原摘要排成 Markdown。

    Args:
        text: 经门禁和权限过滤后的纯文本菜单或模块帮助。
    Returns:
        目录保持原顺序，详情按用途排版；不查询或补全任何指令。
    """
    lines = text.splitlines()
    if not lines:
        return text
    # 模块详情与指令自带的帮助共用一套排版；仅整理已通过权限筛选的行。
    if any("】默认市场：" in line or line.startswith("• /ah ") for line in lines):
        return _market_guide(lines)
    blocks = [f"# {lines[0]}"]
    for line in lines[1:]:
        command, sep, content = line.partition("  ")
        title, colon, summary = content.partition("：")
        if sep and colon and command.startswith("/help "):
            blocks.append(f"## `{command}` {title}：\n\n{summary}")
        else:
            blocks.append(re.sub(r"^(/[^\s`]+)", r"`\1`", line))
    return "\n\n".join(blocks)


def _market_guide(lines: list[str]) -> str:
    """将帮助中的用法、示例、别名拆开，避免整行命令混进说明文字。"""
    intro, market, notes = [], [], []
    groups = {
        title: []
        for title in ("综合查询", "物价与走势", "制作与利润", "市场动态", "更多用法")
    }
    for line in lines:
        if match := re.fullmatch(r"【([^】]+)】默认市场：(.+)", line):
            if not intro:
                intro.append(f"# {match[1]}")
            intro.append(f"## `默认市场` {match[2]}")
            continue
        if line.startswith("市场可填"):
            detail = re.sub(r"(marketKey|市场=[^。，\s]+)", r"`\1`", line)
            market.append(
                detail.replace("市场可填别名（", "**市场可填别名**  \n（").replace(
                    "）或 ", "）  \n或 "
                )
            )
            continue
        if "数据来源：" in line:
            hint, _, source = line.partition("数据来源：")
            if hint:
                groups["更多用法"].append(hint)
            source = source.replace("（快照", "  \n（快照", 1)
            notes.append(f"**数据来源**：{source}")
            continue
        usage, sep, detail = line.removeprefix("• ").partition(" —— ")
        if not sep or not usage.startswith("/"):
            if not intro and not line.startswith(("•", "/")):
                intro.append(f"# {line}")
            else:
                intro.append(line)
            continue
        # 双命令行的两份说明一一对应；格式不匹配时整行保留。
        usages, descriptions = usage.split(" ｜ "), detail.split(" / ")
        if len(usages) != len(descriptions):
            usages, descriptions = [usage], [detail]
        for syntax, description in zip(usages, descriptions, strict=True):
            purpose, _, example = description.partition("，例如 ")
            purpose, _, hint = purpose.partition("；")
            example, _, aliases = example.partition("（或 ")
            alias = f"　别名 {aliases.removesuffix('）')}" if aliases else ""
            card = [f"> **{purpose}**{alias}", f"> `{syntax}`"]
            if example:
                card.append(f"> 示例 `{example}`")
            if hint:
                card.append("> " + re.sub(r"(/\w+)", r"`\1`", hint))
            if "综合" in purpose or "现价和制作" in purpose:
                section = "综合查询"
            elif "配方" in purpose or "利润" in purpose:
                section = "制作与利润"
            elif any(word in purpose for word in ("现价", "比价", "走势")):
                section = "物价与走势"
            elif "捡漏" in purpose or "新鲜度" in purpose:
                section = "市场动态"
            else:
                section = "更多用法"
            groups[section].append("  \n".join(card))
    groups["市场写法"] = market
    groups["数据更新"] = notes
    blocks = intro
    number = 0
    for name, items in groups.items():
        if items:
            number += 1
            blocks.extend([f"## {number:02}  {name}", *items])
    return "\n\n".join(blocks)


def render_markdown(markdown: str) -> bytes:
    """排版成单张 PNG，失败由总控回退原文。

    Args:
        markdown: 要展示的 Markdown 正文，不解释为文件路径。
    Returns:
        内存 PNG 字节。
    Raises:
        ValueError: 空白、超限或布局溢出。
    """
    if len(markdown) > MAX_CHARS or not markdown.strip():
        raise ValueError("正文为空或过长")
    from markdown_it import MarkdownIt
    from PIL import Image, ImageDraw, ImageFont

    # 微软雅黑没有秒表字形，只在图片中用文字代替，回退文本不改。
    markdown = re.sub("⏱️?", "时间：", markdown)
    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(markdown)
    if (
        len(tokens) + sum(len(t.children or []) for t in tokens) > 3000
        or any(
            t.level > 12 or any(c.level > 12 for c in t.children or []) for t in tokens
        )
        or sum(t.type in ("td_open", "th_open") for t in tokens) > 360
    ):
        raise ValueError("排版过于复杂")
    fonts = {}

    def font(size, bold=False):
        if (size, bold) not in fonts:
            for name in [
                _WINDOWS / ("msyhbd.ttc" if bold else "msyh.ttc"),
                _WINDOWS / "NotoSansSC-VF.ttf",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/System/Library/Fonts/PingFang.ttc",
            ]:
                try:
                    if not Path(name).is_file():
                        continue
                    fonts[size, bold] = ImageFont.truetype(str(name), size)
                    break
                except OSError:
                    continue
            else:
                raise ValueError("未安装简中字体")
        return fonts[size, bold]

    # 先测量和记录绘制指令，限制最终画布后再分配像素。
    ops = []

    def box(x, y, w, h, radius, color, before=None):
        op = ("rounded_rectangle", ((x, y, x + w, y + h), radius, color), {})
        ops.insert(len(ops) if before is None else before, op)

    def text(x, y, value, face, color):
        left, top, right, bottom = face.getbbox(value, anchor="lm")
        if (
            x + left < 34
            or x + right > _WIDTH - 34
            or y + top < 30
            or bottom - top > face.size * 1.5
        ):
            raise ValueError("文字溢出")
        ops.append(("text", ((x, y), value, color, face), {"anchor": "lm"}))

    def dash(y, end=_RIGHT):
        for x in range(_LEFT, end - 10, 23):
            box(x, y, 11, 3, 1, _PINK)

    def star(x, y, r, color):
        ops.append(
            (
                "polygon",
                (
                    [
                        (x, y - r),
                        (x + r // 4, y - r // 4),
                        (x + r, y),
                        (x + r // 4, y + r // 4),
                        (x, y + r),
                        (x - r // 4, y + r // 4),
                        (x - r, y),
                        (x - r // 4, y - r // 4),
                    ],
                    color,
                ),
                {},
            )
        )

    def paragraph(
        parts, left, top, width, size=38, heading=False, align_right=False, header=False
    ):
        # 将同一行的字形合并绘制。按真实字体测宽，长英文也可分行。
        line_height = size * 3 // 2
        lines = [[]]
        used = 0
        for value, style in parts:
            code = style in ("code_inline", "command")
            face = font(
                size - 3 if style == "code_inline" else size,
                heading or header or style in ("strong", "command", "purpose"),
            )
            color = {
                "strong": _BOLD,
                "link": "#a21e59",
                "code_inline": _BOLD,
                "fence": "#f8f8f2",
                "command": "#174969",
                "purpose": "#413968",
                "muted": "#635f85",
            }.get(style, _BOLD if heading else _INK)
            if header:
                color = "#422442"
            while value:
                if value[0] == "\n":
                    lines.append([])
                    used = 0
                    value = value[1:]
                    continue
                chunk = value[:128].partition("\n")[0]
                pad = 10 if code else 0
                room = width - used - 2 * pad - 4
                count = len(chunk)
                if face.getlength(chunk) > room:
                    lo, hi = 0, count
                    while hi - lo > 1:
                        mid = (lo + hi) // 2
                        if face.getlength(chunk[:mid]) <= room:
                            lo = mid
                        else:
                            hi = mid
                    count = lo
                    if used and (code or count == 0):
                        lines.append([])
                        used = 0
                        continue
                    if not count:
                        raise ValueError("列宽不足")
                    if style != "fence" and count > 3:
                        # 优先按语义断行，避免中文句末标点独占下一行。
                        breaks = [
                            i + 1
                            for i, c in enumerate(chunk[:count])
                            if c in "，。！？；、" and i >= count // 2
                        ]
                        if breaks:
                            count = breaks[-1]
                        elif chunk[count] in "，。！？：、；）】…":
                            count -= 1
                        elif match := re.search(r"[a-zA-Z_]+$", chunk[:count]):
                            count = match.start() or count
                run = value[:count]
                length = round(face.getlength(run)) + pad * 2
                lines[-1].append((run, face, color, pad, length, style))
                used += length
                value = value[count:]
                if count < len(chunk):
                    lines.append([])
                    used = 0
                if (top + len(lines) * line_height) * _WIDTH > MAX_PIXELS:
                    raise ValueError("正文超高")
        for line in lines:
            x = left + width - sum(item[4] for item in line) if align_right else left
            for run, face, color, pad, length, style in line:
                if pad:
                    box(
                        x,
                        top + 4,
                        length,
                        line_height - 6,
                        10,
                        _SKY if style == "command" else "#fff0f8",
                    )
                if style == "link":
                    box(x, top + line_height - 3, length, 2, 1, _PINK)
                text(x + pad, top + line_height // 2, run, face, color)
                x += length
            top += line_height
        return top

    def spans(token):
        styles = []
        for child in token.children or []:
            if child.nesting == 1:
                styles.append(child.type.removesuffix("_open"))
            elif child.nesting == -1:
                styles.pop()
            elif child.type in ("softbreak", "hardbreak"):
                yield "\n", "text"
            elif child.type == "image":
                yield child.content or "[图片]", "text"
            else:
                yield (
                    child.content,
                    styles[-1] if styles and child.type == "text" else child.type,
                )

    y = 78
    counters = []
    quotes = []
    marker = ""
    row = 0
    for index, token in enumerate(tokens):
        if y * _WIDTH > MAX_PIXELS:
            raise ValueError("正文超高")
        left = _LEFT + len(counters) * 58 + len(quotes) * 24
        width = _RIGHT - left
        if token.type == "blockquote_open":
            quotes.append((left, y))
        elif token.type == "blockquote_close":
            x, start = quotes.pop()
            if y > start:
                box(x, start, 7, y - start - 6, 3, _SKY)
        elif token.type in ("ordered_list_open", "bullet_list_open"):
            counters.append(
                int(token.attrGet("start") or 1) if token.tag == "ol" else None
            )
        elif token.type in ("ordered_list_close", "bullet_list_close"):
            counters.pop()
        elif token.type == "list_item_open":
            marker = "•"
            if counters[-1] is not None:
                marker = f"{counters[-1]}."
                counters[-1] += 1
        elif token.type == "list_item_close":
            marker = ""
        elif token.type == "hr":
            dash(y + 10)
            y += 34
        elif token.type in ("code_block", "fence"):
            start = y
            before = len(ops)
            y = (
                paragraph(
                    [(token.content.removesuffix("\n").expandtabs(4), "fence")],
                    left + 22,
                    y + 18,
                    width - 44,
                    33,
                )
                + 18
            )
            box(left, start, width, y - start, 20, "#2b2b3c", before)
            y += 24
        elif token.type == "table_open":
            row = 0
        elif token.type == "table_close":
            y += 24
        elif token.type == "tr_open":
            cells = []
        elif token.type == "tr_close":
            if not cells or len(cells) > 8:
                raise ValueError("表格过宽")
            start = y
            before = len(ops)
            for col, (parts, right) in enumerate(cells):
                w = width // len(cells)
                bottom = paragraph(
                    parts,
                    left + col * w + 12,
                    start + 12,
                    w - 24,
                    32,
                    align_right=right,
                    header=row == 0,
                )
                y = max(y, bottom + 12)
            box(
                left,
                start,
                width,
                y - start - 2,
                6,
                (_PINK if not row else "#fdf2f8" if row % 2 else "#f9faff"),
                before,
            )
            row += 1
        if token.type != "inline":
            continue
        tag = tokens[index - 1].tag
        value = token.content
        if tag in ("th", "td"):
            cells.append(
                (
                    list(spans(token)),
                    tokens[index - 1].attrGet("style") == "text-align:right",
                )
            )
            continue
        if marker:
            text(left - 51, y + 28, marker, font(34, True), _TITLE)
            left += max(0, round(font(34, True).getlength(marker)) - 42)
            width = _RIGHT - left
            marker = ""
        if quotes and value.startswith("**") and "\n`/" in value:
            # 用标准引用表达一张指令卡，纯 Markdown 客户端也能保留层次。
            start = y
            before = len(ops)
            rows = [[]]
            for run, style in spans(token):
                if run == "\n":
                    rows.append([])
                elif len(rows) == 1:
                    rows[-1].append((run, "purpose" if style == "strong" else "muted"))
                elif len(rows) == 2 and style == "code_inline":
                    command = re.match(r"/\w+(?: [a-zA-Z_]+\b)?", run)
                    if command:
                        rows[-1].append((command[0], "command"))
                        if arguments := run[command.end() :].strip():
                            rows[-1].append(("  " + arguments, "text"))
                    else:
                        rows[-1].append((run, style))
                else:
                    rows[-1].append((run, style))
            y += 16
            for i, parts in enumerate(rows):
                y = paragraph(parts, left + 9, y, width - 38, 37 if i < 2 else 35) + 5
            box(left - 24, start, width + 24, y - start + 12, 24, "#fafbff", before)
            y += 30
            # 卡片已经带有底色，不再叠加普通引用的竖线。
            quotes[-1] = (left - 24, y)
            continue
        if (
            tag == "h1"
            and left == _LEFT
            and len(token.children) == 1
            and token.children[0].type == "text"
            and token.children[0].content == value
            and font(55, True).getlength(value) < 740
        ):
            face = (
                font(62, True)
                if font(62, True).getlength(value) < 740
                else font(55, True)
            )
            x = round((_WIDTH - face.getlength(value)) / 2)
            text(x, y + 43, value, face, _TITLE)
            for sign in (-1, 1):
                sx = 540 + sign * (590 - x)
                star(sx, y + 43, 21, _PINK)
                star(sx + sign * 26, y + 21, 12, "#51c9ec")
            dash(y + 114)
            y += 128
            continue
        if tag == "h2" and left == _LEFT:
            if section := re.fullmatch(r"(\d\d)  (.+)", value):
                y += 20
                box(left, y + 3, 83, 58, 20, _PINK)
                text(left + 18, y + 30, section[1], font(36, True), "#502547")
                y = (
                    paragraph(
                        [(section[2], "text")], left + 103, y, width - 103, 44, True
                    )
                    + 20
                )
                continue
            if badge := re.fullmatch(r"`(默认市场)` (.+)", value):
                y += 5
                y = (
                    paragraph(
                        [(badge[1], "command"), ("   " + badge[2], "purpose")],
                        left,
                        y,
                        width,
                        36,
                    )
                    + 16
                )
                continue
            cmd = re.fullmatch(r"`(/help [^`]+)` (.*)", value)
            if cmd:
                label, title = cmd.groups()
                face = font(36, True)
                w = round(face.getlength(label)) + 48
                if font(43, True).getlength(title) + w < 855:
                    y += 28
                    box(_LEFT, y + 9, 9, 46, 4, _PINK)
                    text(_LEFT + 27, y + 31, title, font(43, True), _BOLD)
                    box(_RIGHT - w, y, w, 65, 23, _SKY)
                    text(_RIGHT - w + 24, y + 30, label, face, "#235574")
                    y += 79
                    continue
        if tag.startswith("h"):
            size = {"h1": 54, "h2": 46}.get(tag, 41)
            y += 16
            box(left, y + 7, 9, size + 2, 4, _PINK)
            y = paragraph(spans(token), left + 26, y, width - 26, size, True) + 16
        else:
            y = paragraph(spans(token), left, y, width) + 17
    if not ops:
        raise ValueError("没有可显示的内容")
    y += 22
    dash(y, 593)
    text(104, y + 162, "Paper Gate", font(60, True), "#615d91")
    text(108, y + 239, "白纸  /  Paper-White", font(34), "#686889")
    box(109, y + 299, 122, 9, 4, _PINK)
    box(242, y + 299, 57, 9, 4, _SKY)
    star(542, y + 120, 26, _PINK)
    star(511, y + 88, 14, "#51c9ec")
    star(932, y + 40, 18, _PINK)
    height = y + 466
    if height * _WIDTH > MAX_PIXELS:
        raise ValueError("画布超限")
    canvas = Image.new("RGB", (_WIDTH, height), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((32, 32, 1048, height - 32), 44, outline="white", width=5)
    for method, args, kwargs in ops:
        getattr(draw, method)(*args, **kwargs)
    with Image.open(_OC) as source:
        oc = source.convert("RGBA")
        oc.thumbnail((426, 426), Image.Resampling.LANCZOS)
        canvas.paste(oc, (_WIDTH - 65 - oc.width, height - 57 - oc.height), oc)
    out = BytesIO()
    canvas.save(out, "PNG")
    return out.getvalue()
