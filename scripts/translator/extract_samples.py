"""从主库 articles 抽 30 条真实日文稿件用于压测与质量抽检。

15 条短标题 + 15 条长摘要，优先取 region='日本' 且标题/摘要仍含假名的
日文原文（未被 LLM 翻译覆盖的条目），按 id 稳定抽样，保证可复现。
输出 samples.jsonl：每行 {"id": ..., "kind": "title"|"summary", "text": ...}。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

_KANA = re.compile(r"[ぁ-んァ-ヶ]")


def extract(db_path: str, out_path: str, n_each: int = 15) -> dict:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT id, title, summary FROM articles "
        "WHERE region='日本' ORDER BY id"
    ).fetchall()
    con.close()

    short, long = [], []
    for aid, title, summary in rows:
        title = str(title or "").strip()
        summary = str(summary or "").strip()
        # 挑仍然保留日文假名的原文条目
        if title and _KANA.search(title) and len(title) <= 60 and len(short) < n_each * 3:
            short.append({"id": f"t-{aid}", "kind": "title", "text": title})
        if summary and _KANA.search(summary) and len(summary) >= 60 and len(long) < n_each * 3:
            long.append({"id": f"s-{aid}", "kind": "summary", "text": summary})

    # 均匀取前 n_each 条（按 id 已排序，稳定可复现）
    step_s = max(1, len(short) // n_each) if len(short) > n_each else 1
    step_l = max(1, len(long) // n_each) if len(long) > n_each else 1
    chosen = short[::step_s][:n_each] + long[::step_l][:n_each]

    Path(out_path).write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in chosen) + "\n",
        encoding="utf-8",
    )
    return {
        "total": len(chosen),
        "title": sum(1 for s in chosen if s["kind"] == "title"),
        "summary": sum(1 for s in chosen if s["kind"] == "summary"),
        "pool_short": len(short),
        "pool_long": len(long),
        "out": out_path,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/acgn-test-platform/local_dev.db")
    ap.add_argument("--out", default="/opt/acgn-translate/work/samples.jsonl")
    ap.add_argument("--n-each", type=int, default=15)
    args = ap.parse_args()
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    print(json.dumps(extract(args.db, args.out, args.n_each), ensure_ascii=False))


if __name__ == "__main__":
    main()
