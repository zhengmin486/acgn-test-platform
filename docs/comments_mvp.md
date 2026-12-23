# 评论区 MVP 接入说明

本分支新增独立模块 `app/comments.py` 与测试 `tests/test_comments_mvp.py`，**未修改任何现有文件**，避免在无法读取 `app/main.py` / `app/models.py` 正文的情况下误覆盖业务代码。

## 已实现能力

- **总开关默认关闭（fail-closed）**：`is_enabled` 默认返回 `False`，写操作返回 `403 comments_disabled`，读操作返回空列表；回滚无需删表。
- **两层楼中楼上限**：仅允许 `主评 -> 回复`，禁止三层及以上嵌套，且禁止跨 `(target_type, target_id)` 回复。
- **软删除**：作者或管理员可软删除，正文中返回 `[已删除]`，保留已有回复结构。
- **审核流**：可选 `require_moderation=True`，新评论进入 `pending` 状态，普通用户不可见，管理员通过 `PATCH /api/comments/{id}/status` 放行/隐藏。
- **防刷与防重提交**：内置按用户的滑动窗口限流（`429`）和可选 `client_request_id` 幂等键。

## 本地验证

```bash
pytest tests/test_comments_mvp.py -q
```

## 挂载到 `app/main.py`（示例）

```python
from app.comments import CommentActor, SQLiteCommentStore, create_comments_router

comment_store = SQLiteCommentStore("data/comments.db")

def get_comment_actor():
    # 替换为现有 app/auth.py 的登录态依赖，未登录抛出 HTTP 401
    ...

app.include_router(
    create_comments_router(
        store=comment_store,
        get_current_user=get_comment_actor,
        is_enabled=lambda: settings.ugc_comments_enabled,  # 建议默认 False
        require_moderation=True,
    )
)
```

后续如需与主库事务/外键统一，实现 `CommentStore` 协议替换为 SQLAlchemy 仓储即可，路由与测试无需大改。
