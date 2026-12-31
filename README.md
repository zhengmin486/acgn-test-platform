# Otaku —— ACGN 内容平台与接口自动化测试后台

**Otaku** 是一个 ACGN 内容平台（动画 / 漫画 / 游戏 / 轻小说的作品库、资讯与档期）。

一个 FastAPI 应用，里面装了一半能正常浏览的 ACGN 内容站，和一半给这些接口做回归的自动化测试后台。同进程、同数据库，但页面布局和权限各走各的：内容站对所有人开放，测试后台只有管理员能进。

最早的起点其实只有后半块。2026 年 3 月它是一套给自家接口做回归用的小工具，内容站压根是为了给测试造点真实数据才顺手弄的，结果越长越大，现在反而是站更像主角。

## 版本更新

- **v0.1（2026-03）** 用例管理、进程内执行、批次间回归对比。当时没有页面，全靠 curl 和 pytest 脚本。
- **v0.2（2026-04）** 给测试后台补了 Web 页面。同进程、同库，页面与 API 各走各的路由，这个骨架一直用到现在。
- **v0.3（2026-05）** 内容站就是从这儿长出来的：作品 / 资讯 / 新番档期三张表，配上 Bangumi、Aniplex、Yuc.wiki 三个抓取脚本。
- **v0.4（2026-06）** 补齐门户那一套：分类入口、关键词搜索、作品详情、标签筛选。到这时候它已经不像个配角了。
- **v0.5（2026-07）** 账号与权限。三级角色、服务端会话、注册与邮箱验证、找回密码、邀请码；公开注册默认关掉，走邀请制。
  （2026-10 起：注册改为「填邮箱 → 收 6 位验证码 → 填验证码 → 设密码 → 建号即登录」，邮箱在建号前验证；
  邮件走 Gmail SMTP（587 + STARTTLS），配置见 [docs/gmail-smtp-setup.md](./docs/gmail-smtp-setup.md)；邀请码改为可选。）
- **v0.6（2026-08）** 个人空间和阿宅画像。收藏（看过 / 未看 / 想看的标注跟收藏是同一行数据）、浏览记录、头像，以及读 Bangumi 公开收藏算出的六维雷达和 LLM 锐评。
- **v0.7（2026-09）** 三个散装同步表单收拢成统一编排：预览 → 确认写入，顺带把词条申请审核和标签归一也做了。
- **v0.8（2026-10 上旬）** 封面本地化（按需派生缩略图）、作品关系识别，以及用例从接口清单自动生成。
- **v1.0（2026-10 中旬）** 部署上线。页面 / API / 同步 / 备份都跑通了，测试用例也攒到 990 多项。
- **v1.1（2026-11 初）** 御宅成分检测：维度 / 阈值 / 评分逻辑完善，新增文案质量护栏（`scripts/lint_persona_copy.py` 体检 + `tests/test_persona_copy.py` 断言）。视觉资产系统化：App 图标与 PWA 图标统一到「圆环 O + 星芒」品牌基因——小尺寸 favicon 用符号版，大尺寸用渐变底白字 Otaku 字标，配 `app/static/manifest.webmanifest` 支持手机主屏安装（资源见 `app/static/img/otaku-*.svg`）。
- **v1.2（2026-11-17）** 测试平台补上判定与统计口径：四态判定 + 判定快照、身份隔离、用例生命周期（待确认 / 驳回）、带参样本与异常用例；结果分析页给出失败归因、路由分组和耗时观察；批次趋势与失败复跑（疑似不稳定从回归中扣除，但不改通过率）。老批次保持 legacy 口径，不被新规则改写。
- **v1.3（2026-12-31）** 站内消息与一对一私信（Alembic `0006`）：新增通知中心与私信会话，接评论回复、评价留言、点赞、内容审核与禁言、投稿审核结果、管理员系统通知与私信提醒；陌生人未回复限 1 条、三档私信接收范围、黑名单、撤回、私信举报与后台处置。

## 界面截图

先看图有个概念就行，都是 1440×900 截的。作品的封面是本地还没抓图时的占位样式，跑过 `fetch_covers.py` 之后会换成真封面：

