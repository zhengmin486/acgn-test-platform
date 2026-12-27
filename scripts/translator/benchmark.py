"""异步压测脚本：对短命翻译容器按并发 1/2/4 压测并汇总指标。

按议题 #6 定案口径：
- 样本 30 条真实日文 ACG 稿件（15 短标题 + 15 长摘要）；
- 并发重点 1 / 2，4 仅作 512m 硬限额与不拖垮主站的负向边界观察；
- 采集冷启动模型加载耗时、P50/P95 单条延迟、峰值 RSS、吞吐（req/s）。

每个并发档起一个短命容器（--memory=512m --memory-swap=512m --cpus=1.0 --network=none），
通过 CT2_CONCURRENCY 控制容器内线程池并发度；单份模型内存，避免多容器叠加撑爆 2C2G。
asyncio 负责并行编排多个档位的容器，与定案的异步压测口径一致。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import time
from pathlib import Path

RUN_BATCH = Path(__file__).with_name("run_batch.sh")
WORK_ROOT = Path("/opt/acgn-translate/bench")


async def run_one_level(samples: list[dict], work: Path, concurrency: int) -> dict:
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    (work / "in.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in samples) + "\n",
        encoding="utf-8",
    )
    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        "bash", str(RUN_BATCH), str(work), str(concurrency),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    wall = round(time.perf_counter() - t0, 3)
    mpath = work / "metrics.json"
    metrics = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
    latencies: list[float] = []
    out_file = work / "out.jsonl"
    if out_file.exists():
        for line in out_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                latencies.append(float(json.loads(line).get("ms", 0)))
    latencies.sort()

    def pct(p: float) -> float:
        if not latencies:
            return 0.0
        return latencies[min(len(latencies) - 1, round((len(latencies) - 1) * p))]

    return {
        "concurrency": concurrency,
        "samples": len(samples),
        "ok": metrics.get("ok", 0),
        "failed": metrics.get("failed", len(samples)),
        "wall_s": wall,
        "req_per_s": round(len(samples) / wall, 2) if wall > 0 else 0,
        "cold_load_s": metrics.get("load_s", 0),
        "inference_s": metrics.get("total_s", 0),
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "peak_rss_mb": metrics.get("peak_rss_mb", 0),
        "cgroup_peak_mb": metrics.get("cgroup_peak_mb", 0),
        "stderr": stderr.decode("utf-8", "replace")[-400:],
    }


async def benchmark(samples: list[dict], concurrencies: list[int], *, serial: bool = True) -> dict:
    """默认串行跑各档（并发档会占满 1 核，并行跑会互相干扰测量）。"""
    levels: list[dict] = []
    if serial:
        for c in concurrencies:
            levels.append(await run_one_level(samples, WORK_ROOT / f"c{c}", c))
    else:
        tasks = [run_one_level(samples, WORK_ROOT / f"c{c}", c) for c in concurrencies]
        levels = list(await asyncio.gather(*tasks))
    return {"sample_count": len(samples), "levels": levels}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", default="/opt/acgn-translate/work/samples.jsonl")
    ap.add_argument("--out", default="/opt/acgn-translate/work/benchmark.json")
    ap.add_argument("--concurrencies", default="1,2,4")
    args = ap.parse_args()

    samples = [
        json.loads(l) for l in Path(args.samples).read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]
    concurrencies = [int(x) for x in args.concurrencies.split(",")]
    report = asyncio.run(benchmark(samples, concurrencies))
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
