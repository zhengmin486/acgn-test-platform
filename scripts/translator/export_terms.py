"""从主库只读导出 ACG 术语表（日文原名 -> 中文通行译名）。

数据源：contents.title_original / aliases 与 contents.title 的对应关系，
以及 optionally 手动补充的 JSON。输出供翻译容器做占位符保护。

只取「日文原名与中文译名确实不同」的条目，过滤掉纯数字/过短/同形异码的噪声，
避免把大量无效映射塞进占位符流程拖慢分词。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

_KANA = re.compile(r"[ぁ-んァ-ヶー]")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def is_japanese(text: str) -> bool:
    return bool(_KANA.search(text))


def is_chinese_name(text: str) -> bool:
    return bool(_CJK.search(text))


def export(db_path: str, out_path: str, limit: int = 20000) -> dict:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    pairs: dict[str, str] = {}
    rows = con.execute(
        "SELECT title_original, title, aliases FROM contents "
        "WHERE title_original IS NOT NULL AND title_original != '' "
        "AND title IS NOT NULL AND title != ''"
    )
    for original, title, aliases in rows:
        original = str(original or "").strip()
        title = str(title or "").strip()
        if not (2 <= len(original) <= 60) or not (2 <= len(title) <= 60):
            continue
        if original == title:
            continue
        # 日文原名含假名，中文译名以汉字为主（排除原名本身就是中文的情况）
        if is_japanese(original) and is_chinese_name(title):
            pairs[original] = title
        # aliases 里也常有日文别名 -> 同一中文名
        if aliases:
            try:
                extra = json.loads(aliases) if isinstance(aliases, str) else aliases
            except (ValueError, TypeError):
                extra = []
            for alias in extra or []:
                alias = str(alias or "").strip()
                if 2 <= len(alias) <= 60 and is_japanese(alias) and alias != title:
                    pairs.setdefault(alias, title)
        if len(pairs) >= limit:
            break
    con.close()

    terms = [[k, v] for k, v in pairs.items()]
    Path(out_path).write_text(
        json.dumps({"terms": terms}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return {"count": len(terms), "out": out_path}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/acgn-test-platform/local_dev.db")
    ap.add_argument("--out", default="/opt/acgn-translate/work/terms.json")
    ap.add_argument("--limit", type=int, default=20000)
    args = ap.parse_args()
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    print(json.dumps(export(args.db, args.out, args.limit), ensure_ascii=False))


if __name__ == "__main__":
    main()