| 页面 | 截图 | 页面 | 截图 |
|---|---|---|---|
| 首页 `/` | ![首页](docs/screenshots/home.png) | 作品库 `/contents` | ![作品库](docs/screenshots/contents.webp) |
| 作品详情 `/contents/{id}` | ![作品详情](docs/screenshots/detail.png) | 资讯 `/articles` | ![资讯](docs/screenshots/articles.webp) |
| 新番档期 `/schedule` | ![新番档期](docs/screenshots/schedule.webp) | 阿宅画像（免登录试算） | ![阿宅画像](docs/screenshots/persona.png) |
| 测试后台（管理员） | ![测试后台](docs/screenshots/testcases.webp) | 数据管理（管理员） | ![数据管理](docs/screenshots/manage.webp) |
| 个人空间 `/me` | ![个人空间](docs/screenshots/me.webp) | | |

## 功能

**内容站（公开）**

`/contents` 能按类型筛、按关键词搜、按标签归类，翻页也还算顺手；作品详情页里除了标签，还有制作信息、角色声优和同系列作品。资讯走的是 Aniplex 官方新闻站，导入时会自动识别题材标签、作品信息（作者 / 公司 / 系列 / 译名）并跟站内作品关联上——标题没出现的作品，也能靠作者、公司与系列名反查补上。`schedule` 是按季度切换的新番档期。

登录后多了 `/me`：收藏（含看过 / 未看 / 想看标注与「标注找回」）、我的评价、浏览记录、资讯收藏、作品申请进度都在那儿。顶部统计数字带可点直达对应筛选视图；收藏 / 我的评价 / 浏览记录支持标题关键词搜索、排序、每页条数切换与卡片 / 紧凑视图，收藏还能勾选后批量标注、清除标注或移出收藏；我的评价按类型与审核状态二级筛选，浏览记录按日期分组并可一键暂停记录新浏览；所有增删改都保留当前筛选与页码，无 JS 也能完整使用（轻量脚本只做全选与下拉联动）。禁言、评价审核中 / 被隐藏会在空间顶部提醒。资料与凭据另开一页 `/settings`（账号设置，入口在右上角头像菜单）：个人资料（性别 / 生日 / 所在地 / 简介）在 `/settings/profile`，邮箱与手机的绑定、更换、解绑在 `/settings/security`，公开主页可见范围在 `/settings/privacy`。另外 `/persona` 填个 Bangumi 用户名就能免登录试算画像，登录后可以绑定，生成六维雷达和 LLM 锐评文案。

**头像上传**（`app/media.py` + `app/static/avatar_crop.js` / `avatar_crop.css`）：在 `/me` 点圆头像选图后，有 JS 时弹 1:1 裁剪预览框（拖动调位置、滑块/滚轮缩放、圆形参考线），确认后浏览器本地压成 **512×512 WebP**（保留透明通道）再上传，请求体通常只有几十 KB，既不受原图大小限制也不容易撞上网关请求体上限；无 JS、浏览器解码失败或本地压缩异常时回退原生表单直传。服务端兜底原图上限默认 **10MB**（`AVATAR_UPLOAD_MAX_BYTES` 可调，另有 `AVATAR_MAX_PIXELS` 默认 5000 万像素防超大图解压占内存），支持 **JPEG / PNG / WebP / GIF（取首帧）/ AVIF / BMP**，自动按 EXIF 方向转正、不贴白底保留透明通道，输出 512×512 WebP。iPhone **HEIC** 不引服务端解码依赖：Safari 浏览器可直接选并本地转 WebP，其他浏览器给出明确提示。若线上走 Nginx 反代，建议把 `client_max_body_size` 调到 `16m`（Nginx 默认仅 1m，会在后端之前直接 413 拦掉大文件直传和封面/作品上传），详见部署说明。

**UGC 社区**：作品详情页支持 1–10 分站内评分（与 Bangumi 外部评分分开统计）、短评 / 长评与「有用」；作品讨论区、资讯评论区、评价回复区共用一套两层楼中楼评论（软删除保留楼结构）。每个用户有独立公开主页 `/users/<username>`，默认展示简介、公开收藏与评价，隐私开关可逐项关闭；性别、生日、所在地、邮箱、手机、浏览记录永不对外公开。内容治理走分级审核：正常内容先发后审，新注册账号、含外链或命中敏感词（`data/ugc_sensitive_words.txt` / `UGC_SENSITIVE_WORDS`）的内容先审后发，硬拦截词直接拒发；带数据库级用户频率限制、重复内容拦截、举报入口与后台「内容管理 → 社区审核」（`/manage/ugc`，支持放行 / 隐藏 / 删除 / 恢复与禁言作者）。

