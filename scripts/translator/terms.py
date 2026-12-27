"""ACG 术语保护：翻译前把日文专名换成占位符，译后还原成通行中文译名。

词表来自主库 contents.title_original -> contents.title（bangumi 原名/中文名），
以及可选的手动补充表。目标是压低「葬送のフリーレン -> 葬送的弗里伦」这类
专名直译翻车率，同时不把中文喂给只认日文的 opus-mt 模型。

占位符用纯 ASCII 字母数字（MT 模型对这类 token 的保留率远高于生僻符号），
形如 ``ZT0Z``；同一条文本里命中多个术语时编号互不冲突。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# 占位符格式：纯大写字母+数字，避免被 SentencePiece 拆散或被模型改写
_PLACEHOLDER = "ZT{n}Z"
_PLACEHOLDER_RE = re.compile(r"ZT(\d+)Z")


def load_terms(path: str | Path | None) -> list[tuple[str, str]]:
    """加载术语表 JSON，返回按日文长度降序的 (ja, zh) 列表。

    文件格式：{"terms": [["日文原名", "中文译名"], ...]} 或直接为二维数组。
    """
    if not path:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    pairs = raw.get("terms", raw) if isinstance(raw, dict) else raw
    cleaned: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in pairs or []:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        ja, zh = str(item[0] or "").strip(), str(item[1] or "").strip()
        if len(ja) < 2 or not zh or ja == zh or ja in seen:
            continue
        seen.add(ja)
        cleaned.append((ja, zh))
    # 长名优先，避免「魔法少女」抢先命中「魔法少女まどか☆マギカ」
    cleaned.sort(key=lambda x: -len(x[0]))
    return cleaned


class TermProtector:
    def __init__(self, terms: list[tuple[str, str]]):
        self.terms = terms
        self._compiled = [(re.compile(re.escape(ja)), zh) for ja, zh in terms]

    def protect(self, text: str) -> tuple[str, dict[str, str]]:
        """把命中的日文术语替换为占位符，返回 (处理后文本, {占位符: 中文译名})。"""
        slots: dict[str, str] = {}
        out = text
        for pattern, zh in self._compiled:
            def _sub(m: re.Match, _zh: str = zh) -> str:
                # 同一个词在同一句里可能多次出现，复用同一占位符
                for existing, target in slots.items():
                    if target == _zh:
                        return existing
                key = _PLACEHOLDER.format(n=len(slots))
                slots[key] = _zh
                return key
            out = pattern.sub(_sub, out)
        return out, slots

    def restore(self, text: str, slots: dict[str, str]) -> str:
        """把译文里的占位符还原为中文通行译名。"""
        if not slots:
            return text

        def _sub(m: re.Match) -> str:
            key = f"ZT{m.group(1)}Z"
            return slots.get(key, m.group(0))

        return _PLACEHOLDER_RE.sub(_sub, text)
