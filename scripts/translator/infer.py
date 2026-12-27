"""容器内翻译入口：JSONL in -> JSONL out，纯离线、零常驻。

由 run_batch.sh 以短命容器拉起：
    docker run --rm --memory=512m --memory-swap=512m --cpus=1.0 --network=none \
      -v <model>:/model:ro -v <work>:/work:rw \
      acgn-ja-zh-ct2:int8

输入 /work/in.jsonl：每行 {"id": ..., "text": "日文"}
输出 /work/out.jsonl：每行 {"id": ..., "text": 原文, "translation": 译文, "ok": bool, "ms": float}
指标 /work/metrics.json：冷启动加载耗时、逐条延迟、峰值 RSS 等

任何单条异常都回退日文原文（ok=false），整批非零退出由宿主机侧兜底回退。
"""

from __future__ import annotations

import json
import os
import resource
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import ctranslate2
import sentencepiece as spm
from terms import TermProtector, load_terms

MODEL_DIR = os.environ.get("CT2_MODEL_DIR", "/model")
WORK_DIR = os.environ.get("CT2_WORK_DIR", "/work")
CONCURRENCY = max(1, int(os.environ.get("CT2_CONCURRENCY", "1")))
BEAM_SIZE = max(1, int(os.environ.get("CT2_BEAM_SIZE", "2")))
MAX_DECODING_LEN = int(os.environ.get("CT2_MAX_DECODING_LEN", "256"))
TERMS_PATH = os.environ.get("CT2_TERMS_PATH", "/work/terms.json")


def peak_rss_mb() -> float:
    # Linux 上 ru_maxrss 单位为 KiB
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def cgroup_peak_mb() -> float | None:
    for p in (
        "/sys/fs/cgroup/memory.peak",
        "/sys/fs/cgroup/memory.max_usage_in_bytes",
    ):
        try:
            return round(int(Path(p).read_text().strip()) / 1024 / 1024, 1)
        except (OSError, ValueError):
            continue
    return None


def main() -> int:
    work = Path(WORK_DIR)
    in_path = work / "in.jsonl"
    out_path = work / "out.jsonl"
    metrics_path = work / "metrics.json"

    rows = []
    with in_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    protector = TermProtector(load_terms(TERMS_PATH))

    t_load = time.perf_counter()
    translator = ctranslate2.Translator(
        MODEL_DIR,
        device="cpu",
        compute_type="int8",
        inter_threads=CONCURRENCY,
        intra_threads=1,
    )
    sp_src = spm.SentencePieceProcessor(model_file=f"{MODEL_DIR}/source.spm")
    sp_tgt = spm.SentencePieceProcessor(model_file=f"{MODEL_DIR}/target.spm")
    load_s = round(time.perf_counter() - t_load, 3)

    def translate_one(row: dict) -> dict:
        rid = row.get("id")
        text = str(row.get("text") or "")
        t0 = time.perf_counter()
        translation, ok = text, False
        try:
            if text.strip():
                protected, slots = protector.protect(text)
                src_tokens = sp_src.encode(protected, out_type=str) + ["</s>"]
                res = translator.translate_batch(
                    [src_tokens],
                    beam_size=BEAM_SIZE,
                    max_decoding_length=MAX_DECODING_LEN,
                )
                decoded = sp_tgt.decode(res[0].hypotheses[0]).replace("▁", " ").strip()
                translation = protector.restore(decoded, slots) or text
                ok = True
        except Exception as exc:  # noqa: BLE001  单条失败回退原文，不让整批崩掉
            print(f"translate failed id={rid}: {exc}", file=sys.stderr, flush=True)
            translation, ok = text, False
        return {
            "id": rid,
            "text": text,
            "translation": translation,
            "ok": ok,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    latencies: list[float] = []
    ok_count = 0
    t_total = time.perf_counter()

    # CONCURRENCY=1 顺序执行；>1 时用线程池并发，Translator 内部按 inter_threads 调度
    if CONCURRENCY == 1:
        ordered = [translate_one(row) for row in rows]
    else:
        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            ordered = list(pool.map(translate_one, rows))

    with out_path.open("w", encoding="utf-8") as fout:
        for rec in ordered:
            latencies.append(rec["ms"])
            ok_count += int(rec["ok"])
            fout.write(json.dumps(rec, ensure_ascii=False) + "\n")

    total_s = round(time.perf_counter() - t_total, 3)
    sorted_ms = sorted(latencies)

    def pct(p: float) -> float:
        if not sorted_ms:
            return 0.0
        idx = min(len(sorted_ms) - 1, round((len(sorted_ms) - 1) * p))
        return sorted_ms[idx]

    metrics = {
        "count": len(rows),
        "ok": ok_count,
        "failed": len(rows) - ok_count,
        "concurrency": CONCURRENCY,
        "beam_size": BEAM_SIZE,
        "load_s": load_s,
        "total_s": total_s,
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "peak_rss_mb": peak_rss_mb(),
        "cgroup_peak_mb": cgroup_peak_mb(),
    }
    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(metrics, ensure_ascii=False), flush=True)
    return 0 if ok_count > 0 or not rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