**站内消息与一对一私信**（`app/messaging.py` / `app/messaging_pages.py`，迁移 `0006`）：
- **通知中心** `/messages`（`/messages?tab=notifications`）：聚合回复我的评论、评价下的留言、评价/评论点赞、内容放行/隐藏/删除、禁言、投稿审核结果、管理员系统通知，以及新私信提醒。自己触发自己的不通知；同一用户对同一内容点赞只提醒一次（取消点赞清未读，防反复点赞骚扰）；待审核（pending）评论先不通知，管理员放行后再发；新私信通知对「同一发信人 + 同一会话」在接收人未读期间合并更新为一条，点进去直达会话并标已读。支持全部 / 未读 / 回复 / 点赞 / 审核·系统筛选与一键全部已读。
- **私信** `/messages?tab=direct`：一对一两人一条会话，会话页 `/messages/c/{id}`（或按用户名打开 `/messages/with/{username}`）。服务端渲染 PRG 为主，无 JS 也能完整收发；有 JS 时每 20 秒静默拉取增量消息与未读数（`/api/messages/*`，未登录 401 JSON，不做 WebSocket 长连接）。导航栏铃铛和头像菜单显示未读数；支持 24 小时内撤回、拉黑/解除拉黑（双向禁发，仅影响私信）、清空本人历史（对方记录保留，对方再来信会话重现）。
- **防骚扰与风控**：默认「所有人可发，但对方回复前陌生人最多发 1 条」；用户可在 `/settings/privacy` 改成三档接收范围（所有人 / 仅我回复过的人 / 关闭私信）与回复、点赞通知开关，并管理私信黑名单。新会话发起人 24 小时最多新建 20 个会话，非管理员每分钟限发 20 条、每小时 100 条；私信不做先审后发，命中敏感词直接拒发，禁言用户不能发私信。私信举报复用 `/ugc/report` 进后台 `/manage/ugc` 举报队列，管理员只看被举报消息及前后各 2 条上下文，可隐藏/删除并禁言，结果通知发信人。
- **系统通知**：管理员在 `/admin/notifications`（站点设置 → 系统通知）给指定用户（逗号/空格分隔，单次最多 100 人）或全体用户发系统通知，可带站内跳转链接，有防误发确认弹窗和最近发送记录。
- **配置与迁移**：私信总开关 `PRIVATE_MESSAGES_ENABLED`（默认 `true`，`false` 时停止新发但保留历史查看，通知中心不受影响）。表结构归 Alembic `0006`（`notifications`、`private_conversations`、`private_messages`、`message_blocks` 四张新表，`users` 加 `message_policy` / `notify_reply` / `notify_vote` 三列），不进冻结的 `crud.py` 补列链。

**测试后台（仅管理员）**，还是当年那套路子。入口在 `/testcases`（用例）、`/batches`（批次历史与趋势）、`/analysis`（结果分析）；生成与确认用例走 `/testcases/generate`。

