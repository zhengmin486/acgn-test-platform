# 2C2G 本地日→中翻译模型：部署、压测与质量评估报告

日期：2026-12-27｜服务器：`otaku-new`（47.118.20.50）｜对应议题 #6

## 1. 服务器资源边界（实测）

| 项 | 实测值 |
|---|---|
| CPU | 2 核 Intel Xeon Platinum（KVM 虚拟 CPU） |
| 内存 | 总 1.70Gi，治理后 `available ~947Mi`，Swap 2.0Gi（已用 194Mi） |
| 磁盘 | `/` 40G，剩 13G |
| 运行时 | Docker 29.10.0，Python 3.12.3，`acgn.service` active |

内存治理（详见议题 #6 评论）：暂停态的 `otaku-mysql` 空转容器 `docker stop`（不删数据卷），释放约 189Mi；`hbrclient` 每日 05:59 有真实异地备份任务，保留不动，故翻译调度避开 `05:55–06:30`。

## 2. 部署方案（定案：短命容器 + 512m 硬限额）

- **隔离**：`docker run --rm --memory=512m --memory-swap=512m --cpus=1.0 --network=none`，模型权重 `:ro` 只读挂载；无常驻进程，批跑/压测时拉起、完事销毁。`--memory-swap` 与 `--memory` 锁同值，不给溢出到宿主机 Swap 的空间。
- **模型**：`guxiangzhuier/opus-mt-ja-zh-ct2-int8`（CTranslate2 int8，model.bin 76MB，权重目录共 80MB）。HF 无 `Helsinki-NLP/opus-mt-ja-zh` 官方仓库（OPUS 官方仅中→日 `opus-mt-tc-big-zh-ja`），故采用社区已量化的日→中 int8 成品，省去 torch 转换，冷启动更快、内存更省。
- **镜像**：`acgn-ja-zh-ct2:int8`，`python:3.12-slim` + `ctranslate2==4.5.0` + `sentencepiece==0.2.0`。构建时用 `clear_execstack.py` 清 `libctranslate2.so` 的 PT_GNU_STACK 可执行位（否则容器拒绝加载）。
- **术语保护**：从主库 `contents.title_original → title` 导出 11,011 条日→中译名表，翻译前把命中的日文专名替换为 ASCII 占位符（`ZT{n}Z`），译后还原成通行中文译名，避免把中文喂给只认日文的模型。
- **解耦**：JSONL 文件输入输出，容器不碰 SQLite；单条异常回退原文，整批失败由 `run_batch.sh` 兜底回退。

### 为什么选 int8 专用小模型而非硬塞 LLM（定量依据）

| 候选 | 权重 | 纯 CPU 运行时峰值 | 512m 限额 | 结论 |
|---|---|---|---|---|
| opus-mt-ja-zh CT2 int8（本方案） | 76MB | **实测 cgroup 峰值 227.5MB** | 充足（余量 >280MB） | 采用 |
| `nllb-200-distilled-600M` 量化 | ~300MB | 叠加 Python 运行时余量过紧 | 偏紧 | 不选 |
| `Qwen2.5-0.5B` / `Qwen3-0.6B` Q4_K_M | 397–491MB | `llama.cpp` 峰值近 946MB | 超 512m，几乎打满 994Mi 可用 | 不选 |
| `Qwen2.5-1.5B` / `Qwen3-1.7B` | ~1GB | 约 1.9–2.3GB | 需升配 4G+ | 不选 |
| `Qwen` 3B | 1.93GB | >2.5GB | 需升配 8G | 不选 |

为日更几篇资讯升配云服务器不划算；长摘要质量不足时通过分级路由把难稿交给按量云端 API（见第 5 节）。

## 3. 压测结果（30 条真实日文稿件：15 短标题 + 15 长摘要）

样本来自主库 `articles` 中 `region='日本'` 且含假名的日文原文，按 id 稳定抽样，可复现。每档起一个短命容器，用 `CT2_CONCURRENCY` 控制容器内线程池并发度（单份模型内存，避免多容器叠加撑爆 2C2G）。

| 并发 | 成功 | 冷启动加载 | 推理总耗时 | P50 单条 | P95 单条 | 吞吐 req/s | 峰值 RSS | cgroup 峰值 |
|---|---|---|---|---|---|---|---|---|
| **1** | 30/30 | 0.493s | 14.68s | **442ms** | **881ms** | **1.78** | 165.9MB | 227.5MB |
| 2 | 30/30 | 0.223s | 17.12s | 1068ms | 2209ms | 1.62 | 172.7MB | 154.6MB |
| 4 | 30/30 | 0.235s | 16.80s | 1954ms | 4196ms | 1.67 | 185.8MB | 164.7MB |

