"""响应体断言：在状态码判定通过之后，校验响应的结构或内容。

设计约束：
- 断言是**可选增强**：assert_field 为空的用例完全走原有状态码口径，历史行为不变；
- 只读响应体、不改任何数据；取不到字段或类型对不上一律记失败，绝不误判为通过；
- 路径用点分表达，字典按键、列表按数字下标，例如 ``items.0.id`` / ``data.user.username``；
- 结果返回 ``(passed, reason, excerpt)``，错误文本前缀由调用方（runner）统一加上，
  避免本模块与 runner / analysis 之间的循环导入。
"""

from __future__ import annotations

import json
from typing import Any

# 断言操作符白名单与展示标签；表单与 API 共用。
ASSERT_OPS: dict[str, str] = {
    "exists": "字段存在",
    "not_empty": "非空",
    "equals": "等于",
    "contains": "包含",
    "gte": "大于等于",
}

_MISSING = object()
_EXCERPT_MAX = 160


def normalize_assertion(
    field: str | None, op: str | None, value: str | None
) -> tuple[str | None, str | None, str | None, str | None]:
    """清洗并校验断言三元组，返回 ``(field, op, value, error)``。

    三者全空表示不启用断言（error 为 None）；只填了一部分或不合法的操作符则报错。
    """
    f = (field or "").strip() or None
    o = (op or "").strip().lower() or None
    v = value if value is not None else None
    if not f and not o and not (v and v.strip()):
        return None, None, None, None
    if o not in ASSERT_OPS:
        return None, None, None, f"不支持的断言操作符：{o or '(空)'}"
    # 全文包含（HTML / 纯文本）：不填字段，只填「包含」与比较文本。
    if not f:
        if o == "contains" and v and str(v).strip():
            return None, o, (v.strip() if isinstance(v, str) else v), None
        return None, None, None, "断言字段不能为空（HTML 全文包含请选「包含」并填文本）"
    if o in ("equals", "contains", "gte") and (v is None or not str(v).strip()):
        return None, None, None, f"操作符「{ASSERT_OPS[o]}」需要填写比较值"
    return f, o, (v.strip() if isinstance(v, str) else v), None


def _lookup(data: Any, path: str) -> Any:
    """按点分路径取值；任一段取不到返回 _MISSING。"""
    current = data
    for part in path.split("."):
        part = part.strip()
        if not part:
            return _MISSING
        if isinstance(current, dict):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, (list, tuple)):
            if not part.isdigit():
                return _MISSING
            idx = int(part)
            if idx >= len(current):
                return _MISSING
            current = current[idx]
        else:
            return _MISSING
    return current


def _excerpt(value: Any) -> str:
    """把实际值压成一小段可读文本，供 error 与 response_excerpt 复用。"""
    if value is _MISSING:
        return "<字段不存在>"
    try:
        text = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, default=str
        )
    except (TypeError, ValueError):
        text = repr(value)
    return text[:_EXCERPT_MAX]


def _coerce(expected: str, actual: Any) -> Any:
    """把字符串形式的期望值转成 actual 的语义类型；转换不了原样返回字符串。"""
    if isinstance(actual, bool):
        low = expected.strip().lower()
        if low in ("true", "1", "yes", "是"):
            return True
        if low in ("false", "0", "no", "否"):
            return False
        return expected
    if isinstance(actual, int):
        try:
            return int(expected.strip())
        except ValueError:
            return expected
    if isinstance(actual, float):
        try:
            return float(expected.strip())
        except ValueError:
            return expected
    if actual is None:
        low = expected.strip().lower()
        if low in ("null", "none", "空"):
            return None
    return expected


def evaluate(
    body: str | bytes | None,
    field: str | None,
    op: str,
    value: str | None,
    *,
    content_type: str = "",
) -> tuple[bool, str | None, str]:
    """对一次响应执行断言，返回 ``(passed, reason, excerpt)``。

    - field 为空时只支持 ``contains``：对原始响应做全文包含校验（适合 HTML 页面）；
    - 有 field 时优先按 JSON 解析响应体，按点分路径取值；
    - ``exists`` / ``not_empty`` / ``equals`` / ``gte`` 在 JSON 上语义最明确。
    """
    raw = body.decode("utf-8", "ignore") if isinstance(body, bytes) else (body or "")
    data: Any = _MISSING
    is_json = False
    if raw.strip():
        try:
            data = json.loads(raw)
            is_json = True
        except (ValueError, TypeError):
            pass

    if not field and op == "contains":
        needle = str(value or "")
        ok = needle in raw
        return ok, (None if ok else f"响应文本不包含 {needle!r}"), _excerpt(raw[:_EXCERPT_MAX])

    actual = _lookup(data, field or "") if is_json else _MISSING
    excerpt = _excerpt(actual)

    if op == "exists":
        ok = actual is not _MISSING and actual is not None
        return ok, (None if ok else f"字段 {field} 不存在或为空"), excerpt

    if op == "not_empty":
        if actual is _MISSING:
            return False, f"字段 {field} 不存在", excerpt
        if actual is None or actual == "" or actual == [] or actual == {}:
            return False, f"字段 {field} 为空", excerpt
        return True, None, excerpt

    if op == "contains":
        if not is_json:
            needle = str(value or "")
            ok = needle in raw
            return ok, (None if ok else f"响应文本不包含 {needle!r}"), _excerpt(raw[:_EXCERPT_MAX])
        if actual is _MISSING:
            return False, f"字段 {field} 不存在", excerpt
        expected = str(value or "")
        if isinstance(actual, (str, list, tuple, dict)):
            ok = expected in actual
        else:
            ok = expected in str(actual)
        return ok, (None if ok else f"字段 {field} 不包含 {expected!r}"), excerpt

    if op == "equals":
        if not is_json or actual is _MISSING:
            return False, f"字段 {field} 不存在（JSON 响应才能做等值断言）", excerpt
        expected = _coerce(str(value or ""), actual)
        ok = expected == actual
        return ok, (None if ok else f"字段 {field} 期望 {expected!r}，实际 {actual!r}"), excerpt

    if op == "gte":
        if not is_json or actual is _MISSING:
            return False, f"字段 {field} 不存在", excerpt
        try:
            threshold = float(str(value or ""))
            actual_num = float(actual) if not isinstance(actual, bool) else float(int(actual))
        except (TypeError, ValueError):
            return False, f"字段 {field} 或比较值不是数字", excerpt
        ok = actual_num >= threshold
        return ok, (None if ok else f"字段 {field} 期望 >= {threshold}，实际 {actual_num}"), excerpt

    return False, f"不支持的断言操作符：{op}", excerpt