- 用例增删改查，单条执行，或者把启用的用例整批跑成一个批次。判定分 `pass / fail / redirect / not_run` 四态，以批次快照为准；每次跑批都对用例集合留一份快照，快照恒等式（启用 = 已执行 + 未执行）由单测钉住
- 批次之间能拉出来对比，看哪些从通过变成了失败；失败后自动同批复跑两次，只在「首次失败 + 连续两次通过」时标「疑似不稳定」并从回归计数里扣除，通过率仍按首次结果算；复跑不一致的单独列一类，不猜根因
- 「结果分析」页按错误前缀把失败自动归成五类（判不了落 To Investigate），给路由分组 × 批次矩阵，以及耗时最长的前 N 条用例；单条执行的失败与批次失败分开统计
- 用例有生命周期（probing → pending_review → active / rejected）：「从接口清单生成」只产探测用例，确认后才进 active；已确认的预期值不再被再次生成自动覆盖，出现差异只报告。身份分匿名 / staff / owner，按身份建独立会话，身份不可用时记 `not_run / identity_unavailable`，不发请求也不降级
- 执行器跑在应用进程里（`TestClient` 发请求），只认本站本地路径，够不着外部地址；单条执行有看门狗超时（`TESTCASE_EXEC_TIMEOUT_SECONDS` 默认 10s），超时记失败并继续，不拖死整批
- 整批执行默认走后台异步：`POST /testcases/execute-all` 与 `POST /api/batches/async` 立即返回批次号，详情页轮询 `/api/batches/{id}/status` 看进度（`TESTCASE_ASYNC_BATCH=false` 可退回旧的同步等待）；进程内锁 + 库内 running 门禁防重复触发，异常批次也收尾为 `failed`；失败或异常的批次按 `TESTCASE_ALERT_EMAIL`（逗号分隔，需配好 SMTP）发一次告警
- 用例可配响应体断言（状态码通过后才验）：`assert_field` 支持点分路径（`items.0.id`），`assert_op` 有存在 / 非空 / 等于 / 包含 / 大于等于；留空字段配「包含」可对 HTML 页面做全文包含校验。断言失败带 `断言不符:` 前缀并记下实际取值摘录，归因落 To Investigate 不猜根因
- 「从接口清单生成」扫一遍全部只读且不带路径参数的路由，自动生成冒烟用例；另有两组人工判断的候选：异常用例（越权、带参边界、不存在 id）与精选用例（覆盖 12 月 UGC 社区 / 个人空间 / 评论区的只读接口，带响应体断言），都在生成页勾选后进待确认；同步 API `POST /api/batches` 保持原有契约不变

## 快速开始

Python 3.13，默认 SQLite，不装额外服务就能跑。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

内容站在 <http://127.0.0.1:8000/>，测试后台在 <http://127.0.0.1:8000/testcases>。

首次启动会建表，按需要写一份开发用的种子数据（`SEED_DEMO_DATA=false` 就换成干净库），再按 `.env` 里的内容建初始账号——库里已经有账号时它不会动。日常维护账号可以这样：

```powershell
python scripts/create_user.py --list
python scripts/create_user.py --username alice --role admin
```

> 部署场景下记得先用 `.env` 覆盖默认口令和 `AUTH_SECRET_KEY`，顺便确认 `.env` 没被提交上去。
> 前置 Nginx 反代请在 `server` 块里设置 `client_max_body_size 16m;`（Nginx 默认 `1m` 会在请求到达 FastAPI 之前直接返回 413，导致头像无 JS 直传、封面或作品图片上传报「413 Request Entity Too Large」；正常浏览器上传头像已被前端压缩到几十 KB，不触发该上限）。

数据除了在后台「数据同步」里点，也可以直接跑脚本：

```powershell
python scripts/import_bangumi.py --help       # 作品条目
python scripts/sync_yuc_schedule.py --help    # 新番档期
python scripts/import_articles.py --help      # 官方资讯
```

