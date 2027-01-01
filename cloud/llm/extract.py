"""LLM 输出提取器：代码块围栏剥离、SLIR 文本抽取、JSON 对象抽取。

规则（对应冻结规范 §2.1）：
* SLIR 文本生成用**普通文本**输出，LLM 常会套 ```slir / ``` 围栏，需要剥离；
* 空内容 / 全空白 / 只有解释文字没有 ``task`` 行 → 抛 :class:`LlmOutputError`
  （绝不把空串当合法代码）。
"""
from __future__ import annotations

import json
import re

from cloud.llm.http import LlmOutputError

_FENCE_RE = re.compile(r"```[ \t]*([A-Za-z0-9_+\-]*)[ \t]*\r?\n(.*?)```", re.S)


def strip_code_fences(text: str, *, prefer_langs: tuple[str, ...] = ("slir", "slirtext")) -> str:
    """剥掉 Markdown 代码围栏；优先取 slir 语言的块，没有则取第一个块。"""
    if not text:
        return ""
    blocks = _FENCE_RE.findall(text)
    if not blocks:
        return text
    for lang, body in blocks:
        if lang.strip().lower() in prefer_langs:
            return body
    return blocks[0][1]


def extract_slir_text(raw: str) -> str:
    """从 LLM 原始响应里抽出可编译的 SLIR 文本（纯文本 + 围栏剥离）。"""
    if not isinstance(raw, str):
        raise LlmOutputError("LLM 响应不是字符串，无法抽取 SLIR 文本")
    text = strip_code_fences(raw).strip()
    if not text:
        raise LlmOutputError("LLM 输出为空（或全为空白），拒绝把空内容当作 SLIR 程序")
    if not re.match(r"^\s*(#|//)?\s*task\s+[A-Za-z_]", text):
        m = re.search(r"(?m)^[ \t]*task[ \t]+[A-Za-z_][A-Za-z0-9_]*", text)
        if not m:
            # 没有 task 行（非法规格）：原样返回，让编译器给出精确中文错误定位
            stripped = text.strip("` \t\r\n")
            if not stripped:
                raise LlmOutputError("LLM 输出中既无 SLIR 代码块也无 task 行")
            return stripped
        text = text[m.start():]
    # 去掉常见的中文解释尾巴（只删明显非 SLIR 的行）
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("```", "说明：", "说明:", "以上", "解释：", "解释:")):
            break
        lines.append(line)
    result = "\n".join(lines).strip()
    if not result:
        raise LlmOutputError("剥离围栏后 SLIR 文本为空")
    return result


def extract_json_object(raw: str) -> dict:
    """从 LLM 响应中抽出第一个 JSON 对象（容忍围栏与前后解释文字）。"""
    if not isinstance(raw, str):
        raise LlmOutputError("LLM 响应不是字符串，无法抽取 JSON")
    text = raw.strip()
    if not text:
        raise LlmOutputError("LLM 输出为空，期望 JSON 对象")
    for lang, body in _FENCE_RE.findall(text):
        if lang.strip().lower() in ("json", "json5", ""):
            try:
                obj = json.loads(body.strip())
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # 扫描平衡花括号找出第一个完整 JSON 对象
    start = text.find("{")
    while start >= 0:
        depth = 0
        in_str = False
        escape = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    snippet = text[start: idx + 1]
                    try:
                        obj = json.loads(snippet)
                    except json.JSONDecodeError:
                        break
                    if isinstance(obj, dict):
                        return obj
                    break
        start = text.find("{", start + 1)
    raise LlmOutputError(f"LLM 输出中找不到合法 JSON 对象（前 200 字符：{text[:200]!r}）")


def extract_code_block(raw: str, langs: tuple[str, ...] = ("c", "cpp", "h")) -> str:
    """抽取 C 代码块（L0/L1 生成用）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise LlmOutputError("LLM 输出为空，期望 C 代码")
    blocks = _FENCE_RE.findall(raw)
    for lang, body in blocks:
        if lang.strip().lower() in langs:
            return body
    for lang, body in blocks:
        if lang.strip().lower() == "":
            return body
    if blocks:
        return blocks[0][1]
    return raw
