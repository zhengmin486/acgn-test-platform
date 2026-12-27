"""news_daily.py 的本地翻译后端（短命容器 + 分级路由）。

实现与 app/news_llm.translate_texts 相同的签名 ``translate(list[str]) -> list[str] | None``，
供 run_import_daily(translate=...) 注入。策略：

1. 主路径走本地 CT2 int8 短命容器（零按量费用、断网、512m 硬限额）；
2. 本地失败/超时的条目，若配置了云端 Key（NEWS_LLM_*），按需补翻（分级路由）；
3. 避开每日 05:55-06:30 的 hbrclient 备份窗口，窗口内不拉容器；
4. 整批失败且无云端兜底时返回 None，由 news_daily 按日文原文入库。

模块放在 scripts/translator 下，通过 sys.path 挂入项目根目录后导入 app.*。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_RUN_BATCH_HERE = HERE / "run_batch.sh"
# 服务器部署目录与仓库代码目录可能不同，缺脚本时回退到部署目录
RUN_BATCH = _RUN_BATCH_HERE if _RUN_BATCH_HERE.is_file() else Path("/opt/acgn-translate/app/run_batch.sh")
IMAGE = "acgn-ja-zh-ct2:int8"
MODEL_DIR = Path(os.environ.get("CT2_MODEL_DIR", "/opt/acgn-translate/model"))
TERMS_PATH = Path(os.environ.get("CT2_TERMS_PATH", "/opt/acgn-translate/work/terms.json"))
TIMEOUT = int(os.environ.get("CT2_TIMEOUT", "600"))

# 避开 hbrclient 每日 05:59 备份及其前后余量
_BACKUP_WINDOW_START = (5, 55)
_BACKUP_WINDOW_END = (6, 30)


def in_backup_window(now: datetime | None = None) -> bool:
    now = now or datetime.now()
    t = (now.hour, now.minute)
    return _BACKUP_WINDOW_START <= t <= _BACKUP_WINDOW_END


def local_available() -> bool:
    if not (MODEL_DIR / "model.bin").is_file():
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", IMAGE],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return probe.returncode == 0


def _translate_local(texts: list[str]) -> list[str] | None:
    if not texts:
        return []
    work = Path(tempfile.mkdtemp(prefix="acgn-ja-zh-", dir="/tmp"))
    try:
        (work / "in.jsonl").write_text(
            "\n".join(json.dumps({"id": i, "text": t}, ensure_ascii=False) for i, t in enumerate(texts))
            + "\n",
            encoding="utf-8",
        )
        if TERMS_PATH.is_file():
            shutil.copyfile(TERMS_PATH, work / "terms.json")
        cmd = ["bash", str(RUN_BATCH), str(work), "1"]
        if shutil.which("timeout"):
            cmd = ["timeout", str(TIMEOUT)] + cmd
        subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT + 30, check=False)
        out = work / "out.jsonl"
        if not out.is_file():
            return None
        recs = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
        if len(recs) != len(texts):
            return None
        recs.sort(key=lambda r: r["id"])
        return [r["translation"] if r.get("ok") else "" for r in recs]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def translate_texts(texts: list[str], *, allow_cloud_fallback: bool = True) -> list[str] | None:
    """本地优先，失败条目按需分级路由到云端 API；整批失败返回 None。"""
    from app import news_llm

    items = [t or "" for t in texts]
    if not items:
        return []

    result: list[str] | None = None
    if local_available() and not in_backup_window():
        result = _translate_local(items)

    if result is None:
        # 本地完全不可用 -> 全量交给云端（若有）
        if allow_cloud_fallback and news_llm.translate_available():
            return news_llm.translate_texts(items)
        return None

    # 只把本地失败的条目交给云端补翻
    if allow_cloud_fallback and news_llm.translate_available():
        failed_idx = [i for i, val in enumerate(result) if not val]
        if failed_idx:
            patched = news_llm.translate_texts([items[i] for i in failed_idx])
            if patched and len(patched) == len(failed_idx):
                for i, val in zip(failed_idx, patched):
                    result[i] = val

    # 仍失败的条目回退日文原文，保证等长且可用
    return [result[i] or items[i] for i in range(len(items))]


def translate_available() -> bool:
    return local_available() or _cloud_ready()


def _cloud_ready() -> bool:
    from app import news_llm
    return news_llm.translate_available()
