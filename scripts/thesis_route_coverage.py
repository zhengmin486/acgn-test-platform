"""毕设材料用：只读统计路由覆盖率，三种口径分层输出。

不写库、不跑测试、不起服务。复用 case_discovery.discover_routes() 的口径，
保证「冒烟候选」与平台 /testcases/generate 页面看到的是同一套算法。

三层口径：
  1. 全部路由       —— app.routes 摊平去重后的总数（对应材料里的 165）；
  2. 冒烟候选       —— discover_routes() 返回，只读 + 无路径参数 + 非黑名单；
  3. 已覆盖用例     —— 库里 source='auto' 且命中候选的用例（按 method+path）。

「路由覆盖率」默认 = 已覆盖 / 冒烟候选，也给出 已覆盖 / 全部路由 供对照。
分母必须写清属于哪一层，不能拿 165 当冒烟数。

用法：
    python scripts/thesis_route_coverage.py              # 输出 markdown 表
    python scripts/thesis_route_coverage.py --json        # 机器可读
    python scripts/thesis_route_coverage.py --out PATH     # 写到文件
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def collect() -> dict:
    from app import case_discovery, crud
    from app.database import SessionLocal

    # 1) 全部路由（摊平 + 按 method+path 去重），口径与 discover_routes 的候选集一致
    all_routes: set[tuple[str, str]] = set()
    for route in case_discovery._all_routes():
        methods = [m for m in getattr(route, "methods", ()) if m in case_discovery.SAFE_METHODS]
        if not methods:
            # 非只读方法也要计入「全部路由」总数，只是候选集不收
            methods = [m for m in getattr(route, "methods", ()) if m != "HEAD"]
        method = "GET" if "GET" in methods else (methods[0] if methods else "")
        path = getattr(route, "path", "")
        if method:
            all_routes.add((method, path))

    # 2) 冒烟候选（平台现成口径）
    candidates = case_discovery.discover_routes()
    candidate_keys = {(i["method"], i["path"]) for i in candidates}

    # 3) 已覆盖用例：只读库，source=auto、启用
    db = SessionLocal()
    try:
        cases = crud.list_cases(db)
    finally:
        db.close()
    auto_keys = {(c.method.upper(), c.path) for c in cases
                 if c.source == "auto" and c.enabled}
    covered = candidate_keys & auto_keys
    uncovered = sorted(candidate_keys - auto_keys)

    total_all = len(all_routes)
    total_cand = len(candidate_keys)
    n_covered = len(covered)
    return {
        "total_routes": total_all,
        "smoke_candidates": total_cand,
        "covered": n_covered,
        "uncovered": [f"{m} {p}" for m, p in uncovered],
        "rate_of_candidates": round(n_covered / total_cand * 100, 1) if total_cand else None,
        "rate_of_all": round(n_covered / total_all * 100, 1) if total_all else None,
        "total_cases_all": len(cases),
        "auto_enabled_cases": len(auto_keys),
    }


def markdown(r: dict) -> str:
    lines = [
        "| 指标 | 数值 | 口径 |",
        "|---|---|---|",
        f"| 全部路由 | {r['total_routes']} | app.routes 摊平去重，含写接口；描述系统规模 |",
        f"| 冒烟候选 | {r['smoke_candidates']} | discover_routes()：只读 + 无路径参数 + 非黑名单 |",
        f"| 已覆盖用例 | {r['covered']} | source=auto 且启用，命中冒烟候选 |",
        f"| **覆盖率（对冒烟候选）** | **{r['rate_of_candidates']}%** | 已覆盖 / 冒烟候选 ← 论文用这个 |",
        f"| 覆盖率（对全部路由） | {r['rate_of_all']}% | 已覆盖 / 全部路由，仅对照，写接口本就不覆盖 |",
        "",
        f"库内用例总数 {r['total_cases_all']}，其中启用 auto {r['auto_enabled_cases']}。",
        "",
    ]
    if r["uncovered"]:
        lines += ["未覆盖的冒烟候选：", ""]
        lines += [f"- `{u}`" for u in r["uncovered"]]
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读统计路由覆盖率（毕设材料用）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--out", default=None, metavar="PATH", help="写出到文件")
    args = parser.parse_args(argv)

    result = collect()
    text = json.dumps(result, ensure_ascii=False, indent=2) if args.json else markdown(result)
    if args.out:
        out = Path(args.out)
        if not out.is_absolute():
            out = ROOT / out
        out.write_text(text, encoding="utf-8")
        print(f"已写入 {out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
