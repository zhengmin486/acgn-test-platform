# 日→中轻量离线翻译（议题 #6）

在 `2C2G` 纯 CPU 服务器上对日文 ACG 资讯做日→中翻译，**零按量费用、无常驻内存、防 OOM 隔离**。

## 模型与选型

- 权重：`guxiangzhuier/opus-mt-ja-zh-ct2-int8`（CTranslate2 int8，76MB），源出 Helsinki-NLP OPUS-MT 日→中体系，经 int8 量化。
  - 说明：HF 上并无 `Helsinki-NLP/opus-mt-ja-zh` 官方仓库（OPUS 官方只有中→日的 `opus-mt-tc-big-zh-ja`），故此取社区已转好的日→中 int8 成品，省去本地用 torch 转换这一步。
- 镜像：`acgn-ja-zh-ct2:int8`（`python:3.12-slim` + `ctranslate2==4.5.0` + `sentencepiece==0.2.0`）。构建时用 `clear_execstack.py` 清掉 `libctranslate2.so` 的 PT_GNU_STACK 可执行位，否则加固内核/容器会拒绝加载。
- 权重不进镜像，宿主机 `:ro` 挂载到 `/model`，换模型无需重建镜像。

## 隔离红线（定案）

| 参数 | 值 | 理由 |
|---|---|---|
| `--rm` | 批跑即销毁 | 平时零常驻内存 |
| `--memory=512m --memory-swap=512m` | 锁死同值 | 不给 swap 溢出空间，防拖垮主站 |
| `--cpus=1.0` | 单核 | 2C 机器留一核给主站 |
| `--network=none` | 断网 | 纯离线，防回源/外联 |
| `-v model:/model:ro` | 只读 | 容器不写权重 |
| 调度窗口 | 避开 `05:55–06:30` | `hbrclient` 每日 05:59 异地备份 |

与主站通过 JSONL 文件解耦：容器不碰 SQLite，输入 `/work/in.jsonl`，输出 `/work/out.jsonl` + `/work/metrics.json`。单条异常回退日文原文，整批超时/非零退出由 `run_batch.sh` 兜底回退。

## 目录与用法

服务器部署目录 `/opt/acgn-translate/`：
- `model/` —— 模型权重（80MB）
- `app/` —— 本目录脚本 + Dockerfile
- `work/` —— JSONL 输入、术语表、样本、压测输出

```bash
# 1) 导出术语保护表（contents.title_original -> title，约 1.1 万条）
python3 /opt/acgn-translate/app/export_terms.py

# 2) 抽 30 条真实日文稿件样本
python3 /opt/acgn-translate/app/extract_samples.py

# 3) 跑单批翻译（work/in.jsonl -> work/out.jsonl）
cp /opt/acgn-translate/work/samples.jsonl /opt/acgn-translate/work/in.jsonl
bash /opt/acgn-translate/app/run_batch.sh /opt/acgn-translate/work 1

# 4) 并发 1/2/4 压测
python3 /opt/acgn-translate/app/benchmark.py
```

## 接入 news_daily.py（分级路由开关）

`app/config.py` 的 `NEWS_TRANSLATE_BACKEND`：
- `cloud`（默认）：维持历史云端 API 行为；
- `local`：本地短命容器优先，失败条目若配了 `NEWS_LLM_*` Key 再交云端补翻；
- `auto`：本地可用走 local，否则回退 cloud；
- `off`：关闭翻译，日文源按原文入库。

线上 `.env` 设 `NEWS_TRANSLATE_BACKEND=local` 即启用；因当前服务器未配云端 Key，失败条目直接回退日文原文，零额外费用。

## 实测与报告

见 `docs/reports/local-translation-benchmark-20261227.md`（压测表、30 条质量抽检、资源边界与分级路由依据）。
