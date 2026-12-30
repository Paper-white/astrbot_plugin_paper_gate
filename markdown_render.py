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
        保持原顺序的 Markdown，不自行查询或补全模块信息。
    """
    lines = text.splitlines()
    if not lines:
        return text
    blocks = [f"# {lines[0]}"]
    for line in lines[1:]:
        command, sep, content = line.partition("  ")
        title, colon, summary = content.partition("：")
        if sep and colon and command.startswith("/help "):
            blocks.append(f"## `{command}` {title}：\n\n{summary}")
        else:
            blocks.append(re.sub(r"^(/[^\s`]+)", r"`\1`", line))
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
            code = style == "code_inline"
            face = font(
                size - 3 if code else size, heading or header or style == "strong"
            )
            color = {
                "strong": _BOLD,
                "link": "#a21e59",
                "code_inline": _BOLD,
                "fence": "#f8f8f2",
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
                    box(x, top + 4, length, line_height - 6, 10, "#fff0f8")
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
        if (
            tag == "h1"
            and left == _LEFT
            and len(token.children) == 1
            and token.children[0].type == "text"
            and token.children[0].content == value
            and font(62, True).getlength(value) < 740
        ):
            face = font(62, True)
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
