# UGC 评论区模块说明

`app/comments.py` 提供评论 JSON API（`/api/comments`），与页面评论（`app/ugc_pages.py`、`app/ugc.py`）共用同一套主库 ORM 与领域规则。

## 当前架构（已从独立 SQLite 迁入主库）

早期 MVP 曾用独立 `data/comments.db`（裸 sqlite3、自建表）验证交互；现已统一到主库：

- 数据表 `ugc_comments`（`app/models.py` 的 `ContentComment`）由 Alembic `0003_ugc_community.py` 建表，支持 SQLite 与生产 MySQL，纳入 `scripts/backup_db.py` 主库备份；
- 存储实现为 `SQLAlchemyCommentStore`（每次操作从 `SessionLocal` 开短会话），不再维护独立文件连接与进程内写锁；
- 创建 / 删除 / 审核委托 `app.ugc`，与 HTML 表单评论共用分级审核、禁言检查与数据库时间窗限流。

## 能力

- **目标类型**：`content`（作品讨论区）、`article`（资讯评论区）、`review`（评价回复区）；
- **两层楼中楼上限**：仅允许 `主评 -> 回复`，禁止三层嵌套与跨目标回复；
- **软删除**：作者或管理员可软删除，正文对外显示 `[已删除]`，保留楼内回复结构；
- **分级审核**：正常文字先发后审；含外链、新注册账号（`UGC_NEW_USER_REVIEW_HOURS`）或命中复核词表转 `pending`；硬拦截词直接拒发；管理员可在后台或 `PATCH /api/comments/{id}/status` 放行 / 隐藏 / 删除；
- **可见性**：未登录与其他用户看不到待审评论，作者本人可见自己的 `pending` 并带「审核中」标记；
- **防刷与幂等**：数据库时间窗限流（默认每分钟 5 条、每小时 30 条，返回 `429`）、可选 `client_request_id` 幂等键；
- **总开关**：`settings.ugc_comments_enabled`（`.env` 的 `UGC_COMMENTS_ENABLED`，默认 `true`），关闭时读接口返回空列表、写接口 `403 comments_disabled`。

## 接口

- `GET    /api/comments?target_type=&target_id=&limit=&offset=&include_hidden=`
- `POST   /api/comments`
- `DELETE /api/comments/{comment_id}`
- `PATCH  /api/comments/{comment_id}/status`（仅管理员）

页面入口：作品详情页「社区评价 / 作品讨论区」、资讯详情页「资讯讨论」、评价详情页 `/reviews/{id}`「回复与讨论」；后台审核在 `/manage/ugc`。

## 本地验证

```bash
pytest tests/test_comments_mvp.py tests/test_ugc_community.py -q
```
