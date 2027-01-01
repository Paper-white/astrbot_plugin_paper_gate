"""把固定命令的纯文本回复排成卡片正文，不参与投递决策。"""

from __future__ import annotations

import re

_COMMAND = re.compile(r"(?<![\w/:])(/[\w-]+(?:\|[\w-]+)*(?: [a-zA-Z][\w|-]*)?)")
_METRIC = re.compile(r"([\u4e00-\u9fff]+) (\d+|未知)")


def _literal(text: str) -> str:
    # 输入不是 Markdown。连实体、自动链接、引用定义和行首列表符也要按原字展示。
    escaped = re.sub(r"([\\`*\[\]<>#|~&!+]|(?<!\w)_|_(?!\w)|^-)", r"\\\1", text)
    return re.sub(r"^(\d{1,9})([.)])(?=\s|$)", r"\1\\\2", escaped)


def _inline(text: str) -> str:
    # 只有限定字符集的命令名能进入反引号，参数不能自行闭合代码跨度。
    return "".join(
        f"`{part}`" if i % 2 else _literal(part)
        for i, part in enumerate(_COMMAND.split(text))
    )


def format_command_markdown(text: str, *, title: str = "") -> str:
    """保留原字段、顺序和数字，仅为明确的文本结构添加排版。

    Args:
        text: 命令生成的原文，包括可能来自用户的字段。
        title: 调用方指定的卡片标题，可省略。

    Returns:
        供本地渲染器使用的 Markdown；空白回复不生成标题卡。
    """
    if not text.strip():
        return ""
    heading = " ".join(title.splitlines()).strip()
    blocks = [f"# {_literal(heading)}"] if heading else []
    echo = text.startswith("[gate_echo] ")
    code = []
    for raw in [*text.splitlines(), ""]:
        if not echo and raw.startswith(("    ", "\t")):
            # 使用缩进代码块，不允许代码内容中的围栏提前结束代码块。
            code.append(raw.expandtabs(4))
            continue
        if code:
            blocks.append("\n".join(code))
            code.clear()
        line = raw.strip()
        if not line:
            continue
        if echo:
            blocks.append(_literal(line))
            continue
        if line.startswith("【") and line.endswith("】"):
            level = "##" if blocks else "#"
            blocks.append(f"{level} {_literal(line[1:-1])}")
            continue

        # 统计只对整行均为明确数值对的结构建表；不拆分自由文本或含 | 的参数。
        fields = line.split("，")
        metrics = [_METRIC.fullmatch(field) for field in fields]
        if 3 <= len(metrics) <= 4 and all(metrics):
            labels, values = zip(*(m.groups() for m in metrics if m), strict=True)
            blocks.append(
                "\n".join(
                    "| " + " | ".join(row) + " |"
                    for row in (labels, ["---:"] * len(labels), values)
                )
            )
        elif match := re.fullmatch(
            r"Token 总计 (\d+|未知)，已上报 (\d+|未知) 次", line
        ):
            total, reported = match.groups()
            blocks.append(f"> **Token 总计** `{total}`，已上报 **{reported}** 次")
        elif line.endswith("："):
            blocks.append(f"### {_literal(line)}")
        elif match := re.fullmatch(r"([^：，。]+)：(.+)", line):
            label, value = match.groups()
            blocks.append(f"**{_literal(label)}：** {_inline(value)}")
        elif line.startswith(("- ", "• ")):
            blocks.append(f"- {_inline(line[2:])}")
        else:
            blocks.append(_inline(line))
    return "\n\n".join(blocks)