作品条目取的是 [bangumi/Archive](https://github.com/bangumi/Archive) 的每周全量导出和 Bangumi API；档期来自 [Yuc.wiki](https://yuc.wiki/)；资讯正文抓自 [ANIPLEX NEWS BOX](https://news.aniplex.co.jp/)。

## 项目结构

```
app/
  main.py            # FastAPI 应用和路由装配
  models.py          # SQLAlchemy 模型
  crud.py            # 数据访问；保留历史幂等补列兜底链（冻结不再新增）
  db_migrate.py      # Alembic 迁移执行器（跨进程锁、基线接入）与启动引导
  auth.py            # 会话、口令、角色
  api.py             # JSON API（/api/**）
  *_pages.py         # 服务端渲染的页面
  templates/         # Jinja2 模板
alembic/             # Alembic 迁移脚本（env.py 与 versions/）
alembic.ini          # Alembic 配置（连接串由 settings.database_url 提供）
scripts/             # 抓取、同步、封面、账号维护、migrate.py 迁移命令
tests/               # pytest，每个用例跑在独立临时库上
conftest.py
```

## 开发

```powershell
python scripts/devtest.py     # 日常默认：只跑与当前改动相关的测试文件
python scripts/devtest.py --collect   # 只看会跑哪些文件及原因，不执行
pytest -q                     # 全量 1690 项，约 8 分钟，慎跑
ruff check .
```

先说最容易踩的两个坑。一是改表结构**只改模型是不够的**，要走下面的 Alembic 迁移流程（历史库靠 `crud.py` 里的幂等补列兜底，新变更不要再往里加 `ensure_*`）。二是 `conftest.py` 默认把测试里的联网关掉了，依赖外部站点的用例要自己 monkeypatch。环境变量都收在 `app/config.py`，常用的几个是 `DATABASE_URL`、`AUTH_SECRET_KEY`、`SEED_DEMO_DATA`、`DB_AUTO_MIGRATE`、`REGISTRATION_MODE`、`COVER_STORAGE_DIR`。

## 数据库结构迁移（Alembic）

自 `0002` 起，新增表、加列、改列、加索引、数据迁移一律写成 `alembic/versions/` 下的迁移脚本，不再往 `crud.init_db()` 里加 `ensure_*` 函数。

- **本地开发 / 单机启动（默认）**：`DB_AUTO_MIGRATE=true`。导入 `app.main`（uvicorn 启动或 TestClient）时会先拿跨进程锁（MySQL 用 `GET_LOCK`，SQLite 用 `.db.migrate.lock` 文件锁），自动把库迁移到最新版本，再做「表为空才写入」的初始播种。
- **历史老库首次接入**：不用手工干预。迁移器发现库里有业务表但没有 `alembic_version` 记录时，会先跑一遍旧的 `ensure_legacy_schema_guards` 兜底链补齐历史列，再 stamp 基线 `0001` 并 `upgrade head`。已经提前补过投稿新列的库（如 `local_dev.db`）也不会重复加列。
- **全新空库**：迁移器检测到库里没有业务表时，先按当前模型 `create_all` 建全表并直接 stamp 到最新版本。因此请不要在全新空库上裸跑 `alembic upgrade head`（`0001` 是历史基线空标记，不负责建全表），统一走 `python scripts/migrate.py upgrade`。

常用命令：

```powershell
python scripts/migrate.py upgrade     # 显式迁移到最新版本（可加 --database-url 指定库）
python scripts/migrate.py current     # 看当前库版本和最新脚本版本
python scripts/migrate.py check       # 流水线检查：不在最新版本返回退出码 1

# 新增表结构变更的步骤：
# 1) 改 app/models.py
# 2) 生成迁移骨架并手写 DDL（SQLAlchemy 类型写 sa.Column(...)，不要只写裸 SQL 字符串）：
python -m alembic -c alembic.ini revision -m "add_xxx_column"
# 3) 本地执行迁移并用 tests/test_db_migrations.py 的模式验证 upgrade/downgrade
python scripts/migrate.py upgrade
```

生产发布如果希望「先迁移、后启动，应用进程不自动改表」，在 `.env` 里设 `DB_AUTO_MIGRATE=false`：这样启动时只做版本门禁检查，库不在最新版本会拒绝启动并提示先跑 `python scripts/migrate.py upgrade`。生产库手动迁移前请先 `mysqldump` 备份。测试代码里自建临时库继续用 `Base.metadata.create_all(engine)` 或 `crud.init_db(engine)`，不需要跑迁移链。

## 已知限制

内容站和测试后台共用一个进程一个库，测试后台的写入会落在同一份数据上。用例执行器只认本站本地路径，拿它测外部服务是不行的。迁移与播种目前仍在 `app.main` 导入期执行（为了兼容直接用 `TestClient(app)` 而不触发 lifespan 的既有测试），多 worker 部署靠迁移锁串行化首次升级；若部署架构改为容器多副本滚动发布，建议配合 `DB_AUTO_MIGRATE=false` 把迁移放到发布前单独执行。

关于测试平台的统计口径，几点要说在前面：老批次（没有判定快照的）一律标 legacy、按旧公式回退，不回填也不改写历史记录；「疑似不稳定」只是同批两次复跑的启发式观察，不是严格 flaky 判定，复跑结果不覆盖首次、不进通过率；「最慢用例」是进程内 `TestClient` 的耗时观察，受机器负载和首次导入影响，不是性能基准，不做达标判定也不跨批比趋势。归因是读错误文本前缀自动归一，判不了的落 To Investigate，不猜根因。

## 技术报告与复盘文档

历史排查、压测与整改过程记录已归档至 [`docs/reports/`](docs/reports/)，详见该目录索引。

## License

MIT，见 [LICENSE](./LICENSE)。