**结论**：
- `concurrency=1` 最优。单核 CPU 下并发升到 2/4 吞吐不升反降（1.78 → 1.62/1.67 req/s），P50/P95 延迟线性上涨约 2.4× / 4.4×——CPU 已成瓶颈，多线程只是排队。因此线上默认 `concurrency=1`，与定案一致。
- 全程 30/30 成功，零失败回退；cgroup 峰值最高 227.5MB，距 512m 硬限额余量 >280MB，未触发 OOM，主机 `available` 全程稳定在 ~947Mi，主站无影响。
- 冷启动模型加载 0.2–0.5s，短命容器方案完全可行。

> 压测口径说明：定案把无常驻服务的压测从原待办的 `httpx + asyncio` HTTP 口径调整为「短命容器批量推理」，由 asyncio 并行编排各并发档容器；指标（冷启动、P50/P95、峰值 RSS、吞吐）与定案完全一致。

## 4. 30 条质量抽检

逐条人工评估（漏译 / 专有名词误译 / 语句通顺度），结论按稿件类型分层：

**短标题（15 条）**：整体可读，主线信息基本到位。术语保护生效例：
- 「青春ブタ野郎はディアフレンドの夢を見ない」→《青春猪头少年不会梦到迪亚佛兰德》（通行译名，未直译）
- 「青春ブタ野郎はバニーガール先輩の夢を見ない」→《青春猪头少年不会梦到兔女郎学姊》

短标题典型瑕疵：
- 片假名专名偶有误译：`キャストメイクアップムービー ディレクターズカット版` → 「Cast Daming Movie Diremotor Research 版」（生造词）；`ビックカメラ` → 「Bick Camera」（应为「友都八喜 / BicCamera」）
- 部分保留日文假名：`ブレス`、`GROTESQQQUE-グロテスク-`、`美樹さやか` 未进词表时残留

**长摘要（15 条）**：信息量大时质量明显下滑，出现语序错乱、专名直译、量化符号损坏：
- [27] 语序颠倒：「こやまひろかず描き下ろしの…を公開しました。さらに…ムビチケ前売券が発売決定」被译成「发布了一个由 mubichike 预售票…此外…请查看页面」，主干错位
- [16] 占位符边界：`★5キオク 美樹さやか` → ` ⁇ 5キオク 美树さやか`，星级符号损坏且残留假名
- [25] 专名直译：`ブース`（展位）→ 「靴子」；`風を継ぐもの` → 「继承风的」
- [29] 专名直译：`一番くじ` → 「最完整阵容」，`アクスタ` → 「Acsta」

**定性结论**：本地 int8 小模型适合短标题与弱术语密度的官宣摘要（可机翻后编辑）；长摘要、专有名词密集或营销文案类稿件错误率偏高，不宜直接发布。

## 5. 本地模型 vs 云端 API 分级路由

- 当前服务器**未配置** `NEWS_LLM_*` / `PERSONA_LLM_*` Key，故本地 vs API 对照无法在本机实测，报告不虚构 API 译文与成本数据。
- 分流开关已在代码中落地：`NEWS_TRANSLATE_BACKEND`（`cloud` / `local` / `auto` / `off`）。`local` 模式下本地容器优先，失败条目若配了云端 Key 再交 API 补翻，失败再回退日文原文。
- 建议路由口径：短标题与官宣摘要走本地（零费用）；`kind=summary` 且长度 >120 字、或含高密度片假名专名的长摘要，走按量云端 API；也可在本地质量抽检持续不达标时整体切 `auto` + 云端补翻。
- API 对照方法（待配 Key 后执行）：取同一批 30 条样本，分别跑本地与云端，按「漏译 / 专名误译 / 通顺度」三项 1–5 分盲评，并记录单条 API 费用，回填本表。

## 6. 复用清单与上线检查

- 源码：`scripts/translator/`（Dockerfile、clear_execstack.py、infer.py、terms.py、run_batch.sh、export_terms.py、extract_samples.py、benchmark.py、news_local_translate.py、compose.translate.yaml、README.md）
- 服务器资产：`/opt/acgn-translate/{model,app,work}`，镜像 `acgn-ja-zh-ct2:int8`
- 上线开关：`.env` 设 `NEWS_TRANSLATE_BACKEND=local`；日更走 `run_sync.py --task news`（cron 00/08/16 点，天然避开 05:59 备份窗口）
- 回滚：`NEWS_TRANSLATE_BACKEND=cloud` 即回到历史云端链路；本地容器无常驻，无需清理
