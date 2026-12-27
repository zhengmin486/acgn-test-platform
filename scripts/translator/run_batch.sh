#!/usr/bin/env bash
# 短命翻译容器封装：拉起 -> 翻译 JSONL -> 销毁，平时零常驻内存。
#
# 用法：
#   bash run_batch.sh <work_dir> [concurrency]
#
# work_dir 需包含 in.jsonl（每行 {"id":..., "text": "..."}），
# 运行后生成 out.jsonl 与 metrics.json。可选 work_dir/terms.json 作术语保护。
#
# 限额按议题 #6 定案：512m 内存 + 512m swap（不给溢出空间）+ 1 核 + 断网，
# 模型权重以 :ro 挂载。调用方负责避开每日 05:59 的 hbrclient 备份窗口。
set -euo pipefail

WORK_DIR="${1:?usage: run_batch.sh <work_dir> [concurrency]}"
CONCURRENCY="${2:-1}"
IMAGE="acgn-ja-zh-ct2:int8"
MODEL_DIR="${CT2_MODEL_DIR:-/opt/acgn-translate/model}"
TIMEOUT="${CT2_TIMEOUT:-600}"

if [[ ! -f "$WORK_DIR/in.jsonl" ]]; then
  echo "missing $WORK_DIR/in.jsonl" >&2
  exit 2
fi

# 超时/非零退出时，逐条回退日文原文，保证上游永远拿得到等长结果
fallback() {
  python3 - "$WORK_DIR" <<'PY'
import json, sys
from pathlib import Path
w = Path(sys.argv[1])
out = w / "out.jsonl"
if out.exists():
    sys.exit(0)
rows = [json.loads(l) for l in (w / "in.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
with out.open("w", encoding="utf-8") as f:
    for r in rows:
        t = str(r.get("text") or "")
        f.write(json.dumps({"id": r.get("id"), "text": t, "translation": t, "ok": False, "ms": 0.0}, ensure_ascii=False) + "\n")
(w / "metrics.json").write_text(json.dumps({"count": len(rows), "ok": 0, "failed": len(rows), "fallback": True}, ensure_ascii=False), encoding="utf-8")
PY
}

if command -v timeout >/dev/null 2>&1; then
  RUNNER=(timeout "$TIMEOUT")
else
  RUNNER=()
fi

rc=0
"${RUNNER[@]}" docker run --rm \
  --memory=512m --memory-swap=512m --cpus=1.0 --network=none \
  -e CT2_CONCURRENCY="$CONCURRENCY" \
  -e CT2_TERMS_PATH="/work/terms.json" \
  -v "$MODEL_DIR:/model:ro" \
  -v "$WORK_DIR:/work:rw" \
  "$IMAGE" || rc=$?

if [[ "$rc" -ne 0 ]]; then
  echo "translation container exited $rc, falling back to original text" >&2
  fallback
fi
exit 0
