"""数据库访问层：内容表查询、搜索与初始化播种。

当前 API 只读；建/改/删由测试用独立临时 SQLite 覆盖，
MySQL 接入与 Alembic 迁移尚未落地。
"""

import math
import random
import re
import secrets
import time
import unicodedata
import urllib.parse
from collections.abc import Iterable
from datetime import date, datetime, timedelta

from sqlalchemy import (
    Engine,
    case,
    delete as sa_delete,
    exists,
    func,
    inspect,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, defer, sessionmaker

from app.config import settings
from app.database import Base
from app.fake_data import FAKE_CONTENTS
from app.rating import MIN_RATING_COUNT, effective_rating
from app.search_query import parse_query, season_variants
from app.tagging import canonical_genre, expand_genre_names, split_tags
from app.models import (
    AnimeSchedule,
    AnonymousPersonaResult,
    Article,
    ArticleContentLink,
    ArticleEntity,
    ArticleFavorite,
    ArticleTag,
    BangumiCollection,
    BilibiliFollow,
    CASE_SOURCE_MANUAL,
    CASE_STATUS_ACTIVE,
    Content,
    ContentEntityLink,
    ContentFavorite,
    ContentCast,
    ContentCredit,
    ContentFact,
    ContentRelation,
    ContentStudio,
    ContentSubmission,
    ContentTag,
    ContentViewHistory,
    EmailChangeToken,
    EmailVerificationCode,
    EmailVerificationToken,
    Entity,
    ExecutionBatch,
    ExecutionRecord,
    InviteCode,
    PasswordResetToken,
    PersonaLabelStat,
    PersonaReport,
    PhoneVerificationCode,
    ScheduleSyncRun,
    Series,
    SyncTaskRun,
    Tag,
    UserSiteImport,
    TestCase,
    User,
)
from app.schemas import TestCaseCreate
from app.security import hash_password, hash_token


def list_contents(
    db: Session,
    content_type: str | None = None,
    tag: str | None = None,
    tags: list[str] | None = None,
    year: int | None = None,
    skip: int = 0,
    limit: int | None = None,
) -> list[Content]:
    """查询内容列表，可按类型、标签与年份筛选，按 id 排序。

    ``tag`` 为单个标签名（精确匹配、区分大小写）；``tags`` 为多个标签名，
    走 AND 语义（同时命中全部标签）。两者可叠加（内部合并去重），
    与类型、年份筛选可叠加。``year`` 命中 ``contents.year``（发行年），
    是独立于题材标签的检索维度（见 app/tagging.py：年份不进 content_tags）。

    ``skip`` / ``limit`` 为 DB 级分页（下沉自此前的 Python 切片），避免一次性
    把筛选后的全量行物化成 ORM 对象。两者都不传时等价旧行为（全量返回），
    由调用方（api 层）决定是否限流——本函数只负责把 limit 透传到 SQL。
    """
    stmt = select(Content)

    if content_type is not None:
        stmt = stmt.where(Content.type == content_type)
    if year is not None:
        stmt = stmt.where(Content.year == year)
    wanted = normalize_tag_names(list(tags or []) + ([tag] if tag else []))
    if wanted:
        for name in wanted:
            link = aliased(ContentTag)
            tag_row = aliased(Tag)
            stmt = (
                stmt.join(link, link.content_id == Content.id)
                .join(tag_row, tag_row.id == link.tag_id)
                .where(tag_row.name == name)
            )
        stmt = stmt.distinct()

    stmt = stmt.order_by(Content.id)
    if skip:
        stmt = stmt.offset(skip)
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def count_list_contents(
    db: Session,
    content_type: str | None = None,
    tag: str | None = None,
    tags: list[str] | None = None,
    year: int | None = None,
) -> int:
    """筛选后的作品计数，与 ``list_contents`` 同筛选口径、不含分页。

    单独走 ``func.count`` 查询，避免为拿总数而把全量行物化成 ORM 对象
    （此前 /api/contents 用 ``len(list_contents(...))`` 取总数，正是内存尖峰来源）。
    """
    stmt = select(func.count()).select_from(Content)

    if content_type is not None:
        stmt = stmt.where(Content.type == content_type)
    if year is not None:
        stmt = stmt.where(Content.year == year)
    wanted = normalize_tag_names(list(tags or []) + ([tag] if tag else []))
    if wanted:
        for name in wanted:
            link = aliased(ContentTag)
            tag_row = aliased(Tag)
            stmt = (
                stmt.join(link, link.content_id == Content.id)
                .join(tag_row, tag_row.id == link.tag_id)
                .where(tag_row.name == name)
            )
        stmt = stmt.distinct()

    return db.scalar(stmt) or 0


def count_contents_by_type(db: Session) -> dict[str, int]:
    """按类型统计内容条数（首页分类浏览卡片）；空表返回空 dict。"""
    rows = db.execute(
        select(Content.type, func.count()).group_by(Content.type)
    ).all()
    return {content_type: count for content_type, count in rows}


def count_articles(db: Session, published_only: bool = True) -> int:
    """资讯总数（首页 hero 数据行）；默认只数已发布。"""
    stmt = select(func.count()).select_from(Article)
    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))
    return int(db.execute(stmt).scalar_one())


def list_top_contents(db: Session, limit: int = 6) -> list[Content]:
    """评分榜：按评分从高到低取前 limit 条（首页推荐在「零命中」时回落用它）。"""
    stmt = (
        select(Content)
        # 榜单按「有效评分」排：人数不足的（1 个人打的 10 分）按 0 沉底，
        # 不再顶在评分榜 / 首页前面（2026-10-28）。
        .order_by(_effective_rating_expr().desc(), Content.id.asc())
        .limit(limit)
    )
    return list(db.scalars(stmt))

def list_contents_by_ids(db: Session, content_ids) -> list[Content]:
    """按 id 批量取作品（选题式测试提交后回填作品用）。

    返回顺序由数据库决定，不保证与传入顺序一致——调用方要按 id 回查就自己
    建字典。上限由调用方保证：路由侧已把条数压到题面大小以内（最多一两百），
    不会撞 SQLite 的 999 参数上限。
    """
    ids = [int(value) for value in content_ids]
    if not ids:
        return []
    return list(db.scalars(select(Content).where(Content.id.in_(ids))).all())


def get_content(db: Session, content_id: int) -> Content | None:
    """按主键查询，不存在返回 None（由路由层转 404）。"""
    return db.get(Content, content_id)


def get_contents_by_ids(db: Session, content_ids: list[int]) -> list[Content]:
    """按主键批量取作品，供作品审核页展示「修改目标」；空列表返回空。"""
    if not content_ids:
        return []
    return list(db.scalars(select(Content).where(Content.id.in_(content_ids))))


# ---------- 详情页「相关内容推荐」的打分口径 ----------

# 创作者 / 公司关系权重：同原作作者最亲，其次核心创作者、制作公司、
# 出版社 / 发行方，最后是音乐 / 插画（与产品定的推荐顺序一致）。
_RELATION_ROLE_WEIGHTS: dict[str, int] = {
    "原作": 60,
    "作者": 60,
    "导演": 40,
    "系列构成": 40,
    "脚本": 35,
    "人物设定": 30,
    "角色设计": 30,
    "动画制作": 30,
    "制作": 30,
    "出版社": 20,
    "发行": 20,
    "音乐": 15,
    "插画": 15,
}
# 表里没列到的角色按实体类型兜底（长尾职位：演出 / 作画监督 / 制作协力 …）。
_RELATION_ROLE_DEFAULT_PERSON = 15
_RELATION_ROLE_DEFAULT_COMPANY = 20
# 关系分累加封顶：同公司 + 同创作者多重命中时不无限堆分
_RELATION_SCORE_CAP = 120
# 题材补位分封顶：题材只是补位，不能盖过真实创作关系
_TAG_SCORE_CAP = 40
# 跨类型降权系数：只在「没有任何真实创作关系」时生效——真实原作 / 创作者
# 关系不被简单的跨类型降权覆盖。
_CROSS_TYPE_FACTOR = 0.6
# 题材 IDF 缓存：全局标签频次短时间内不变，避免每个详情页都聚合一次全表。
_TAG_IDF_CACHE: dict = {"at": 0.0, "values": {}}
_TAG_IDF_TTL = 300.0


def _tag_idf_weights(db: Session) -> dict[int, float]:
    """题材标签的 IDF 权重（tag_id -> 3~12）：越稀有的题材，关联信号越强。

    「冒险」「RPG」这类大路标签被压到低位，免得把半个库都算成相关。
    """
    now = time.time()
    if _TAG_IDF_CACHE["values"] and now - _TAG_IDF_CACHE["at"] < _TAG_IDF_TTL:
        return _TAG_IDF_CACHE["values"]
    rows = db.execute(
        select(ContentTag.tag_id, func.count()).group_by(ContentTag.tag_id)
    ).all()
    total = sum(count for _, count in rows) or 1
    values = {
        tag_id: max(3.0, min(12.0, math.log(total / (count + 1)) * 4.0))
        for tag_id, count in rows
    }
    _TAG_IDF_CACHE["at"] = now
    _TAG_IDF_CACHE["values"] = values
    return values


def list_related_contents_with_reasons(
    db: Session,
    content: Content,
    limit: int = 12,
    exclude_ids: Iterable[int] | None = None,
) -> list[tuple[Content, str]]:
    """详情页相关内容推荐：(作品, 推荐理由)，理由全部来自库内真实关联。

    三层召回，前一层有结果时不拿后一层硬凑：

    1. **实体关系**（主）：本作品的作者 / 公司实体 id 反查共享这些实体的
       作品（``ix_content_entity_links_entity`` 有索引，不是全表扫描），
       按角色权重累加（原作 > 导演/系列构成 > 动画制作 > 出版社/发行 >
       音乐/插画），累加封顶；
    2. **题材标签**（补位）：共同题材按 IDF 加权（稀有题材更值钱），同样封顶；
    3. **同类型榜单**（兜底）：仅当 1、2 完全没有候选时启用，理由如实写
       「同类型高分」，不伪装成相关。

    - ``exclude_ids``：调用方（详情页）传入系列区已展示的作品，默认去重；
    - 跨类型候选只在没有真实创作关系时降权（0.6），有关系的跨类型不降；
    - 候选不足就少给几条，允许空态，不强行填满。

    **默认 12 条（2026-10-24，原 6）**：详情页海报网格
    （.detail-poster-grid，auto-fill + --detail-card-min 150px）在 PC 各断点
    实测 5 列（lg 936px）/ 6 列（xl 1116px）/ 7 列（xxl 1296px），6 条在 6/7
    列宽只铺一行、末行空缺，版面明显发虚。12 条在最常见的 6 列宽正好排满 2
    行；7 列末行 5/7、5 列末行 2/5 是已知取舍（与首页 HOME_RECOMMEND_MAX=100
    同一哲学：不凑整除、不硬填）。手机 2 列排 6 行，区块在详情页最底部，
    滚动成本可接受。
    """
    exclude = {int(value) for value in (exclude_ids or ())}
    exclude.add(content.id)
    scored: dict[int, dict] = {}

    # ① 按实体 ID 召回共享创作者 / 公司的作品
    mine_entities = db.execute(
        select(ContentEntityLink.entity_id, ContentEntityLink.role).where(
            ContentEntityLink.content_id == content.id
        )
    ).all()
    if mine_entities:
        entity_ids = [entity_id for entity_id, _ in mine_entities]
        entity_meta = {
            row.id: (row.name, row.entity_type)
            for row in db.scalars(select(Entity).where(Entity.id.in_(entity_ids)))
        }
        for cid, role, entity_id in db.execute(
            select(
                ContentEntityLink.content_id,
                ContentEntityLink.role,
                ContentEntityLink.entity_id,
            ).where(ContentEntityLink.entity_id.in_(entity_ids))
        ).all():
            if cid in exclude:
                continue
            weight = _RELATION_ROLE_WEIGHTS.get(role)
            if weight is None:
                kind = entity_meta.get(entity_id, ("", ""))[1]
                weight = (
                    _RELATION_ROLE_DEFAULT_COMPANY
                    if kind == ENTITY_TYPE_COMPANY
                    else _RELATION_ROLE_DEFAULT_PERSON
                )
            entry = scored.setdefault(
                cid, {"rel": 0.0, "roles": {}, "tag": 0.0, "tags": []}
            )
            entry["rel"] += weight
            name = entity_meta.get(entity_id, ("", ""))[0]
            entry["roles"].setdefault((weight, role), set()).add(name)

    # ② 题材（IDF 加权）补位
    my_tag_names = list_content_tags(db, content.id)
    if my_tag_names:
        canonical_mine = {canonical_genre(name) or name for name in my_tag_names}
        tag_rows = db.execute(
            select(Tag.id, Tag.name).where(Tag.name.in_(my_tag_names))
        ).all()
        tag_ids = [tag_id for tag_id, _ in tag_rows]
        if tag_ids:
            name_by_id = dict(tag_rows)
            idf = _tag_idf_weights(db)
            for cid, tag_id in db.execute(
                select(ContentTag.content_id, ContentTag.tag_id).where(
                    ContentTag.tag_id.in_(tag_ids)
                )
            ).all():
                if cid in exclude:
                    continue
                name = name_by_id.get(tag_id, "")
                canonical = canonical_genre(name) or name
                if canonical not in canonical_mine:
                    continue
                entry = scored.setdefault(
                    cid, {"rel": 0.0, "roles": {}, "tag": 0.0, "tags": []}
                )
                entry["tag"] += idf.get(tag_id, 3.0)
                entry["tags"].append(canonical)

    if not scored:
        # ③ 兜底：连一个关系 / 题材信号都没有时才退回同类型榜单
        stmt = (
            select(Content)
            .where(Content.type == content.type, Content.id.notin_(exclude))
            .order_by(Content.rating.desc(), Content.id.asc())
            .limit(limit)
        )
        return [(row, "同类型高分") for row in db.scalars(stmt)]

    by_id = {row.id: row for row in get_contents_by_ids(db, list(scored))}
    ranked: list[tuple[float, float, int, str]] = []
    for cid, entry in scored.items():
        row = by_id.get(cid)
        if row is None:
            continue
        relation_score = min(entry["rel"], _RELATION_SCORE_CAP)
        tag_score = min(entry["tag"], _TAG_SCORE_CAP)
        total = relation_score + tag_score
        if total <= 0:
            continue
        # 有真实创作关系的跨类型不降权；纯题材 / 榜单关系的跨类型降权
        if relation_score == 0 and row.type != content.type:
            total *= _CROSS_TYPE_FACTOR
        parts: list[str] = []
        if entry["roles"]:
            for (_weight, role), names in sorted(
                entry["roles"].items(), key=lambda item: -item[0][0]
            )[:2]:
                who = "、".join(sorted(name for name in names if name)) or "同一创作者"
                parts.append(f"同{role}：{who}")
        if entry["tags"]:
            parts.append("同题材：" + "、".join(list(dict.fromkeys(entry["tags"]))[:3]))
        ranked.append((total, float(row.rating or 0), row.id, "；".join(parts)))

    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [
        (by_id[cid], reason) for _total, _rating, cid, reason in ranked[:limit]
    ]


def list_related_contents(
    db: Session,
    content: Content,
    limit: int = 12,
    exclude_ids: Iterable[int] | None = None,
) -> list[Content]:
    """详情页相关内容推荐（只要作品、不要理由时用它）。

    排序口径见 ``list_related_contents_with_reasons``：
    实体关系（原作 / 导演 / 制作公司 / 出版社 / 音乐插画）→ IDF 题材补位 →
    同类型榜单兜底。``exclude_ids`` 传系列区已展示的作品即可默认去重。
    默认条数与 ``list_related_contents_with_reasons`` 保持一致（12）。
    """
    return [
        row
        for row, _ in list_related_contents_with_reasons(
            db, content, limit=limit, exclude_ids=exclude_ids
        )
    ]


def list_related_articles(
    db: Session,
    content: Content,
    limit: int = 5,
) -> list[Article]:
    """详情页相关资讯：提到该作品的已发布资讯（识别关联 ∪ 标题 LIKE）。

    两个来源互补，且都只做「真实匹配」、不做推测性关联：
    - 识别关联（article_content_links）：资讯导入 / 回填时按作品标题、
      译名（title_original / aliases）以及作者 / 公司 / 系列等作品信息
      写入（app/article_tags）——资讯通篇没出现作品标题、只说了
      「河村动画新发表」时，靠这层反查到旗下作品；
    - 标题 LIKE：文章三段文本里出现作品标题原文。刚导入还没跑过识别
      的作品靠它立即能看到相关资讯（识别是批量落库，非实时）。

    显式关联优先占位（排在前），标题 LIKE 补剩余名额；同序内按发布
    时间倒序。作品标题为空时只走关联——译名关联不依赖标题。
    """
    linked_ids = (
        select(ArticleContentLink.article_id)
        .where(ArticleContentLink.content_id == content.id)
        .scalar_subquery()
    )
    conditions = [Article.id.in_(linked_ids)]
    keyword = (content.title or "").strip()
    # 标题太短（1~2 字，如「空」「AIR」）时 LIKE 会在正文里乱命中，
    # 这种作品只走识别关联——宁可少，不要假相关。
    if keyword and len(keyword) >= 3:
        pattern = f"%{keyword.lower()}%"
        conditions.append(
            or_(
                func.lower(Article.title).like(pattern),
                func.lower(Article.summary).like(pattern),
                func.lower(Article.body).like(pattern),
            )
        )
    stmt = (
        select(Article)
        .where(
            Article.is_published.is_(True),
            or_(*conditions),
        )
        .order_by(
            case((Article.id.in_(linked_ids), 0), else_=1),
            Article.published_at.desc(),
            Article.id.desc(),
        )
        .limit(limit)
    )
    return list(db.scalars(stmt))


# ---------- 作品标签（随 Bangumi 导入写入，站内只读） ----------

# 单个作品最多保留的标签数：与 Bangumi 导入的截断规则一致，防止标签刷屏。
MAX_CONTENT_TAGS = 5

# 标签名长度上限（Tag.name 为 String(80)）：超长标签直接丢弃，不截断——
# 截断会产生语义错误的标签，丢弃只损失一个可选筛选维度。
TAG_NAME_MAX_LENGTH = 80

# 单篇资讯最多保留的识别标签数：与作品标签上限一致，防止标签刷屏。
MAX_ARTICLE_TAGS = 5

# 多标签筛选上限：URL 里最多同时按几个标签取交集。再多结果必然为空，
# 反而失去「缩小范围」的意义，也拖慢查询（每个标签一次连接）。
MAX_TAG_FILTERS = 5


def parse_tag_query(
    tags: str | None, tag: str | None = None, *, limit: int = MAX_TAG_FILTERS
) -> list[str]:
    """把 ``?tags=a,b``（逗号分隔，兼容中文逗号/顿号）与旧 ``?tag=`` 合并成列表。

    去重且保持原顺序（先写的权重更高），最多 ``limit`` 个。
    单标签 ``?tag=`` 保留兼容：详情页等旧链接仍可跳转，语义不变。
    """
    names = [
        name.strip()
        for name in (tags or "").replace("，", ",").replace("、", ",").split(",")
        if name.strip()
    ]
    single = (tag or "").strip()
    if single and single not in names:
        names.append(single)
    return names[:limit]


def normalize_tag_names(tag_names: list[str]) -> list[str]:
    """标签名卫生规则（作品标签与资讯识别标签共用，避免两套实现漂移）：

    - 去首尾空白、丢弃空名与超长名（TAG_NAME_MAX_LENGTH，不截断）；
    - 去重且保持原顺序（先出现的排名更靠前）。
    """
    names: list[str] = []
    for raw in tag_names:
        name = (raw or "").strip()
        if not name or len(name) > TAG_NAME_MAX_LENGTH or name in names:
            continue
        names.append(name)
    return names


def get_or_create_tag(db: Session, name: str) -> Tag:
    """按名称取标签，不存在则创建；调用方负责把名称裁剪到长度上限内。"""
    tag = db.scalar(select(Tag).where(Tag.name == name))
    if tag is None:
        tag = Tag(name=name)
        db.add(tag)
        db.flush()  # 先拿到 id，便于同批次的关联行引用
    return tag


def replace_content_tags(db: Session, content_id: int, tag_names: list[str]) -> list[str]:
    """用给定标签列表整体替换某作品的标签，返回最终生效的标签名列表。

    - 名称走 normalize_tag_names 卫生规则；
    - 最多保留前 MAX_CONTENT_TAGS 个（导入侧已按标注数截断，这里兜底）；
    - 先删旧关联再建新关联：重复导入同一作品不会堆叠关联行，
      标签被源站移除后本地同步移除（标签是派生命名，不是本地资产）。
    """
    names = normalize_tag_names(tag_names)[:MAX_CONTENT_TAGS]

    db.execute(sa_delete(ContentTag).where(ContentTag.content_id == content_id))
    for name in names:
        tag = get_or_create_tag(db, name)
        db.add(ContentTag(content_id=content_id, tag_id=tag.id))
    db.commit()
    # 标签变了，推荐索引必须作废：否则最长滞后 TAG_INDEX_TTL_SECONDS 才生效，
    # 期间推荐仍按旧标签算（测试里改完标签立刻查推荐，不失效就会读到上一次的结果）。
    invalidate_tag_index()
    return names


def list_content_tags(db: Session, content_id: int) -> list[str]:
    """某作品的标签名列表（按 tag_id 稳定排序，即入库顺序）。"""
    return list(
        db.scalars(
            select(Tag.name)
            .join(ContentTag, ContentTag.tag_id == Tag.id)
            .where(ContentTag.content_id == content_id)
            .order_by(Tag.id)
        )
    )


def list_content_tags_map(db: Session, content_ids) -> dict[int, list[str]]:
    """批量取多部作品的标签：{content_id: [标签名]}（一次查询，避免列表页 N+1）。

    传入的 id 全部出现在结果里（无标签的作品对应空列表），顺序稳定；
    传入空列表直接返回空 dict，不查库。
    """
    cleaned = sorted({int(item) for item in content_ids or []})
    if not cleaned:
        return {}
    result: dict[int, list[str]] = {content_id: [] for content_id in cleaned}
    rows = db.execute(
        select(ContentTag.content_id, Tag.name)
        .join(Tag, Tag.id == ContentTag.tag_id)
        .where(ContentTag.content_id.in_(cleaned))
        .order_by(Tag.id)
    )
    for content_id, name in rows:
        result[int(content_id)].append(name)
    return result


def replace_content_studios(
    db: Session, content_id: int, names: list[str]
) -> list[str]:
    """整体替换某作品的制作公司（保序去重，最多 80 字符），返回最终列表。"""
    cleaned: list[str] = []
    for name in names or []:
        text_value = str(name).strip()
        if text_value and len(text_value) <= 80 and text_value not in cleaned:
            cleaned.append(text_value)

    db.execute(sa_delete(ContentStudio).where(ContentStudio.content_id == content_id))
    for name in cleaned:
        db.add(ContentStudio(content_id=content_id, name=name))
    db.commit()
    return cleaned


def list_content_studios(db: Session, content_id: int) -> list[str]:
    """某作品的制作公司列表（按写入顺序）。"""
    return list(
        db.scalars(
            select(ContentStudio.name)
            .where(ContentStudio.content_id == content_id)
            .order_by(ContentStudio.id)
        )
    )


def replace_content_credits(
    db: Session, content_id: int, credits: list[dict]
) -> int:
    """整体替换某作品的制作人员（幂等），返回写入条数。"""
    rows: list[ContentCredit] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(credits or []):
        role = str(item.get("role") or "").strip()[:30]
        name = str(item.get("name") or "").strip()[:100]
        if not role or not name:
            continue
        key = (role, name)
        if key in seen:
            continue
        seen.add(key)
        detail = str(item.get("detail") or "").strip()[:200] or None
        person_id = item.get("person_id")
        tier = str(item.get("tier") or "main")
        if tier not in ("main", "long", "candidate"):
            tier = "main"
        rows.append(
            ContentCredit(
                content_id=content_id,
                person_id=int(person_id) if person_id else None,
                role=role,
                name=name,
                detail=detail,
                sort_order=int(item.get("sort_order") or index),
                tier=tier,
            )
        )

    db.execute(sa_delete(ContentCredit).where(ContentCredit.content_id == content_id))
    for row in rows:
        db.add(row)
    db.commit()
    return len(rows)


def promote_staff_candidates(
    db: Session,
    *,
    names: list[str] | None = None,
    threshold: int = 10,
) -> int:
    """长尾职员转正：本站累计 ≥ threshold 部作品的候选升级为 long（展示）。

    - 「作品数」按 ``distinct content_id`` 统计，同一作品多职位只算一部；
    - names 给定时只检查这些人（同步单部作品后的增量检查），为空则全表扫；
    - 不维护「知名名单」：数据越多越准，名单不会过时。
    """
    stmt = (
        select(ContentCredit.name, func.count(func.distinct(ContentCredit.content_id)))
        .where(ContentCredit.tier.in_(("candidate", "long")))
        .group_by(ContentCredit.name)
        .having(func.count(func.distinct(ContentCredit.content_id)) >= threshold)
    )
    if names:
        stmt = stmt.where(ContentCredit.name.in_(names))
    eligible = [str(name) for name, _count in db.execute(stmt)]
    if not eligible:
        return 0

    result = db.execute(
        update(ContentCredit)
        .where(ContentCredit.tier == "candidate", ContentCredit.name.in_(eligible))
        .values(tier="long")
    )
    db.commit()
    return result.rowcount or 0


def list_content_credits(
    db: Session, content_id: int, tier: str | None = None
) -> list[ContentCredit]:
    """某作品的制作人员（按 sort_order 稳定排序）。"""
    stmt = select(ContentCredit).where(ContentCredit.content_id == content_id)
    if tier:
        stmt = stmt.where(ContentCredit.tier == tier)
    return list(db.scalars(stmt.order_by(ContentCredit.sort_order, ContentCredit.id)))


def replace_content_cast(db: Session, content_id: int, cast: list[dict]) -> int:
    """整体替换角色-声优（只存原版配音），返回写入条数。"""
    rows: list[ContentCast] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(cast or []):
        character = str(item.get("character") or "").strip()[:100]
        actor = str(item.get("actor") or "").strip()[:100]
        if not character or not actor:
            continue
        key = (character, actor)
        if key in seen:
            continue
        seen.add(key)
        character_id = item.get("character_id")
        person_id = item.get("person_id")
        relation = str(item.get("relation") or "").strip()[:10] or None
        rows.append(
            ContentCast(
                content_id=content_id,
                character=character,
                character_id=int(character_id) if character_id else None,
                person_id=int(person_id) if person_id else None,
                actor=actor,
                relation=relation,
                sort_order=int(item.get("sort_order") or index),
            )
        )

    db.execute(sa_delete(ContentCast).where(ContentCast.content_id == content_id))
    for row in rows:
        db.add(row)
    db.commit()
    return len(rows)


def list_content_cast(
    db: Session, content_id: int, limit: int | None = None
) -> list[ContentCast]:
    """某作品的角色-声优（按出场顺序）。"""
    stmt = (
        select(ContentCast)
        .where(ContentCast.content_id == content_id)
        .order_by(ContentCast.sort_order, ContentCast.id)
    )
    if limit:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def replace_content_facts(db: Session, content_id: int, facts: dict) -> int:
    """整体替换客观信息键值（幂等），返回写入条数。"""
    items = []
    for key, value in (facts or {}).items():
        name = str(key).strip()[:50]
        text_value = str(value).strip()[:500]
        if name and text_value:
            items.append((name, text_value))

    db.execute(sa_delete(ContentFact).where(ContentFact.content_id == content_id))
    for name, text_value in items:
        db.add(ContentFact(content_id=content_id, key=name, value=text_value))
    db.commit()
    return len(items)


def list_content_facts(db: Session, content_id: int) -> list[tuple[str, str]]:
    """某作品的客观信息（按写入顺序）。"""
    rows = db.execute(
        select(ContentFact.key, ContentFact.value)
        .where(ContentFact.content_id == content_id)
        .order_by(ContentFact.id)
    ).all()
    return [(str(key), str(value)) for key, value in rows]


def _build_tag_index(db: Session) -> tuple[dict, dict, set]:
    """扫出「作品 → 规范题材标签」索引：(标量表, 标签表, 站内标签全集)。

    只取打分真正需要的标量列，不取整个 Content 实体：「作品 × 标签」是十几万行
    的 JOIN 结果，取实体等于把每一行都实例化成 ORM 对象（本函数只用其中几个
    字段），而 Content.aliases 是 JSON 列，每行还会触发一次 json.loads。线上
    12012 部作品实测首页 1.78s，96% 耗在这两件事上（2026-10-26 改）。
    """
    rows = db.execute(
        select(
            Content.id,
            Content.bangumi_id,
            Content.title,
            Content.type,
            Content.year,
            Content.rating,
            # 评分人数一起取：这些 dict 直接喂给卡片模板，缺了它卡片就无法
            # 判断分数能不能显示，低票的 10 分会照样漏出来。
            Content.rating_count,
            Tag.name,
        )
        .join(ContentTag, ContentTag.content_id == Content.id)
        .join(Tag, Tag.id == ContentTag.tag_id)
        .order_by(Content.id, Tag.id)
    ).all()
    # 同一作品在结果里占多行（每个标签一行），标量只在首次登记即可
    plain_by_id: dict[int, dict] = {}
    tags_by_content: dict[int, set[str]] = {}
    site_tags: set[str] = set()
    for content_id, bangumi_id, title, content_type, year, rating, rating_count, tag_name in rows:
        if content_id not in plain_by_id:
            plain_by_id[content_id] = {
                "id": content_id,
                "bangumi_id": bangumi_id,
                "title": title,
                "type": content_type,
                "year": year,
                "rating": rating,
                "rating_count": rating_count,
            }
        name = str(tag_name)
        # 站内标签也归一到规范名：未洗过的长尾写法（「日常系」）能对上口味词
        canonical = canonical_genre(name) or name
        site_tags.update((name, canonical))
        tags_by_content.setdefault(content_id, set()).add(canonical)
    return plain_by_id, tags_by_content, site_tags


# 「作品 × 题材标签」索引的进程内缓存：全站一份，按 TTL 复用（单位秒）。
# 作品与标签都是低频写入，而每次重建要扫十几万行 JOIN——首页请求、同步后的
# 报告重算、兜底推荐都会走这里，不缓存就是同样的活重复三遍（2026-10-28）。
TAG_INDEX_TTL_SECONDS = 600
# 按数据库 URL 分槽，而不是单槽全局变量：pytest 每个用例建自己的临时 SQLite
# 文件，单槽会让 A 用例扫出来的索引被 B 用例继续用（2026-10-28 改）。线上只有一个
# 库，实际就是单槽；多进程部署的注意事项见 _tag_index 的注释。
_tag_index_cache: dict[str, tuple[float, tuple[dict, dict, set]]] = {}


def _tag_index(db: Session) -> tuple[dict, dict, set]:
    """取索引：TTL 内复用上次的扫描结果。

    返回值全链路只读（打分时的 tags & avoided 是集合运算，不会就地改这两个集合），
    所以同一库共享一份是安全的。

    **前提：uvicorn 单 worker（无 --workers）**，因此进程内缓存不会读到另一个
    进程的旧数据。若以后改成多 worker / gunicorn 多进程，每个进程各持一份缓存
    会互相不一致，届时要么把 TTL 压到极低、要么换成进程外缓存——这一条务必同步改。
    """
    bind = db.get_bind()
    url = getattr(bind, "url", None) or getattr(getattr(bind, "engine", None), "url", None)
    key = str(url) if url is not None else "default"
    now = time.monotonic()
    cached = _tag_index_cache.get(key)
    if cached is not None and now - cached[0] < TAG_INDEX_TTL_SECONDS:
        return cached[1]
    index = _build_tag_index(db)
    _tag_index_cache[key] = (now, index)
    return index


def invalidate_tag_index() -> None:
    """作品入库 / 标签变更后作废所有标签派生缓存（推荐索引 + 筛选栏计数）。

    这样推荐不会按旧标签算、筛选栏 chips 计数也不会滞后（最长滞后 TTL）。
    """
    _tag_index_cache.clear()
    _tag_count_cache.clear()


# ---------- 筛选栏标签计数缓存（防重查询洪泛） ----------
# /contents?all_tags=1 走全量标签计数：线上 30 万行 content_tags 聚合 ~2.4s，
# 单 worker 并发堆积会顶到 1.3G 触发 OOM（2026-11 代理池洪泛事故）。标签是低频
# 写入，缓存结果与 _tag_index 同 TTL、同失效时机即可，命中时降到毫秒级。
# key 含 db URL + content_type + exclude + limit，保证不同筛选口径互不串。
TAG_COUNT_TTL_SECONDS = 300
_tag_count_cache: dict[str, tuple[float, list[tuple[str, int]]]] = {}


def _db_cache_key(db: Session) -> str:
    bind = db.get_bind()
    url = getattr(bind, "url", None) or getattr(getattr(bind, "engine", None), "url", None)
    return str(url) if url is not None else "default"


def recommend_contents(
    db: Session,
    *,
    positive_tags: list[str],
    avoided_tags: list[str],
    exclude_bangumi_ids: set[int] | None = None,
    limit: int = 6,
    positive_weights: dict[str, float] | None = None,
) -> list[dict]:
    """按口味从站内作品库挑推荐：本命题材命中打分，避雷题材一票否决。

    - 匹配两侧都过题材归一：口味词（画像里的 Bangumi 原始标签 / 用户自然语言）
      经 ``tagging.expand_genre_names`` 展开成站内真实标签名，作品标签也归一到
      规范名——「日常系」「致郁系」「体育竞技」不再精确对撞落空（避雷静默失效）；
    - 只推有题材标签的作品（无标签无法证明命中）；
    - 命中数为主排序，评分做同分加权；已收藏（bangumi_id 命中快照）的剔除；
    - 避雷标签出现在作品标签里就直接跳过——宁可少推，不推雷；
    - ``positive_weights`` 给个别口味词更高权重（键与 positive_tags 同口径的
      原始词，如「近期口味」命中的标签权重高于「总口味」），缺省等权——
      等权时得分与旧行为完全一致（命中数 × 10 + 评分）。
    """
    exclude = {int(value) for value in (exclude_bangumi_ids or [])}

    # 索引走进程内缓存：上面的 JOIN 每次重扫是首页最大的一笔开销，而作品与标签
    # 都属于低频写入，TTL 内直接复用上一次的结果，打分口径与返回结构均未变。
    plain_by_id, tags_by_content, site_tags = _tag_index(db)

    positive = expand_genre_names(positive_tags or [], site_tags)
    avoided = set(expand_genre_names(avoided_tags or [], site_tags))
    # 权重键与 positive_tags 同口径（展开前的原始口味词），展开后的规范名继承权重
    raw_weights = positive_weights or {}
    weights: dict[str, float] = {}
    for raw in positive_tags or []:
        for name in expand_genre_names([raw], site_tags):
            weights[name] = float(raw_weights.get(raw, 1.0))

    scored: list[dict] = []
    for content_id, tags in tags_by_content.items():
        item = plain_by_id[content_id]
        bangumi_id = item["bangumi_id"]
        if bangumi_id is not None and int(bangumi_id) in exclude:
            continue
        if tags & avoided:
            continue
        matched = [name for name in positive if name in tags]
        if not matched:
            continue
        scored.append(
            {
                "content_id": item["id"],
                "title": item["title"],
                "type": item["type"],
                "year": item["year"],
                # rating 保留源站原值：展示端要连「人数」一起判断才渲染「--」；
                # 但排序与加权一律用 effective_rating（人数不足按 0），
                # 否则「1 个人打的 10 分」既排在最前、又被当成高分加权顶上首页
                # （2026-10-28 实测就是这两个现象）。
                "rating": float(item["rating"] or 0),
                "rating_count": item["rating_count"],
                "matched": matched[:3],
                "score": sum(weights.get(name, 1.0) for name in matched) * 10
                + effective_rating(item["rating"], item["rating_count"]),
            }
        )

    scored.sort(
        key=lambda item: (
            -item["score"],
            -effective_rating(item["rating"], item["rating_count"]),
            item["content_id"],
        )
    )
    results = []
    for item in scored[: max(0, limit)]:
        results.append(
            {
                "content_id": item["content_id"],
                "title": item["title"],
                "type": item["type"],
                "year": item["year"],
                "rating": item["rating"],
                # 卡片要连人数一起判断分数能不能显示，缺了它首页仍会漏出 10.0
                "rating_count": item["rating_count"],
                "matched": item["matched"],
                "reason": f"命中本命题材：{'、'.join(item['matched'])}",
            }
        )
    return results


QUIZ_TYPES = ("anime", "comic", "game", "novel")
# 主题面只出动画：站内动画压倒性多数（7894 vs 1428/1464/1226），四类均分会把
# 问卷稀释成「你看过动画吗」；漫画/游戏/轻小说改走折叠的「附加题」，想看的人
# 自己展开，不占主题面题量（2026-10-28 用户定）。
QUIZ_MAIN_TYPES = ("anime",)
QUIZ_EXTRA_TYPES = ("comic", "game", "novel")
# 附加题每类抽几张（可选，页面默认折叠）
QUIZ_EXTRA_PER_TYPE = 4
# 热度池的倍数：每个类目先按热度倒序取「名额 × 本值」条作候选，再从中随机抽。
# 太小则题目永远是那几部顶流；太大则混进大量冷门。
QUIZ_POOL_FACTOR = 6

# 年份分层（发行年区间 + 该段占比）：老番 / 中段 / 新番。
# 纯按热度排序时题面 57% 落在 2010s、2020 年后只占四分之一（2026-10-28 线上实测：
# top120 池子里 2010s 68 部、2020s 31 部、2000s 18 部、1990s 3 部），追新番的人
# 一张自己看过的题卡都摸不到；分层后每段各占一份，越新的段权重越高。
QUIZ_YEAR_BUCKETS = (
    (None, 2009, 0.20),
    (2010, 2019, 0.35),
    (2020, None, 0.45),
)

# 题材保底：常见观看口味各保底抽几张，避免热度池把题面洗成「少年漫改专场」
# （热度排序天然偏话题作，治愈 / 日常 / 悬疑可能一张都不出现，题材垂直度就测不准）。
# 词取站内标签（content_tags ← Bangumi 题材词），组内是或关系。
QUIZ_GENRE_BUCKETS = (
    ("热血战斗", ("热血", "战斗")),
    ("恋爱", ("恋爱",)),
    ("日常搞笑", ("日常", "搞笑")),
    ("科幻机战", ("科幻", "机战", "萝卜")),
    ("奇幻异世界", ("奇幻", "异世界")),
    ("治愈", ("治愈",)),
    ("悬疑推理", ("悬疑", "推理")),
    ("校园青春", ("校园", "青春")),
)
# 题材保底占题面的比例：20 题 → 每类 1 张（共 8 张），100 题 → 每类 5 张（共 40 张）。
QUIZ_GENRE_SHARE = 0.4

# 题面热度带：题测要能区分「只看热门」和「专挖冷门」，但也不能出太冷门没人认识的。
# rating_count 是 Bangumi 评分人数，量级约 100（极冷门）~ 10 万+（霸权番）。
# - FLOOR：低于这数的作品社区里基本没人知道，当题面等于送分 / 劝退，直接不要；
# - 同桶内改成「跨热度均匀取样」（见 _quiz_take_stratified），保证每套题里既有
#   全民霸权、也有评分区才摸得到的冷门——这样主流厨 / 冷门挖掘机都摸得着，不会
#   人人都是评价党 / 主流厨（2026-10-29 修：此前题库只取热度头部，且作答 popularity
#   被清零，mainstream 维度恒 50，全掉进主流厨 / 评价党）。
QUIZ_POP_FLOOR = 800


def _quiz_columns():
    """题面要取的标量列：不取 Content 实体（aliases 是 JSON 列，取实体会逐行 json.loads）。

    series_id 一并取出来，仅供系列去重用（不渲染）——同一季的多季 / 剧场版
    同时被抽中，等于白白占掉两个名额。
    """
    return (
        Content.id,
        Content.title,
        Content.type,
        Content.year,
        Content.rating,
        Content.rating_count,
        Content.image_url,
        Content.series_id,
    )


def _quiz_pool(
    db: Session,
    content_type: str,
    *,
    limit: int,
    year_min: int | None = None,
    year_max: int | None = None,
    pop_min: int | None = QUIZ_POP_FLOOR,
    pop_max: int | None = None,
) -> list:
    """圈一个热度池：类目 + 有本地封面 + 可选年段 + 可选热度带，评分人数倒序。

    ``pop_min`` 默认 ``QUIZ_POP_FLOOR``：太冷门（评分人数极少）的作品社区里没人
    认识，当题面等于送分；``pop_max`` 可用来单独切「热门带」或「冷门带」。
    结果按评分人数降序，供 _quiz_take_stratified 按热度排名均匀取样。
    """
    stmt = select(*_quiz_columns()).where(
        Content.type == content_type,
        Content.image_url.is_not(None),
        Content.image_url != "",
    )
    if year_min is not None:
        stmt = stmt.where(Content.year >= year_min)
    if year_max is not None:
        stmt = stmt.where(Content.year <= year_max)
    if pop_min is not None:
        stmt = stmt.where(Content.rating_count >= pop_min)
    if pop_max is not None:
        stmt = stmt.where(Content.rating_count <= pop_max)
    stmt = stmt.order_by(
        func.coalesce(Content.rating_count, 0).desc(), Content.rating.desc()
    ).limit(max(0, int(limit)))
    return db.execute(stmt).all()


def _quiz_genre_pools(db: Session, per_genre: int) -> dict[str, list]:
    """一次查出所有保底题材的候选，按题材组切好（组内保持热度倒序）。

    一条 join 查询代替「每组一条」：8 个题材组串行查 8 次，在选题页首屏就是
    8 次往返；这里按热度全局排序后顺序扫一遍，每组只留前
    ``per_genre × QUIZ_POOL_FACTOR`` 条（同一作品命中组内多个标签时只留一次）。
    """
    labels = {name: label for label, names in QUIZ_GENRE_BUCKETS for name in names}
    stmt = (
        select(*_quiz_columns(), Tag.name)
        .join(ContentTag, ContentTag.content_id == Content.id)
        .join(Tag, Tag.id == ContentTag.tag_id)
        .where(
            Content.type == QUIZ_MAIN_TYPES[0],
            Content.image_url.is_not(None),
            Content.image_url != "",
            Content.rating_count >= QUIZ_POP_FLOOR,
            Tag.name.in_(tuple(labels)),
        )
        .order_by(func.coalesce(Content.rating_count, 0).desc(), Content.rating.desc())
    )
    # 候选窗口加宽到 3 倍：题材桶单类只取 1 张，但窗口要覆盖从热门到冷门，
    # 随机抽样时才可能摸到冷门（否则题材桶全是头部热门，全题面偏热）。
    cap = max(1, per_genre * QUIZ_POOL_FACTOR * 3)
    groups: dict[str, list] = {label: [] for label, _names in QUIZ_GENRE_BUCKETS}
    for row in db.execute(stmt).all():
        bucket = groups[labels[row[-1]]]
        if len(bucket) < cap:
            bucket.append(row[:-1])
    return groups


def _quiz_keys(row) -> tuple[str, ...]:
    """系列去重键（可能两个）：同 IP 的多季 / 剧场版视为同一部。

    同时给出标题归一键与 ``series_id`` 键，任一命中即算同系列——线上系列
    归得并不齐，同一个 IP 常见「一季有 series_id、二季没有」，只取一种键会漏。
    """
    keys: list[str] = []
    title = str(row[1] or "")
    if title:
        keys.append(f"t:{series_title_key(title)}")
    series_id = row[7] if len(row) > 7 else None
    if series_id:
        keys.append(f"sid:{int(series_id)}")
    return tuple(keys) or (f"id:{row[0]}",)


def _quiz_same_series(left: str, right: str) -> bool:
    """两个归一键是否属于同一系列：完全相同，或短的整串是长的前缀（≥4 字）。

    ``series_title_key`` 只剥**尾部**的季 / 剧场版标记，中缀的剥不掉：
    「进击的巨人 第三季 Part.2」「新世纪福音战士剧场版 Air/真心为你」都会保留
    全名。所以再叠一层前缀判断——与首页去重同一套口径，只认「整串是前缀」且
    前缀 ≥ 4 字：「魔法少女小圆」不是「魔法少女奈叶」的前缀，不会误并。

    ``sid:`` 键只做全等比较：数字前缀（sid:12 / sid:123）会假命中。
    """
    if left == right:
        return True
    if left.startswith("sid:") or right.startswith("sid:"):
        return False
    short, longer = (left, right) if len(left) <= len(right) else (right, left)
    # "t:" 占 2 个字符，余下 ≥ 4 字才算有效前缀
    return len(short) >= 6 and longer.startswith(short)


def _quiz_take(
    rng: random.Random, pool, count: int, seen: set, used: list | None = None
) -> list:
    """从池里随机取 count 条（跳过已选的，跳过同系列已出现的）。

    必须**边取边判**：先把整池过滤一遍再 ``rng.sample``，同一池里的两季会在
    过滤阶段同时通过，然后被一起抽中（2026-10-28 实测：进击的巨人第三季与正传、
    EVA TV 与剧场版同时出现在同一批题面）。
    """
    if count <= 0:
        return []
    fresh = [row for row in pool if row[0] not in seen]
    if not fresh:
        return []
    rng.shuffle(fresh)
    take: list = []
    for row in fresh:
        if len(take) >= count:
            break
        if used is not None:
            keys = _quiz_keys(row)
            if any(_quiz_same_series(key, taken) for key in keys for taken in used):
                continue
        take.append(row)
        seen.add(row[0])
        if used is not None:
            used.extend(_quiz_keys(row))
    return take


def _quiz_take_stratified(
    rng: random.Random, pool, count: int, seen: set, used: list | None = None
) -> list:
    """跨热度均匀取样：``pool`` 已按热度降序，等间隔取 ``count`` 个，跳过已选 / 同系列。

    纯随机（_quiz_take）在「只取热度头部」的池子里只会抽到热门；分层抽样让一套题
    同时覆盖热度高低两端——既有全民霸权，也有评分区才摸得到的冷门。主流厨与
    冷门挖掘机的判定才都有样本，不会人人都是同一顶帽子（2026-10-29）。
    """
    if count <= 0:
        return []
    fresh = [row for row in pool if row[0] not in seen]
    if not fresh:
        return []
    n = len(fresh)
    if count >= n:
        return _quiz_take(rng, fresh, count, seen, used)
    # 等间隔下标 + 随机相位：覆盖从最热到最冷的两端，每段只取一个避免扎堆
    step = max(1, n // count)
    phase = rng.randrange(step)
    taken: list = []
    for k in range(count):
        idx = phase + k * step
        if idx >= n:
            break
        row = fresh[idx]
        if used is not None:
            keys = _quiz_keys(row)
            if any(_quiz_same_series(key, taken_key) for key in keys for taken_key in used):
                continue
        taken.append(row)
        seen.add(row[0])
        if used is not None:
            used.extend(_quiz_keys(row))
    # 系列去重滤掉太多没凑满时，从剩余里随机补（仍跳同系列）
    if len(taken) < count:
        rest = [row for row in fresh if row[0] not in seen]
        rng.shuffle(rest)
        for row in rest:
            if len(taken) >= count:
                break
            if used is not None:
                keys = _quiz_keys(row)
                if any(_quiz_same_series(key, taken_key) for key in keys for taken_key in used):
                    continue
            taken.append(row)
            seen.add(row[0])
            if used is not None:
                used.extend(_quiz_keys(row))
    rng.shuffle(taken)
    return taken


def _quiz_payload(rows) -> list[dict]:
    return [
        {
            "id": content_id,
            "title": title,
            "type": content_type,
            "year": year,
            "rating": rating,
            "rating_count": rating_count,
            "image_url": image_url,
        }
        for content_id, title, content_type, year, rating, rating_count, image_url, _series_id in rows
    ]


def sample_quiz_contents(
    db: Session, size: int = 20, seed: object = 0, types=None
) -> list[dict]:
    """选题式成分测试的题面：题材保底 + 年份分层 + 热度打底 + 随机打散。

    - 默认只出**动画**（``QUIZ_MAIN_TYPES``）：站内动画压倒性多数，四类均分会把
      问卷稀释成「你看过动画吗」。漫画 / 游戏 / 轻小说传 ``types=QUIZ_EXTRA_TYPES``
      单独取一小批，页面上折进「附加题」，不占主题面题量；
    - **题材保底**（``QUIZ_GENRE_BUCKETS``）：常见观看口味各留一份名额，先把题面
      的题材面铺开。热度排序天然偏话题作 / 少年漫改，不加保底时治愈、悬疑、日常
      可能一张都不出现，「题材垂直度」这一维就测不出东西；
    - **年份分层**（``QUIZ_YEAR_BUCKETS``）：剩余名额按老番 / 中段 / 新番分配。
      纯按热度排时 2020 年后的新番只有四分之一能进池（评分人数还没攒够），
      追新番的人整页题卡都不认识——而这正是「题面要新」的关键；
    - 每段内部仍按「评分人数 + 评分」圈热度池、只取有本地封面的；但不再纯随机——
      改成**跨热度均匀取样**（``_quiz_take_stratified``）：候选窗口加宽（≥120）、
      按评分人数降序，等间隔取，保证一套题里既有全民霸权、也有评分区才摸得到的
      冷门。否则题库只取热度头部 + 作答 popularity 被清零，mainstream 维度恒 50，
      人人都是主流厨 / 评价党（2026-10-29 修）。某段候选不够（小库 / 年代集中）
      时用全动画池兜底，所以 ``year`` 为空的条目也不会永远被漏掉；
    - ``seed`` 决定抽到哪几张：同一 seed 题目稳定（刷新 / 回来接着选不会换题），
      页面换一个 seed 就是「换一批」；
    - **同系列只出一张**：多季 / 剧场版（《链锯人》TV 与剧场版、《辉夜》2019 与
      2022）同时进题面等于白占两个名额，按 ``series_id`` + 标题归一键去重；
    - 只 select 需要的标量列，不取 Content 实体：aliases 是 JSON 列，取实体会
      每行触发一次 json.loads（首页那个 1.78s 的旧坑）。
    """
    picked_types = tuple(types or QUIZ_MAIN_TYPES)
    size = max(1, int(size))
    rng = random.Random(str(seed))

    # 附加题（漫画 / 游戏 / 轻小说）：类目均分 + 热度池。题量小，不做年份 / 题材分层。
    if picked_types != QUIZ_MAIN_TYPES:
        per_type = max(1, size // len(picked_types))
        picked = []
        seen_extra: set = set()
        used_extra: list = []
        for content_type in picked_types:
            rows = _quiz_pool(db, content_type, limit=per_type * QUIZ_POOL_FACTOR)
            picked.extend(_quiz_take(rng, rows, per_type, seen_extra, used_extra))
        rng.shuffle(picked)
        return _quiz_payload(picked)

    picked: list = []
    seen: set = set()
    used_keys: list = []

    # 1) 题材保底：先占掉一批，保证常见口味在题面里都有落点。
    #    用跨热度均匀取样：单类窗口已加宽到 3 倍，随机相位从热门到冷门都可能摸到。
    per_genre = max(1, round(size * QUIZ_GENRE_SHARE / len(QUIZ_GENRE_BUCKETS)))
    genre_pools = _quiz_genre_pools(db, per_genre)
    for label, _names in QUIZ_GENRE_BUCKETS:
        if len(picked) >= size:
            break
        picked.extend(
            _quiz_take_stratified(
                rng,
                genre_pools[label],
                min(per_genre, size - len(picked)),
                seen,
                used_keys,
            )
        )

    # 2) 年份分层：剩余名额按老 / 中 / 新分配，除不尽的余数给新番。
    #    每段窗口足够大（≥60）且按热度降序，分层抽样把热度高低两端都铺开——
    #    追新番的人摸到新番、补老番的人摸到老番，主流 / 冷门都看得见过。
    remain = size - len(picked)
    if remain > 0:
        quotas = [int(remain * share) for _lo, _hi, share in QUIZ_YEAR_BUCKETS]
        quotas[-1] += remain - sum(quotas)
        for (year_min, year_max, _share), quota in zip(QUIZ_YEAR_BUCKETS, quotas):
            if quota <= 0:
                continue
            pool = _quiz_pool(
                db,
                QUIZ_MAIN_TYPES[0],
                year_min=year_min,
                year_max=year_max,
                limit=max(quota * QUIZ_POOL_FACTOR * 4, 120),
            )
            picked.extend(_quiz_take_stratified(rng, pool, quota, seen, used_keys))

    # 3) 兜底：小库 / 年代集中时某些段候选为空，用全动画池补齐（同样分层抽样）
    if len(picked) < size:
        pool = _quiz_pool(
            db, QUIZ_MAIN_TYPES[0], limit=max(size * QUIZ_POOL_FACTOR * 4, 240)
        )
        picked.extend(
            _quiz_take_stratified(rng, pool, size - len(picked), seen, used_keys)
        )

    rng.shuffle(picked)
    return _quiz_payload(picked)


# 首页「推荐作品」的编辑口味：站长的本命 / 避雷（站内标签口径，匹配时经 tagging 展开）。
# 换口味只改这两行——本命命中越多排名越前，避雷命中一票否决。
# 避雷只写「真正与本命相斥」的题材：硬核科幻/奇幻 不写——科幻/奇幻是很多本命作品的
# 副标签（凉宫春日就是 科幻+搞笑+校园），一刀切会把入坑作也否掉；而纯硬核作品没有
# 日常/百合/搞笑 标签，本来就命中不了本命，用不着否决。
HOME_TASTE_POSITIVE = ("日常", "轻喜剧", "后宫", "党争", "百合", "扭曲情感")
HOME_TASTE_AVOIDED = ("宏大叙事", "致郁系", "体育竞技", "大男主爽番")

# 系列归一键要剥的尾部形态词：季/期用正则（带数字），这些直接按后缀剥。
_SERIES_SEASON_RE = re.compile(
    r"(?:第[0-9一二三四五六七八九十百]+[季期部章篇]|[0-9]+\s*期|(?:season|シーズン)\s*[0-9]+)\s*$",
    re.IGNORECASE,
)
_SERIES_TAIL_WORDS = (
    "剧场版", "劇場版", "总集篇", "總集篇", "特别篇", "特別篇", "特典", "番外篇", "番外",
    "完结篇", "完結篇", "前篇", "后篇", "後篇", "ova", "oad", "续", "續",
)
_SERIES_TAIL_PUNCT = " 　、。，,.!！?？·・-–—~～&＆:：/／\\'\"「」『』【】()（）"


def series_title_key(title: str) -> str:
    """标题的系列归一键：剥掉季/期/剧场版/特典等后缀与尾部标点。

    只做保守归一（不猜剧情）：剥完还剩下的差异交给「前缀聚类」兜底——
    「街角魔族」是「街角魔族 2丁目」的前缀，两者归到同一系列。
    """
    name = unicodedata.normalize("NFKC", (title or "").strip())
    for _ in range(3):
        stripped = _SERIES_SEASON_RE.sub("", name)
        lowered = stripped.casefold()
        for word in _SERIES_TAIL_WORDS:
            if lowered.endswith(word):
                stripped = stripped[: -len(word)]
                lowered = stripped.casefold()
        stripped = stripped.rstrip(_SERIES_TAIL_PUNCT)
        if stripped == name or not stripped:
            break
        name = stripped
    return name.casefold()


def _home_pick_group_key(row: Content, title_keys: list[str]) -> str:
    """推荐位的系列分组键：始终按标题前缀聚类（与 series_id 无关）。

    用前缀聚类而非 series_id，是因为 series_id 只覆盖「已在库里显式归系列」的作品，
    而像「街角魔族 2丁目」「摇曳百合 夏日时光！」这类卷/副标题续作未必进过系列，
    只有前缀聚类能稳定把它们和正传并成一组，保证「多季只推一季」。series_id 仍服务于
    系列浏览页，但不参与首页去重，避免系列未建全时首页出现重复。

    前缀聚类只认「整标题是另一部的前缀」（且前缀 ≥ 4 字）——
    「摇曳百合」→「摇曳百合 夏日时光」，不会把「魔法少女小圆」和「魔法少女奈叶」
    误并（两者互不为前缀）。
    """
    key = series_title_key(row.title)
    if not key:  # 无标题的脏数据各自成组，避免空前缀把整批并成一个系列
        return f"id:{row.id}"
    for existing in title_keys:
        if existing and (key.startswith(existing) or existing.startswith(key)):
            return f"t:{existing}"
    return f"t:{key}"


def dedupe_series_picks(
    db: Session,
    picks: list[dict],
    limit: int,
    skip_content_ids: set[int] | None = None,
) -> list[Content]:
    """把 recommend_contents 的挑选结果按系列前缀聚类去重，返回有序 Content 列表。

    - **同系列只占一个推荐位**：按标题前缀聚类（与 series_id 无关，series_id 只
      服务系列浏览页），代表取该系列最早的一部（年份优先，其次 id）——推荐位
      要能从第一季看起；组序按 picks 的推荐顺序（命中数→评分）；
    - ``skip_content_ids``：登录用户已收藏 / 标注的作品不再占推荐位（游客态不传，
      行为与旧版首页完全一致）。跳过时不登记系列前缀键——用户已看过第一季时，
      推荐位上放第二季比硬塞第一季合理。
    """
    skip = {int(value) for value in (skip_content_ids or [])}
    rows = get_contents_by_ids(db, [item["content_id"] for item in picks])
    by_id = {row.id: row for row in rows}

    # 按推荐顺序（命中数→评分）聚组；组内顺序不代表推荐位顺序
    groups: dict[str, list[Content]] = {}
    order: list[str] = []
    title_keys: list[str] = []
    for item in picks:
        row = by_id.get(item["content_id"])
        if row is None or row.id in skip:
            continue
        key = _home_pick_group_key(row, title_keys)
        if key.startswith("t:") and key[2:] not in title_keys:
            title_keys.append(key[2:])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    ordered: list[Content] = []
    for key in order:
        # 同系列只推一部：取最早的一季（年份优先，其次 id）
        ordered.append(min(groups[key], key=lambda row: (row.year or 9999, row.id)))
        if len(ordered) >= limit:
            break
    return ordered


def list_home_recommendations(db: Session, limit: int = 8) -> list[Content]:
    """首页推荐作品：按站长的编辑口味挑（与成分检测的推荐同一套匹配口径）。

    - 本命题材命中越多越靠前，同命中数按评分；避雷题材一票否决（9.9 分也不推）；
    - **同系列只占一个推荐位**（dedupe_series_picks，取最早的一季从头看起）；
    - 门户面对游客，没有「已收藏」概念，不传排除集；
    - 目录还小 / 一个命中都没有时回落到评分榜（list_top_contents），保证新站不空；
      只要有命中就只推命中，不拿高分作品稀释口味。
    """
    picks = recommend_contents(
        db,
        positive_tags=list(HOME_TASTE_POSITIVE),
        avoided_tags=list(HOME_TASTE_AVOIDED),
        limit=max(limit * 4, limit),
    )
    if not picks:
        return list_top_contents(db, limit=limit)
    return dedupe_series_picks(db, picks, limit=limit)


def list_engaged_content_ids(db: Session) -> set[int]:
    """有互动的作品 id：被收藏 / 标注 / 浏览过（多用户并集，补全与封面共用）。

    标注已并入收藏行（content_favorites），所以只需扫收藏与浏览记录两张表。
    """
    ids: set[int] = set()
    for model in (ContentFavorite, ContentViewHistory):
        ids.update(int(value) for value in db.scalars(select(model.content_id).distinct()))
    return ids


def list_person_works(db: Session, person_id: int) -> dict:
    """按 Bangumi 人物 id 聚合作品：{credits: [(内容, 职位)], cast: [(内容, 角色)]}。"""
    credit_rows = db.execute(
        select(Content, ContentCredit.role)
        .join(ContentCredit, ContentCredit.content_id == Content.id)
        .where(ContentCredit.person_id == person_id)
        .order_by(Content.rating.desc(), Content.id.desc())
    ).all()
    cast_rows = db.execute(
        select(Content, ContentCast.character)
        .join(ContentCast, ContentCast.content_id == Content.id)
        .where(ContentCast.person_id == person_id)
        .order_by(Content.rating.desc(), Content.id.desc())
    ).all()
    return {
        "credits": [(content, str(role)) for content, role in credit_rows],
        "cast": [(content, str(character)) for content, character in cast_rows],
    }


def person_name(db: Session, person_id: int) -> str:
    """从已有记录里取人物名（声优或制作人员），取不到返回空串。"""
    name = db.scalar(
        select(ContentCredit.name).where(ContentCredit.person_id == person_id).limit(1)
    ) or db.scalar(
        select(ContentCast.actor).where(ContentCast.person_id == person_id).limit(1)
    )
    return str(name or "")


def list_contents_by_studio(db: Session, name: str) -> list[Content]:
    """某制作公司的作品（按评分倒序）。"""
    return list(
        db.scalars(
            select(Content)
            .join(ContentStudio, ContentStudio.content_id == Content.id)
            .where(ContentStudio.name == name)
            .order_by(Content.rating.desc(), Content.id.desc())
        )
    )


def list_tags_with_counts(
    db: Session,
    limit: int | None = 30,
    content_type: str | None = None,
    exclude: Iterable[str] | None = None,
) -> list[tuple[str, int]]:
    """标签及关联作品数，按作品数从多到少（筛选栏用）；空库返回空列表。

    count 统计的是 content_tags 关联行数；作品被删除后关联行仍在，
    计数可能略高于可见作品数——标签筛选走内连接，结果不受影响。
    content_type 传入时只统计该类型作品上的标签：动画的「机战」「BL」、
    游戏的「PC」「RPG」不跨类型混入筛选栏（四类内容各用各的标签集）。

    ``exclude`` 用于把不该出现在题材组的标签挡在 SQL 之外（形式载体与
    当前类型的专属词）：过滤必须发生在 limit 之前，否则高频形式词会
    把前 N 个名额吃光，题材组反而空了。

    默认（``content_type=None``）只统计全站题材频率：``content_tags`` 已经把
    标签与作品关联在一起，不需要再 ``JOIN contents`` 表。那一步冗余 join 会让
    SQLite 把几十万行标签关联物化成临时表再聚合——线上 4000+ 题材、30 万行
    关联时实测从 ~15ms 涨到 ~180ms（2026-10-26 改）。只有按类型过滤时才需要
    join ``Content`` 来加 ``Content.type`` 的 where 条件。
    """
    # TTL 缓存：命中即返回（拷贝，避免调用方改动污染缓存）。key 覆盖所有影响
    # 结果的入参；exclude 归一化为排序 tuple（入参常是 set，不可哈希）。
    exclude_key = tuple(sorted(exclude)) if exclude else ()
    cache_key = (_db_cache_key(db), content_type, exclude_key, limit)
    now = time.monotonic()
    cached = _tag_count_cache.get(cache_key)
    if cached is not None and now - cached[0] < TAG_COUNT_TTL_SECONDS:
        return list(cached[1])

    if content_type is not None:
        # 按类型统计：必须 join Content 才能加类型过滤
        stmt = (
            select(Tag.name, func.count(ContentTag.id))
            .select_from(ContentTag)
            .join(Tag, Tag.id == ContentTag.tag_id)
            .join(Content, Content.id == ContentTag.content_id)
            .where(Content.type == content_type)
        )
    else:
        # 全站统计：content_tags 已含 tag↔content 关联，无需再碰 contents 表
        stmt = (
            select(Tag.name, func.count(ContentTag.id))
            .select_from(ContentTag)
            .join(Tag, Tag.id == ContentTag.tag_id)
        )
    if exclude:
        stmt = stmt.where(Tag.name.not_in(list(exclude)))
    stmt = (
        stmt.group_by(Tag.id, Tag.name)
        .order_by(func.count(ContentTag.id).desc(), Tag.name)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    result = [(name, count) for name, count in db.execute(stmt).all()]
    _tag_count_cache[cache_key] = (now, list(result))
    return result


def list_years_with_counts(
    db: Session,
    content_type: str | None = None,
) -> list[tuple[int, int]]:
    """发行年份及关联作品数（筛选栏「年份」分类用），按年份倒序（新→旧）。

    年份来自 ``contents.year``（发行年，独立于 content_tags 题材标签），
    content_type 传入时只统计该类型作品上的年份，与标签筛选栏口径一致
    （动画/漫画/游戏/轻小说各用各的年份分布）。只数有年份的作品；
    年份为空（未归档发行年）的作品不进入年份筛选。
    """
    stmt = (
        select(Content.year, func.count(Content.id))
        .select_from(Content)
        .where(Content.year.isnot(None))
    )
    if content_type:
        stmt = stmt.where(Content.type == content_type)
    stmt = (
        stmt.group_by(Content.year)
        .order_by(Content.year.desc())
    )
    return [(int(year), count) for year, count in db.execute(stmt).all()]


def list_media_with_counts(
    db: Session,
    content_type: str | None = None,
) -> list[tuple[str, int]]:
    """放送形态（TV / 剧场版 / OVA / OAD / WEB）及作品数，按作品数降序。

    数据来自 ``contents.media``（清洗脚本从标签搬进来的客观信息列），
    不再混在题材标签里；只数有值的作品，未归档的进不了形式筛选。
    """
    return _column_with_counts(db, Content.media, content_type)


def list_source_material_with_counts(
    db: Session,
    content_type: str | None = None,
) -> list[tuple[str, int]]:
    """原作载体（漫画改 / 小说改 / 游戏改 / 原创…）及作品数，按作品数降序。

    与 ``list_media_with_counts`` 同源，走 ``contents.source_material`` 列。
    """
    return _column_with_counts(db, Content.source_material, content_type)


def _column_with_counts(db: Session, column, content_type: str | None):
    """按 contents 上的某列分组计数（形式筛选两列共用），空值不计数。"""
    stmt = (
        select(column, func.count(Content.id))
        .select_from(Content)
        .where(column.isnot(None), column != "")
    )
    if content_type:
        stmt = stmt.where(Content.type == content_type)
    stmt = stmt.group_by(column).order_by(func.count(Content.id).desc(), column)
    return [(str(value), int(count)) for value, count in db.execute(stmt).all()]


def list_type_specific_tags_with_counts(
    db: Session,
    content_type: str,
    names: Iterable[str],
    limit: int | None = None,
) -> list[tuple[str, int]]:
    """当前类型的专属标签（游戏类型词 / 书籍形态词）及作品数，按作品数降序。

    这些词是题材的子集但只在对应类型下才有筛选价值：给动画看「RPG」没意义，
    留在题材组里又会把「视觉小说」这类词排在动画题材前面。词表来自
    ``app.tagging.TYPE_SPECIFIC_TAGS``；词表里没有的类型（动画 / 漫画）直接返回空。
    """
    wanted = list(names)
    if not wanted:
        return []
    stmt = (
        select(Tag.name, func.count(ContentTag.id))
        .join(ContentTag, ContentTag.tag_id == Tag.id)
        .join(Content, Content.id == ContentTag.content_id)
        .where(Content.type == content_type, Tag.name.in_(wanted))
        .group_by(Tag.id, Tag.name)
        .order_by(func.count(ContentTag.id).desc(), Tag.name)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return [(name, int(count)) for name, count in db.execute(stmt).all()]


def list_favorite_counts(db: Session, content_ids) -> dict[int, int]:
    """批量取作品的收藏人数：``{content_id: 收藏数}``。

    与「收藏最多」排序同源（content_favorites 里 favorited=1 按 content_id
    聚合，见 _content_search_stmt 的相关子查询）；页面卡片只查当前页的 id，
    一次 group by 带出，避免逐作品查库（N+1）。没有收藏的作品不出现在
    返回里，模板侧按 0 处理。
    """
    ids = [int(value) for value in content_ids or []]
    if not ids:
        return {}
    rows = db.execute(
        select(ContentFavorite.content_id, func.count())
        .where(
            ContentFavorite.favorited.is_(True),
            ContentFavorite.content_id.in_(ids),
        )
        .group_by(ContentFavorite.content_id)
    ).all()
    return {int(content_id): int(count) for content_id, count in rows}


def list_all_tag_names(db: Session) -> list[str]:
    """全部标签名（识别词表用，按 id 稳定排序）。

    只返回名字，不做计数过滤：孤儿标签（已无作品关联）也保留在词表里——
    它们仍是有效的题材词，历史资讯可能提到。
    """
    return list(db.scalars(select(Tag.name).order_by(Tag.id)))


def list_tags_page(
    db: Session,
    *,
    keyword: str = "",
    page: int = 1,
    page_size: int = 50,
) -> tuple[int, list[tuple[Tag, int]]]:
    """管理端标签分页：[(Tag, 关联作品数)]，按作品数降序、同数按名称。

    与面向读者的 ``list_tags_with_counts`` 的区别：左连接把孤儿标签
    （计数 0）也列出来——管理页要能看见并清理它们；支持关键词过滤。
    """
    stmt = (
        select(Tag, func.count(ContentTag.id))
        .join(ContentTag, ContentTag.tag_id == Tag.id, isouter=True)
        .group_by(Tag.id, Tag.name)
    )
    if keyword:
        stmt = stmt.where(Tag.name.like(f"%{keyword}%"))
    total_stmt = select(func.count()).select_from(Tag)
    if keyword:
        total_stmt = total_stmt.where(Tag.name.like(f"%{keyword}%"))
    total = int(db.scalar(total_stmt) or 0)
    rows = db.execute(
        stmt.order_by(func.count(ContentTag.id).desc(), Tag.name)
        .offset((max(page, 1) - 1) * page_size)
        .limit(page_size)
    ).all()
    return total, [(tag, count) for tag, count in rows]


def tag_health(db: Session) -> dict:
    """标签体系健康度（管理端看板用，一次查询出齐）。

    返回：
    - tag_total / used / orphan：标签行总数、被引用的、无人引用的（孤儿）；
    - content_total / without_tags：作品总数、一部题材标签都没有的作品数；
    - by_type：{类型: (作品数, 有题材标签的作品数)}——分区题材覆盖度；
    - tags_per_content：有标签作品的平均 / 最大标签数。
    """
    tag_total = int(db.scalar(select(func.count()).select_from(Tag)) or 0)
    used = int(
        db.scalar(select(func.count(func.distinct(ContentTag.tag_id)))) or 0
    )
    content_total = int(db.scalar(select(func.count()).select_from(Content)) or 0)
    without_tags = int(
        db.scalar(
            select(func.count())
            .select_from(Content)
            .where(Content.id.not_in(select(ContentTag.content_id)))
        )
        or 0
    )
    tagged_by_type = {
        content_type: count
        for content_type, count in db.execute(
            select(Content.type, func.count(func.distinct(Content.id)))
            .join(ContentTag, ContentTag.content_id == Content.id)
            .group_by(Content.type)
        )
    }
    total_by_type = count_contents_by_type(db)
    # 平均 / 最大标签数：先按作品分组计数，再对计数取聚合（不能对 count 直接 avg）
    per_content = (
        select(func.count(ContentTag.tag_id).label("tag_count"))
        .group_by(ContentTag.content_id)
        .subquery()
    )
    avg_tags, max_tags = db.execute(
        select(func.avg(per_content.c.tag_count), func.max(per_content.c.tag_count))
    ).one()
    return {
        "tag_total": tag_total,
        "used": used,
        "orphan": max(tag_total - used, 0),
        "content_total": content_total,
        "without_tags": without_tags,
        "by_type": {
            content_type: (total, tagged_by_type.get(content_type, 0))
            for content_type, total in total_by_type.items()
        },
        "avg_tags": round(float(avg_tags), 1) if avg_tags else 0.0,
        "max_tags": int(max_tags or 0),
    }


def rename_tag(db: Session, name: str, new_name: str) -> tuple[bool, str]:
    """改规范名；目标名已存在时拒绝（那种情况应该用合并）。"""
    tag = db.scalar(select(Tag).where(Tag.name == name))
    if tag is None:
        return False, f"标签「{name}」不存在"
    cleaned = (new_name or "").strip()
    if not cleaned or len(cleaned) > TAG_NAME_MAX_LENGTH:
        return False, "新名称不能为空或超过长度上限"
    if cleaned == name:
        return False, "名称没有变化"
    if db.scalar(select(Tag.id).where(Tag.name == cleaned)) is not None:
        return False, f"「{cleaned}」已存在；要合并两个标签请用合并功能"
    tag.name = cleaned
    db.commit()
    return True, f"已将「{name}」改名为「{cleaned}」"


def merge_tags(db: Session, source_name: str, target_name: str) -> tuple[bool, str]:
    """把源标签的全部关联并入目标标签，然后删除源标签行。

    - 目标不存在时退化为改名（源标签直接改名成目标名）；
    - 作品已同时带有两个标签时，删掉源关联（联合唯一约束下不能有两行）；
    - 返回 (是否成功, 页面回显消息)。
    """
    source = db.scalar(select(Tag).where(Tag.name == source_name))
    if source is None:
        return False, f"源标签「{source_name}」不存在"
    if source_name == target_name:
        return False, "源标签与目标标签相同"
    target = db.scalar(select(Tag).where(Tag.name == target_name))
    if target is None:
        source.name = target_name
        db.commit()
        return True, f"「{target_name}」不存在，已将「{source_name}」改名为它"

    rows = list(db.scalars(select(ContentTag).where(ContentTag.tag_id == source.id)))
    moved = 0
    for row in rows:
        clash = db.scalar(
            select(ContentTag.id).where(
                ContentTag.content_id == row.content_id,
                ContentTag.tag_id == target.id,
            )
        )
        if clash is not None:
            db.delete(row)  # 已有目标标签：这条重复关联直接去掉
        else:
            row.tag_id = target.id
            moved += 1
    db.delete(source)
    db.commit()
    return True, f"已把 {moved} 条关联并入「{target_name}」，并删除「{source_name}」"


def delete_orphan_tags(db: Session) -> int:
    """删除没有任何作品引用的标签行，返回删除行数（管理端一键清理）。"""
    orphan_ids = [
        int(tag_id)
        for tag_id in db.scalars(
            select(Tag.id).where(Tag.id.not_in(select(ContentTag.tag_id).distinct()))
        )
    ]
    if not orphan_ids:
        return 0
    db.execute(sa_delete(Tag).where(Tag.id.in_(orphan_ids)))
    db.commit()
    return len(orphan_ids)


def list_content_titles(db: Session) -> list[tuple[int, str]]:
    """全部作品的 (id, 标题)（关联识别的匹配词表，按 id 排序）。

    显式 order_by：同名多作品只关联 id 最小的一条（见
    replace_article_content_links），词表顺序决定「第一条」是谁，
    不依赖 SQLite 的行序巧合。
    """
    return [
        (row[0], row[1])
        for row in db.execute(select(Content.id, Content.title).order_by(Content.id)).all()
    ]


# ---------- 资讯自动识别（标签 / 关联作品，写入见 app/article_tags.py） ----------


def replace_article_tags(db: Session, article_id: int, tag_names: list[str]) -> list[str]:
    """替换某篇资讯的识别标签：先删旧关联再按 names 建新关联，返回最终标签名。

    与 replace_content_tags 同一套卫生规则（normalize_tag_names + 前
    MAX_ARTICLE_TAGS 个截断）；传空列表 = 清空该资讯的标签。

    与 replace_content_tags 的差别：本函数**不自行 commit**——调用方
    （导入批次 / 回填 CLI）按自己的事务边界统一提交，失败可整体回滚。
    """
    names = normalize_tag_names(tag_names)[:MAX_ARTICLE_TAGS]
    db.execute(sa_delete(ArticleTag).where(ArticleTag.article_id == article_id))
    for name in names:
        tag = get_or_create_tag(db, name)
        db.add(ArticleTag(article_id=article_id, tag_id=tag.id))
    return names


def list_article_tags(db: Session, article_id: int) -> list[str]:
    """某篇资讯的识别标签名列表（按关联行入库顺序，即识别得分序）。"""
    return list(
        db.scalars(
            select(Tag.name)
            .join(ArticleTag, ArticleTag.tag_id == Tag.id)
            .where(ArticleTag.article_id == article_id)
            .order_by(ArticleTag.id)
        )
    )


def article_tags_map(db: Session, article_ids: list[int]) -> dict[int, list[str]]:
    """批量取多篇资讯的识别标签（列表页用，一次查询，避免 N+1）。

    返回 {article_id: [标签名...]}；没有标签的资讯不出现在字典里（模板按
    ``map.get(article.id)`` 取用，缺失即空态）。组内顺序同 list_article_tags
    （关联行入库顺序，即识别得分序）。
    """
    if not article_ids:
        return {}
    rows = db.execute(
        select(ArticleTag.article_id, Tag.name)
        .join(Tag, Tag.id == ArticleTag.tag_id)
        .where(ArticleTag.article_id.in_(article_ids))
        .order_by(ArticleTag.article_id, ArticleTag.id)
    ).all()
    result: dict[int, list[str]] = {}
    for article_id, name in rows:
        result.setdefault(article_id, []).append(name)
    return result


def replace_article_content_links(db: Session, article_id: int, works: list[Content]) -> list[Content]:
    """替换某篇资讯的关联作品：先删旧关联再按 works 建新关联。

    works 为识别出的作品对象（调用方已按得分排序，可直接传 Content；
    允许混入 None——调用方按 id 取作品时可能取空，这里统一跳过）。
    同 id 去重且保持传入顺序（得分序），供页面按相关度渲染。
    空列表 = 清空关联。

    与 replace_article_tags 一样不自行 commit（调用方统一事务边界）。
    """
    unique: list[Content] = []
    seen: set[int] = set()
    for content in works or []:
        if content is None or content.id in seen:
            continue
        seen.add(content.id)
        unique.append(content)
    db.execute(sa_delete(ArticleContentLink).where(ArticleContentLink.article_id == article_id))
    for content in unique:
        db.add(ArticleContentLink(article_id=article_id, content_id=content.id))
    return unique


def list_article_contents(db: Session, article_id: int, limit: int | None = None) -> list[Content]:
    """某篇资讯关联的作品列表（按关联行入库顺序，即识别得分序；limit 限制条数）。"""
    stmt = (
        select(Content)
        .join(ArticleContentLink, ArticleContentLink.content_id == Content.id)
        .where(ArticleContentLink.article_id == article_id)
        .order_by(ArticleContentLink.id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def count_article_content_links(db: Session, article_id: int) -> int:
    """某篇资讯的关联作品数（CLI 汇总与去重跳过判断用）。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ArticleContentLink)
            .where(ArticleContentLink.article_id == article_id)
        )
        or 0
    )


# ---------- 资讯「作品信息」标签（词表查询与落库，匹配见 app/article_tags.py） ----------

# 单篇资讯最多保留的作品信息标签数（作者/公司/系列/译名）。比题材标签
# （MAX_ARTICLE_TAGS=5）宽松：一篇资讯常同时涉及动画公司与原作者；
# 与关联作品上限（MAX_ARTICLE_LINKS=6）不同口径，互不影响。
MAX_ARTICLE_ENTITIES = 8


def list_work_info_terms(db: Session) -> list[tuple[str, str, str | None, int, str, float]]:
    """作品信息词表行：(name, kind, entity_type, content_id, title, rating)。

    三类来源（与「作品关联」的口径一致——标签服务关联，关联也用同一词表）：

    - ``kind="entity"``：作者 / 公司名，经 content_entity_links 反查其作品
      （一个实体通常关联多部作品，返回多行）；
    - ``kind="series"``：系列名，经 contents.series_id 反查同系列作品；
    - ``kind="alias"``：作品译名（title_original + aliases），指向单部作品；
      等于自身标题的别名跳过——标题匹配已覆盖，重复计分会双倍加分。

    同一 (name, kind) 可能出现多行（多角色关联 / 多作品共用），由调用方
    （app/article_tags.build_info_terms）按 content_id 去重后分组。
    """
    rows: list[tuple[str, str, str | None, int, str, float]] = []
    for name, entity_type, content_id, title, rating in db.execute(
        select(Entity.name, Entity.entity_type, Content.id, Content.title, Content.rating)
        .join(ContentEntityLink, ContentEntityLink.entity_id == Entity.id)
        .join(Content, Content.id == ContentEntityLink.content_id)
    ):
        rows.append((name, "entity", entity_type, content_id, title, rating or 0.0))
    for name, content_id, title, rating in db.execute(
        select(Series.name, Content.id, Content.title, Content.rating).join(
            Content, Content.series_id == Series.id
        )
    ):
        rows.append((name, "series", None, content_id, title, rating or 0.0))
    for content_id, title, title_original, aliases, rating in db.execute(
        select(Content.id, Content.title, Content.title_original, Content.aliases, Content.rating)
    ):
        candidates = [title_original, *(aliases or [])]
        for alias in candidates:
            name = str(alias or "").strip()
            if not name or name == title.strip():
                continue
            rows.append((name, "alias", None, content_id, title, rating or 0.0))
    return rows


# ---------- ACGN 系游戏准入词表（资讯导入白名单，2026-10-23） ----------

# 准入标签：只收明确的 ACG 向标签。RPG(471) / ACT(416) / AVG(280) 太宽——
# 使命召唤、侠盗猎车手这类欧美 3A 也带这些标签，不能作为放行依据（线上实测）。
ACGN_GAME_TAGS: tuple[str, ...] = ("Galgame", "乙女向", "同人", "JRPG")

# 词条最短长度（回放 151 条线上真实数据后收紧，2026-10-23）：
# 纯假名 4 字符、含汉字 3 字、纯 ASCII 5 字符。
# 起点是「2 字也收」，实测「ツキ」「リラ」「海底」这类 2~3 字通用词条会在普通
# 游戏稿里到处命中（サバキスタン→ツキ、リラックマ→リラ），把该拒的稿子放进来。
# 人工 IP 表的别名不受这个限制——那是人工确认过的 IP，两个字也要生效。
_MIN_KANA_TERM = 4
_MIN_CJK_TERM = 3
_MIN_ASCII_TERM = 5

# 占位角色名：Bangumi 的角色字段里会用「主人公」「ヒロイン」这类泛指代替无名角色，
# 它们出现在任何一篇游戏稿里都会命中（回放时「ほの暮しの庭」因为「主人公」被放行）。
_PLACEHOLDER_CHARACTERS: frozenset[str] = frozenset({
    "主人公", "ヒロイン", "モブ", "村人", "兵士", "住民", "店員", "少年", "少女",
    "主人公(仮)", "プレイヤー", "勇者", "魔王",
})


def _split_alias_blob(raw) -> list[str]:
    """把 aliases 里的脏格式拆成干净别名。

    Bangumi 导入过程留下过 ``["{\\n[中文别名|xx]\\n[English]\\n}"]`` 这种把多个
    别名塞进一个字符串的记录，直接展开会得到一个永远匹配不到的长名字。
    这里按 ``[...]`` 拆开，并去掉 ``中文别名|`` 前缀。正常别名原样返回。
    """
    out: list[str] = []
    for item in raw or []:
        text = str(item or "").strip()
        if not text:
            continue
        if "\n[" in text or text.startswith("{"):
            for match in re.findall(r"\[([^\[\]]+)\]", text):
                name = match.split("|", 1)[-1].strip()
                if name:
                    out.append(name)
        else:
            out.append(text)
    return out


def _usable_game_term(name) -> bool:
    """词条是否够长（太短的会在正文里误匹配）。

    分三档：纯 ASCII 5 字符、纯假名 4 字符、含汉字 3 字。
    「ツキ」「リラ」这类 2~3 字词条在日语标题里到处命中，必须丢掉。
    """
    text = str(name or "").strip()
    if not text:
        return False
    if all(ord(ch) < 128 for ch in text):
        return len(text) >= _MIN_ASCII_TERM
    kana = sum(1 for ch in text if "\u3040" <= ch <= "\u30ff")
    non_ascii = sum(1 for ch in text if ord(ch) >= 128)
    if kana == non_ascii:  # 全假名（含长音符）
        return len(text) >= _MIN_KANA_TERM
    return len(text) >= _MIN_CJK_TERM


def list_acgn_game_terms(
    db: Session, manual_aliases: Iterable[str] = ()
) -> list[str]:
    """ACGN 系游戏的实体词表（资讯导入白名单）。

    准入集合（哪些游戏算 ACGN 系）：
    1. 标签 ∈ ``ACGN_GAME_TAGS``（Galgame / 乙女向 / 同人 / JRPG）；
    2. 与动画 / 漫画 / 轻小说共享 series（有明确改编关联）；
    3. 命中人工 IP 表（补宝可梦这类没有 ACG 标签的 IP，以及二游）。

    对每个准入作品展开 6 类词条：**标题 / 原名 / 别名 / 系列名 / 角色名 / 创作者公司**。
    这样「セイバー新宿ver.」「Fate/hollow ataraxia 复刻」这种标题里没有「Galgame」
    字样的资讯也能命中；而 Call of Duty / 侠盗猎车手不在准入集合里，它们的标题、
    角色与公司词根本不会进词表——这比维护一张 3A 黑名单可靠。

    每轮导入调用一次即可（cron 每轮新进程），不要按文章逐条调用：2464 部游戏
    展开成数千词条，逐篇重算是浪费。
    """
    game_rows = db.execute(
        select(
            Content.id,
            Content.title,
            Content.title_original,
            Content.aliases,
            Content.series_id,
        ).where(Content.type == "game")
    ).all()

    tagged_ids = set(
        db.scalars(
            select(ContentTag.content_id)
            .join(Tag, Tag.id == ContentTag.tag_id)
            .where(Tag.name.in_(ACGN_GAME_TAGS))
        )
    )
    # 非游戏作品占用的系列：游戏与其同系列 = 有改编关联（动画化 / 漫画化）。
    non_game_series = set(
        db.scalars(
            select(Content.series_id)
            .where(Content.type != "game", Content.series_id.is_not(None))
            .distinct()
        )
    )
    manual = [str(alias).strip().lower() for alias in manual_aliases]
    manual = [alias for alias in manual if alias]

    allowed: set[int] = set()
    for content_id, title, original, aliases, series_id in game_rows:
        if content_id in tagged_ids:
            allowed.add(content_id)
            continue
        if series_id is not None and series_id in non_game_series:
            allowed.add(content_id)
            continue
        if manual:
            names = [title, original, *_split_alias_blob(aliases)]
            haystack = " ".join(str(name) for name in names if name).lower()
            if any(alias in haystack for alias in manual):
                allowed.add(content_id)

    terms: list[str] = []
    seen: set[str] = set()

    def _add(name, *, manual: bool = False) -> None:
        text = str(name or "").strip()
        if not text or text in seen:
            return
        if not manual and not _usable_game_term(text):
            return
        seen.add(text)
        terms.append(text)

    # 人工表的别名本身也进词表：库里没有该 IP 的游戏条目时（例如只有动画、或游戏
    # 未收录），作品扩展一条都产生不了，这个别名就是唯一的命中途径。
    # 人工确认过的 IP 不做最短长度过滤（「月姫」「NieR」这种短名也要生效）。
    for alias in manual_aliases:
        _add(alias, manual=True)

    if not allowed:
        return terms

    series_names: dict[int, str] = {}
    series_ids = {
        row[4] for row in game_rows if row[0] in allowed and row[4] is not None
    }
    if series_ids:
        series_names = dict(
            db.execute(select(Series.id, Series.name).where(Series.id.in_(series_ids))).all()
        )

    for content_id, title, original, aliases, series_id in game_rows:
        if content_id not in allowed:
            continue
        _add(title)
        _add(original)
        for alias in _split_alias_blob(aliases):
            _add(alias)
        if series_id is not None:
            _add(series_names.get(series_id))

    for character in db.scalars(
        select(ContentCast.character)
        .where(ContentCast.content_id.in_(allowed))
        .distinct()
    ):
        if str(character or "").strip() in _PLACEHOLDER_CHARACTERS:
            continue
        _add(character)

    for entity_name in db.scalars(
        select(Entity.name)
        .join(ContentEntityLink, ContentEntityLink.entity_id == Entity.id)
        .where(ContentEntityLink.content_id.in_(allowed))
        .distinct()
    ):
        _add(entity_name)

    return terms


def replace_article_entities(
    db: Session,
    article_id: int,
    terms: list[tuple[str, str, str | None, int | None, int]],
) -> list[ArticleEntity]:
    """替换某篇资讯的作品信息标签：先删旧关联再按 terms 建新关联。

    terms 为 (name, kind, entity_type, content_id, score) 五元组（调用方
    已按得分排序）；按 score 降序截断到 MAX_ARTICLE_ENTITIES 个，同
    (article_id, name) 去重。传空列表 = 清空。

    与 replace_article_tags / replace_article_content_links 一样不自行
    commit（调用方统一事务边界）。
    """
    unique: list[tuple[str, str, str | None, int | None, int]] = []
    seen: set[str] = set()
    for name, kind, entity_type, content_id, score in terms or []:
        name = (name or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        unique.append((name, kind, entity_type, content_id, score))
        if len(unique) >= MAX_ARTICLE_ENTITIES:
            break
    db.execute(sa_delete(ArticleEntity).where(ArticleEntity.article_id == article_id))
    rows = [
        ArticleEntity(
            article_id=article_id,
            name=name,
            kind=kind,
            entity_type=entity_type,
            content_id=content_id,
            score=score,
        )
        for name, kind, entity_type, content_id, score in unique
    ]
    for row in rows:
        db.add(row)
    return rows


def list_article_entities(db: Session, article_id: int) -> list[ArticleEntity]:
    """某篇资讯的作品信息标签（按得分降序、同分按入库序）。"""
    return list(
        db.scalars(
            select(ArticleEntity)
            .where(ArticleEntity.article_id == article_id)
            .order_by(ArticleEntity.score.desc(), ArticleEntity.id)
        )
    )


def count_article_entities(db: Session, article_id: int) -> int:
    """某篇资讯的作品信息标签数（CLI 汇总与去重跳过判断用）。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ArticleEntity)
            .where(ArticleEntity.article_id == article_id)
        )
        or 0
    )


# ---------- 作品关系：作者 / 公司花名册 + 系列（识别见 app/entity_links.py） ----------

# 实体类型三分（与内容类型 person/company/association 的展示标签配套）。
ENTITY_TYPE_PERSON = "person"
ENTITY_TYPE_COMPANY = "company"
ENTITY_TYPE_ASSOCIATION = "association"
ENTITY_TYPES = (ENTITY_TYPE_PERSON, ENTITY_TYPE_COMPANY, ENTITY_TYPE_ASSOCIATION)
ENTITY_TYPE_LABELS = {
    ENTITY_TYPE_PERSON: "个人",
    ENTITY_TYPE_COMPANY: "公司",
    ENTITY_TYPE_ASSOCIATION: "协会",
}

# 资讯「作品信息」标签的中文标注：键 (ArticleEntity.kind, entity_type)，
# 值 = chip / CLI 里的小标注。资讯详情页与回填脚本共用，避免两处口径漂移。
WORK_INFO_KIND_LABELS = {
    ("entity", ENTITY_TYPE_PERSON): "作者",
    ("entity", ENTITY_TYPE_COMPANY): "公司",
    ("entity", ENTITY_TYPE_ASSOCIATION): "协会",
    ("series", None): "系列",
    ("alias", None): "译名",
}

# 名称 / 角色长度上限：与 Entity.name String(120)、role String(40) 对齐，
# 超长直接丢弃不截断——截断人名会产生错误的关联。
ENTITY_NAME_MAX_LENGTH = 120
ENTITY_ROLE_MAX_LENGTH = 40
SERIES_NAME_MAX_LENGTH = 200

# 单部作品最多保留的作者/公司关联数：一部作品通常原作+作画+动画制作+音乐
# 几个角色，12 个足够容纳且防止信息卡里的杂项刷屏。
MAX_CONTENT_ENTITY_LINKS = 12


def normalize_entity_name(name: str | None) -> str:
    """实体名卫生规则：NFKC 归一 + 去首尾空白（不做大小写合并）。

    Bangumi 信息卡的键值可能带全角字符或首尾空白；名字本身的大小写是
    身份的一部分（A-1 Pictures 与 a-1 pictures 不是同一家公司），故只做
    NFKC 与 strip。
    """
    if not name:
        return ""
    return unicodedata.normalize("NFKC", str(name)).strip()


def _clean_entity_link(link) -> tuple[str, str, str] | None:
    """把 (name, entity_type, role) 三元组清洗成规范形态，不合格返回 None。

    三项全部去空白；name 上限 ENTITY_NAME_MAX_LENGTH、role 上限
    ENTITY_ROLE_MAX_LENGTH；entity_type 不在枚举内回落为 person。
    """
    name = normalize_entity_name(link[0] if link else "")
    role = (link[2] if link and len(link) > 2 else "") or ""
    role = unicodedata.normalize("NFKC", str(role)).strip()[:ENTITY_ROLE_MAX_LENGTH]
    entity_type = (link[1] if link and len(link) > 1 else "") or ENTITY_TYPE_PERSON
    entity_type = entity_type if entity_type in ENTITY_TYPES else ENTITY_TYPE_PERSON
    if not name or len(name) > ENTITY_NAME_MAX_LENGTH or not role:
        return None
    return name, entity_type, role


def get_or_create_entity(
    db: Session,
    name: str,
    entity_type: str = ENTITY_TYPE_PERSON,
) -> Entity:
    """按名称取实体，不存在则创建；调用方负责把名称归一化到长度上限内。

    与 get_or_create_tag 同模式：flush 拿到 id 供同批关联行引用，commit 由
    调用方（replace_content_entity_links 或导入批次）统一决定。
    """
    entity = db.scalar(select(Entity).where(Entity.name == name))
    if entity is None:
        entity = Entity(name=name, entity_type=entity_type)
        db.add(entity)
        db.flush()
    return entity


def replace_content_entity_links(
    db: Session,
    content_id: int,
    links: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]]:
    """整体替换某作品的作者/公司关联，返回最终生效的 (name, type, role)。

    - links 每项为 (名称, 类型, 角色)，走 _clean_entity_link 清洗，
      同 (名称, 角色) 去重（类型以首次出现的为准）；
    - 最多保留前 MAX_CONTENT_ENTITY_LINKS 项；
    - 先删旧关联再建新关联：重复导入同一作品不堆叠行，信息卡更新后本地
      同步更新（与 replace_content_tags 同语义）；
    - 与 replace_content_tags 一样自行 commit（导入侧每步独立提交）。
    """
    cleaned: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for link in links or []:
        item = _clean_entity_link(link)
        if item is None:
            continue
        name, _entity_type, role = item
        if (name, role) in seen:
            continue
        seen.add((name, role))
        cleaned.append(item)
        if len(cleaned) >= MAX_CONTENT_ENTITY_LINKS:
            break

    db.execute(sa_delete(ContentEntityLink).where(ContentEntityLink.content_id == content_id))
    for name, entity_type, role in cleaned:
        entity = get_or_create_entity(db, name, entity_type)
        db.add(ContentEntityLink(content_id=content_id, entity_id=entity.id, role=role))
    db.commit()
    return cleaned


def list_content_entity_links(
    db: Session,
    content_id: int,
) -> list[tuple[int, str, str]]:
    """某作品的关联明细 (link_id, role, name)（管理端删除用，按关联行 id 序）。"""
    rows = db.execute(
        select(ContentEntityLink.id, ContentEntityLink.role, Entity.name)
        .join(Entity, Entity.id == ContentEntityLink.entity_id)
        .where(ContentEntityLink.content_id == content_id)
        .order_by(ContentEntityLink.id)
    ).all()
    return [(row[0], row[1], row[2]) for row in rows]


def list_content_entity_roles(
    db: Session,
    content_id: int,
) -> dict[str, list[str]]:
    """某作品的作者/公司按角色分组：{角色: [名称...]}（详情页 chips 用）。

    组内顺序即关联行入库顺序（识别得分序）；角色之间保持首次出现顺序。
    """
    grouped: dict[str, list[str]] = {}
    for _link_id, role, name in list_content_entity_links(db, content_id):
        grouped.setdefault(role, []).append(name)
    return grouped


def list_content_entity_roles_typed(
    db: Session,
    content_id: int,
) -> dict[str, list[tuple[str, str]]]:
    """与 list_content_entity_roles 同构，但每组元素带实体类型：(名称, person/company)。

    详情页要把人（导演 / 音乐 / 角色设计 …）挪进 Staff 表、只在「关系」里留
    公司，这需要类型信息；老函数保持原返回值不破坏既有调用与断言。
    """
    grouped: dict[str, list[tuple[str, str]]] = {}
    rows = db.execute(
        select(ContentEntityLink.role, Entity.name, Entity.entity_type)
        .join(Entity, Entity.id == ContentEntityLink.entity_id)
        .where(ContentEntityLink.content_id == content_id)
        .order_by(ContentEntityLink.id)
    ).all()
    for role, name, entity_type in rows:
        grouped.setdefault(role, []).append(
            (str(name), str(entity_type or ENTITY_TYPE_PERSON))
        )
    return grouped


def count_content_entity_links(db: Session, content_id: int) -> int:
    """某作品的作者/公司关联数（CLI 汇总与去重跳过判断用）。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ContentEntityLink)
            .where(ContentEntityLink.content_id == content_id)
        )
        or 0
    )


def delete_content_entity_link(db: Session, link_id: int) -> bool:
    """删除单条作品-实体关联（管理端手工纠错），返回是否删除。"""
    return delete_content_entity_links(db, [link_id]) > 0


def delete_content_entity_links(db: Session, ids) -> int:
    """批量删除作品-实体关联（管理端多选删除），返回删除行数。

    ids 先去重再删：勾选框按关联行提交，同一 id 重复提交会导致行数统计偏大。
    """
    cleaned = sorted({int(item) for item in ids if str(item).strip().isdigit()})
    if not cleaned:
        return 0
    result = db.execute(
        sa_delete(ContentEntityLink).where(ContentEntityLink.id.in_(cleaned))
    )
    db.commit()
    return result.rowcount or 0


def add_content_entity_link(
    db: Session,
    content_id: int,
    name: str,
    role: str,
    entity_type: str = ENTITY_TYPE_PERSON,
) -> tuple[bool, str]:
    """管理端手工补一条作品-实体关联，返回 (是否成功, 说明)。

    已存在的同 (作品, 实体, 角色) 组合视为成功并提示「已存在」——手工补录
    重复点击不应报错。角色为空或名称超长则拒绝。
    """
    item = _clean_entity_link((name, entity_type, role))
    if item is None:
        return False, "名称或角色为空（或名称超长）"
    clean_name, clean_type, clean_role = item
    entity = get_or_create_entity(db, clean_name, clean_type)
    link = ContentEntityLink(content_id=content_id, entity_id=entity.id, role=clean_role)
    db.add(link)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return True, f"已存在：{clean_name}（{clean_role}）"
    return True, f"已添加：{clean_name}（{clean_role}）"


def list_entities_with_counts(
    db: Session,
    entity_type: str | None = None,
    limit: int | None = None,
) -> list[tuple[Entity, int]]:
    """实体花名册及关联作品数，按作品数从多到少（索引页用）。

    entity_type 给定时只返回该类型；作品数统计关联行数（弱关联，作品被删
    后关联行仍在，计数可能略高于可见作品数，页面内连接查不到即不展示）。
    """
    stmt = (
        select(Entity, func.count(ContentEntityLink.id))
        .join(ContentEntityLink, ContentEntityLink.entity_id == Entity.id)
        .group_by(Entity.id, Entity.name, Entity.entity_type)
        .order_by(func.count(ContentEntityLink.id).desc(), Entity.name)
    )
    if entity_type in ENTITY_TYPES:
        stmt = stmt.where(Entity.entity_type == entity_type)
    if limit is not None:
        stmt = stmt.limit(limit)
    return [(entity, count) for entity, count in db.execute(stmt).all()]


def get_entity_by_name(db: Session, name: str) -> Entity | None:
    """按名称取实体（名称需先归一化）；索引页跳转与筛选反查共用。"""
    return db.scalar(select(Entity).where(Entity.name == normalize_entity_name(name)))


def list_entity_contents(
    db: Session,
    entity_id: int,
    limit: int | None = None,
) -> list[Content]:
    """某实体的全部作品（评分降序、同分按 id；limit 限制条数）。

    内连接：作品被删后关联行查不到即不出现。同一作品以多个角色关联同一
    实体时只出现一次（distinct）。
    """
    stmt = (
        select(Content)
        .join(ContentEntityLink, ContentEntityLink.content_id == Content.id)
        .where(ContentEntityLink.entity_id == entity_id)
        .distinct()
        .order_by(Content.rating.desc(), Content.id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


def list_entity_contents_with_roles(
    db: Session,
    entity_id: int,
    limit: int | None = None,
) -> list[tuple[Content, list[str]]]:
    """某实体的作品 + 该实体在每部作品里的职责（原作 / 动画制作 / 导演 …）。

    与 list_entity_contents 同一口径（评分降序、同分按 id、内连接去重），
    但每部作品附带职责列表：同一作品以多个角色关联同一实体时全部带上
    （联合唯一 (content_id, entity_id, role) 保证不重复）。供 /creators
    实体页展示「这部作品里他是干嘛的」。
    """
    rows = db.execute(
        select(Content, ContentEntityLink.role)
        .join(ContentEntityLink, ContentEntityLink.content_id == Content.id)
        .where(ContentEntityLink.entity_id == entity_id)
        .order_by(Content.rating.desc(), Content.id)
    ).all()
    merged: dict[int, tuple[Content, list[str]]] = {}
    for content, role in rows:
        entry = merged.get(content.id)
        if entry is None:
            entry = (content, [])
            merged[content.id] = entry
        role = str(role)
        if role and role not in entry[1]:
            entry[1].append(role)
    result = list(merged.values())
    if limit is not None:
        result = result[:limit]
    return result


def get_or_create_series(db: Session, name: str) -> Series:
    """按名称取系列，不存在则创建；名称需先归一化到长度上限内。

    flush 不 commit：系列设置跟随导入/回填批次的事务边界（与
    get_or_create_entity 的差别是后者在替换函数内统一提交）。
    """
    series = db.scalar(select(Series).where(Series.name == name))
    if series is None:
        series = Series(name=name)
        db.add(series)
        db.flush()
    return series


def set_content_series(db: Session, content_id: int, series_name: str | None) -> str | None:
    """设置（或清除）某作品的所属系列，返回最终系列名（None = 已清除）。

    空名 = 清除系列；系列名超长（SERIES_NAME_MAX_LENGTH）直接拒绝并返回
    None。自行 commit（管理端单次操作与导入批次都按这一语义）。
    """
    name = normalize_entity_name(series_name)[:SERIES_NAME_MAX_LENGTH]
    content = db.get(Content, content_id)
    if content is None:
        return None
    if not name:
        content.series_id = None
        db.commit()
        return None
    series = get_or_create_series(db, name)
    content.series_id = series.id
    db.commit()
    return series.name


def get_series(db: Session, series_id: int) -> Series | None:
    """按 ID 取系列。"""
    return db.get(Series, series_id)


def get_series_by_name(db: Session, name: str) -> Series | None:
    """按名称取系列（名称需先归一化）；/creators/{name} 解析与筛选反查共用。"""
    return db.scalar(select(Series).where(Series.name == normalize_entity_name(name)))


def list_series_with_counts(
    db: Session,
    limit: int | None = None,
) -> list[tuple[Series, int]]:
    """全部系列及作品数，按作品数从多到少（索引页用）。"""
    stmt = (
        select(Series, func.count(Content.id))
        .join(Content, Content.series_id == Series.id)
        .group_by(Series.id, Series.name)
        .order_by(func.count(Content.id).desc(), Series.name)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return [(series, count) for series, count in db.execute(stmt).all()]


def list_series_contents(
    db: Session,
    series_id: int,
    exclude_content_id: int | None = None,
    limit: int | None = None,
) -> list[Content]:
    """同系列的作品（评分降序；exclude_content_id 排除「当前作品」自身）。"""
    stmt = (
        select(Content)
        .where(Content.series_id == series_id)
        .order_by(Content.rating.desc(), Content.id)
    )
    if exclude_content_id is not None:
        stmt = stmt.where(Content.id != exclude_content_id)
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(db.scalars(stmt))


# ---------- 作品关系（前作 / 续作 / 衍生作） ----------

RELATION_PREQUEL = "前作"
RELATION_SEQUEL = "续作"
RELATION_SPINOFF = "衍生作"
RELATION_TYPES = (RELATION_PREQUEL, RELATION_SEQUEL, RELATION_SPINOFF)
# 系列区里「只有 series_id、没有显式关系」的作品用它标注，与上面三种区分。
SERIES_SAME_LABEL = "同系列"

# 反向关系的镜像：A 是 B 的续作 ⇒ B 是 A 的前作；衍生作双向同义。
_MIRROR_RELATION = {
    RELATION_SEQUEL: RELATION_PREQUEL,
    RELATION_PREQUEL: RELATION_SEQUEL,
    RELATION_SPINOFF: RELATION_SPINOFF,
}

# 系列区内排序：前作 / 续作 最亲，衍生作次之，纯同系列最后。
_SERIES_SECTION_ORDER = {
    RELATION_PREQUEL: 0,
    RELATION_SEQUEL: 0,
    RELATION_SPINOFF: 1,
    SERIES_SAME_LABEL: 2,
}

# Bangumi 关联条目的 relation -> 本站关系类型。只收「同一条作品线」的三种，
# 音乐 / 画集 / 书籍 / 三次元 / 联动等不进系列区（它们不是作品续衍关系）。
BANGUMI_RELATION_MAP = {
    "续集": RELATION_SEQUEL,
    "前传": RELATION_PREQUEL,
    "衍生": RELATION_SPINOFF,
    "总集篇": RELATION_SPINOFF,
}


def list_content_relations(
    db: Session, content_id: int
) -> list[tuple[Content, str]]:
    """该作品的真实关系作品（前作 / 续作 / 衍生作），归一到「本作视角」。

    双向查询：本表只按「本作 → 对方」的方向存，反向行（对方 → 本作）取镜像
    类型后同样是本作视角（A 是 B 的续作 ⇒ B 是 A 的前作）。同一对作品被
    两端各写一条时保留关系更近的一条（前作 / 续作 > 衍生作）。
    """
    rows = db.execute(
        select(
            ContentRelation.relation_type,
            ContentRelation.from_content_id,
            ContentRelation.to_content_id,
        ).where(
            or_(
                ContentRelation.from_content_id == content_id,
                ContentRelation.to_content_id == content_id,
            )
        )
    ).all()

    labels: dict[int, str] = {}
    for relation_type, from_id, to_id in rows:
        if from_id == content_id:
            other_id, label = to_id, relation_type
        else:
            other_id = from_id
            label = _MIRROR_RELATION.get(relation_type, relation_type)
        if not other_id or other_id == content_id:
            continue
        rank = _SERIES_SECTION_ORDER.get(label, 9)
        known = labels.get(other_id)
        if known is not None and _SERIES_SECTION_ORDER.get(known, 9) <= rank:
            continue
        labels[other_id] = label

    if not labels:
        return []
    by_id = {row.id: row for row in get_contents_by_ids(db, list(labels))}
    return [(by_id[cid], labels[cid]) for cid in labels if cid in by_id]


def replace_content_relations(
    db: Session, content_id: int, relations: list[tuple[int, str]]
) -> int:
    """替换式写入本作品的出向关系（与实体关联同一套幂等语义）。

    ``relations`` 为 ``[(对方作品 id, 关系类型), ...]``；只写本作 → 对方方向，
    对端由它自己的回填补齐。重复运行先删旧的出向行再插，不堆叠。
    """
    db.execute(
            sa_delete(ContentRelation).where(
                ContentRelation.from_content_id == content_id
            )
        )
    written = 0
    seen: set[tuple[int, str]] = set()
    for other_id, relation_type in relations:
        if other_id == content_id or relation_type not in RELATION_TYPES:
            continue
        key = (other_id, relation_type)
        if key in seen:
            continue
        seen.add(key)
        db.add(
            ContentRelation(
                from_content_id=content_id,
                to_content_id=other_id,
                relation_type=relation_type,
            )
        )
        written += 1
    db.commit()
    return written


def list_series_section(
    db: Session, content: Content, limit: int | None = None
) -> list[tuple[Content, str]]:
    """详情页「系列作品」区：真实关系 ∪ 同系列（series_id），去重后排序。

    - 真实关系（前作 / 续作 / 衍生作）来自 content_relations；
    - 同系列来自 contents.series_id，标注为「同系列」；
    - 两来源重复时关系标签优先（series_id 只做兜底）；
    - 排序：前作 / 续作 → 衍生作 → 同系列，同档内按年份升序（能从头看起）。
    """
    labels: dict[int, str] = {}
    for other, label in list_content_relations(db, content.id):
        labels[other.id] = label
    if content.series_id is not None:
        for row in list_series_contents(
            db, content.series_id, exclude_content_id=content.id
        ):
            labels.setdefault(row.id, SERIES_SAME_LABEL)

    by_id = {row.id: row for row in get_contents_by_ids(db, list(labels))}
    items = [(by_id[cid], labels[cid]) for cid in labels if cid in by_id]
    items.sort(
        key=lambda pair: (
            _SERIES_SECTION_ORDER.get(pair[1], 2),
            pair[0].year or 9999,
            pair[0].id,
        )
    )
    if limit is not None:
        items = items[:limit]
    return items


def has_content_entity_recognition(db: Session, content_id: int) -> bool:
    """某作品是否已有关系数据（作者/公司关联或所属系列）。

    回填 CLI 的跳过判断：已识别的作品默认不再重算（--force 才重算），
    避免每次全量回填都重复请求 Bangumi。
    """
    if count_content_entity_links(db, content_id) > 0:
        return True
    content = db.get(Content, content_id)
    return bool(content and content.series_id is not None)


def _article_keyword_condition(q: str):
    """资讯关键词召回条件：整串 + 题材词（parse_query 识别）分别对标题/摘要/正文做 LIKE。

    搜「治愈日常」也能召回正文里带「治愈」「日常」的资讯，不必整串匹配。
    """
    conditions = [
        func.lower(Article.title).like(f"%{q.lower()}%"),
        func.lower(Article.summary).like(f"%{q.lower()}%"),
        func.lower(Article.body).like(f"%{q.lower()}%"),
    ]
    for genre in parse_query(q).genres:
        genre_pattern = f"%{genre.lower()}%"
        conditions.extend(
            (
                func.lower(Article.title).like(genre_pattern),
                func.lower(Article.summary).like(genre_pattern),
                func.lower(Article.body).like(genre_pattern),
            )
        )
    return or_(*conditions)


def list_articles(
    db: Session,
    category: str | None = None,
    published_only: bool = True,
    limit: int | None = None,
    q: str | None = None,
    exclude_pr: bool = False,
) -> list[Article]:
    """查询资讯列表，可按分类筛选与关键词搜索，默认只显示已发布文章；limit 限制返回条数。

    q 为标题/摘要/正文的关键词包含匹配（不区分大小写），与 search_articles_page 同语义。
    题材词（app/search_query 识别）额外作为独立 LIKE 召回——搜「治愈日常」
    也能召回正文里带「治愈」「日常」的资讯，不必整串匹配。

    exclude_pr：为 True 时主 feed 折叠官方 PR（来源类型 = 官方PR）内容；
    order_by 改为 priority_score 降序、其次发布时间倒序（核心内容优先、兼顾时效性）。
    """
    stmt = select(Article)

    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))

    if category:
        stmt = stmt.where(Article.category == category)

    if exclude_pr:
        stmt = stmt.where(Article.source_type != "官方PR")

    if q:
        stmt = stmt.where(_article_keyword_condition(q))

    stmt = stmt.order_by(
        Article.priority_score.desc(),
        Article.published_at.desc(),
        Article.id.desc(),
    )

    if limit is not None:
        stmt = stmt.limit(limit)

    return list(db.scalars(stmt))


# 资讯列表页每页条数（模板头条 + 网格的版式按 20 条排布最稳：1 头条 + 19 网格）。
ARTICLES_PAGE_SIZE = 20


def list_articles_page(
    db: Session,
    *,
    q: str | None = None,
    source: str | None = None,
    category: str | None = None,
    page: int = 1,
    page_size: int = ARTICLES_PAGE_SIZE,
    published_only: bool = True,
    first_page_extra: int = 0,
) -> tuple[int, list[Article]]:
    """资讯列表页的全量分页查询：按发布时间从新到旧，可按来源/分类筛选 + 关键词搜索。

    与 list_home_feed 的分工（两者不要混用）：
    - 本函数服务 /articles 列表页，契约是**全部资讯**——不折叠官方 PR、
      不做类别配额，只做分页；模板文案「共 N 篇资讯 · 按发布时间从新到旧排列」
      就是照这个口径写的。
    - 首页 / 的精选位仍走 list_home_feed（折叠官方 PR + 优先级排序 + 单类别配额）。

    ``first_page_extra``：第一页额外多取几条。列表页第一页有一条独立的头条位
    （`articles[0]`），剩下的才进网格——不补这一条，网格就是 ``page_size - 1`` 条，
    桌面 4 列时最后一行空一格（2026-10-23 用户报「第一页少一个作品」）。
    补 1 条后第一页是「1 头条 + page_size 条网格」，后续页偏移量相应顺延。

    返回 (total, items)：total 是筛选后的全量条数，供「第 x / y 页」与计数展示。
    """
    stmt = select(Article)

    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))
    if source:
        stmt = stmt.where(Article.source == source)
    if category:
        stmt = stmt.where(Article.category == category)
    if q:
        stmt = stmt.where(_article_keyword_condition(q))

    extra = max(0, first_page_extra)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if page <= 1:
        offset = 0
        limit = page_size + extra
    else:
        # 第一页吃掉了 extra 条，后面的页全部往后顺延，避免同一条资讯出现两次。
        offset = extra + (page - 1) * page_size
        limit = page_size
    items = list(
        db.scalars(
            stmt.order_by(Article.published_at.desc(), Article.id.desc())
            .offset(offset)
            .limit(limit)
            # 列表页不渲染正文（body 是最大的列，资讯正文动辄几十 KB）：
            # 延迟加载，行对象在需要时才会补查这一列，列表 SQL 不再拖全量正文。
            .options(defer(Article.body))
        )
    )
    return total, items


def articles_page_total_pages(total: int, page_size: int, first_page_extra: int = 0) -> int:
    """资讯列表页的总页数（第一页多取 extra 条，剩余条数按 page_size 折算）。"""
    extra = max(0, first_page_extra)
    rest = max(0, total - extra)
    if total <= 0:
        return 1
    return max(1, (rest + page_size - 1) // page_size)


def article_source_counts(
    db: Session, *, published_only: bool = True
) -> list[tuple[str, int]]:
    """资讯来源及其条数（列表页筛选条用），按条数降序。

    列表页要让人看清「哪个源有多少条」——官方 PR 被首页 feed 折叠后，
    这里是它唯一能被发现的地方，所以筛选条必须是全量口径。
    """
    stmt = select(Article.source, func.count(Article.id))
    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))
    rows = db.execute(
        stmt.group_by(Article.source).order_by(func.count(Article.id).desc())
    ).all()
    return [(str(name or "未知来源"), int(count)) for name, count in rows]


def article_category_counts(
    db: Session, *, published_only: bool = True
) -> list[tuple[str, int]]:
    """资讯的 ACGN 分类及条数（列表页筛选条用），按条数降序。

    与来源筛选的分工（2026-10-21 用户定稿）：筛选条按 **ACGN 类型**组织
    （动画 / 漫画 / 游戏 / 轻小说），分不出 ACGN 类型的留在「综合动态」兜底桶——
    资讯本身仍保留 source 字段，只是不做筛选入口。
    零条目的分类不出现在筛选条里（由调用方按 counts 渲染）。
    """
    stmt = select(Article.category, func.count(Article.id))
    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))
    rows = db.execute(
        stmt.group_by(Article.category).order_by(func.count(Article.id).desc())
    ).all()
    return [(str(name or "未分类"), int(count)) for name, count in rows]



def list_home_feed(
    db: Session,
    *,
    limit: int = 30,
    per_subject_cap: int = 12,
    exclude_pr: bool = True,
) -> list[Article]:
    """首页资讯 feed：按优先级总分排序，软配额上限 limit 条，且每类主体最多 per_subject_cap 条，
    避免单一类别挤占全部位置（兼顾类别覆盖）。

    - exclude_pr：主 feed 折叠官方 PR（Aniplex 等纯宣发），它们仍可在资讯频道按来源浏览；
    - 排序：priority_score 降序 > 发布时间倒序；
    - 软配额：先取前 limit 条候选（已按优先级排好），再做类别覆盖裁剪，不强行用低价值凑满。
    """
    stmt = (
        select(Article)
        .where(Article.is_published.is_(True))
    )
    if exclude_pr:
        stmt = stmt.where(Article.source_type != "官方PR")
    stmt = stmt.order_by(
        Article.priority_score.desc(),
        Article.published_at.desc(),
        Article.id.desc(),
    ).limit(limit * 2)  # 多取一些，给类别覆盖裁剪留余量
    # 首页 feed 只渲染摘要 / 头图：正文列延迟加载，列表 SQL 不拖全量正文
    #（每页 60 行 × 几十 KB 的 body 是首页查询里最大的隐形开销）。
    candidates = list(db.scalars(stmt.options(defer(Article.body))))

    selected: list[Article] = []
    per_subject: dict[str, int] = {}
    for article in candidates:
        subject = article.category or "综合动态"
        if per_subject.get(subject, 0) >= per_subject_cap:
            continue
        selected.append(article)
        per_subject[subject] = per_subject.get(subject, 0) + 1
        if len(selected) >= limit:
            break
    return selected


def get_article(
    db: Session,
    article_id: int,
    published_only: bool = True,
) -> Article | None:
    """按 ID 查询资讯；默认不向普通页面展示未发布文章。"""
    stmt = select(Article).where(Article.id == article_id)

    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))

    return db.scalar(stmt)

def _alias_like(value: str):
    """aliases JSON 数组元素的 LIKE 条件（SQLite JSON1 json_each）。

    JSON 列以 json.dumps 默认序列化落盘，中文被转义成 ``\\uXXXX``——对整列
    LIKE 中文必落空；json_each 解出原始元素值再匹配，与序列化格式无关。
    json_each 是表值函数，须用 ``table_valued("value")`` 声明列。
    """
    je = func.json_each(Content.aliases).table_valued("value")
    return exists(select(1).select_from(je).where(je.c.value.like(value)))


def _tag_recall(pattern: str):
    """关键词命中任一题材标签名的 EXISTS 条件（搜索召回用，非筛选）。"""
    return exists(
        select(1)
        .select_from(ContentTag)
        .join(Tag, Tag.id == ContentTag.tag_id)
        .where(ContentTag.content_id == Content.id, Tag.name.like(pattern))
    )


def _info_recall(pattern: str):
    """作品信息命中（排名次于标题组）：题材标签 / 公司·作者 / 角色·声优。

    三路 EXISTS 各自独立子查询，任一命中即算信息命中——搜「京都动画」
    召回其出品的作品、搜声优名召回其参演作品，都排在纯简介命中之前。
    """
    entity_hit = exists(
        select(1)
        .select_from(ContentEntityLink)
        .join(Entity, Entity.id == ContentEntityLink.entity_id)
        .where(
            ContentEntityLink.content_id == Content.id,
            Entity.name.like(pattern),
        )
    )
    cast_hit = exists(
        select(1)
        .select_from(ContentCast)
        .where(
            ContentCast.content_id == Content.id,
            or_(
                ContentCast.character.like(pattern),
                ContentCast.actor.like(pattern),
            ),
        )
    )
    return or_(_tag_recall(pattern), entity_hit, cast_hit)


def _title_hit(pattern: str):
    """标题类命中：title / title_original（日文原名）/ aliases 别名。"""
    return or_(
        func.lower(Content.title).like(pattern),
        func.lower(Content.title_original).like(pattern),
        _alias_like(pattern),
    )


def _effective_rating_expr():
    """排序用的「有效评分」SQL 表达式：评分人数不足时按 0 参与排序。

    与 app.rating.effective_rating 同一口径，只是 order_by 必须落在 SQL 里
    （数据库排序，不能拿 Python 值排）。这样「1 个人打的 10 分」就不会
    顶在「评分最高」的最前面，而是沉到末尾（2026-10-28）。
    人数未知（NULL）保留原值——还没回填的存量行不该被误伤成 0。
    """
    return case(
        (Content.rating_count.is_(None), Content.rating),
        (Content.rating_count >= MIN_RATING_COUNT, Content.rating),
        else_=0.0,
    )


def _content_search_stmt(
    keyword: str,
    content_type: str | None,
    tag: str | None = None,
    creator: str | None = None,
    tags: list[str] | None = None,
    year: int | None = None,
    genres: list[str] | None = None,
    season_number: int | None = None,
    media: str | None = None,
    source_material: str | None = None,
    sort: str | None = None,
):
    """内容搜索的共享查询；可叠加类型、标签、作者与年份筛选。

    匹配语义（2026-10-19 搜索增强后，比旧版只放宽不收紧）：

    - 关键词：标题 / 简介 包含匹配之外，扩展到 **日文原名**（title_original）、
      **别名**（aliases，json_each 解包后 LIKE）、**作品信息**（题材标签名 /
      公司·作者 / 角色·声优，EXISTS 召回）；
    - 季数（``season_number``）：要求标题类字段命中任一季数写法变体
      （第二季 = 第2季 = 第二期 = Ⅱ = 2nd，见 app/search_query.season_variants）；
      keyword 此时应传入剥掉季数词的主体（查询理解层负责）；
    - ``genres``：查询理解层识别出的题材意图，与 ``tags`` 同 **AND** 筛选语义
      （每个题材各做一次别名连接，同时命中的作品才出现）；
    - 作者/公司筛选走 content_entity_links/entities 连接按名称等值匹配；
    - 年份筛选走 ``contents.year`` 等值匹配。

    排名：有关键词时按 标题类命中(3) > 作品信息命中(2) > 其余/简介(1) 排序，
    同级内评分降序、再按 id 稳定排序；纯筛选浏览（无关键词）保持旧版按 id
    排序，既有断言不受影响。tag 与 creator 同时给定时连接会放大行数，任一
    筛选生效时统一 distinct。
    """
    stmt = select(Content)
    pattern = f"%{keyword.lower()}%" if keyword else None
    if pattern is not None:
        stmt = stmt.where(
            or_(
                _title_hit(pattern),
                _info_recall(pattern),
                func.lower(Content.summary).like(pattern),
            )
        )
    if season_number:
        variant_conds = []
        for variant in season_variants(season_number):
            variant_conds.extend(
                (
                    func.lower(Content.title).like(f"%{variant}%"),
                    func.lower(Content.title_original).like(f"%{variant}%"),
                    _alias_like(f"%{variant}%"),
                )
            )
        stmt = stmt.where(or_(*variant_conds))
    if content_type is not None:
        stmt = stmt.where(Content.type == content_type)
    if year is not None:
        stmt = stmt.where(Content.year == year)
    # 形式筛选走 contents 的客观信息列（清洗脚本从标签搬过来的），
    # 与题材标签完全解耦：选了 TV 不影响题材 chips 的计数范围。
    if media:
        stmt = stmt.where(Content.media == media)
    if source_material:
        stmt = stmt.where(Content.source_material == source_material)
    wanted = normalize_tag_names(
        list(tags or []) + list(genres or []) + ([tag] if tag else [])
    )
    for name in wanted:
        link = aliased(ContentTag)
        tag_row = aliased(Tag)
        stmt = (
            stmt.join(link, link.content_id == Content.id)
            .join(tag_row, tag_row.id == link.tag_id)
            .where(tag_row.name == name)
        )
    if creator:
        stmt = (
            stmt.join(ContentEntityLink, ContentEntityLink.content_id == Content.id)
            .join(Entity, Entity.id == ContentEntityLink.entity_id)
            .where(Entity.name == creator)
        )
    if wanted or creator:
        stmt = stmt.distinct()
    # 排序优先级：显式排序 > 关键词相关度 > 默认 id 序。
    # 显式排序是用户点了 chips 的结果，必须压过相关度；相关度只在没选排序时用。
    if sort == "favorites":
        # 收藏人数：相关子查询而不是 join——join 会与上面的 distinct 打架
        # （计数被连接放大），相关子查询按 content_id 逐行求值，语义正确。
        favorite_count = (
            select(func.count())
            .select_from(ContentFavorite)
            .where(
                ContentFavorite.content_id == Content.id,
                ContentFavorite.favorited.is_(True),
            )
            .scalar_subquery()
        )
        stmt = stmt.order_by(
            favorite_count.desc(), _effective_rating_expr().desc(), Content.id.asc()
        )
    elif sort == "rating":
        stmt = stmt.order_by(_effective_rating_expr().desc(), Content.id.asc())
    elif sort == "newest":
        # 年份倒序（无发行年的排最后），同年再按评分降序兜底，
        # 否则同一年的一千部作品内部顺序全靠 id，看着像随机。
        stmt = stmt.order_by(
            Content.year.desc(), _effective_rating_expr().desc(), Content.id.asc()
        )
    elif pattern is not None:
        rank = case(
            (_title_hit(pattern), 3),
            (_info_recall(pattern), 2),
            else_=1,
        )
        stmt = stmt.order_by(rank.desc(), _effective_rating_expr().desc(), Content.id)
    else:
        stmt = stmt.order_by(Content.id)
    return stmt


def search_contents(
    db: Session,
    keyword: str,
    tag: str | None = None,
    creator: str | None = None,
    tags: list[str] | None = None,
    year: int | None = None,
    genres: list[str] | None = None,
    season_number: int | None = None,
    media: str | None = None,
    source_material: str | None = None,
    sort: str | None = None,
) -> list[Content]:
    """内容搜索不分页版（语义与分页版一致）。

    不分页、返回全部匹配；分页需求用 search_contents_page。
    tags 为多标签 AND 筛选（与 tag 可叠加）；genres 为查询理解层的题材
    意图（同 AND 语义）；season_number 要求标题命中季数写法变体。
    """
    return list(
        db.scalars(
            _content_search_stmt(
                keyword,
                None,
                tag,
                creator,
                tags,
                year,
                genres,
                season_number,
                media,
                source_material,
                sort,
            )
        )
    )


def search_contents_page(
    db: Session,
    *,
    keyword: str = "",
    content_type: str | None = None,
    tag: str | None = None,
    creator: str | None = None,
    tags: list[str] | None = None,
    year: int | None = None,
    genres: list[str] | None = None,
    season_number: int | None = None,
    media: str | None = None,
    source_material: str | None = None,
    sort: str | None = None,
    page: int = 1,
    page_size: int = 20,
    ops_filter: str | None = None,
    admin_sort: str | None = None,
) -> tuple[int, list[Content]]:
    """分页搜索内容：关键词、类型、标签、作者、年份与题材意图可叠加，返回 (总数, 当前页)。

    条件均可缺省：只给类型即按类型浏览，只给关键词即全字段搜索（标题/
    原名/别名/标签/简介），只给标签即按标签归类浏览（多标签 AND），
    只给作者即按作者/公司浏览，只给年份即按发行年浏览。genres 与
    season_number 由查询理解层（app/search_query）解析后传入。
    media / source_material 是形式载体（TV / 漫画改…），走 contents 列；
    sort 为显式排序（rating / favorites / newest），None 表示默认序。
    ops_filter / admin_sort 供后台管理列表使用（前台不传，行为不变）：
    - ops_filter：no_cover（无封面）/ no_bangumi（未绑 Bangumi）/ no_rating（无评分人数）；
    - admin_sort：newest（最近收录，id 倒序）/ oldest（最早收录）/ rating_desc（评分优先）。
    """
    stmt = _content_search_stmt(
        keyword,
        content_type,
        tag,
        creator,
        tags,
        year,
        genres,
        season_number,
        media,
        source_material,
        None if admin_sort else sort,
    )
    if ops_filter == "no_cover":
        stmt = stmt.where(Content.image_url.is_(None))
    elif ops_filter == "no_bangumi":
        stmt = stmt.where(Content.bangumi_id.is_(None))
    elif ops_filter == "no_rating":
        stmt = stmt.where(
            or_(Content.rating_count.is_(None), Content.rating_count == 0)
        )
    if admin_sort == "newest":
        stmt = stmt.order_by(None).order_by(Content.id.desc())
    elif admin_sort == "oldest":
        stmt = stmt.order_by(None).order_by(Content.id.asc())
    elif admin_sort == "rating_desc":
        stmt = stmt.order_by(None).order_by(Content.rating.desc(), Content.id.desc())
    # 计数子查询去掉 ORDER BY 让 SQLite 能扁平化：否则它会把整张 contents
    # （含 summary / aliases 等大文本列）全字段物化成临时表再数行数，耗时随
    # 作品文本量暴涨。排序只影响取数、不影响总数，去掉零副作用（2026-10-26）。
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    items = list(
        db.scalars(stmt.offset((page - 1) * page_size).limit(page_size))
    )
    return total, items


def seed_if_empty(db: Session) -> int:
    """表为空且开关打开时播种开发/测试数据，返回写入行数；表已有数据则不动（幂等）。

    ``SEED_DEMO_DATA=false`` 时直接返回 0：上线用干净库，真实数据由后台
    「数据同步」灌入（见 README 数据管理一节）。
    """
    if not settings.seed_demo_data:
        return 0
    if db.scalars(select(Content.id).limit(1)).first() is not None:
        return 0
    for row in FAKE_CONTENTS:
        db.add(Content(**row))
    db.commit()
    return len(FAKE_CONTENTS)


# 历史遗留的 users 补列定义：``(列名, DDL 片段)``，SQLite 与 MySQL 通用。
# 属于 Alembic 接入前的旧模式，保留给历史库首次接入兜底与旧测试；新列请写 Alembic 迁移。
_USER_EMAIL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("email", "VARCHAR(200)"),
    ("email_verified", "BOOLEAN NOT NULL DEFAULT 0"),
    ("email_verified_at", "DATETIME"),
    ("password_changed_at", "DATETIME"),
)


def ensure_user_email_columns(engine: Engine) -> list[str]:
    """为已存在的 users 表补齐邮箱验证列与邮箱唯一索引（幂等，返回新增列名）。

    ``create_all`` 不会给已存在的表追加列，历史库（SQLite / MySQL）在启用邮箱验证后
    会因「缺少 email_verified 列」直接报错，这里在启动时按需 ALTER TABLE。
    补列后把既有行统一回填为「已验证」——它们是加该功能之前的账号（脚本创建的管理员等），
    不应该因为启用邮箱验证而被挡在登录之外。
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("users")}
    added: list[str] = []
    for name, ddl in _USER_EMAIL_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
        added.append(name)

    # 只有 email_verified 这一列本身是新增时才回填：后续再加别的新列（例如
    # password_changed_at）不能顺带把「已注册但尚未验证」的账号改成已验证。
    if "email_verified" in added:
        with engine.begin() as connection:
            connection.execute(text("UPDATE users SET email_verified = 1"))

    inspector = inspect(engine)
    if "uq_users_email" not in {index["name"] for index in inspector.get_indexes("users")}:
        with engine.begin() as connection:
            connection.execute(text("CREATE UNIQUE INDEX uq_users_email ON users (email)"))
    return added


# 启动时按需补齐的 users「个人空间」列（简介）。历史库同样只能幂等 ALTER，
# 不回填任何值——简介默认为空，由用户自行填写。
_USER_PROFILE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("bio", "TEXT"),
    ("avatar_url", "VARCHAR(500)"),
    # 个人资料（仅本人可见）：性别 / 生日 / 所在地
    ("gender", "VARCHAR(10)"),
    ("birthday", "DATE"),
    ("location", "VARCHAR(50)"),
    # 账号与安全：绑定手机（有值即已验证）+ 绑定时间
    ("phone", "VARCHAR(20)"),
    ("phone_bound_at", "DATETIME"),
)

# 成分检测 LLM 文案的用户级接口配置（OpenAI 兼容）：填了 Key 就走用户额度，
# 没填回落到站点级 PERSONA_LLM_*。历史库幂等 ALTER，不回填（默认未配置）。
_USER_LLM_COLUMNS: tuple[tuple[str, str], ...] = (
    ("llm_provider", "VARCHAR(20)"),
    ("llm_api_key", "VARCHAR(200)"),
    ("llm_base_url", "VARCHAR(200)"),
    ("llm_model", "VARCHAR(100)"),
)


def ensure_user_profile_columns(engine: Engine) -> list[str]:
    """为已存在的 users 表补齐个人空间 / 账号安全列（简介、头像、资料三项、手机），幂等。

    与 ensure_user_email_columns 同一模式：create_all 只建新表、不给已有表加列，
    个人空间功能上线前创建的库需要在启动时补列，否则查询 bio 直接报错。
    账号与安全页的 phone / phone_bound_at 也在这里补，避免再散一个 ensure_*。
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("users")}
    added: list[str] = []
    for name, ddl in _USER_PROFILE_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
        added.append(name)
    # 唯一索引每次都确认一次（幂等、只查元数据）：历史库可能只补过列、
    # 没建成索引（早期版本或脏数据导致失败），这里顺手兜住。
    ensure_user_phone_index(engine)
    return added


def ensure_user_phone_index(engine: Engine) -> None:
    """为 users.phone 补唯一索引（SQLite / MySQL 通用的 CREATE UNIQUE INDEX IF NOT EXISTS）。

    手机号可以不填（NULL），而唯一索引允许多行 NULL，因此未绑定账号不会互相冲突。
    已有重复号码时 DB 会拒绝创建索引——这正是我们希望暴露的数据问题，
    此时由应用层的 ``get_user_by_phone`` 兜住重复绑定。
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return
    existing = {index["name"] for index in inspector.get_indexes("users")}
    if "uq_users_phone" in existing:
        return
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_phone ON users (phone)")
            )
    except Exception:  # 历史脏数据导致建索引失败时不影响启动，业务层仍会拦重复
        pass


def ensure_user_llm_columns(engine: Engine) -> list[str]:
    """为已存在的 users 表补齐成分检测 LLM 配置列（provider/key/base_url/model），幂等。

    与 ensure_user_profile_columns 同一模式：create_all 只建新表、不给已有表加列，
    用户级 LLM 功能上线前创建的库需要在启动时补列，否则读写 llm_api_key 直接报错。
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("users")}
    added: list[str] = []
    for name, ddl in _USER_LLM_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


# 启动时按需补齐的 contents 列（封面图）。项目没有 Alembic，历史库只能幂等
# ALTER；不回填任何值——没有封面的条目继续走渐变占位，由导入/回填脚本落图。
_CONTENT_IMAGE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("image_url", "VARCHAR(500)"),
)

# 作品发行年（来自 Bangumi date）：标签归一时单独成列，避免年份混进内容标签。
_CONTENT_YEAR_COLUMNS: tuple[tuple[str, str], ...] = (
    ("year", "INTEGER"),
)

# 客观信息列（媒介 / 原作载体 / 话数）与元数据补全时间，同样走幂等 ALTER。
_CONTENT_META_COLUMNS: tuple[tuple[str, str], ...] = (
    ("media", "VARCHAR(20)"),
    ("source_material", "VARCHAR(20)"),
    ("episodes", "INTEGER"),
    ("meta_fetched_at", "DATETIME"),
)


def ensure_test_case_source_column(engine: Engine) -> list[str]:
    """为已存在的 test_cases 表补齐 source 列（manual / auto），幂等。

    用例自动生成需要区分「人工录入」与「自动生成」：前者永不被自动改动，
    后者可被更新期望值或下线。历史库不会自动得到这一列，需在这里补。
    """
    inspector = inspect(engine)
    if "test_cases" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("test_cases")}
    if "source" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE test_cases ADD COLUMN source VARCHAR(10)"))
        # 既有行统一视为人工录入：它们在自动生成功能之前就存在。
        connection.execute(
            text(f"UPDATE test_cases SET source = '{CASE_SOURCE_MANUAL}' WHERE source IS NULL")
        )
    return ["source"]


def ensure_test_platform_phase2_columns(engine: Engine) -> list[str]:
    """为测试平台二期补齐九列（test_cases 5 / test_runs 1 / test_batches 3），幂等。

    项目无 Alembic：create_all 只建新表，历史库不会自动得到这些列，
    ORM 一次 SELECT 全列会直接 no such column——与 source 列同一模式。

    默认值保证基线不变：历史用例的 identity 视为 staff（旧执行器固定最高 staff
    身份）、case_status 视为 active（旧用例全部进批次）。expect_range 与三个批次
    列保持 NULL：NULL 即精确匹配，case_set 为 NULL 即 legacy 批次。
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    added: list[str] = []

    def columns_of(table: str) -> set[str]:
        return {column["name"] for column in inspector.get_columns(table)}

    # 一个表只在这个表确实存在时补；缺表由 create_all 负责（新表自带全部列）。
    if "test_cases" in tables:
        existing = columns_of("test_cases")
        with engine.begin() as connection:
            if "expect_range" not in existing:
                connection.execute(text("ALTER TABLE test_cases ADD COLUMN expect_range VARCHAR(10)"))
                added.append("test_cases.expect_range")
            if "identity" not in existing:
                connection.execute(text("ALTER TABLE test_cases ADD COLUMN identity VARCHAR(10) NOT NULL DEFAULT 'staff'"))
                connection.execute(text("UPDATE test_cases SET identity = 'staff' WHERE identity IS NULL"))
                added.append("test_cases.identity")
            if "case_status" not in existing:
                connection.execute(text("ALTER TABLE test_cases ADD COLUMN case_status VARCHAR(20) NOT NULL DEFAULT 'active'"))
                connection.execute(text("UPDATE test_cases SET case_status = 'active' WHERE case_status IS NULL"))
                added.append("test_cases.case_status")
            # 确认留痕：NULL 表示「从未经人工确认」，历史 active 用例保持 NULL，
            # 不回填、不伪造确认时间与确认人。
            if "confirmed_at" not in existing:
                connection.execute(text("ALTER TABLE test_cases ADD COLUMN confirmed_at DATETIME"))
                added.append("test_cases.confirmed_at")
            if "confirmed_by" not in existing:
                connection.execute(text("ALTER TABLE test_cases ADD COLUMN confirmed_by INTEGER"))
                added.append("test_cases.confirmed_by")

    if "test_runs" in tables:
        existing = columns_of("test_runs")
        if "retries" not in existing:
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE test_runs ADD COLUMN retries TEXT"))
            added.append("test_runs.retries")

    if "test_batches" in tables:
        existing = columns_of("test_batches")
        with engine.begin() as connection:
            for name in ("meta", "env", "case_set"):
                if name not in existing:
                    connection.execute(text(f"ALTER TABLE test_batches ADD COLUMN {name} TEXT"))
                    added.append(f"test_batches.{name}")

    return added


def ensure_content_image_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐封面列（image_url），幂等，返回新增列名。

    与 ensure_user_profile_columns 同一模式：create_all 只建新表、不给已有表
    加列，封面功能上线前创建的库需要在启动时补列，否则读取 image_url 直接报错。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in _CONTENT_IMAGE_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


def ensure_content_year_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 year 列，幂等，返回新增列名。

    历史库的行留 NULL，由 scripts/clean_content_tags.py 或下一次同步回填。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in _CONTENT_YEAR_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


# 评分人数（Bangumi rating.total）。有了它才能区分「真高分」和「1 个人打的 10 分」，
# 见 app/rating.py 的口径说明。历史库的行留 NULL，表示「人数未知」——
# 未知按可信处理（不会导致存量作品无法显示评分），由回填脚本逐步补齐。
_CONTENT_RATING_COUNT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("rating_count", "INTEGER"),
)


def ensure_content_rating_count_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 rating_count 列，幂等，返回新增列名。

    与 ensure_content_year_column 同一模式：create_all 只建新表、不给老表加列，
    历史库必须在这里 ALTER。不回填任何值，回填交给
    scripts/backfill_rating_count.py（要回源查，不能凭空造）。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in _CONTENT_RATING_COUNT_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


# 封面按需下载：低热作品先只记远端地址，被访问时再下载回填 image_url。
_CONTENT_REMOTE_IMAGE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("remote_image_url", "VARCHAR(500)"),
)


def ensure_content_remote_image_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 remote_image_url 列，幂等，返回新增列名。

    历史库行留 NULL，表示「没记远端地址」，按需下载直接跳过、不报错。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in _CONTENT_REMOTE_IMAGE_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


# 所属系列（作品关系功能）：同系列的多季 / 剧场版指向 series 表同一行。
_CONTENT_SERIES_COLUMNS: tuple[tuple[str, str], ...] = (
    ("series_id", "INTEGER"),
)


def ensure_content_series_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 series_id 列，幂等，返回新增列名。

    历史库的行留 NULL（未归系列），由 scripts/link_entities.py 回填。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in _CONTENT_SERIES_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


# 收藏行新增的「名单标志 + 标注」列（历史库只能幂等 ALTER）。
_CONTENT_FAVORITE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("favorited", "BOOLEAN NOT NULL DEFAULT 1"),
    ("status", "VARCHAR(20)"),
    ("status_updated_at", "DATETIME"),
)


def ensure_content_book_kind_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 book_kind 列，幂等，返回新增列名。

    历史库的行留 NULL（未判定），由 scripts/import_bangumi 新导入时写入，
    存量书籍用 scripts/mark_book_kinds.py 回填。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    if "book_kind" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE contents ADD COLUMN book_kind VARCHAR(20)"))
    return ["book_kind"]


def ensure_content_meta_failed_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 meta_failed_at 列，幂等，返回新增列名。

    记录「补全失败」的时间，供详情页做失败冷却（见 app/bangumi_meta.:
    meta_is_stale）。历史行留 NULL：要么补全成功过、要么还没试过。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    if "meta_failed_at" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE contents ADD COLUMN meta_failed_at DATETIME"))
    return ["meta_failed_at"]


def ensure_content_cast_relation_column(engine: Engine) -> list[str]:
    """为已存在的 content_cast 表补齐 relation 列（Bangumi 角色重要度），幂等。

    无 Alembic：create_all 只建新表、不给老表加列，历史库必须在这里 ALTER。
    历史行留 NULL（重刷元数据后才有值），排序与展示按「未知」兜底，不会报错。
    """
    inspector = inspect(engine)
    if "content_cast" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("content_cast")}
    if "relation" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE content_cast ADD COLUMN relation VARCHAR(10)"))
    return ["relation"]


def ensure_content_summary_original_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐原文简介列（简介语言切换的「原文」一侧），幂等。

    与 title_original 同一性质：create_all 只建新表、不给老库加列，
    所以历史库必须在这里 ALTER。可空 Text——为空表示这部只有一种语言，
    详情页据此不渲染语言切换入口。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    if "summary_original" in existing:
        return []

    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE contents ADD COLUMN summary_original TEXT"))
    return ["summary_original"]


def ensure_content_title_alias_columns(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐日文原名与别名列（搜索增强），幂等，返回新增列名。

    title 存 name_cn or name 二选一，中文名条目的日文原名与 infobox「别名」
    此前不入库，搜原名/别名搜不到。历史行由 scripts/backfill_title_aliases.py
    按官方归档回填；aliases 在 SQLite 侧以 ``DEFAULT '[]'`` 落列——SQLite 的
    ADD COLUMN 带 NOT NULL 必须同时给常量默认值，空数组正好是「无别名」。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in (
        ("title_original", "VARCHAR(200)"),
        ("aliases", "JSON NOT NULL DEFAULT '[]'"),
    ):
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


def ensure_favorite_status_columns(engine: Engine) -> list[str]:
    """为收藏行补齐 favorited / status / status_updated_at，并把旧标注表搬进来。

    历史库的 content_favorites 只有 (user_id, content_id)，标注单独存在
    content_status 表里。这里补列后一次性搬迁：已有收藏行只补状态列，
    没有收藏行则插入一行（favorited=1——标注过的作品自动成为收藏），
    搬完删掉旧表。旧表不存在（全新库 / 已迁移过）就只补列，天然幂等。
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "content_favorites" not in tables:
        return []

    existing = {column["name"] for column in inspector.get_columns("content_favorites")}
    added: list[str] = []
    for name, ddl in _CONTENT_FAVORITE_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE content_favorites ADD COLUMN {name} {ddl}")
            )
        added.append(name)

    if "content_status" not in tables:
        return added

    with engine.begin() as connection:
        # 1) 只有标注、没有收藏行的作品：整行搬过来（标注过的自动成为收藏）
        connection.execute(
            text(
                "INSERT INTO content_favorites "
                "(user_id, content_id, favorited, status, status_updated_at, created_at) "
                "SELECT cs.user_id, cs.content_id, 1, cs.status, cs.updated_at, cs.updated_at "
                "FROM content_status cs "
                "WHERE NOT EXISTS ("
                "SELECT 1 FROM content_favorites cf "
                "WHERE cf.user_id = cs.user_id AND cf.content_id = cs.content_id)"
            )
        )
        # 2) 收藏与标注都有的作品：把标注值补进已有行（收藏时间保留原值）
        connection.execute(
            text(
                "UPDATE content_favorites SET "
                "status = (SELECT cs.status FROM content_status cs "
                "WHERE cs.user_id = content_favorites.user_id "
                "AND cs.content_id = content_favorites.content_id), "
                "status_updated_at = (SELECT cs.updated_at FROM content_status cs "
                "WHERE cs.user_id = content_favorites.user_id "
                "AND cs.content_id = content_favorites.content_id) "
                "WHERE EXISTS (SELECT 1 FROM content_status cs "
                "WHERE cs.user_id = content_favorites.user_id "
                "AND cs.content_id = content_favorites.content_id)"
            )
        )
        connection.execute(text("DROP TABLE content_status"))
    return added


def ensure_content_meta_columns(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐客观信息列，幂等，返回新增列名。"""
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("contents")}
    added: list[str] = []
    for name, ddl in _CONTENT_META_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE contents ADD COLUMN {name} {ddl}"))
        added.append(name)
    return added


# 画像报告的自定义语气 / 追加提示词列（历史库同样只能幂等 ALTER）。
_PERSONA_REPORT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("tone_prompt", "TEXT"),
    ("extra_prompt", "TEXT"),
    # B站追番表绑定的 UID（成分检测第二数据源，重新同步时覆盖）。
    ("bilibili_mid", "VARCHAR(30)"),
)


def ensure_persona_report_columns(engine: Engine) -> list[str]:
    """为已存在的 persona_reports 表补齐自定义语气 / 追加提示词列，幂等。"""
    inspector = inspect(engine)
    if "persona_reports" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("persona_reports")}
    added: list[str] = []
    for name, ddl in _PERSONA_REPORT_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE persona_reports ADD COLUMN {name} {ddl}")
            )
        added.append(name)
    return added


def ensure_article_image_column(engine: Engine) -> list[str]:
    """为已存在的 articles 表补齐头图列（image_url），幂等，返回新增列名。

    资讯图片功能上线前创建的库没有这一列，读取 image_url 会直接报错；
    历史行的 NULL 由 scripts/backfill_article_images.py 回填。
    """
    inspector = inspect(engine)
    if "articles" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("articles")}
    if "image_url" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE articles ADD COLUMN image_url VARCHAR(500)"))
    return ["image_url"]


def ensure_article_ip_name_column(engine: Engine) -> list[str]:
    """为已存在的 articles 表补齐「作品名／」前缀列（ip_name），幂等，返回新增列名。

    识别回填（scripts/link_articles.py）要用它当 extra_names 强信号；
    历史行留 NULL——导入时没有前缀的资讯本就无此信号。
    """
    inspector = inspect(engine)
    if "articles" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("articles")}
    if "ip_name" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE articles ADD COLUMN ip_name VARCHAR(200)"))
    return ["ip_name"]


# 申请的客观信息列：与 contents 同名列一一对应，让申请能覆盖详情页的结构化信息，
# 而不是只能改标题 / 简介 / 评分四项。
_CONTENT_SUBMISSION_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("year", "INTEGER"),
    ("media", "VARCHAR(20)"),
    ("episodes", "INTEGER"),
    ("source_material", "VARCHAR(20)"),
    # 社区共建扩展：基线快照、显式清空字段、修改理由/来源、标签建议、封面提案、已读时间。
    # status 列本身是 VARCHAR(20)，新增 withdrawn（已撤回）不需要改表结构。
    ("base_snapshot", "JSON"),
    ("clear_fields", "JSON"),
    ("reason", "VARCHAR(500)"),
    ("source_url", "VARCHAR(500)"),
    ("tags", "JSON"),
    ("cover_image_url", "VARCHAR(500)"),
    ("user_read_at", "DATETIME"),
)


def ensure_content_manual_fields_column(engine: Engine) -> list[str]:
    """为已存在的 contents 表补齐 manual_fields（人工修正保护字段）列，幂等。

    单独放在这里而不是并进 ensure_content_meta_columns：后者的返回列集合被
    既有迁移测试固定断言，新增独立函数语义也更清楚。
    """
    inspector = inspect(engine)
    if "contents" not in inspector.get_table_names():
        return []
    existing = {column["name"] for column in inspector.get_columns("contents")}
    if "manual_fields" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE contents ADD COLUMN manual_fields JSON"))
    return ["manual_fields"]


def ensure_content_submission_extra_columns(engine: Engine) -> list[str]:
    """为已存在的 content_submissions 表补齐客观信息列，幂等，返回新增列名。

    历史申请行留 NULL，语义是「当时没填 / 不改动原值」，审核时按此处理。
    """
    inspector = inspect(engine)
    if "content_submissions" not in inspector.get_table_names():
        return []

    existing = {
        column["name"] for column in inspector.get_columns("content_submissions")
    }
    added: list[str] = []
    for name, ddl in _CONTENT_SUBMISSION_EXTRA_COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE content_submissions ADD COLUMN {name} {ddl}")
            )
        added.append(name)
    return added


def ensure_article_classification_columns(engine: Engine) -> list[str]:
    """为已存在的 articles 表补齐分类 / 优先级列，幂等，返回新增列名。

    2026-10 资讯重构：主体类型 / 游戏子类 / 事件类型 / 地区 / 来源类型 /
    priority_score / is_adult 七列。历史行的 NULL 由各管线写入时按来源默认补，
    或由 scripts 回填；读取侧已给合理默认值（见 app/models.Article）。
    """
    inspector = inspect(engine)
    if "articles" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("articles")}
    added: list[str] = []
    _COLUMNS: tuple[tuple[str, str], ...] = (
        ("region", "VARCHAR(20)"),
        ("subcategory", "VARCHAR(20)"),
        ("event_type", "VARCHAR(20)"),
        ("source_type", "VARCHAR(20)"),
        ("priority_score", "INTEGER"),
        ("is_adult", "BOOLEAN"),
    )
    for name, ddl in _COLUMNS:
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE articles ADD COLUMN {name} {ddl}")
            )
        added.append(name)

    # 旧数据兜底：ALTER 不给默认值，历史行先按模型默认值补齐，避免排序时读到 NULL。
    # 更精确的（事件类型 / 地区 / 优先级）由 scripts/backfill_article_classification.py 重算。
    _DEFAULTS: tuple[tuple[str, str], ...] = (
        ("region", "'日本'"),
        ("subcategory", "''"),
        ("event_type", "'其他'"),
        ("source_type", "'媒体编译'"),
        ("priority_score", "0"),
        ("is_adult", "0"),
    )
    with engine.begin() as connection:
        for name, default in _DEFAULTS:
            connection.execute(
                text(f"UPDATE articles SET {name} = {default} WHERE {name} IS NULL")
            )
    return added


def ensure_article_major_column(engine: Engine) -> list[str]:
    """为已存在的 articles 表补齐「重大官宣」标记列，幂等，返回新增列名。

    2026-10-22 配额豁免：动画化 / 制作決定 / 续作決定 这类官宣走独立额度入库
    （不占 NEWS_DAILY_QUOTA）。豁免额度按**自然日**计，而 cron 每轮是独立进程，
    所以必须落库才能跨轮数出「今天已经豁免了几条」——靠内存计数会每轮重置。
    历史行一律置 0（它们本来就是按普通配额进来的）。
    """
    inspector = inspect(engine)
    if "articles" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("articles")}
    if "is_major" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE articles ADD COLUMN is_major BOOLEAN"))
        connection.execute(text("UPDATE articles SET is_major = 0 WHERE is_major IS NULL"))
    return ["is_major"]


def ensure_schedule_work_info_columns(engine: Engine) -> list[str]:
    """为已存在的 anime_schedules 表补齐 work_type / work_tags 列，幂等，返回新增列名。

    源站条目给作品类型（原创/漫画改编/小说改编…）与题材标签，2026-10 起入库；
    历史行留 NULL，由下一次 scripts/sync_yuc_schedule.py 同步时回填。
    """
    inspector = inspect(engine)
    if "anime_schedules" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("anime_schedules")}
    added: list[str] = []
    if "work_type" not in existing:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE anime_schedules ADD COLUMN work_type VARCHAR(50)"))
        added.append("work_type")
    if "work_tags" not in existing:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE anime_schedules ADD COLUMN work_tags VARCHAR(200)"))
        added.append("work_tags")
    if "category" not in existing:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE anime_schedules ADD COLUMN category VARCHAR(20)"))
        added.append("category")
    return added


def ensure_schedule_time_columns(engine: Engine) -> list[str]:
    """为已存在的 anime_schedules 表补齐 air_date / box_office 列，幂等，返回新增列名。

    - air_date：特殊分类按时间分组排版与排序的依据（ISO 日期 YYYY-MM-DD）；
    - box_office：内地总票房（仅大陆引进剧场版页有），如「内地总票房￥6.78亿」。

    历史行留 NULL，由下一次 scripts/sync_yuc_schedule.py 同步时从 broadcast_note
    与票房块回填（upsert 的 compare 字段已含这两列）。
    """
    inspector = inspect(engine)
    if "anime_schedules" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("anime_schedules")}
    added: list[str] = []
    if "air_date" not in existing:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE anime_schedules ADD COLUMN air_date VARCHAR(10)"))
        added.append("air_date")
    if "box_office" not in existing:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE anime_schedules ADD COLUMN box_office VARCHAR(50)"))
        added.append("box_office")
    return added


def ensure_schedule_link_columns(engine: Engine) -> list[str]:
    """为已存在的 anime_schedules 表补齐档期↔作品库关联列，幂等，返回新增列名。

    - bangumi_subject_id：Bangumi 条目 id（唯一键），跨译名的确定性关联基准；
    - content_id：站内作品主键（contents.id），档期卡片据此直跳作品详情页。

    两列都只建弱关联、不建外键：作品被删除时档期行保留，只是失去跳转目标。
    历史行留 NULL，由 scripts/fill_schedule_works.py 的关联模式回填。

    模型里两列都声明了 index=True，但 ALTER TABLE ADD COLUMN 不会带出索引
    （create_all 只建新表、不给已有表加列），所以历史库要显式补索引——
    「按 subject_id 反查档期」是将来收录自动连通的热路径。
    """
    inspector = inspect(engine)
    if "anime_schedules" not in inspector.get_table_names():
        return []

    existing = {column["name"] for column in inspector.get_columns("anime_schedules")}
    added: list[str] = []
    for name in ("bangumi_subject_id", "content_id"):
        if name in existing:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(f"ALTER TABLE anime_schedules ADD COLUMN {name} INTEGER")
            )
        added.append(name)

    # 索引：与模型声明的 index=True 对齐（名字沿用 SQLAlchemy 的默认命名）。
    indexed = {index["name"] for index in inspector.get_indexes("anime_schedules")}
    for name in ("bangumi_subject_id", "content_id"):
        index_name = f"ix_anime_schedules_{name}"
        if index_name in indexed:
            continue
        with engine.begin() as connection:
            connection.execute(
                text(
                    f"CREATE INDEX IF NOT EXISTS {index_name} "
                    f"ON anime_schedules ({name})"
                )
            )
        added.append(index_name)
    return added


def ensure_invite_role_column(engine: Engine) -> list[str]:
    """为 invite_codes 表补齐 role 列（幂等）。

    该列记录邀请码登记的目标角色（user / admin），注册消费时以码内记录为准建号。
    历史库 ALTER 时带 NOT NULL DEFAULT 'user'，既有行统一回填为普通用户，
    不改动任何已存在数据语义；新库由 create_all 建好带默认值的列。
    """
    inspector = inspect(engine)
    if "invite_codes" not in inspector.get_table_names():
        return []
    existing = {column["name"] for column in inspector.get_columns("invite_codes")}
    if "role" in existing:
        return []
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE invite_codes ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'user'")
        )
    return ["role"]


# 历史幂等补列 / 补索引兜底链：汇总于 Alembic 接入之前（含 0002 投稿工作流迁移）。
# 自 0002 起新增结构变更一律写 alembic/versions 迁移脚本，不再往这个列表里加函数。
# 列表保留的用途只有两个：
# 1. init_db 供测试与独立脚本在临时库上一次性建全表结构；
# 2. 从未接入过 Alembic 的历史库首次升级时，先补齐历史列再 stamp 基线，避免老库缺历史列。
# 用函数名字符串登记：ensure_content_favorite_content_index 定义在本文件靠后的索引区，
# 模块顶层按名引用会触发 NameError；调用时再通过 globals() 解析就不受定义先后限制。
_LEGACY_SCHEMA_GUARDS: tuple[str, ...] = (
    "ensure_user_email_columns",
    "ensure_user_profile_columns",
    "ensure_user_llm_columns",
    "ensure_content_image_column",
    "ensure_content_year_column",
    "ensure_content_remote_image_column",
    "ensure_content_series_column",
    "ensure_content_book_kind_column",
    "ensure_content_title_alias_columns",
    "ensure_content_summary_original_column",
    "ensure_content_rating_count_column",
    "ensure_favorite_status_columns",
    "ensure_content_favorite_content_index",
    "ensure_content_meta_columns",
    "ensure_content_manual_fields_column",
    "ensure_content_meta_failed_column",
    "ensure_content_cast_relation_column",
    "ensure_persona_report_columns",
    "ensure_test_case_source_column",
    "ensure_test_platform_phase2_columns",
    "ensure_article_image_column",
    "ensure_article_ip_name_column",
    "ensure_article_classification_columns",
    "ensure_article_major_column",
    "ensure_content_submission_extra_columns",
    "ensure_schedule_work_info_columns",
    "ensure_schedule_time_columns",
    "ensure_schedule_link_columns",
    "ensure_invite_role_column",
)


def ensure_legacy_schema_guards(engine: Engine) -> list[str]:
    """按原 init_db 顺序执行历史 ensure_* 兜底链（全部幂等），返回本次补齐的列/索引名。"""
    added: list[str] = []
    for name in _LEGACY_SCHEMA_GUARDS:
        added.extend(globals()[name](engine))
    return added


def seed_initial_data(engine: Engine) -> int:
    """播种初始数据（演示内容、默认账号、首页海报配置行），返回播种的内容行数。

    三个播种步骤各自按「目标表为空」判断幂等，不会覆盖已有业务数据。
    """
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        seeded = seed_if_empty(db)
        ensure_default_users(db)
        # 首页海报配置行（单行，默认「关闭自动更新」）：表由 create_all 建好，
        # 这里保证配置行存在，重启后模式 / 频率 / 游标全部延续。
        from app import home_posters  # 函数内 import：home_posters 依赖 models，不进顶层循环

        home_posters.ensure_config(db)
        return seeded
    finally:
        db.close()


# UGC 社区新增在 users / contents 上的列：正式结构归 Alembic 0003 管理，不进上面的
# 冻结历史兜底链；这里单独提供幂等补列供 init_db（临时旧表场景）与手工建小表的测试补齐，
# 避免 ORM 查询 User / Content 全列时报 no such column。
_UGC_USER_COLUMNS: tuple[tuple[str, str], ...] = (
    ("profile_public", "BOOLEAN NOT NULL DEFAULT 1"),
    ("show_bio_public", "BOOLEAN NOT NULL DEFAULT 1"),
    ("show_collections_public", "BOOLEAN NOT NULL DEFAULT 1"),
    ("show_reviews_public", "BOOLEAN NOT NULL DEFAULT 1"),
    ("muted_until", "DATETIME"),
    ("pause_view_history", "BOOLEAN NOT NULL DEFAULT 0"),
)
_UGC_CONTENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ugc_score", "FLOAT"),
    ("ugc_score_count", "INTEGER NOT NULL DEFAULT 0"),
)


def ensure_ugc_columns(engine: Engine) -> list[str]:
    """幂等补齐 UGC 社区在 users / contents 上的新列（返回 ``table.column`` 列表）。"""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    added: list[str] = []
    for table_name, specs in (
        ("users", _UGC_USER_COLUMNS),
        ("contents", _UGC_CONTENT_COLUMNS),
    ):
        if table_name not in tables:
            continue
        existing = {col["name"] for col in inspector.get_columns(table_name)}
        for name, ddl in specs:
            if name in existing:
                continue
            with engine.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE {table_name} ADD COLUMN {name} {ddl}")
                )
            added.append(f"{table_name}.{name}")
    return added


def init_db(engine: Engine) -> int:
    """测试与独立脚本显式建库入口：create_all + 补列兜底链 + 初始播种，返回内容播种行数。

    - create_all 只新增缺失的表，不改动、不清空已有表与数据；
    - 这里不写入 alembic_version：之后若走 Alembic 启动/迁移，会按「历史库首次接入」
      自动补跑 ensure_legacy_schema_guards 后 stamp 基线并升级，结果一致；
    - 线上/开发服务启动请走 app.db_migrate.bootstrap_startup（带迁移锁与 Alembic 版本记录）。
    """
    Base.metadata.create_all(bind=engine)
    ensure_legacy_schema_guards(engine)
    ensure_ugc_columns(engine)
    return seed_initial_data(engine)


# ---------- 账号与认证 ----------

# 角色取值（三级，由低到高）：
# - user  普通用户：只能使用内容平台（含个人空间）；
# - admin 管理员：额外可使用测试管理平台（用例 / 执行 / 批次 / 数据管理）；
# - owner 站长：最高级，具备管理员全部能力，并独占角色管理等站点级操作。
ROLE_USER = "user"
ROLE_ADMIN = "admin"
ROLE_OWNER = "owner"
VALID_ROLES = (ROLE_USER, ROLE_ADMIN, ROLE_OWNER)

# 角色展示名：导航徽标、账号列表、个人空间统一使用这一套。
ROLE_LABELS = {
    ROLE_OWNER: "站长",
    ROLE_ADMIN: "管理员",
    ROLE_USER: "普通用户",
}

# 角色等级：数值越大权限越高，用于「至少达到某角色」的判断。
ROLE_RANK = {ROLE_USER: 1, ROLE_ADMIN: 2, ROLE_OWNER: 3}


def role_rank(role: str) -> int:
    """角色等级；未知角色返回 0（最低），不会误判为有权限。"""
    return ROLE_RANK.get(role, 0)


def has_role(role: str, minimum: str) -> bool:
    """role 是否达到 minimum 等级（含同级）；未知角色一律 False。"""
    if minimum not in ROLE_RANK:
        return False
    return role_rank(role) >= role_rank(minimum)


def count_users(db: Session) -> int:
    """账号总数（用于判断是否需要创建初始账号）。"""
    return db.scalar(select(func.count()).select_from(User)) or 0


def list_users(db: Session) -> list[User]:
    """全部账号（按 id 升序），供站长的角色管理页展示。"""
    return list(db.scalars(select(User).order_by(User.id)))


def highest_staff_account(db: Session) -> User | None:
    """权限最高的 staff 账号（站长优先于管理员），没有则返回 None。

    用例执行与自动生成都以这个账号的身份发请求——测试工具是管理员用的，
    匿名身份只能测到一堆 401/303，测不到后台接口本身。
    """
    staff = [user for user in list_users(db) if has_role(user.role, ROLE_ADMIN)]
    if not staff:
        return None
    return max(staff, key=lambda user: ROLE_RANK.get(user.role, 0))


def set_user_role(db: Session, user: User, role: str) -> User:
    """修改账号角色；角色非法时抛 ValueError（由路由层回显）。"""
    if role not in VALID_ROLES:
        raise ValueError(f"角色不合法，可选值：{'、'.join(VALID_ROLES)}")
    if user.role == role:
        return user
    user.role = role
    db.commit()
    db.refresh(user)
    return user


def count_owners(db: Session) -> int:
    """站长账号数量；用于阻止把最后一个站长降级。"""
    return (
        db.scalar(select(func.count()).select_from(User).where(User.role == ROLE_OWNER))
        or 0
    )


def get_user(db: Session, user_id: int) -> User | None:
    """按主键查询账号；不存在返回 None。"""
    return db.get(User, user_id)


def get_user_by_username(db: Session, username: str) -> User | None:
    """按用户名查询账号（登录时使用）；不存在返回 None。"""
    return db.scalar(select(User).where(User.username == username))


def get_user_by_email(db: Session, email: str) -> User | None:
    """按邮箱查询账号（邮箱唯一时使用）；空邮箱返回 None。"""
    address = normalize_email(email)
    if not address:
        return None
    return db.scalar(select(User).where(User.email == address))


def normalize_email(email: str | None) -> str | None:
    """清理邮箱：去首尾空格并转小写；空串统一视为 None。"""
    address = (email or "").strip().lower()
    return address or None


def create_user(
    db: Session,
    *,
    username: str,
    password: str,
    role: str = ROLE_USER,
    email: str | None = None,
    require_verification: bool | None = None,
) -> User:
    """创建账号：校验角色与用户名，密码只存哈希，明文不落库。

    - ``email`` 为空表示该账号不参与邮箱验证（脚本创建的管理员、历史账号），
      落地时 ``email_verified=True``，启用验证功能后也不会被挡在登录之外；
    - ``require_verification`` 为 None 时自动判断：带邮箱且功能开启 -> 需要验证，
      否则不需要；调用方也可显式指定（测试与管理入口用）。
    """
    name = username.strip()
    if not name:
        raise ValueError("用户名不能为空")
    if role not in VALID_ROLES:
        raise ValueError(f"角色不合法，可选值：{'、'.join(VALID_ROLES)}")
    if get_user_by_username(db, name) is not None:
        raise ValueError(f"用户名已存在：{name}")
    address = normalize_email(email)
    if address is not None and get_user_by_email(db, address) is not None:
        raise ValueError(f"邮箱已被注册：{address}")
    if require_verification is None:
        require_verification = bool(address) and settings.email_verification_enabled
    user = User(
        username=name,
        password_hash=hash_password(password),
        role=role,
        email=address,
        email_verified=not require_verification,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ---------- 个人空间：简介 / 作品收藏 / 浏览记录 ----------

# 简介长度上限：与用户名同级的常规约束，超限在路由层回显错误，不落库。
MAX_BIO_LENGTH = 500

# 每个用户的浏览记录上限：写入时按 viewed_at 倒序裁剪，保留最近 N 条，
# 防止单账号记录无限增长；收藏不设上限（收藏是用户主动行为，量级可控）。
VIEW_HISTORY_LIMIT = 100

# 作品标注：登录用户对作品的显式标记，与收藏共处一行（见 models.ContentFavorite）。
# 标注会自动把作品加入收藏；取消收藏不会清掉标注。
CONTENT_STATUS_LABELS = {
    "seen": "看过",
    "unseen": "未看",
    "want": "想看",
}

# 列表筛选用：status=NULL 表示「在名单里但还没标注」，与三个标注值并列成筛选项。
STATUS_FILTER_UNMARKED = "unmarked"

# ACGN 内容类型全集。注意「文学」不是这里的一员——它只是小说条目上的一个
# 标注（contents.book_kind），见 app/page_common.BOOK_KIND_LABELS。
CONTENT_TYPES = ("anime", "comic", "game", "novel")

SUBMISSION_KIND_CREATE = "create"
SUBMISSION_KIND_UPDATE = "update"
SUBMISSION_KINDS = (SUBMISSION_KIND_CREATE, SUBMISSION_KIND_UPDATE)
SUBMISSION_KIND_LABELS = {
    SUBMISSION_KIND_CREATE: "新增作品",
    SUBMISSION_KIND_UPDATE: "修改作品",
}

SUBMISSION_STATUS_PENDING = "pending"
SUBMISSION_STATUS_APPROVED = "approved"
SUBMISSION_STATUS_REJECTED = "rejected"
SUBMISSION_STATUS_WITHDRAWN = "withdrawn"
SUBMISSION_STATUSES = (
    SUBMISSION_STATUS_PENDING,
    SUBMISSION_STATUS_APPROVED,
    SUBMISSION_STATUS_REJECTED,
    SUBMISSION_STATUS_WITHDRAWN,
)
SUBMISSION_STATUS_LABELS = {
    SUBMISSION_STATUS_PENDING: "待审核",
    SUBMISSION_STATUS_APPROVED: "已通过",
    SUBMISSION_STATUS_REJECTED: "已驳回",
    SUBMISSION_STATUS_WITHDRAWN: "已撤回",
}

SUBMISSION_MAX_TITLE = 200
SUBMISSION_MAX_SUMMARY = 2000

# 申请可填的客观信息取值：与 app/bangumi_meta.py 的入库口径保持一致，
# 避免用户手填出详情页展示不出来的第三种写法。
SUBMISSION_MEDIA_CHOICES = ("TV", "剧场版", "OVA", "Web", "游戏", "小说", "漫画")
SUBMISSION_SOURCE_MATERIAL_CHOICES = (
    "漫画原作",
    "小说原作",
    "游戏原作",
    "原创",
)
SUBMISSION_YEAR_MIN = 1900
SUBMISSION_YEAR_MAX = 2100
SUBMISSION_EPISODES_MAX = 10000
SUBMISSION_MAX_REASON = 500
SUBMISSION_MAX_SOURCE_URL = 500
SUBMISSION_MAX_NOTE = 500
SUBMISSION_MAX_TAG_INPUT = 200
# 标签建议上限与作品标签上限保持一致：审核合并标签时本来也只保留 MAX_CONTENT_TAGS 个。
SUBMISSION_TAG_MAX_COUNT = MAX_CONTENT_TAGS
# 投稿防刷：单账号每小时最多提交 10 条、待审核积压最多 20 条。按数据库计数，
# 重启不失效，也不误伤「连交几条不同申请」的正常用户。
SUBMISSION_RATE_LIMIT = 10
SUBMISSION_RATE_WINDOW_SECONDS = 3600
SUBMISSION_MAX_PENDING_PER_USER = 20

# 审核页冲突处理里「保留线上当前值」的选项值；其余（含缺省）表示采用提案值。
SUBMISSION_CHOICE_CURRENT = "current"
SUBMISSION_CHOICE_PROPOSAL = "proposal"

# 作品申请里 Bangumi 补全链路也会写入的客观字段：审核落地后记入 content.manual_fields，
# 防止 Bangumi TTL 到期重跑把人工修正值冲掉。
SUBMISSION_META_MANUAL_FIELDS = ("year", "media", "episodes", "source_material")


def set_user_bio(db: Session, user: User, bio: str | None) -> User:
    """更新个人简介：去首尾空白，空串按未填写（None）处理；超长抛 ValueError。"""
    text = (bio or "").strip()
    if len(text) > MAX_BIO_LENGTH:
        raise ValueError(f"简介长度不能超过 {MAX_BIO_LENGTH} 个字符")
    user.bio = text or None
    db.commit()
    db.refresh(user)
    return user


# ---------------------------------------------------------------------------
# 个人资料（性别 / 生日 / 所在地）：只在个人空间展示给本人，站内无公开用户主页。
# 三项都允许为空（"保密 / 未填写"），空值一律落 NULL，便于前端统一判断。
# ---------------------------------------------------------------------------

# 性别取值与展示名：只保留主流平台的三档，NULL 即「保密」。
GENDER_LABELS = {
    "male": "男",
    "female": "女",
    "other": "其他",
}

# 所在地：自由文本（「浙江 杭州」这种），不做省市级联，限长防止塞进整段文字。
MAX_LOCATION_LENGTH = 50

# 生日下限：早于 1900 年基本是误输入（也挡住 0001-01-01 之类的脏值）。
MIN_BIRTH_YEAR = 1900

# 星座划界表：(起始月, 起始日, 星座名)，自 1 月起按时间顺序排列。
# 摩羯座横跨年末年初，所以它同时出现在表头（12/22 起）与兜底（1/1~1/19）。
_ZODIAC_BOUNDS: tuple[tuple[int, int, str], ...] = (
    (1, 20, "水瓶座"),
    (2, 19, "双鱼座"),
    (3, 21, "白羊座"),
    (4, 20, "金牛座"),
    (5, 21, "双子座"),
    (6, 22, "巨蟹座"),
    (7, 23, "狮子座"),
    (8, 23, "处女座"),
    (9, 23, "天秤座"),
    (10, 24, "天蝎座"),
    (11, 23, "射手座"),
    (12, 22, "摩羯座"),
)


def zodiac_sign(birthday: date | None) -> str | None:
    """由生日算星座（现算不落库）；未填生日返回 None。"""
    if birthday is None:
        return None
    sign = "摩羯座"  # 1/1~1/19 落在表头之前，属摩羯
    for month, day, name in _ZODIAC_BOUNDS:
        if (birthday.month, birthday.day) >= (month, day):
            sign = name
        else:
            break
    return sign


def age_from_birthday(birthday: date | None, today: date | None = None) -> int | None:
    """由生日算周岁（现算不落库）；未填或未来日期返回 None。"""
    if birthday is None:
        return None
    today = today or date.today()
    years = today.year - birthday.year
    if (today.month, today.day) < (birthday.month, birthday.day):
        years -= 1
    return years if years >= 0 else None


def parse_birthday(raw: str | None) -> date | None:
    """把 ``YYYY-MM-DD`` 字符串解析成 date；空串按未填写（None）。

    非法格式 / 未来日期 / 早于 1900 年都抛 ValueError，由页面回显错误提示。
    """
    raw_text = (raw or "").strip()
    if not raw_text:
        return None
    try:
        parsed = date.fromisoformat(raw_text)
    except ValueError as exc:
        raise ValueError("生日格式不正确，请按 年-月-日 填写") from exc
    if parsed > date.today():
        raise ValueError("生日不能是未来的日期")
    if parsed.year < MIN_BIRTH_YEAR:
        raise ValueError(f"生日不能早于 {MIN_BIRTH_YEAR} 年")
    return parsed


def set_user_details(
    db: Session,
    user: User,
    *,
    gender: str | None,
    birthday: str | None,
    location: str | None,
) -> User:
    """更新个人资料三字段（性别 / 生日 / 所在地）：空值清空为 NULL，非法值抛 ValueError。

    三项一次性写入并一次 commit：页面是同一个表单提交，避免半保存状态。
    """
    gender_value = (gender or "").strip().lower()
    if gender_value and gender_value not in GENDER_LABELS:
        raise ValueError("性别取值无效")
    location_text = (location or "").strip()
    if len(location_text) > MAX_LOCATION_LENGTH:
        raise ValueError(f"所在地长度不能超过 {MAX_LOCATION_LENGTH} 个字符")

    user.gender = gender_value or None
    user.birthday = parse_birthday(birthday)
    user.location = location_text or None
    db.commit()
    db.refresh(user)
    return user


def update_user_profile(
    db: Session,
    user: User,
    *,
    bio: str | None,
    gender: str | None,
    birthday: str | None,
    location: str | None,
) -> User:
    """一次保存「简介 + 性别 + 生日 + 所在地」：先全量校验，再一起写库。

    页面只有一个表单，用这个入口可以避免「简介存进去了、资料那几项校验失败」
    的半保存状态；任一字段非法直接抛 ValueError，库里一个字都不改。
    """
    bio_text = (bio or "").strip()
    if len(bio_text) > MAX_BIO_LENGTH:
        raise ValueError(f"简介长度不能超过 {MAX_BIO_LENGTH} 个字符")
    gender_value = (gender or "").strip().lower()
    if gender_value and gender_value not in GENDER_LABELS:
        raise ValueError("性别取值无效")
    location_text = (location or "").strip()
    if len(location_text) > MAX_LOCATION_LENGTH:
        raise ValueError(f"所在地长度不能超过 {MAX_LOCATION_LENGTH} 个字符")
    parsed_birthday = parse_birthday(birthday)

    user.bio = bio_text or None
    user.gender = gender_value or None
    user.birthday = parsed_birthday
    user.location = location_text or None
    db.commit()
    db.refresh(user)
    return user


# ---------------------------------------------------------------------------
# 账号与安全（设置页 /settings/security）：绑定邮箱 / 绑定手机
#
# 两条通道的语义刻意保持一致：
# - 绑定（或换绑）= 先证明「新凭据归你」（邮箱点确认链接、手机输验证码）；
# - 解绑 = 先证明「旧凭据归你」（邮箱要当前密码、手机要当前号码的验证码），
#   避免拿到一个已登录会话就能把别人的找回通道换掉。
# 两者都不改密码、不动会话，解绑后账号仍可用用户名 + 密码登录。
# ---------------------------------------------------------------------------

# 手机号列宽（VARCHAR(20)）：当前只存 11 位大陆号码，留余量给将来的国际号码。
MAX_PHONE_LENGTH = 20

# 大陆手机号：1 开头、第二位 3-9、共 11 位。不做携号转网 / 号段表的细分校验，
# 那类规则变化快，真正的校验靠短信验证码（收不到码就绑不上）。
_PHONE_PATTERN = re.compile(r"^1[3-9]\d{9}$")

# 验证码用途：bind = 校验待绑定的新号码；unbind = 校验当前已绑定的号码。
PHONE_PURPOSE_BIND = "bind"
PHONE_PURPOSE_UNBIND = "unbind"
PHONE_PURPOSES = (PHONE_PURPOSE_BIND, PHONE_PURPOSE_UNBIND)

# 6 位数字码只有百万种可能，必须限制尝试次数：超过即作废，要求重新发送。
PHONE_CODE_MAX_ATTEMPTS = 5

# 验证码位数（补零到 6 位）。
PHONE_CODE_DIGITS = 6


def normalize_phone(phone: str | None) -> str | None:
    """清理手机号：去空格、连字符、括号与 +86 / 0086 前缀；空串统一视为 None。

    归一化的意义是「同一个号码只有一种写法」——否则唯一索引与合作方回填的
    数据里会出现 ``138 0013 8000`` / ``+8613800138000`` 两个「不同」的号。
    """
    raw = (phone or "").strip()
    if not raw:
        return None
    cleaned = re.sub(r"[\s\-()]", "", raw)
    for prefix in ("+86", "0086", "86"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            cleaned = cleaned[len(prefix):]
            break
    return cleaned or None


def validate_phone(phone: str | None) -> tuple[str | None, str]:
    """校验手机号，返回 ``(归一化号码, 错误信息)``；错误信息为空串表示通过。"""
    value = normalize_phone(phone)
    if not value:
        return None, "请输入手机号"
    if len(value) > MAX_PHONE_LENGTH:
        return value, "手机号长度超出限制"
    if not _PHONE_PATTERN.match(value):
        return value, "手机号格式不正确：请填写 11 位大陆手机号"
    return value, ""


def mask_phone(phone: str | None) -> str:
    """手机号脱敏：``13800138000`` -> ``138****8000``；太短的脏值整体打码。"""
    value = normalize_phone(phone)
    if not value:
        return ""
    if len(value) < 7:
        return "*" * len(value)
    return f"{value[:3]}****{value[-4:]}"


def mask_email(email: str | None) -> str:
    """邮箱脱敏：``alice@example.com`` -> ``a***@example.com``（与个人空间口径一致）。"""
    address = normalize_email(email)
    if not address:
        return ""
    local, _, domain = address.partition("@")
    if not domain:
        return f"{local[:1]}***"
    return f"{local[:1]}***@{domain}"


def get_user_by_phone(db: Session, phone: str) -> User | None:
    """按手机号查询账号（绑定时判重）；空号码返回 None。"""
    value = normalize_phone(phone)
    if not value:
        return None
    return db.scalar(select(User).where(User.phone == value))


def set_user_email(db: Session, user: User, email: str) -> User:
    """把邮箱写成给定地址并标记为已验证（换绑确认后调用）。

    能走到这里说明用户已经通过**新地址**收到并点击了确认链接，或由管理员
    手动放行，地址可用性已经证明，因此 email_verified 直接置 True。
    号码 / 地址唯一性由调用方（页面路由）先查一遍，这里只负责落库。
    """
    address = normalize_email(email)
    if not address:
        raise ValueError("邮箱不能为空")
    now = datetime.now()
    user.email = address
    user.email_verified = True
    user.email_verified_at = now
    db.commit()
    db.refresh(user)
    return user


def clear_user_email(db: Session, user: User) -> User:
    """解绑邮箱：置 NULL 并复位验证状态，同时作废待确认的换绑令牌。

    历史账号本来就没有邮箱，语义与「从未绑定」一致；解绑后仍可用用户名 +
    密码登录，只是不能再通过邮箱找回密码。作废待确认令牌是安全考虑：
    否则「先发起换绑、再解绑」会让一个旧链接在解绑后仍能把邮箱改回去。
    """
    now = datetime.now()
    for row in db.scalars(
        select(EmailChangeToken).where(
            EmailChangeToken.user_id == user.id,
            EmailChangeToken.consumed_at.is_(None),
        )
    ):
        row.consumed_at = now
    user.email = None
    user.email_verified = False
    user.email_verified_at = None
    db.commit()
    db.refresh(user)
    return user


def email_change_cooldown_remaining(db: Session, user: User) -> int:
    """距离下次可发起邮箱换绑还剩多少秒（复用邮件重发的冷却配置）。"""
    created = db.scalar(
        select(func.max(EmailChangeToken.created_at)).where(
            EmailChangeToken.user_id == user.id
        )
    )
    if created is None:
        return 0
    elapsed = (datetime.now() - created).total_seconds()
    remaining = settings.email_resend_cooldown_seconds - elapsed
    return max(0, int(remaining))


def set_user_phone(db: Session, user: User, phone: str) -> User:
    """把手机号写成给定号码并记录绑定时间（验证码校验通过后调用）。

    phone 有值即表示已验证（见 models.User 的类文档），因此不另设标志位。
    """
    value, error = validate_phone(phone)
    if error:
        raise ValueError(error)
    user.phone = value
    user.phone_bound_at = datetime.now()
    db.commit()
    db.refresh(user)
    return user


def clear_user_phone(db: Session, user: User) -> User:
    """解绑手机：置 NULL 并清掉绑定时间。"""
    user.phone = None
    user.phone_bound_at = None
    db.commit()
    db.refresh(user)
    return user


def issue_email_change_token(db: Session, user: User, new_email: str) -> str:
    """签发换绑邮箱令牌，明文只在本返回值中出现一次（由调用方拼进确认链接）。

    同一账号此前未消费的换绑令牌一并作废：同一时刻只有最新一封邮件里的
    链接有效，避免用户点了旧邮件把邮箱改成更早提交的地址。
    """
    address = normalize_email(new_email)
    if not address:
        raise ValueError("邮箱不能为空")
    now = datetime.now()
    for row in db.scalars(
        select(EmailChangeToken).where(
            EmailChangeToken.user_id == user.id,
            EmailChangeToken.consumed_at.is_(None),
        )
    ):
        row.consumed_at = now
    token = secrets.token_urlsafe(32)
    db.add(
        EmailChangeToken(
            user_id=user.id,
            new_email=address,
            token_hash=hash_token(token),
            expires_at=now + timedelta(
                seconds=settings.email_verification_token_ttl_seconds
            ),
            created_at=now,
        )
    )
    db.commit()
    return token


def latest_pending_email_change(db: Session, user: User) -> EmailChangeToken | None:
    """该账号当前「未消费且未过期」的换绑记录（页面据此显示待确认地址）。"""
    now = datetime.now()
    return db.scalar(
        select(EmailChangeToken)
        .where(
            EmailChangeToken.user_id == user.id,
            EmailChangeToken.consumed_at.is_(None),
            EmailChangeToken.expires_at >= now,
        )
        .order_by(EmailChangeToken.created_at.desc(), EmailChangeToken.id.desc())
    )


def consume_email_change_token(db: Session, token: str) -> User | None:
    """校验并消费换绑令牌：成功把邮箱改成 new_email 并返回账号，失败返回 None。

    失败包括：令牌不存在、已消费、已过期、账号已不存在，或目标邮箱此刻已被
    别人占用（并发下两个账号抢同一地址）——最后一种不改任何数据，返回 None。
    """
    candidate = (token or "").strip()
    if not candidate:
        return None
    record = db.scalar(
        select(EmailChangeToken).where(
            EmailChangeToken.token_hash == hash_token(candidate)
        )
    )
    if record is None or record.consumed_at is not None:
        return None
    if record.expires_at < datetime.now():
        return None
    user = db.get(User, record.user_id)
    if user is None:
        return None
    occupied = get_user_by_email(db, record.new_email)
    if occupied is not None and occupied.id != user.id:
        return None
    record.consumed_at = datetime.now()
    db.commit()
    return set_user_email(db, user, record.new_email)


def confirm_pending_email_change(db: Session, user: User) -> User | None:
    """站内兜底：直接确认该账号最新一条待确认换绑（未配置 SMTP 时使用）。

    与 auth 的「未配置邮件服务时在页面上给出验证链接」是同一取舍：本地 /
    测试环境没有邮件服务，靠这个入口把流程走完；配置了 SMTP 的部署上，
    调用方必须自己关掉这条路径（路由层判断 mailer.smtp_enabled()）。
    """
    record = latest_pending_email_change(db, user)
    if record is None:
        return None
    record.consumed_at = datetime.now()
    db.commit()
    return set_user_email(db, user, record.new_email)


def issue_phone_code(
    db: Session, user: User, phone: str, purpose: str = PHONE_PURPOSE_BIND
) -> str:
    """签发短信验证码（6 位数字），返回明文验证码。

    - 库中只存 SHA-256 哈希，明文只在本返回值与短信正文里出现；
    - 同一账号同类未消费的旧码一并作废，保证「同一时刻只有一个有效码」；
    - 冷却（两次发送间隔）由 ``phone_code_cooldown_remaining`` 判断，路由层负责。
    """
    if purpose not in PHONE_PURPOSES:
        raise ValueError("验证码用途无效")
    value, error = validate_phone(phone)
    if error:
        raise ValueError(error)
    now = datetime.now()
    for row in db.scalars(
        select(PhoneVerificationCode).where(
            PhoneVerificationCode.user_id == user.id,
            PhoneVerificationCode.consumed_at.is_(None),
        )
    ):
        row.consumed_at = now
    code = "".join(secrets.choice("0123456789") for _ in range(PHONE_CODE_DIGITS))
    db.add(
        PhoneVerificationCode(
            user_id=user.id,
            phone=value,
            purpose=purpose,
            code_hash=hash_token(f"{value}:{code}"),
            expires_at=now + timedelta(seconds=settings.sms_code_ttl_seconds),
            created_at=now,
        )
    )
    db.commit()
    return code


def phone_code_cooldown_remaining(db: Session, user: User) -> int:
    """距离下次可发送验证码还剩多少秒（0 表示可以立即发送）。"""
    created = db.scalar(
        select(func.max(PhoneVerificationCode.created_at)).where(
            PhoneVerificationCode.user_id == user.id
        )
    )
    if created is None:
        return 0
    elapsed = (datetime.now() - created).total_seconds()
    remaining = settings.sms_resend_cooldown_seconds - elapsed
    return max(0, int(remaining))


def pending_phone_code(db: Session, user: User) -> PhoneVerificationCode | None:
    """该账号当前「未消费且未过期」的验证码记录（页面据此显示「已发送至…」）。

    不含验证码明文——明文只在发送那一次出现，之后无法取回。
    """
    now = datetime.now()
    return db.scalar(
        select(PhoneVerificationCode)
        .where(
            PhoneVerificationCode.user_id == user.id,
            PhoneVerificationCode.consumed_at.is_(None),
            PhoneVerificationCode.expires_at >= now,
        )
        .order_by(PhoneVerificationCode.created_at.desc(), PhoneVerificationCode.id.desc())
    )


def discard_phone_code(db: Session, user: User) -> None:
    """放弃当前待验证的验证码（用户点「取消」时调用）。"""
    now = datetime.now()
    for row in db.scalars(
        select(PhoneVerificationCode).where(
            PhoneVerificationCode.user_id == user.id,
            PhoneVerificationCode.consumed_at.is_(None),
        )
    ):
        row.consumed_at = now
    db.commit()


def consume_phone_code(
    db: Session,
    user: User,
    phone: str,
    code: str,
    purpose: str = PHONE_PURPOSE_BIND,
) -> bool:
    """校验并消费验证码：号码 + 验证码 + 用途三者都要对上，成功返回 True。

    失败一律返回 False（不区分「码错」「码过期」「码已被用掉」），避免给
    攻击者提供「这个码存在只是不对」的信息。每次失败 attempts 加一，超过
    ``PHONE_CODE_MAX_ATTEMPTS`` 直接作废该码，必须重新发送。
    成功后由调用方决定是绑定还是解绑（见路由层），本函数只负责「证明号码归属」。
    """
    value, error = validate_phone(phone)
    if error:
        return False
    record = pending_phone_code(db, user)
    if record is None or record.phone != value or record.purpose != purpose:
        return False
    record.attempts += 1
    submitted = (code or "").strip()
    expected_hash = hash_token(f"{value}:{submitted}")
    if not submitted or record.code_hash != expected_hash:
        if record.attempts >= PHONE_CODE_MAX_ATTEMPTS:
            record.consumed_at = datetime.now()
        db.commit()
        return False
    record.consumed_at = datetime.now()
    db.commit()
    return True


# ---------- 注册邮箱验证码 ----------
# 注册流程在「建号之前」验证邮箱，所以验证码不属于任何账号：只按邮箱寻址，
# 与短信验证码（按 user_id 寻址）分开成表，避免给「还没有账号」的记录留空 user_id。

EMAIL_PURPOSE_REGISTER = "register"
EMAIL_PURPOSES = (EMAIL_PURPOSE_REGISTER,)


def _random_digits(count: int) -> str:
    """生成 count 位随机数字验证码（secrets，不用 random）。"""
    return "".join(secrets.choice("0123456789") for _ in range(count))


def issue_email_code(
    db: Session,
    email: str,
    purpose: str = EMAIL_PURPOSE_REGISTER,
    ip: str | None = None,
) -> str:
    """签发邮箱验证码，返回明文（唯一一次出现的地方）。

    - 库中只存 SHA-256 哈希，明文只在本返回值与邮件正文里出现；
    - 该邮箱同类未消费的旧码一并作废，保证「同一时刻只有一个有效码」；
    - 冷却与频率限制由路由层判断（``email_code_cooldown_remaining`` /
      ``email_code_send_blocked_reason``），本函数只负责签发。
    """
    if purpose not in EMAIL_PURPOSES:
        raise ValueError("验证码用途无效")
    address = normalize_email(email)
    if not address:
        raise ValueError("邮箱不能为空")
    now = datetime.now()
    for row in db.scalars(
        select(EmailVerificationCode).where(
            EmailVerificationCode.email == address,
            EmailVerificationCode.purpose == purpose,
            EmailVerificationCode.consumed_at.is_(None),
        )
    ):
        row.consumed_at = now
    code = _random_digits(settings.email_code_digits)
    db.add(
        EmailVerificationCode(
            email=address,
            purpose=purpose,
            code_hash=hash_token(f"{address}:{code}"),
            ip=(ip or "").strip() or None,
            expires_at=now + timedelta(seconds=settings.email_code_ttl_seconds),
            created_at=now,
        )
    )
    db.commit()
    return code


def email_code_cooldown_remaining(
    db: Session, email: str, purpose: str = EMAIL_PURPOSE_REGISTER
) -> int:
    """该邮箱距下次可发码还剩多少秒（0 = 可以立即发送）。"""
    address = normalize_email(email)
    if not address:
        return 0
    created = db.scalar(
        select(func.max(EmailVerificationCode.created_at)).where(
            EmailVerificationCode.email == address,
            EmailVerificationCode.purpose == purpose,
        )
    )
    if created is None:
        return 0
    remaining = settings.email_resend_cooldown_seconds - (
        datetime.now() - created
    ).total_seconds()
    return max(0, int(remaining))


def _count_email_codes_since(
    db: Session, since: datetime, *, email: str | None = None, ip: str | None = None
) -> int:
    """统计窗口内已签发的验证码条数（邮箱维度或 IP 维度）。"""
    stmt = select(func.count()).select_from(EmailVerificationCode).where(
        EmailVerificationCode.created_at >= since
    )
    if email:
        stmt = stmt.where(EmailVerificationCode.email == normalize_email(email))
    if ip:
        stmt = stmt.where(EmailVerificationCode.ip == ip)
    return db.scalar(stmt) or 0


def email_code_send_blocked_reason(
    db: Session, email: str, ip: str | None = None
) -> str:
    """发码频率限制：返回非空串表示本次应拒绝发送（串即给用户的原因）。"""
    now = datetime.now()
    address = normalize_email(email)
    if address and _count_email_codes_since(
        db,
        now - timedelta(seconds=settings.email_code_email_window_seconds),
        email=address,
    ) >= settings.email_code_max_per_email:
        return "该邮箱申请验证码过于频繁，请稍后再试"
    if ip and _count_email_codes_since(
        db,
        now - timedelta(seconds=settings.email_code_ip_window_seconds),
        ip=ip,
    ) >= settings.email_code_max_per_ip:
        return "当前网络申请验证码过于频繁，请稍后再试"
    return ""


def pending_email_code(
    db: Session, email: str, purpose: str = EMAIL_PURPOSE_REGISTER
) -> EmailVerificationCode | None:
    """该邮箱当前「未消费且未过期」的验证码记录（不含明文）。"""
    address = normalize_email(email)
    if not address:
        return None
    now = datetime.now()
    return db.scalar(
        select(EmailVerificationCode)
        .where(
            EmailVerificationCode.email == address,
            EmailVerificationCode.purpose == purpose,
            EmailVerificationCode.consumed_at.is_(None),
            EmailVerificationCode.expires_at >= now,
        )
        .order_by(
            EmailVerificationCode.created_at.desc(), EmailVerificationCode.id.desc()
        )
    )


def verify_email_code(
    db: Session, email: str, code: str, purpose: str = EMAIL_PURPOSE_REGISTER
) -> tuple[bool, str]:
    """校验**并消费**邮箱验证码，返回 ``(是否通过, 说明)``。

    - 通过：立即写 consumed_at（同一码不能再用第二次），说明为空串；
    - 失败：区分「没有有效验证码 / 验证码不正确 / 错误次数过多」，
      每次失败 attempts 加一，超过 ``email_code_max_attempts`` 直接作废该码。
    """
    address = normalize_email(email)
    if not address:
        return False, "邮箱不能为空"
    record = pending_email_code(db, address, purpose)
    if record is None:
        return False, "验证码不存在或已失效，请重新发送验证码"
    record.attempts += 1
    submitted = (code or "").strip()
    if not submitted or record.code_hash != hash_token(f"{address}:{submitted}"):
        if record.attempts >= settings.email_code_max_attempts:
            record.consumed_at = datetime.now()
            db.commit()
            return False, "验证码错误次数过多，请重新发送验证码"
        db.commit()
        return False, "验证码不正确"
    record.consumed_at = datetime.now()
    db.commit()
    return True, ""


def count_favorites(
    db: Session, user_id: int, content_type: str | None = None
) -> int:
    """收藏作品数（个人空间统计卡）；指定 content_type 时只数该分类。

    只数 favorited 行：取消过收藏但标注还在的作品不算在名单里。
    """
    # 内连接 contents，与列表/分类计数口径一致：作品被删后残留的关系行不算进名单。
    stmt = (
        select(func.count())
        .select_from(ContentFavorite)
        .join(Content, Content.id == ContentFavorite.content_id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.favorited.is_(True),
        )
    )
    if content_type is not None:
        stmt = stmt.where(Content.type == content_type)
    return db.scalar(stmt) or 0


def _get_favorite_row(
    db: Session, user_id: int, content_id: int
) -> ContentFavorite | None:
    """取用户与作品的关系行（不论是否仍在收藏名单里）。"""
    return db.scalar(
        select(ContentFavorite).where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.content_id == content_id,
        )
    )


def is_favorite(db: Session, user_id: int, content_id: int) -> bool:
    """是否已收藏该作品（详情页按钮状态）。"""
    return (
        db.scalar(
            select(ContentFavorite.id).where(
                ContentFavorite.user_id == user_id,
                ContentFavorite.content_id == content_id,
                ContentFavorite.favorited.is_(True),
            )
        )
        is not None
    )


def add_favorite(db: Session, user_id: int, content_id: int) -> bool:
    """收藏作品；已收藏时返回 False（幂等，不产生重复行）。

    取消过收藏但标注还在的作品直接复用原行：把 favorited 翻回 True，
    标注原样恢复可见。
    """
    row = _get_favorite_row(db, user_id, content_id)
    if row is None:
        db.add(
            ContentFavorite(user_id=user_id, content_id=content_id, favorited=True)
        )
        db.commit()
        return True
    if row.favorited:
        return False
    row.favorited = True
    db.commit()
    return True


def remove_favorite(db: Session, user_id: int, content_id: int) -> bool:
    """取消收藏；返回是否真的取消了（幂等）。

    **不动标注**：只把 favorited 置 False。收藏了但没看是名单里的常态，
    看过 / 想看是耐久事实，移出名单不该把它抹掉；行里两个字段都空了才删行。
    """
    row = _get_favorite_row(db, user_id, content_id)
    if row is None or not row.favorited:
        return False
    row.favorited = False
    if row.status is None:
        db.delete(row)
    db.commit()
    return True


def _like_pattern(keyword: str) -> str:
    """构造大小写不敏感的 LIKE 模式并转义 % _ \\，配合 .ilike(pattern, escape="\\\\") 使用。"""
    escaped = (
        keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


def clear_favorites(
    db: Session,
    user_id: int,
    content_type: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
) -> int:
    """清空收藏，返回取消收藏的条数；可同时限定分类、标注与搜索关键词范围。

    - content_type 非空：只清空该分类；
    - status 非空：只清空该标注（``unmarked`` 表示未标注）；与页面当前筛选一致，
      避免用户筛着「想看」点清空却把「看过」也一起清掉；
    - keyword 非空：只清空标题匹配关键词的收藏（与搜索框结果范围一致）；
    - 语义与单条取消一致：标注保留（只是不再出现在名单里），空壳行顺手删掉。
    """
    stmt = update(ContentFavorite).where(
        ContentFavorite.user_id == user_id,
        ContentFavorite.favorited.is_(True),
    )
    if content_type is not None:
        stmt = stmt.where(
            ContentFavorite.content_id.in_(
                select(Content.id).where(Content.type == content_type)
            )
        )
    if status == STATUS_FILTER_UNMARKED:
        stmt = stmt.where(ContentFavorite.status.is_(None))
    elif status is not None:
        stmt = stmt.where(ContentFavorite.status == status)
    if keyword and keyword.strip():
        stmt = stmt.where(
            ContentFavorite.content_id.in_(
                select(Content.id).where(
                    Content.title.ilike(_like_pattern(keyword.strip()), escape="\\")
                )
            )
        )
    result = db.execute(stmt.values(favorited=False))
    db.execute(
        sa_delete(ContentFavorite).where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.favorited.is_(False),
            ContentFavorite.status.is_(None),
        )
    )
    db.commit()
    return result.rowcount or 0


# 收藏/标注找回列表的排序取值（页面下拉与 crud 共用白名单）。
FAVORITE_SORT_VALUES = ("recent", "marked", "rating", "title")


def _favorite_order_by(sort: str):
    if sort == "rating":
        return (Content.rating.desc(), Content.id.desc())
    if sort == "title":
        return (Content.title.asc(), Content.id.asc())
    if sort == "marked":
        return (
            ContentFavorite.status_updated_at.desc(),
            ContentFavorite.created_at.desc(),
            Content.id.desc(),
        )
    return (ContentFavorite.created_at.desc(), Content.id.desc())


def list_favorites(
    db: Session,
    user_id: int,
    page: int = 1,
    page_size: int = 20,
    content_type: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
    sort: str = "recent",
) -> tuple[int, list[Content]]:
    """收藏作品分页：内连接 contents，作品已删则不展示。

    - content_type 非空时按内容类型筛选（追番 / 漫画 / 游戏 / 轻小说）；
    - status 非空时按标注筛选；传 ``STATUS_FILTER_UNMARKED`` 筛「未标注」；
    - keyword 非空时按标题模糊搜索（大小写不敏感，% 与 _ 按字面匹配）；
    - sort 取值见 FAVORITE_SORT_VALUES，未知值回退按收藏时间倒序。
    """
    base = (
        select(Content)
        .join(ContentFavorite, ContentFavorite.content_id == Content.id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.favorited.is_(True),
        )
    )
    if content_type is not None:
        base = base.where(Content.type == content_type)
    if status == STATUS_FILTER_UNMARKED:
        base = base.where(ContentFavorite.status.is_(None))
    elif status is not None:
        base = base.where(ContentFavorite.status == status)
    if keyword and keyword.strip():
        base = base.where(
            Content.title.ilike(_like_pattern(keyword.strip()), escape="\\")
        )
    total = (
        db.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    )
    items = list(
        db.scalars(
            base.order_by(*_favorite_order_by(sort))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return total, items


def count_marked_contents(db: Session, user_id: int) -> int:
    """有标注的作品总数（不论是否仍在收藏名单里），供「标注找回」视图计数。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ContentFavorite)
            .join(Content, Content.id == ContentFavorite.content_id)
            .where(
                ContentFavorite.user_id == user_id,
                ContentFavorite.status.is_not(None),
            )
        )
        or 0
    )


def list_marked_contents(
    db: Session,
    user_id: int,
    page: int = 1,
    page_size: int = 20,
    content_type: str | None = None,
    status: str | None = None,
    keyword: str | None = None,
    sort: str = "marked",
) -> tuple[int, list[Content]]:
    """列出有标注的作品（含已取消收藏但标注仍保留的），默认按标注时间倒序。

    解决「详情页显示已标注，但个人空间收藏列表只查 favorited=True 找不到」的断点；
    同样支持标题搜索与排序切换（recent/marked/rating/title）。
    """
    base = (
        select(Content)
        .join(ContentFavorite, ContentFavorite.content_id == Content.id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.status.is_not(None),
        )
    )
    if content_type is not None:
        base = base.where(Content.type == content_type)
    if status is not None:
        base = base.where(ContentFavorite.status == status)
    if keyword and keyword.strip():
        base = base.where(
            Content.title.ilike(_like_pattern(keyword.strip()), escape="\\")
        )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    order = _favorite_order_by(sort)
    if sort == "recent":
        order = (
            ContentFavorite.status_updated_at.desc(),
            ContentFavorite.created_at.desc(),
            Content.id.desc(),
        )
    items = list(
        db.scalars(
            base.order_by(*order)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return total, items


def get_favorited_content_ids(
    db: Session, user_id: int, content_ids: list[int]
) -> set[int]:
    """批量判断哪些作品当前仍在收藏名单里（标注找回视图展示「未在收藏夹」徽标用）。"""
    if not content_ids:
        return set()
    return set(
        db.scalars(
            select(ContentFavorite.content_id).where(
                ContentFavorite.user_id == user_id,
                ContentFavorite.favorited.is_(True),
                ContentFavorite.content_id.in_(content_ids),
            )
        )
    )


def _has_orphan_rows(
    db: Session, model, user_id: int, target_column, target_ids
) -> bool:
    """只读探测某关系表是否存在孤儿行（避免每次打开空间都做无谓的 DELETE 写事务）。"""
    return (
        db.scalar(
            select(model.id)
            .where(model.user_id == user_id, target_column.not_in(target_ids))
            .limit(1)
        )
        is not None
    )


def cleanup_orphan_user_relations(db: Session, user_id: int) -> dict[str, int]:
    """回收当前用户在已删除作品/资讯上残留的孤儿关系行（个人空间访问时惰性清理）。

    先做只读 EXISTS 探测：没有孤儿行时不执行 DELETE、不开启写事务（SQLite 单写者下
    避免每次打开个人空间都抢一次写锁）；确有孤儿时才清理。返回各表清理条数。
    """
    content_ids = select(Content.id)
    deleted_favs = 0
    if _has_orphan_rows(
        db, ContentFavorite, user_id, ContentFavorite.content_id, content_ids
    ):
        deleted_favs = db.execute(
            sa_delete(ContentFavorite).where(
                ContentFavorite.user_id == user_id,
                ContentFavorite.content_id.not_in(content_ids),
            )
        ).rowcount or 0
    deleted_history = 0
    if _has_orphan_rows(
        db, ContentViewHistory, user_id, ContentViewHistory.content_id, content_ids
    ):
        deleted_history = db.execute(
            sa_delete(ContentViewHistory).where(
                ContentViewHistory.user_id == user_id,
                ContentViewHistory.content_id.not_in(content_ids),
            )
        ).rowcount or 0
    article_ids = select(Article.id)
    deleted_article_favs = 0
    if _has_orphan_rows(
        db, ArticleFavorite, user_id, ArticleFavorite.article_id, article_ids
    ):
        deleted_article_favs = db.execute(
            sa_delete(ArticleFavorite).where(
                ArticleFavorite.user_id == user_id,
                ArticleFavorite.article_id.not_in(article_ids),
            )
        ).rowcount or 0
    # 评价的孤儿清理在 ugc 领域层（还要连带清评论/点赞/重算分数），局部导入避免循环依赖
    from app import ugc

    deleted_reviews = ugc.cleanup_orphan_reviews(db, user_id)
    if deleted_favs or deleted_history or deleted_article_favs:
        db.commit()
    return {
        "favorites": deleted_favs,
        "history": deleted_history,
        "article_favorites": deleted_article_favs,
        "reviews": deleted_reviews,
    }


def batch_set_content_status(
    db: Session, user_id: int, content_ids: list[int], status: str
) -> int:
    """批量写标注（自动加入收藏名单），单事务提交，返回处理条数；非法标注抛 ValueError。"""
    if status not in CONTENT_STATUS_LABELS:
        raise ValueError(f"不支持的标注：{status}")
    now = datetime.now()
    changed = 0
    for cid in dict.fromkeys(content_ids):
        row = _get_favorite_row(db, user_id, cid)
        if row is None:
            db.add(
                ContentFavorite(
                    user_id=user_id,
                    content_id=cid,
                    favorited=True,
                    status=status,
                    status_updated_at=now,
                )
            )
        else:
            row.status = status
            row.status_updated_at = now
            row.favorited = True
        changed += 1
    db.commit()
    return changed


def batch_clear_content_status(
    db: Session, user_id: int, content_ids: list[int]
) -> int:
    """批量清除标注（收藏关系保留；两字段都空的行删除），单事务提交，返回处理条数。"""
    changed = 0
    for cid in dict.fromkeys(content_ids):
        row = _get_favorite_row(db, user_id, cid)
        if row is None or row.status is None:
            continue
        row.status = None
        row.status_updated_at = None
        if not row.favorited:
            db.delete(row)
        changed += 1
    db.commit()
    return changed


def batch_remove_favorites(db: Session, user_id: int, content_ids: list[int]) -> int:
    """批量移出收藏夹（标注保留，与单条取消收藏语义一致），单事务提交，返回处理条数。"""
    changed = 0
    for cid in dict.fromkeys(content_ids):
        row = _get_favorite_row(db, user_id, cid)
        if row is None or not row.favorited:
            continue
        row.favorited = False
        if row.status is None:
            db.delete(row)
        changed += 1
    db.commit()
    return changed


def update_user_privacy(
    db: Session,
    account: "User",
    *,
    profile_public: bool,
    show_bio_public: bool,
    show_collections_public: bool,
    show_reviews_public: bool,
    message_policy: str | None = None,
    notify_reply: bool | None = None,
    notify_vote: bool | None = None,
) -> None:
    """保存公开主页与消息隐私开关；可选消息参数为 None 时保持原值（兼容旧调用）。"""
    account.profile_public = bool(profile_public)
    account.show_bio_public = bool(show_bio_public)
    account.show_collections_public = bool(show_collections_public)
    account.show_reviews_public = bool(show_reviews_public)
    if message_policy is not None:
        account.message_policy = message_policy
    if notify_reply is not None:
        account.notify_reply = bool(notify_reply)
    if notify_vote is not None:
        account.notify_vote = bool(notify_vote)
    db.commit()


# ---------- 资讯收藏（2026-10-24） ----------
# 与作品收藏（ContentFavorite）同一套写法，但独立成表：主体是 Article，
# 没有「标注」概念（作品收藏的 status 是看没看过，资讯不存在这个状态），
# 所以取消收藏就是删行，不存在「留空壳行」的分支。


def is_article_favorite(db: Session, user_id: int, article_id: int) -> bool:
    """是否已收藏该资讯（详情页按钮状态）。"""
    return (
        db.scalar(
            select(ArticleFavorite.id).where(
                ArticleFavorite.user_id == user_id,
                ArticleFavorite.article_id == article_id,
            )
        )
        is not None
    )


def add_article_favorite(db: Session, user_id: int, article_id: int) -> bool:
    """收藏资讯；已收藏时返回 False（幂等，不产生重复行）。"""
    if is_article_favorite(db, user_id, article_id):
        return False
    db.add(ArticleFavorite(user_id=user_id, article_id=article_id))
    db.commit()
    return True


def remove_article_favorite(db: Session, user_id: int, article_id: int) -> bool:
    """取消收藏；返回是否真的取消了（幂等）。"""
    result = db.execute(
        sa_delete(ArticleFavorite).where(
            ArticleFavorite.user_id == user_id,
            ArticleFavorite.article_id == article_id,
        )
    )
    db.commit()
    return bool(result.rowcount)


def clear_article_favorites(db: Session, user_id: int) -> int:
    """清空资讯收藏，返回清除条数。"""
    result = db.execute(
        sa_delete(ArticleFavorite).where(ArticleFavorite.user_id == user_id)
    )
    db.commit()
    return result.rowcount or 0


def count_article_favorites(db: Session, user_id: int) -> int:
    """资讯收藏总数（Tab 徽标）。

    **内连接 articles，与列表口径一致**：资讯被管理员删除后关系行仍保留，
    但列表里查不到——徽标若按关系行计数就会出现「显示 1 条、点进去是空的」。
    """
    return (
        db.scalar(
            select(func.count(ArticleFavorite.id))
            .select_from(ArticleFavorite)
            .join(Article, ArticleFavorite.article_id == Article.id)
            .where(ArticleFavorite.user_id == user_id)
        )
        or 0
    )


def list_article_favorites(
    db: Session, user_id: int, page: int = 1, page_size: int = 20
) -> tuple[int, list[Article]]:
    """收藏资讯分页（按收藏时间倒序）：内连接 articles，资讯已删则不展示。"""
    base = (
        select(Article)
        .join(ArticleFavorite, ArticleFavorite.article_id == Article.id)
        .where(ArticleFavorite.user_id == user_id)
    )
    total = (
        db.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    )
    items = list(
        db.scalars(
            base.order_by(
                ArticleFavorite.created_at.desc(),
                Article.id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return total, items


def favorite_type_counts(db: Session, user_id: int) -> dict[str, int]:
    """按内容类型统计收藏数，供个人空间分类筛选条展示各分类条数。

    只统计仍能在 contents 中找到、且仍在名单里的作品（与列表语义一致）。
    """
    rows = db.execute(
        select(Content.type, func.count())
        .select_from(ContentFavorite)
        .join(Content, Content.id == ContentFavorite.content_id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.favorited.is_(True),
        )
        .group_by(Content.type)
    ).all()
    return {content_type: count for content_type, count in rows}


def get_content_status(db: Session, user_id: int, content_id: int) -> str | None:
    """取用户对某作品的标注；未标注返回 None。

    不看 favorited：取消收藏后标注仍然有效（详情页照样显示已标注）。
    """
    return db.scalar(
        select(ContentFavorite.status).where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.content_id == content_id,
        )
    )


def get_content_statuses(
    db: Session, user_id: int, content_ids: list[int]
) -> dict[int, str]:
    """批量取多部作品的标注，供收藏列表展示徽标。"""
    if not content_ids:
        return {}
    rows = db.execute(
        select(ContentFavorite.content_id, ContentFavorite.status).where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.content_id.in_(content_ids),
            ContentFavorite.status.is_not(None),
        )
    ).all()
    return {content_id: status for content_id, status in rows}


def set_content_status(
    db: Session, user_id: int, content_id: int, status: str
) -> str:
    """写作品标注（看过 / 未看 / 想看），同一作品只保留一条，**并自动收藏**。

    没有关系行就建一行（favorited=True）；有行就更新标注并把 favorited 置回 True
    ——标注过的作品天然是名单成员。返回写入的标注值；非法值抛 ValueError。
    """
    if status not in CONTENT_STATUS_LABELS:
        raise ValueError(f"不支持的标注：{status}")
    row = _get_favorite_row(db, user_id, content_id)
    now = datetime.now()
    if row is None:
        db.add(
            ContentFavorite(
                user_id=user_id,
                content_id=content_id,
                favorited=True,
                status=status,
                status_updated_at=now,
            )
        )
    else:
        row.status = status
        row.status_updated_at = now
        row.favorited = True
    db.commit()
    return status


def clear_content_status(db: Session, user_id: int, content_id: int) -> bool:
    """清除标注：收藏不受影响，返回是否真的清掉了标注（幂等）。

    行里两个字段都空了（本来就没收藏）才删行，不留空壳。
    """
    row = _get_favorite_row(db, user_id, content_id)
    if row is None or row.status is None:
        return False
    row.status = None
    row.status_updated_at = None
    if not row.favorited:
        db.delete(row)
    db.commit()
    return True


def list_content_status(
    db: Session,
    user_id: int,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
) -> tuple[int, list[tuple[Content, str, datetime]]]:
    """有标注的作品分页（按标注时间倒序），供御宅成分检测等场景使用。

    返回 (总数, [(内容, 标注, 标注时间)])；不论是否仍在收藏名单里。
    """
    base = (
        select(Content, ContentFavorite.status, ContentFavorite.status_updated_at)
        .join(ContentFavorite, ContentFavorite.content_id == Content.id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.status.is_not(None),
        )
    )
    if status is not None:
        base = base.where(ContentFavorite.status == status)
    total = (
        db.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    )
    rows = db.execute(
        base.order_by(ContentFavorite.status_updated_at.desc(), Content.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return total, [(row[0], row[1], row[2]) for row in rows]


def list_user_taste_rows(
    db: Session, user_id: int
) -> list[tuple[Content, list[str], str | None, bool, datetime | None]]:
    """登录用户的口味原料：收藏 / 标注作品 + 题材标签（一次查询批量带出，无 N+1）。

    与个人空间同口径：「行存在即有关系」——favorited=True 或 status 非空都算
    （取消收藏但留标注的作品仍是口味证据）；作品已删（内连接落空）不计。
    返回 [(内容, 题材标签, 标注, 在收藏名单, 活动时间)]；活动时间取
    status_updated_at，没有标注时回落 created_at，供「近期口味」按新鲜度取样。
    """
    rows = db.execute(
        select(
            Content,
            ContentFavorite.status,
            ContentFavorite.favorited,
            ContentFavorite.status_updated_at,
            ContentFavorite.created_at,
        )
        .join(ContentFavorite, ContentFavorite.content_id == Content.id)
        .where(
            ContentFavorite.user_id == user_id,
            or_(
                ContentFavorite.favorited.is_(True),
                ContentFavorite.status.is_not(None),
            ),
        )
        .order_by(ContentFavorite.created_at.desc(), ContentFavorite.id.desc())
    ).all()
    if not rows:
        return []
    tags_map = list_content_tags_map(db, [row[0].id for row in rows])
    result: list[tuple[Content, list[str], str | None, bool, datetime | None]] = []
    for content, status, favorited, status_updated_at, created_at in rows:
        result.append(
            (
                content,
                tags_map.get(content.id, []),
                status,
                bool(favorited),
                status_updated_at or created_at,
            )
        )
    return result


def count_user_taste_rows(db: Session, user_id: int) -> tuple[int, int, int]:
    """口味原料的纯计数：(总条数, 收藏数, 标注数)。

    与 ``list_user_taste_rows`` 完全同口径（行存在即有关系：favorited 或 status
    非空；作品已删则内连接落空不计），但只做一次聚合查询。原本页面为了显示一个
    数字要付两份代价：先把整批 Content 实例化，再顺带跑一次 list_content_tags_map
    把标签批量拉出来——而标签在只取 len() 的场景里根本用不上（2026-10-28 改）。
    """
    row = db.execute(
        select(
            func.count(),
            func.sum(case((ContentFavorite.favorited.is_(True), 1), else_=0)),
            func.sum(case((ContentFavorite.status.is_not(None), 1), else_=0)),
        )
        .select_from(ContentFavorite)
        .join(Content, Content.id == ContentFavorite.content_id)
        .where(
            ContentFavorite.user_id == user_id,
            or_(
                ContentFavorite.favorited.is_(True),
                ContentFavorite.status.is_not(None),
            ),
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)


def count_content_status(
    db: Session, user_id: int, status: str | None = None
) -> int:
    """有标注的作品数（不论是否仍在收藏名单里）；指定 status 时只数该标注。"""
    stmt = (
        select(func.count())
        .select_from(ContentFavorite)
        .join(Content, Content.id == ContentFavorite.content_id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.status.is_not(None),
        )
    )
    if status is not None:
        stmt = stmt.where(ContentFavorite.status == status)
    return db.scalar(stmt) or 0


def content_status_counts(db: Session, user_id: int) -> dict[str, int]:
    """按标注值统计「收藏名单内」的条数（看过 / 未看 / 想看），供统计卡与筛选条。

    只数 favorited 行：取消收藏后标注虽然保留，但不在列表里，
    计数跟着列表走，避免数字对不上。
    """
    rows = db.execute(
        select(ContentFavorite.status, func.count())
        .select_from(ContentFavorite)
        .join(Content, Content.id == ContentFavorite.content_id)
        .where(
            ContentFavorite.user_id == user_id,
            ContentFavorite.favorited.is_(True),
            ContentFavorite.status.is_not(None),
        )
        .group_by(ContentFavorite.status)
    ).all()
    return {status: count for status, count in rows}


# ---------- 作品申请 ----------


def _normalize_content_fields(
    title: str,
    content_type: str,
    summary: str,
    *,
    year=None,
    media=None,
    episodes=None,
    source_material=None,
) -> tuple[dict | None, str | None]:
    """校验并规范化申请字段；返回 (规范化字段, 错误信息)。

    评分不走这个流程：contents.rating 是外部数据源（Bangumi 等）聚合出来的
    统计数据，只能由导入 / 补全链路写入，申请表单不接收用户自填评分，
    否则等于允许用户随手编一个分数并通过审核落进内容库。

    客观信息（年份 / 媒介 / 话数 / 原作载体）全部可选：留空返回 None，
    语义是「这条不改动原值」，因此只改简介的申请不会顺手把年份清空。
    """
    title = (title or "").strip()
    content_type = (content_type or "").strip().lower()
    summary = (summary or "").strip()
    if not title:
        return None, "标题不能为空"
    if len(title) > SUBMISSION_MAX_TITLE:
        return None, f"标题不能超过 {SUBMISSION_MAX_TITLE} 个字符"
    if content_type not in CONTENT_TYPES:
        return None, "类型不合法"
    if not summary:
        return None, "简介不能为空"
    if len(summary) > SUBMISSION_MAX_SUMMARY:
        return None, f"简介不能超过 {SUBMISSION_MAX_SUMMARY} 个字符"

    year_text = str(year or "").strip()
    year_value = None
    if year_text:
        if not year_text.isdigit():
            return None, "年份必须是数字"
        year_value = int(year_text)
        if not SUBMISSION_YEAR_MIN <= year_value <= SUBMISSION_YEAR_MAX:
            return None, f"年份需在 {SUBMISSION_YEAR_MIN} 到 {SUBMISSION_YEAR_MAX} 之间"

    episodes_text = str(episodes or "").strip()
    episodes_value = None
    if episodes_text:
        if not episodes_text.isdigit():
            return None, "话数必须是数字"
        episodes_value = int(episodes_text)
        if not 1 <= episodes_value <= SUBMISSION_EPISODES_MAX:
            return None, f"话数需在 1 到 {SUBMISSION_EPISODES_MAX} 之间"

    media_value = (str(media or "").strip() or None)
    if media_value and media_value not in SUBMISSION_MEDIA_CHOICES:
        return None, f"媒介只能是：{' / '.join(SUBMISSION_MEDIA_CHOICES)}"

    source_value = (str(source_material or "").strip() or None)
    if source_value and source_value not in SUBMISSION_SOURCE_MATERIAL_CHOICES:
        return None, f"原作载体只能是：{' / '.join(SUBMISSION_SOURCE_MATERIAL_CHOICES)}"

    return {
        "title": title,
        "content_type": content_type,
        "summary": summary,
        "year": year_value,
        "media": media_value,
        "episodes": episodes_value,
        "source_material": source_value,
    }, None


def find_content_by_title(db: Session, title: str) -> Content | None:
    """按标题精确查找作品（忽略大小写与首尾空白），供新增申请查重。

    用于拦住「库里明明有，用户又提一条新增」的重复条目——重复数据一旦
    通过审核就会分裂出两个详情页，事后合并比事前拦住麻烦得多。
    """
    keyword = (title or "").strip()
    if not keyword:
        return None
    return db.scalar(select(Content).where(func.lower(Content.title) == keyword.lower()))


def _normalize_submission_clear_fields(
    clear_fields, fields: dict, kind: str
) -> list[str]:
    """校验「显式清空」字段列表：只能清空四个客观字段，且不能同时填新值。"""
    if not clear_fields:
        return []
    names: list[str] = []
    for name in clear_fields:
        name = str(name)
        if name not in SUBMISSION_OPTIONAL_FIELDS:
            raise ValueError("不支持的清空字段")
        if name not in names:
            names.append(name)
    if kind != SUBMISSION_KIND_UPDATE:
        return []
    label_map = {sub: label for sub, _, label in SUBMISSION_DIFF_FIELDS}
    for name in names:
        if fields.get(name) is not None:
            raise ValueError(
                f"「{label_map[name]}」同时填写了新值并勾选了清空，请二选一"
            )
    return sorted(names)


def _normalize_submission_reason(reason) -> str | None:
    text = str(reason or "").strip()
    if len(text) > SUBMISSION_MAX_REASON:
        raise ValueError(f"修改理由不能超过 {SUBMISSION_MAX_REASON} 字")
    return text or None


def _normalize_submission_source_url(source_url) -> str | None:
    text = str(source_url or "").strip()
    if not text:
        return None
    if len(text) > SUBMISSION_MAX_SOURCE_URL or any(ch.isspace() for ch in text):
        raise ValueError("参考来源链接格式不正确或过长（不超过 500 字）")
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("参考来源链接必须是 http:// 或 https:// 开头的有效网址")
    return text


def _normalize_submission_tags(tags) -> list[str]:
    """把用户输入的标签建议（字符串或列表）规范化并限个数。"""
    if tags is None:
        return []
    if isinstance(tags, str):
        text = tags.strip()
        if len(text) > SUBMISSION_MAX_TAG_INPUT:
            raise ValueError(f"标签建议内容过长（不超过 {SUBMISSION_MAX_TAG_INPUT} 字）")
        raw_items = re.split(r"[,，、;；\s]+", text) if text else []
    else:
        raw_items = [str(item).strip() for item in tags]
    raw_items = [item for item in raw_items if item]
    for item in raw_items:
        if len(item) > TAG_NAME_MAX_LENGTH:
            raise ValueError(
                f"标签「{item[:15]}…」过长，单个标签不能超过 {TAG_NAME_MAX_LENGTH} 字"
            )
    names = normalize_tag_names(raw_items)
    if len(names) > SUBMISSION_TAG_MAX_COUNT:
        raise ValueError(f"标签建议最多 {SUBMISSION_TAG_MAX_COUNT} 个")
    return names


def _submission_signature(
    kind: str, content_id: int | None, fields: dict, clear_list: list[str], tag_names: list[str]
) -> tuple:
    """判重签名：两次申请的内容含义是否完全一致（不看封面文件名）。"""
    return (
        kind,
        content_id,
        fields["title"],
        fields["content_type"],
        fields["summary"],
        fields["year"],
        fields["media"],
        fields["episodes"],
        fields["source_material"],
        tuple(clear_list),
        tuple(tag_names),
    )


def _enforce_submission_limits(
    db: Session, user_id: int, kind: str, fields: dict,
    clear_list: list[str], tag_names: list[str], target_id: int | None,
) -> None:
    """投稿防刷与防重：每小时频率、待审积压、完全相同的重复单、同名待审新增。"""
    now = datetime.now()
    window_start = now - timedelta(seconds=SUBMISSION_RATE_WINDOW_SECONDS)
    recent = db.scalar(
        select(func.count())
        .select_from(ContentSubmission)
        .where(
            ContentSubmission.user_id == user_id,
            ContentSubmission.created_at >= window_start,
        )
    ) or 0
    if recent >= SUBMISSION_RATE_LIMIT:
        raise ValueError(
            f"提交太频繁：每小时最多提交 {SUBMISSION_RATE_LIMIT} 条作品申请，请稍后再试"
        )
    pending_count = count_content_submissions(
        db, user_id=user_id, status=SUBMISSION_STATUS_PENDING
    )
    if pending_count >= SUBMISSION_MAX_PENDING_PER_USER:
        raise ValueError(
            f"你已有 {pending_count} 条待审核申请（上限 {SUBMISSION_MAX_PENDING_PER_USER} 条），"
            "请等审核处理后再提交，或在「我的作品申请」撤回不再需要的申请"
        )

    sig = _submission_signature(kind, target_id, fields, clear_list, tag_names)
    my_pending = list(
        db.scalars(
            select(ContentSubmission)
            .where(
                ContentSubmission.user_id == user_id,
                ContentSubmission.status == SUBMISSION_STATUS_PENDING,
            )
            .order_by(ContentSubmission.id.desc())
            .limit(SUBMISSION_MAX_PENDING_PER_USER + 5)
        )
    )
    for old in my_pending:
        old_fields = {
            "title": old.title,
            "content_type": old.content_type,
            "summary": old.summary,
            "year": old.year,
            "media": old.media,
            "episodes": old.episodes,
            "source_material": old.source_material,
        }
        old_sig = _submission_signature(
            old.kind, old.content_id, old_fields,
            sorted(old.clear_fields or []), list(old.tags or []),
        )
        if old_sig == sig:
            raise ValueError(
                f"你已提交过一条内容完全相同的待审核申请（#{old.id}），"
                "请直接在「我的作品申请」查看进度，不要重复提交"
            )

    if kind == SUBMISSION_KIND_CREATE:
        pending_dup = db.scalar(
            select(ContentSubmission).where(
                ContentSubmission.kind == SUBMISSION_KIND_CREATE,
                ContentSubmission.status == SUBMISSION_STATUS_PENDING,
                func.lower(ContentSubmission.title) == fields["title"].lower(),
            )
        )
        if pending_dup is not None:
            raise ValueError(
                f"已有人提交了同名作品的新增申请（#{pending_dup.id}），正在审核中，"
                "请勿重复提交"
            )


def submit_content(
    db: Session,
    user_id: int,
    kind: str,
    title: str,
    content_type: str,
    summary: str,
    content_id: int | None = None,
    *,
    year=None,
    media=None,
    episodes=None,
    source_material=None,
    clear_fields=None,
    reason=None,
    source_url=None,
    tags=None,
    cover_image_url: str | None = None,
    enforce_limits: bool = True,
) -> ContentSubmission:
    """创建一条待审核的申请（新增 / 修改），返回申请对象。

    除基础字段与客观信息外，还支持：
    - clear_fields：修改申请里显式清空（设为未指定）的客观字段名；
    - reason / source_url / tags / cover_image_url：修改理由、参考来源、标签建议、封面提案；
    - enforce_limits：投稿频率 / 积压 / 重复单拦截（默认开启，测试或内部直调可关）。

    评分不在申请范围内：row.rating 只存「提交时目标作品的当前评分」快照。
    base_snapshot 记录提交时目标作品的字段基线，审核通过时据此只应用用户改过的字段。
    """
    if kind not in SUBMISSION_KINDS:
        raise ValueError("申请类型不合法")
    fields, error = _normalize_content_fields(
        title,
        content_type,
        summary,
        year=year,
        media=media,
        episodes=episodes,
        source_material=source_material,
    )
    if error:
        raise ValueError(error)
    reason_value = _normalize_submission_reason(reason)
    source_value = _normalize_submission_source_url(source_url)
    tag_names = _normalize_submission_tags(tags)

    target_id = None
    rating_snapshot = 0.0
    base_snapshot = None
    clear_list = _normalize_submission_clear_fields(clear_fields, fields, kind)
    if kind == SUBMISSION_KIND_UPDATE:
        if content_id is None:
            raise ValueError("缺少要修改的作品")
        target = get_content(db, content_id)
        if target is None:
            raise ValueError("要修改的作品不存在")
        target_id = target.id
        rating_snapshot = float(target.rating or 0)
        base_snapshot = submission_baseline(target)
        if fields["title"] != target.title:
            dup = find_content_by_title(db, fields["title"])
            if dup is not None and dup.id != target.id:
                raise ValueError(
                    f"作品库已有同名作品「{dup.title}」（#{dup.id}）；"
                    f"若你想修改的是那部作品，请到 /contents/{dup.id} 页申请"
                )
    else:
        duplicate = find_content_by_title(db, fields["title"])
        if duplicate is not None:
            raise ValueError(
                f"作品库已有同名作品「{duplicate.title}」，"
                f"请直接到该作品页申请修改（/contents/{duplicate.id}/edit）"
            )
        clear_list = []

    if enforce_limits:
        _enforce_submission_limits(
            db, user_id, kind, fields, clear_list, tag_names, target_id
        )

    row = ContentSubmission(
        user_id=user_id,
        kind=kind,
        content_id=target_id,
        status=SUBMISSION_STATUS_PENDING,
        rating=rating_snapshot,
        base_snapshot=base_snapshot,
        clear_fields=clear_list or None,
        reason=reason_value,
        source_url=source_value,
        tags=tag_names or None,
        cover_image_url=cover_image_url or None,
        **fields,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def get_usernames_by_ids(db: Session, user_ids: list[int]) -> dict[int, str]:
    """批量取账号名，供审核页显示「谁提的」而不是「用户 #3」。"""
    ids = [int(uid) for uid in user_ids if uid]
    if not ids:
        return {}
    rows = db.execute(
        select(User.id, User.username).where(User.id.in_(ids))
    ).all()
    return {row[0]: row[1] for row in rows}


# 修改申请的新旧对比字段：(申请列名, 作品列名, 展示名)。
# 评分不参与对比：它由外部数据源维护，申请流程不产生变化。
SUBMISSION_DIFF_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("title", "title", "标题"),
    ("content_type", "type", "类型"),
    ("summary", "summary", "简介"),
    ("year", "year", "年份"),
    ("media", "media", "媒介"),
    ("episodes", "episodes", "话数"),
    ("source_material", "source_material", "原作载体"),
)

# 这四个留空表示「不改动原值」，与必填的四项区别对待。
SUBMISSION_OPTIONAL_FIELDS = ("year", "media", "episodes", "source_material")

# 对比里长文本的截断长度：审核页是列表，简介全文铺开会把整行撑爆。
SUBMISSION_DIFF_TEXT_LIMIT = 80


def _diff_text(value, limit: int = SUBMISSION_DIFF_TEXT_LIMIT) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


SUBMISSION_COLUMN_MAP: dict[str, str] = {
    sub_col: content_col for sub_col, content_col, _ in SUBMISSION_DIFF_FIELDS
}


def submission_baseline(content: Content) -> dict:
    """从作品取字段基线快照（键用申请列名，如 content_type）。"""
    return {
        sub_col: getattr(content, content_col)
        for sub_col, content_col, _ in SUBMISSION_DIFF_FIELDS
    }


def submission_proposed_changes(
    row: ContentSubmission, current: Content | None = None
) -> dict:
    """这条申请实际想修改的字段及目标值（键为申请列名）。

    核心原则：用户没改过的字段绝不进变更集，避免全字段快照覆盖回滚别人的修改。
    - 有 base_snapshot 的新申请：只收「提案值 != 基线值」的字段与显式清空字段；
    - 无 base_snapshot 的历史申请：有 current 就按「提案值 != 线上当前值」取差集，
      没有 current 才退化为「必填 + 非空客观字段」。
    """
    clears = {name for name in (row.clear_fields or []) if name in SUBMISSION_OPTIONAL_FIELDS}
    base = row.base_snapshot if isinstance(row.base_snapshot, dict) else None
    changes: dict = {}
    for sub_col, content_col, _ in SUBMISSION_DIFF_FIELDS:
        value = getattr(row, sub_col)
        if sub_col in SUBMISSION_OPTIONAL_FIELDS:
            if sub_col in clears:
                # 原值本来就是 None 时无需再清空一次。
                base_val = base.get(sub_col) if base is not None else (
                    getattr(current, content_col) if current is not None else None
                )
                if base_val is not None:
                    changes[sub_col] = None
                continue
            if value is None:
                continue
        if base is not None:
            if sub_col not in base or value != base[sub_col]:
                changes[sub_col] = value
            continue
        if current is not None and value == getattr(current, content_col):
            continue
        changes[sub_col] = value
    return changes


def submission_conflicts(
    row: ContentSubmission, content: Content | None
) -> list[str]:
    """返回存在并发修改冲突的字段（申请列名列表）。

    冲突定义：字段在用户的提案变更集里，但线上当前值既不等于提交时的基线值、
    也不等于提案值——即用户提交后，又有别人改过同一个字段。
    """
    if (
        row.kind != SUBMISSION_KIND_UPDATE
        or not isinstance(row.base_snapshot, dict)
        or content is None
    ):
        return []
    changes = submission_proposed_changes(row, content)
    conflicts: list[str] = []
    for sub_col, new_value in changes.items():
        live_value = getattr(content, SUBMISSION_COLUMN_MAP[sub_col])
        base_value = row.base_snapshot.get(sub_col)
        if live_value != base_value and live_value != new_value:
            conflicts.append(sub_col)
    return conflicts


def submission_diff(
    row: ContentSubmission,
    content: Content | None,
    *,
    type_labels: dict | None = None,
) -> list[dict]:
    """修改申请的新旧对比，返回含完整值与截断展示值的字典列表。

    返回项字段：
    - field / label：申请列名与中文名；
    - old / new：当前线上值与提案值的展示文本（简介截断到 80 字，仅用于列表排版）；
    - old_full / new_full / base_text：未截断的完整文本（详情页展示用）；
    - user_changed：用户是否提出改这一项（不在变更集里即「保持不变」，kept=True）；
    - changed：应用提案后是否会改变线上当前值；**先用原始值比较再截断**，
      避免简介第 80 字以后的不同被误判成「没有改动」；
    - conflict：该项是否与提交后他人的修改冲突。
    """
    labels = type_labels or {}
    changes = submission_proposed_changes(row, content)
    conflicts = set(submission_conflicts(row, content))
    result: list[dict] = []
    for sub_col, content_col, label in SUBMISSION_DIFF_FIELDS:
        user_changed = sub_col in changes
        base_map = row.base_snapshot if isinstance(row.base_snapshot, dict) else {}
        base_value = base_map.get(sub_col, getattr(content, content_col) if content is not None else None)
        if content is not None:
            live_value = getattr(content, content_col)
        else:
            # 目标已删除时，拿基线值充作参照，仍能看到用户当时想改成什么。
            live_value = base_value
        proposed_value = changes[sub_col] if user_changed else (
            base_value if content is None else live_value
        )

        def fmt(val, _col=sub_col):
            if _col == "content_type":
                return (labels.get(val, val) if val else "") or ""
            return "" if val is None else str(val)

        old_full = fmt(live_value)
        new_full = fmt(proposed_value) if user_changed else old_full
        base_text = fmt(base_value)
        old_text = _diff_text(old_full)
        new_text = _diff_text(new_full)
        result.append(
            {
                "field": sub_col,
                "label": label,
                "old": old_text,
                "new": new_text,
                "old_full": old_full,
                "new_full": new_full,
                "base": base_text,
                "changed": bool(user_changed and proposed_value != live_value),
                "user_changed": user_changed,
                "kept": not user_changed,
                "conflict": sub_col in conflicts,
            }
        )
    return result


def get_content_submission(
    db: Session, submission_id: int
) -> ContentSubmission | None:
    """按主键取作品申请，不存在返回 None。"""
    return db.get(ContentSubmission, submission_id)


def next_pending_submission_id(db: Session) -> int | None:
    """取队列里最早提交的一条待审核申请 id（审核页处理完后自动跳下一条用）。"""
    return db.scalar(
        select(ContentSubmission.id)
        .where(ContentSubmission.status == SUBMISSION_STATUS_PENDING)
        .order_by(ContentSubmission.created_at, ContentSubmission.id)
        .limit(1)
    )


def list_content_submissions(
    db: Session,
    *,
    user_id: int | None = None,
    status: str | None = None,
    content_id: int | None = None,
    kind: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[ContentSubmission]]:
    """作品申请分页（按提交时间倒序）；可按提交人、状态、目标作品与类型筛选。"""
    base = select(ContentSubmission)
    if user_id is not None:
        base = base.where(ContentSubmission.user_id == user_id)
    if status is not None:
        base = base.where(ContentSubmission.status == status)
    if content_id is not None:
        base = base.where(ContentSubmission.content_id == content_id)
    if kind is not None:
        base = base.where(ContentSubmission.kind == kind)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    items = list(
        db.scalars(
            base.order_by(
                ContentSubmission.created_at.desc(),
                ContentSubmission.id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return total, items


def count_content_submissions(
    db: Session,
    *,
    user_id: int | None = None,
    status: str | None = None,
    kind: str | None = None,
) -> int:
    """作品申请条数；可按提交人、状态与类型筛选。"""
    stmt = select(func.count()).select_from(ContentSubmission)
    if user_id is not None:
        stmt = stmt.where(ContentSubmission.user_id == user_id)
    if status is not None:
        stmt = stmt.where(ContentSubmission.status == status)
    if kind is not None:
        stmt = stmt.where(ContentSubmission.kind == kind)
    return db.scalar(stmt) or 0


def withdraw_content_submission(
    db: Session, submission_id: int, user_id: int
) -> tuple[ContentSubmission | None, str | None]:
    """提交人撤回自己的待审核申请；成功后清理暂存封面文件。"""
    from app import media  # 函数内 import：数据层不依赖媒体模块初始化顺序

    row = get_content_submission(db, submission_id)
    if row is None or row.user_id != user_id:
        return None, "申请不存在"
    if row.status != SUBMISSION_STATUS_PENDING:
        return row, "只有待审核的申请可以撤回"

    staged_cover = row.cover_image_url
    result = db.execute(
        update(ContentSubmission)
        .where(
            ContentSubmission.id == submission_id,
            ContentSubmission.user_id == user_id,
            ContentSubmission.status == SUBMISSION_STATUS_PENDING,
        )
        .values(status=SUBMISSION_STATUS_WITHDRAWN, cover_image_url=None)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        db.expire(row)
        return get_content_submission(db, submission_id), "该申请状态已变化，无法撤回"
    db.commit()
    if staged_cover:
        media.remove_cover_file(staged_cover)
    db.refresh(row)
    return row, None


def count_unread_reviewed_submissions(db: Session, user_id: int) -> int:
    """提交人尚未查看结果的已审结（通过 / 驳回）申请条数。"""
    return db.scalar(
        select(func.count())
        .select_from(ContentSubmission)
        .where(
            ContentSubmission.user_id == user_id,
            ContentSubmission.status.in_(
                (SUBMISSION_STATUS_APPROVED, SUBMISSION_STATUS_REJECTED)
            ),
            ContentSubmission.user_read_at.is_(None),
        )
    ) or 0


def mark_reviewed_submissions_read(
    db: Session, user_id: int, submission_ids: list[int] | None = None
) -> None:
    """把当前展示的已审结申请标为已读（只标用户在本页真正看到的行）。"""
    stmt = (
        update(ContentSubmission)
        .where(
            ContentSubmission.user_id == user_id,
            ContentSubmission.status.in_(
                (SUBMISSION_STATUS_APPROVED, SUBMISSION_STATUS_REJECTED)
            ),
            ContentSubmission.user_read_at.is_(None),
        )
        .values(user_read_at=datetime.now())
        .execution_options(synchronize_session=False)
    )
    if submission_ids is not None:
        if not submission_ids:
            return
        stmt = stmt.where(ContentSubmission.id.in_(submission_ids))
    db.execute(stmt)
    db.commit()


def admin_update_content_direct(
    db: Session,
    content: Content,
    *,
    title: str,
    content_type: str,
    summary: str,
    year=None,
    media=None,
    episodes=None,
    source_material=None,
    tags: list[str] | None = None,
    actor_id: int,
    reason: str = "",
) -> tuple[ContentSubmission | None, str | None]:
    """后台直接编辑作品并立即生效（staff 专用，免走提案待审队列）。

    落地口径与 decide_content_submission 对齐：
    - 字段格式复用 _normalize_content_fields；评分不允许手填（外部数据源统计口径）。
    - 编辑表单预填当前值，四个客观字段留空即「清空为未指定」（落 NULL），
      并全部记入 content.manual_fields，防止 Bangumi 补全重跑把人工修正/清空冲掉。
    - 同时落一条 status='approved' 的 ContentSubmission 备查（存 base_snapshot 与实际终值），
      但**不经过 submit_content**：不占提交人每小时防刷配额、不产生 pending 待审计数；
      user_read_at 直接置为当前时间，避免操作人个人空间冒出「未读审核结果」提示。
    """
    values, error = _normalize_content_fields(
        title,
        content_type,
        summary,
        year=year,
        media=media,
        episodes=episodes,
        source_material=source_material,
    )
    if error:
        return None, error
    duplicate = find_content_by_title(db, values["title"])
    if duplicate is not None and duplicate.id != content.id:
        return None, (
            f"标题与库中另一部作品「{duplicate.title}」（#{duplicate.id}）同名，未保存"
        )
    try:
        norm_reason = _normalize_submission_reason(reason)
    except ValueError as exc:
        return None, str(exc)
    norm_tags = normalize_tag_names(tags or [])[:MAX_CONTENT_TAGS]

    before = submission_baseline(content)
    now = datetime.now()

    content.title = values["title"]
    content.type = values["content_type"]
    content.summary = values["summary"]
    manual = list(content.manual_fields or [])
    for col in SUBMISSION_META_MANUAL_FIELDS:
        setattr(content, col, values[col])
        if col not in manual:
            manual.append(col)
    content.manual_fields = sorted(manual)
    cleared = [col for col in SUBMISSION_META_MANUAL_FIELDS if values[col] is None]

    row = ContentSubmission(
        user_id=actor_id,
        kind="update",
        content_id=content.id,
        title=content.title,
        content_type=content.type,
        summary=content.summary,
        rating=content.rating or 0.0,
        year=content.year,
        media=content.media,
        episodes=content.episodes,
        source_material=content.source_material,
        status="approved",
        reviewer_id=actor_id,
        reviewed_at=now,
        review_note="后台直接修改（免审生效）",
        applied_content_id=content.id,
        base_snapshot=before,
        clear_fields=cleared,
        reason=norm_reason or "后台直接编辑",
        tags=norm_tags,
        user_read_at=now,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    if tags is not None:
        replace_content_tags(db, content.id, norm_tags)
    db.refresh(content)
    return row, None


def decide_content_submission(
    db: Session,
    submission_id: int,
    *,
    approve: bool,
    reviewer_id: int,
    note: str = "",
    field_choices: dict[str, str] | None = None,
    allow_conflicts: bool = False,
    apply_cover: bool = True,
    tag_mode: str = "merge",
) -> tuple[ContentSubmission | None, str | None]:
    """审核作品申请：approve=True 按变更集写入 / 更新 contents，False 驳回。

    保证：
    - 原子占位 + 单事务提交：先执行 ``UPDATE ... WHERE status='pending'`` 抢占处理权，
      后续所有校验与内容写入在同一事务里；任何失败 ``rollback`` 后申请仍是 pending，
      既不会「占坑失败卡住单子」，也不会并发重复写库；
    - 修改申请只应用变更集（submission_proposed_changes），不改的字段保持线上现值；
    - 冲突保护：存在并发冲突且未显式传 allow_conflicts=True 时拒绝直接通过，
      引导管理员到详情页逐项选择保留「线上当前值」还是「提案值」；
    - 通过前二次查重：create 撞已有同名作品、update 改名撞其他作品同名都拒绝落库；
    - 客观字段经提案写入后计入 content.manual_fields，防 Bangumi TTL 重跑覆盖；
    - 驳回时清理暂存封面文件；审核说明重置 user_read_at 让提交人收到未读提示。
    """
    from app import media  # 函数内 import，避免数据层顶层循环依赖

    note_text = (note or "").strip()
    if len(note_text) > SUBMISSION_MAX_NOTE:
        return None, f"审核说明不能超过 {SUBMISSION_MAX_NOTE} 字"
    if tag_mode not in ("merge", "replace", "skip"):
        tag_mode = "merge"

    row = get_content_submission(db, submission_id)
    if row is None:
        return None, "申请不存在"
    if row.status != SUBMISSION_STATUS_PENDING:
        return row, "该申请已处理"

    new_status = (
        SUBMISSION_STATUS_APPROVED if approve else SUBMISSION_STATUS_REJECTED
    )
    staged_cover = row.cover_image_url
    result = db.execute(
        update(ContentSubmission)
        .where(
            ContentSubmission.id == submission_id,
            ContentSubmission.status == SUBMISSION_STATUS_PENDING,
        )
        .values(
            status=new_status,
            reviewer_id=reviewer_id or None,
            reviewed_at=datetime.now(),
            review_note=note_text or None,
            user_read_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        db.expire(row)
        return get_content_submission(db, submission_id), "该申请已处理"

    db.expire(row)
    row = get_content_submission(db, submission_id)
    replaced_cover: str | None = None
    final_tags: list[str] | None = None

    if not approve:
        row.cover_image_url = None
        from app import messaging

        messaging.notify_submission_decided(db, row, approve=False, note=note_text)
        db.commit()
        if staged_cover:
            media.remove_cover_file(staged_cover)
        db.refresh(row)
        return row, None

    choices = field_choices or {}
    if row.kind == SUBMISSION_KIND_CREATE:
        duplicate = find_content_by_title(db, row.title)
        if duplicate is not None:
            db.rollback()
            return (
                get_content_submission(db, submission_id),
                f"作品库已存在同名作品「{duplicate.title}」（#{duplicate.id}），不能重复入库；"
                "可将本条驳回并引导用户到已有作品页申请修改",
            )
        # 用户新增单里明确填了的客观字段也属人工维护，纳入 Bangumi 同步保护；
        # 留空的字段不标，留给 Bangumi 补全填充。
        create_manual = sorted(
            f for f in SUBMISSION_META_MANUAL_FIELDS if getattr(row, f) is not None
        )
        content = Content(
            title=row.title,
            type=row.content_type,
            summary=row.summary,
            rating=0.0,
            year=row.year,
            media=row.media,
            episodes=row.episodes,
            source_material=row.source_material,
            image_url=row.cover_image_url if apply_cover else None,
            manual_fields=create_manual or None,
        )
        if row.tags and tag_mode != "skip":
            final_tags = list(row.tags)
        db.add(content)
        db.flush()
        row.applied_content_id = content.id
    else:
        content = (
            get_content(db, row.content_id) if row.content_id is not None else None
        )
        if content is None:
            db.rollback()
            return (
                get_content_submission(db, submission_id),
                "目标作品已不存在，无法通过（可改为驳回）",
            )
        changes = submission_proposed_changes(row, content)
        conflicts = submission_conflicts(row, content)
        if conflicts and not allow_conflicts:
            db.rollback()
            return (
                get_content_submission(db, submission_id),
                f"该申请与审核期间的最新修改存在 {len(conflicts)} 处字段冲突，"
                "请打开申请详情页逐项确认后再通过",
            )
        if "title" in changes:
            duplicate = find_content_by_title(db, str(changes["title"]))
            if duplicate is not None and duplicate.id != content.id:
                db.rollback()
                return (
                    get_content_submission(db, submission_id),
                    f"修改后的标题与库中另一部作品「{duplicate.title}」（#{duplicate.id}）"
                    "同名，请先驳回或要求修改标题",
                )
        for sub_col, content_col, _ in SUBMISSION_DIFF_FIELDS:
            if sub_col not in changes:
                continue
            # 冲突项若管理员选了「保留当前值」，就跳过不覆盖。
            if sub_col in conflicts and choices.get(sub_col) == SUBMISSION_CHOICE_CURRENT:
                continue
            setattr(content, content_col, changes[sub_col])
        # 客观信息写入成功后加进人工保护名单（被跳过的不加）。
        manual = list(content.manual_fields or [])
        for sub_col in SUBMISSION_META_MANUAL_FIELDS:
            if sub_col in changes and not (
                sub_col in conflicts
                and choices.get(sub_col) == SUBMISSION_CHOICE_CURRENT
            ):
                if sub_col not in manual:
                    manual.append(sub_col)
        if manual != list(content.manual_fields or []):
            content.manual_fields = sorted(manual)

        if row.cover_image_url and apply_cover:
            if content.image_url != row.cover_image_url:
                replaced_cover = content.image_url
            content.image_url = row.cover_image_url

        if row.tags and tag_mode != "skip":
            if tag_mode == "replace":
                final_tags = list(row.tags)
            else:
                existing_tags = list_content_tags(db, content.id)
                final_tags = normalize_tag_names(
                    list(existing_tags) + list(row.tags)
                )[:MAX_CONTENT_TAGS]
        row.applied_content_id = content.id

    # 把提案快照列在内存里也同步好，保证 db.refresh 后对象一致。
    row.status = new_status
    from app import messaging

    messaging.notify_submission_decided(db, row, approve=True, note=note_text)
    db.commit()
    if final_tags is not None:
        replace_content_tags(db, row.applied_content_id, final_tags)
    if replaced_cover:
        media.remove_cover_file(replaced_cover)
    db.refresh(row)
    return row, None


def parse_bangumi_subject_id(raw) -> int | None:
    """从纯数字或 Bangumi 链接（bgm.tv/subject/123）解析条目 ID，失败返回 None。"""
    text = str(raw or "").strip()
    if text.isdigit():
        value = int(text)
        return value if value > 0 else None
    match = re.search(r"(?:bgm\.tv|bangumi\.tv)/subject/(\d+)", text)
    if match:
        value = int(match.group(1))
        return value if value > 0 else None
    return None


def bind_content_bangumi(
    db: Session,
    content_id: int,
    bangumi_input,
    *,
    fetcher=None,
) -> tuple[Content | None, str | None]:
    """给作品绑定 Bangumi 条目并拉取评分、元数据、封面与题材标签。

    供审核通过后给「用户新增但还没有 Bangumi 来源的作品」补全外部资料。
    - bangumi_input 支持纯数字 ID 或 https://bgm.tv/subject/<id> 链接；
    - fetcher 可注入（签名同 bangumi_meta.fetch_subject_meta），测试不联网；
    - 已绑定其他 Bangumi ID 的作品拒绝改绑；本作品的 manual_fields 人工修正字段
      在同步时依然受保护，不会被源站值覆盖。
    """
    from app import bangumi_meta, media  # 函数内 import，避免循环导入
    from scripts.import_bangumi import extract_cover_url, extract_tags

    bid = parse_bangumi_subject_id(bangumi_input)
    if bid is None:
        return None, "请输入有效的 Bangumi 条目 ID 或链接（如 12345 或 https://bgm.tv/subject/12345）"
    content = get_content(db, content_id)
    if content is None:
        return None, "作品不存在"
    if content.bangumi_id is not None and content.bangumi_id != bid:
        return (
            content,
            f"该作品已绑定 Bangumi #{content.bangumi_id}，不能改绑其他条目",
        )
    existing = db.scalar(
        select(Content).where(Content.bangumi_id == bid, Content.id != content.id)
    )
    if existing is not None:
        return (
            content,
            f"Bangumi #{bid} 已绑定在作品「{existing.title}」（#{existing.id}）上，不能重复绑定",
        )

    load = fetcher or bangumi_meta.fetch_subject_meta
    try:
        raw = load(bid)
    except Exception as exc:
        return content, f"从 Bangumi 拉取数据失败：{exc}"
    subject = (raw or {}).get("subject") or {}
    if not isinstance(subject, dict) or not subject:
        return content, "Bangumi 返回的条目数据为空"

    content.bangumi_id = bid
    content.source_url = f"https://bgm.tv/subject/{bid}"
    rating_info = subject.get("rating") or {}
    score = rating_info.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool) and score > 0:
        content.rating = float(score)
    total = rating_info.get("total")
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        content.rating_count = total
    name = (subject.get("name") or "").strip()
    if name and name != content.title and not content.title_original:
        content.title_original = name[:200]

    remote_cover = extract_cover_url(subject)
    if remote_cover and not content.image_url:
        content.remote_image_url = remote_cover
    db.commit()

    # 复用既有元数据补全（内含 studios / Staff / 客观字段，且尊重 manual_fields）。
    bangumi_meta.sync_content_meta(db, content, payload=raw)

    # 封面：已有提案封面不动；没有封面时按需下载一次，失败留 remote_image_url 兜底。
    if remote_cover and not content.image_url:
        media.fetch_cover_on_demand(content)

    bgm_tags = extract_tags(subject, limit=MAX_CONTENT_TAGS)
    if bgm_tags:
        merged = normalize_tag_names(
            list(list_content_tags(db, content.id)) + bgm_tags
        )[:MAX_CONTENT_TAGS]
        replace_content_tags(db, content.id, merged)

    db.refresh(content)
    return content, None


# ---------- 御宅成分检测：Bangumi 收藏快照 / 报告 ----------


def replace_bangumi_collections(
    db: Session, user_id: int, items: list[dict]
) -> int:
    """用本次同步结果整体替换某账号的 Bangumi 收藏快照，返回写入条数。"""
    db.execute(
        sa_delete(BangumiCollection).where(BangumiCollection.user_id == user_id)
    )
    rows = [BangumiCollection(user_id=user_id, **item) for item in items]
    db.add_all(rows)
    db.commit()
    return len(rows)


def list_bangumi_collections(
    db: Session, user_id: int
) -> list[BangumiCollection]:
    """某账号的全部 Bangumi 收藏快照（按作品 id 升序，便于稳定分析）。"""
    return list(
        db.scalars(
            select(BangumiCollection)
            .where(BangumiCollection.user_id == user_id)
            .order_by(BangumiCollection.subject_id)
        )
    )


def count_bangumi_collections(db: Session, user_id: int) -> int:
    """某账号已同步的 Bangumi 收藏条数。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(BangumiCollection)
            .where(BangumiCollection.user_id == user_id)
        )
        or 0
    )


def clear_bangumi_collections(db: Session, user_id: int) -> int:
    """清空某账号的 Bangumi 收藏快照，返回删除行数。"""
    result = db.execute(
        sa_delete(BangumiCollection).where(BangumiCollection.user_id == user_id)
    )
    db.commit()
    return result.rowcount or 0


# ---------- B站追番快照（成分检测第二数据源） ----------


def replace_bilibili_follows(db: Session, user_id: int, items: list[dict]) -> int:
    """覆盖写入某账号的 B站追番快照，返回写入条数。

    与 Bangumi 快照同模式：先删后插（(user_id, season_id) 唯一），
    重新同步即全量刷新，不留陈旧条目。
    """
    db.execute(sa_delete(BilibiliFollow).where(BilibiliFollow.user_id == user_id))
    for item in items:
        db.add(
            BilibiliFollow(
                user_id=user_id,
                season_id=int(item["season_id"]),
                title=str(item["title"]),
                season_type=int(item.get("season_type") or 1),
                season_type_name=item.get("season_type_name"),
                follow_status=int(item.get("follow_status") or 0),
                rating=item.get("rating"),
                follow_count=int(item.get("follow_count") or 0),
                year=item.get("year"),
                tags=list(item.get("tags") or []),
                series_title=item.get("series_title"),
                season_title=item.get("season_title"),
                is_finish=bool(item.get("is_finish")),
            )
        )
    db.commit()
    return len(items)


def list_bilibili_follows(db: Session, user_id: int) -> list[BilibiliFollow]:
    """某账号的全部 B站追番快照（按 season_id 升序，稳定分析）。"""
    return list(
        db.scalars(
            select(BilibiliFollow)
            .where(BilibiliFollow.user_id == user_id)
            .order_by(BilibiliFollow.season_id)
        )
    )


def count_bilibili_follows(db: Session, user_id: int) -> int:
    """某账号已同步的 B站追番条数。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(BilibiliFollow)
            .where(BilibiliFollow.user_id == user_id)
        )
        or 0
    )


def clear_bilibili_follows(db: Session, user_id: int) -> int:
    """清空某账号的 B站追番快照，返回删除行数。"""
    result = db.execute(
        sa_delete(BilibiliFollow).where(BilibiliFollow.user_id == user_id)
    )
    db.commit()
    return result.rowcount or 0


def get_persona_report(db: Session, user_id: int) -> PersonaReport | None:
    """取某账号的画像报告（每账号一份）。"""
    return db.scalar(select(PersonaReport).where(PersonaReport.user_id == user_id))


# 单次「同步到本站」最多新建多少部作品：收藏动辄上千条，一次点击不该无上限写库。
PERSONA_SITE_SYNC_LIMIT = 200

# Bangumi 收藏状态 → 站内标注：只在「看过 / 在看 / 想看」时补站内收藏与标注，
# 抛弃 / 搁置只补作品条目，不往个人空间塞负向记录。
SITE_SYNC_MARK_STATUS = {"seen": "seen", "want": "want"}

# SQLite 的参数上限较低（老版本 999），批量 in_ 查询按块拆开。
_ID_CHUNK = 400


def count_contents_by_bangumi(db: Session, bangumi_ids: list[int]) -> int:
    """给定 Bangumi 条目里有多少已在本站作品库（按 bangumi_id 精确匹配）。"""
    ids = [int(item) for item in bangumi_ids if item]
    found = 0
    for start in range(0, len(ids), _ID_CHUNK):
        chunk = ids[start : start + _ID_CHUNK]
        found += (
            db.scalar(
                select(func.count())
                .select_from(Content)
                .where(Content.bangumi_id.in_(chunk))
            )
            or 0
        )
    return found


def _bangumi_work_summary(work: dict) -> str:
    """为收藏同步进来的作品拼一段可读简介（快照里没有原始 summary）。"""
    parts = []
    year = work.get("year")
    type_label = str(work.get("type_label") or "")
    if year and type_label:
        parts.append(f"{year} 年的{type_label}")
    elif type_label:
        parts.append(type_label)
    score = work.get("score")
    if score:
        parts.append(f"Bangumi 评分 {float(score):.1f}")
    header = "，".join(parts)
    # 简介里的标签也只列题材，避免把年份/公司/声优写进正文
    tags = split_tags([str(tag) for tag in (work.get("tags") or [])])[0][:5]
    if tags:
        header += ("，标签：" if header else "标签：") + " / ".join(tags)
    note = f"由 Bangumi 收藏同步（bgm.tv/subject/{work.get('subject_id')}）"
    return f"{header}。{note}。" if header else f"{note}。"


def import_works_to_site(
    db: Session,
    user_id: int,
    works: list[dict],
    *,
    limit: int = PERSONA_SITE_SYNC_LIMIT,
) -> dict:
    """把 Bangumi 收藏里的作品补进站内作品库，并镜像收藏 / 标注。

    约定：
    - 以 ``bangumi_id`` 去重：站内已有只做关联，**不覆盖**人工维护的标题 / 简介 / 标签；
    - 新作品用收藏快照里的元数据生成简介，封面留空（页面走渐变占位）；
    - 只对「看过 / 在看 / 想看」补站内收藏与标注；已有手动标注不覆盖；
    - 单次最多新建 ``limit`` 部，返回统计供页面回显（``limited`` 表示还有剩余）。
    """
    stats = {
        "new": 0,
        "linked": 0,
        "skipped": 0,
        "favorited": 0,
        "marked": 0,
        "limited": False,
    }

    prepared: list[dict] = []
    seen: set[int] = set()
    for work in works:
        subject_id = work.get("subject_id")
        title = str(work.get("title") or "").strip()
        try:
            subject_id = int(subject_id)
        except (TypeError, ValueError):
            stats["skipped"] += 1
            continue
        if subject_id <= 0 or not title or subject_id in seen:
            stats["skipped"] += 1
            continue
        seen.add(subject_id)
        prepared.append(work)

    content_ids: dict[int, int] = {}
    ids = [int(work["subject_id"]) for work in prepared]
    for start in range(0, len(ids), _ID_CHUNK):
        chunk = ids[start : start + _ID_CHUNK]
        for bangumi_id, content_id in db.execute(
            select(Content.bangumi_id, Content.id).where(Content.bangumi_id.in_(chunk))
        ):
            if bangumi_id is not None:
                content_ids[int(bangumi_id)] = int(content_id)

    stats["linked"] = sum(
        1 for work in prepared if int(work["subject_id"]) in content_ids
    )

    pending = [
        work for work in prepared if int(work["subject_id"]) not in content_ids
    ]
    if limit > 0 and len(pending) > limit:
        pending = pending[:limit]
        stats["limited"] = True

    for work in pending:
        subject_id = int(work["subject_id"])
        raw_tags = [str(tag) for tag in (work.get("tags") or []) if str(tag).strip()]
        genres, studios, tag_year = split_tags(raw_tags)
        work_year = work.get("year") or tag_year
        content = Content(
            title=str(work["title"]).strip()[:200],
            type=str(work.get("type") or "anime"),
            summary=_bangumi_work_summary(work),
            rating=float(work.get("score") or work.get("rate") or 0),
            bangumi_id=subject_id,
            source_url=f"https://bgm.tv/subject/{subject_id}",
            year=int(work_year) if work_year else None,
            title_original=(str(work.get("title_original") or "").strip() or None),
        )
        # 并发兜底：两个请求同时插入同一 bangumi_id 会撞唯一索引，
        # 用 SAVEPOINT 只回滚这一条，再按「已在站内」处理，不让整批 500。
        try:
            with db.begin_nested():
                db.add(content)
                db.flush()  # 先拿 id，标签关联与收藏引用都要用
        except IntegrityError:
            try:
                db.expunge(content)
            except Exception:  # noqa: BLE001 - 对象可能已不在会话里
                pass
            existing_id = db.scalar(
                select(Content.id).where(Content.bangumi_id == subject_id)
            )
            if existing_id is not None:
                content_ids[subject_id] = int(existing_id)
                stats["linked"] += 1
            else:
                stats["skipped"] += 1
            continue

        # 标签只入题材；公司单独成表，年份已在 Content.year（见 app/tagging.py）
        if genres:
            replace_content_tags(db, content.id, genres)
        if studios:
            replace_content_studios(db, content.id, studios)
        db.add(UserSiteImport(user_id=user_id, content_id=content.id))
        content_ids[subject_id] = content.id
        stats["new"] += 1

    targets = []
    for work in prepared:
        content_id = content_ids.get(int(work["subject_id"]))
        site_status = SITE_SYNC_MARK_STATUS.get(str(work.get("status") or ""))
        if content_id and site_status:
            targets.append((content_id, site_status))

    if targets:
        # 同一作品只保留一条关系行：先按作品去重，再批量取已有行（避免 N+1）
        planned: dict[int, str] = {}
        for content_id, site_status in targets:
            planned.setdefault(content_id, site_status)
        target_ids = list(planned)
        rows: dict[int, ContentFavorite] = {}
        for start in range(0, len(target_ids), _ID_CHUNK):
            chunk = target_ids[start : start + _ID_CHUNK]
            for row in db.scalars(
                select(ContentFavorite).where(
                    ContentFavorite.user_id == user_id,
                    ContentFavorite.content_id.in_(chunk),
                )
            ):
                rows[int(row.content_id)] = row

        for content_id, site_status in planned.items():
            row = rows.get(content_id)
            now = datetime.now()
            if row is None:
                # 收藏与标注是同一行：标注过的作品天然进入名单
                db.add(
                    ContentFavorite(
                        user_id=user_id,
                        content_id=content_id,
                        favorited=True,
                        status=site_status,
                        status_updated_at=now,
                    )
                )
                stats["favorited"] += 1
                stats["marked"] += 1
                continue
            if not row.favorited:
                row.favorited = True
                stats["favorited"] += 1
            # 已有手动标注不覆盖（与「不覆盖人工维护数据」的约定一致）
            if row.status is None:
                row.status = site_status
                row.status_updated_at = now
                stats["marked"] += 1

    db.commit()
    return stats


def count_user_site_imports(db: Session, user_id: int) -> int:
    """某账号通过「同步到本站」新建了多少部作品。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(UserSiteImport)
            .where(UserSiteImport.user_id == user_id)
        )
        or 0
    )


def list_user_site_imports(
    db: Session, user_id: int, limit: int = 10
) -> list[tuple[Content, datetime]]:
    """我导入的作品（按导入时间倒序）：内连接 contents，已删的不展示。"""
    rows = db.execute(
        select(Content, UserSiteImport.created_at)
        .join(UserSiteImport, UserSiteImport.content_id == Content.id)
        .where(UserSiteImport.user_id == user_id)
        .order_by(UserSiteImport.created_at.desc(), UserSiteImport.id.desc())
        .limit(limit)
    ).all()
    return [(content, created_at) for content, created_at in rows]


def undo_site_imports(db: Session, user_id: int) -> dict:
    """撤销本账号导入的作品：没被别人使用的真删，被使用的保留并计数。

    「被使用」的判定：有其它账号的收藏 / 标注 / 浏览记录，或其它账号也导入过。
    删除时连同标签关联与自己的收藏 / 标注 / 浏览记录一起清掉，不留孤儿行。
    """
    rows = list(
        db.scalars(select(UserSiteImport).where(UserSiteImport.user_id == user_id))
    )
    stats = {"removed": 0, "kept": 0}
    for row in rows:
        content_id = int(row.content_id)
        content = db.get(Content, content_id)
        if content is None:
            db.delete(row)
            continue

        used_by_others = (
            db.scalar(
                select(func.count())
                .select_from(ContentFavorite)
                .where(
                    ContentFavorite.content_id == content_id,
                    ContentFavorite.user_id != user_id,
                )
            )
            or db.scalar(
                select(func.count())
                .select_from(ContentViewHistory)
                .where(
                    ContentViewHistory.content_id == content_id,
                    ContentViewHistory.user_id != user_id,
                )
            )
            or db.scalar(
                select(func.count())
                .select_from(UserSiteImport)
                .where(
                    UserSiteImport.content_id == content_id,
                    UserSiteImport.user_id != user_id,
                )
            )
        )
        if used_by_others:
            stats["kept"] += 1
            continue

        db.execute(sa_delete(ContentTag).where(ContentTag.content_id == content_id))
        db.execute(
            sa_delete(ContentFavorite).where(ContentFavorite.content_id == content_id)
        )
        db.execute(
            sa_delete(ContentViewHistory).where(
                ContentViewHistory.content_id == content_id
            )
        )
        db.delete(content)
        db.delete(row)
        stats["removed"] += 1

    db.commit()
    return stats


def set_persona_username(
    db: Session, user_id: int, username: str
) -> PersonaReport:
    """记录账号绑定的 Bangumi 用户名（同步时调用；无报告则先建空壳）。"""
    row = get_persona_report(db, user_id)
    if row is None:
        row = PersonaReport(user_id=user_id, bangumi_username=username, payload={})
        db.add(row)
    else:
        row.bangumi_username = username
    db.commit()
    db.refresh(row)
    return row


# 游客结果快照的保留天数：给「先去注册再回来领」留足回头窗口，
# 又不至于让这张表无限长大（2026-10-28）。
ANONYMOUS_RESULT_TTL_DAYS = 30


def save_anonymous_persona_result(
    db: Session, payload: dict, *, source: str = "quiz"
) -> int:
    """游客结果落一份快照，返回结果 id（用来签结果令牌）。

    顺带清一次过期快照：这个入口本身就是「有人刚算完」，比另起定时任务省事。
    """
    row = AnonymousPersonaResult(
        payload=payload or {},
        source=(source or "quiz")[:20],
        created_at=datetime.now(),
    )
    db.add(row)
    db.commit()
    purge_anonymous_persona_results(db)
    return int(row.id)


def load_anonymous_persona_result(
    db: Session, result_id: int
) -> AnonymousPersonaResult | None:
    try:
        return db.get(AnonymousPersonaResult, int(result_id))
    except (TypeError, ValueError):
        return None


def claim_anonymous_persona_result(
    db: Session, result_id: int, user_id: int
) -> dict | None:
    """把游客快照认领给某个账号，返回 payload 供写入正式报告。

    已被认领、过期、不存在都返回 None——认领是一次性的，别人先领走了就不该
    再被同一个令牌搬第二遍。
    """
    row = load_anonymous_persona_result(db, result_id)
    if row is None or row.claimed_by is not None:
        return None
    cutoff = datetime.now() - timedelta(days=ANONYMOUS_RESULT_TTL_DAYS)
    if row.created_at and row.created_at < cutoff:
        return None
    row.claimed_by = int(user_id)
    row.claimed_at = datetime.now()
    db.commit()
    return row.payload or {}


def purge_anonymous_persona_results(db: Session) -> int:
    """删掉超过保留期的匿名结果，返回删除条数。"""
    cutoff = datetime.now() - timedelta(days=ANONYMOUS_RESULT_TTL_DAYS)
    result = db.execute(
        sa_delete(AnonymousPersonaResult).where(
            AnonymousPersonaResult.created_at < cutoff
        )
    )
    db.commit()
    return int(result.rowcount or 0)


def record_persona_label(
    db: Session, label_key: str, total_prefix: str | None = None
) -> tuple[int, int]:
    """给某个成分桶记一次，返回 (该桶计数, 分母)。

    用于结果页的「占已测用户的 X%」。计数口径是「生成一次 +1」，不做用户去重
    （理由见 models.PersonaLabelStat 的文档）。任何异常都不该连累出报告——
    调用方负责 try/except，这里只做纯数据操作。

    total_prefix：分母只统计以该前缀开头的行。稀有度 2026-10-30 起改按**称号**
    分桶（键形如 "T:GUNPLA"），而库里还留着旧口径的「番剧党·恋爱」这类键；
    不加前缀过滤，旧数据会把分母撑大，把所有人算得偏稀有。
    """
    key = (label_key or "").strip()[:60]
    if not key:
        return 0, 0
    row = db.scalar(select(PersonaLabelStat).where(PersonaLabelStat.label_key == key))
    if row is None:
        row = PersonaLabelStat(label_key=key, count=0, updated_at=datetime.now())
        db.add(row)
    row.count += 1
    row.updated_at = datetime.now()
    db.commit()
    total_query = select(func.coalesce(func.sum(PersonaLabelStat.count), 0))
    if total_prefix:
        total_query = total_query.where(
            PersonaLabelStat.label_key.like(total_prefix + "%")
        )
    total = db.scalar(total_query)
    return int(row.count), int(total or 0)


def save_persona_report(
    db: Session,
    user_id: int,
    *,
    bangumi_username: str | None,
    tone: str,
    payload: dict,
    narrative: str | None = None,
    source: str = "template",
    tone_prompt: str | None = None,
    extra_prompt: str | None = None,
    bilibili_mid: str | None = None,
) -> PersonaReport:
    """新建或覆盖某账号的画像报告（重新生成即覆盖）。

    bilibili_mid 传 None 表示「不改动」——重新生成报告不应把已绑定的
    B站 UID 弄丢（与 bangumi_username 由调用方显式传值不同）。
    """
    row = get_persona_report(db, user_id)
    if row is None:
        row = PersonaReport(user_id=user_id)
        db.add(row)
    row.bangumi_username = bangumi_username
    row.tone = tone
    row.payload = payload
    row.narrative = narrative
    row.narrative_source = source
    row.tone_prompt = tone_prompt
    row.extra_prompt = extra_prompt
    if bilibili_mid is not None:
        row.bilibili_mid = bilibili_mid
    row.generated_at = datetime.now()
    db.commit()
    db.refresh(row)
    return row


def set_persona_bilibili_mid(db: Session, user_id: int, mid: str) -> PersonaReport:
    """记录账号绑定的 B站 UID（同步追番表时调用；无报告则先建空壳）。"""
    row = get_persona_report(db, user_id)
    if row is None:
        row = PersonaReport(user_id=user_id, bilibili_mid=mid, payload={})
        db.add(row)
    else:
        row.bilibili_mid = mid
    db.commit()
    db.refresh(row)
    return row


def set_persona_narrative(
    db: Session, user_id: int, text: str, source: str = "manual"
) -> PersonaReport | None:
    """保存用户贴回的 LLM 文案（没有报告时返回 None）。"""
    row = get_persona_report(db, user_id)
    if row is None:
        return None
    row.narrative = (text or "").strip() or None
    row.narrative_source = source
    db.commit()
    db.refresh(row)
    return row


def clear_persona(db: Session, user_id: int) -> None:
    """清除某账号的收藏快照与画像报告（隐私：一键删除）。"""
    db.execute(
        sa_delete(BangumiCollection).where(BangumiCollection.user_id == user_id)
    )
    db.execute(sa_delete(BilibiliFollow).where(BilibiliFollow.user_id == user_id))
    db.execute(sa_delete(PersonaReport).where(PersonaReport.user_id == user_id))
    db.commit()


# ---------- 用户级 LLM 配置（成分检测文案，OpenAI 兼容） ----------


def get_user_llm_config(db: Session, user_id: int) -> dict:
    """取某账号的 LLM 接口配置（空串表示未配置对应项）。"""
    row = db.get(User, user_id)
    if row is None:
        return {"provider": "", "api_key": "", "base_url": "", "model": ""}
    return {
        "provider": (row.llm_provider or "").strip(),
        "api_key": (row.llm_api_key or "").strip(),
        "base_url": (row.llm_base_url or "").strip(),
        "model": (row.llm_model or "").strip(),
    }


def set_user_llm_config(
    db: Session,
    user_id: int,
    *,
    provider: str,
    api_key: str,
    base_url: str = "",
    model: str = "",
) -> None:
    """保存某账号的 LLM 接口配置（覆盖写）。"""
    row = db.get(User, user_id)
    if row is None:
        return
    row.llm_provider = (provider or "").strip()[:20]
    row.llm_api_key = (api_key or "").strip()[:200]
    row.llm_base_url = (base_url or "").strip().rstrip("/")[:200]
    row.llm_model = (model or "").strip()[:100]
    db.commit()


def clear_user_llm_config(db: Session, user_id: int) -> None:
    """清除某账号的 LLM 接口配置（回落到站点级配置 / 手动贴回模式）。"""
    row = db.get(User, user_id)
    if row is None:
        return
    row.llm_provider = None
    row.llm_api_key = None
    row.llm_base_url = None
    row.llm_model = None
    db.commit()


def count_view_history(db: Session, user_id: int) -> int:
    """浏览记录条数（个人空间统计卡）：内连接 contents，与列表口径一致。"""
    return (
        db.scalar(
            select(func.count())
            .select_from(ContentViewHistory)
            .join(Content, Content.id == ContentViewHistory.content_id)
            .where(ContentViewHistory.user_id == user_id)
        )
        or 0
    )


def record_content_view(db: Session, user_id: int, content_id: int) -> None:
    """记录一次浏览：已浏览过则只更新 viewed_at（不堆叠行）。

    写入后按 viewed_at 倒序裁剪，每人最多保留 VIEW_HISTORY_LIMIT 条。
    新写入/更新的记录一定是最新的，不会被误裁。
    """
    now = datetime.now()
    row = db.scalar(
        select(ContentViewHistory).where(
            ContentViewHistory.user_id == user_id,
            ContentViewHistory.content_id == content_id,
        )
    )
    if row is None:
        db.add(
            ContentViewHistory(
                user_id=user_id, content_id=content_id, viewed_at=now
            )
        )
    else:
        row.viewed_at = now
    db.commit()

    stale_ids = db.scalars(
        select(ContentViewHistory.id)
        .where(ContentViewHistory.user_id == user_id)
        .order_by(ContentViewHistory.viewed_at.desc(), ContentViewHistory.id.desc())
        .offset(VIEW_HISTORY_LIMIT)
    ).all()
    if stale_ids:
        db.execute(
            sa_delete(ContentViewHistory).where(ContentViewHistory.id.in_(stale_ids))
        )
        db.commit()


def remove_view_history(db: Session, user_id: int, content_id: int) -> bool:
    """删除一条浏览记录；返回是否真的删除了一行（幂等）。"""
    result = db.execute(
        sa_delete(ContentViewHistory).where(
            ContentViewHistory.user_id == user_id,
            ContentViewHistory.content_id == content_id,
        )
    )
    db.commit()
    return bool(result.rowcount)


def clear_view_history(db: Session, user_id: int) -> int:
    """清空浏览记录，返回删除行数。"""
    result = db.execute(
        sa_delete(ContentViewHistory).where(ContentViewHistory.user_id == user_id)
    )
    db.commit()
    return result.rowcount or 0


def list_view_history(
    db: Session,
    user_id: int,
    page: int = 1,
    page_size: int = 20,
    keyword: str | None = None,
    content_type: str | None = None,
) -> tuple[int, list[tuple[Content, datetime]]]:
    """浏览记录分页（按浏览时间倒序）：内连接 contents，作品已删则不展示。

    支持按作品类型筛选与标题关键词搜索（关键词与 % _ 按字面匹配）；
    返回 (总数, [(Content, viewed_at), ...])，模板按作品字段 + 浏览时间渲染。
    """
    base = (
        select(Content, ContentViewHistory.viewed_at)
        .join(ContentViewHistory, ContentViewHistory.content_id == Content.id)
        .where(ContentViewHistory.user_id == user_id)
    )
    if content_type is not None:
        base = base.where(Content.type == content_type)
    if keyword and keyword.strip():
        base = base.where(
            Content.title.ilike(_like_pattern(keyword.strip()), escape="\\")
        )
    total = (
        db.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    )
    rows = db.execute(
        base.order_by(
            ContentViewHistory.viewed_at.desc(),
            ContentViewHistory.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return total, [(row.Content, row.viewed_at) for row in rows]


# ---------- 邮箱验证 ----------


def list_unverified_users(db: Session) -> list[User]:
    """待验证账号（有邮箱且未验证），按注册时间倒序。"""
    return list(
        db.scalars(
            select(User)
            .where(User.email.is_not(None), User.email_verified.is_(False))
            .order_by(User.created_at.desc(), User.id.desc())
        )
    )


# ---------- 一次性令牌（邮箱验证 / 找回密码共用） ----------
# 两类令牌结构完全一致：库中只存明文令牌的 SHA-256，明文只出现在邮件或页面链接里。
# 这里抽成通用函数，避免「验证」与「重置」两套逻辑各写一遍后行为跑偏。


def _issue_token(db: Session, model, user_id: int, ttl_seconds: int) -> str:
    """签发一次性令牌：先作废该用户旧的未消费令牌，返回只出现一次的明文。"""
    now = datetime.now()
    for row in db.scalars(
        select(model).where(model.user_id == user_id, model.consumed_at.is_(None))
    ):
        row.consumed_at = now
    token = secrets.token_urlsafe(32)
    db.add(
        model(
            user_id=user_id,
            token_hash=hash_token(token),
            expires_at=now + timedelta(seconds=ttl_seconds),
            created_at=now,
        )
    )
    db.commit()
    return token


def _lookup_token(db: Session, model, token: str):
    """按哈希取回「未消费且未过期」的令牌记录；不存在或不可用返回 None。"""
    candidate = (token or "").strip()
    if not candidate:
        return None
    record = db.scalar(select(model).where(model.token_hash == hash_token(candidate)))
    if record is None or record.consumed_at is not None:
        return None
    if record.expires_at < datetime.now():
        return None
    return record


def _latest_token_created_at(db: Session, model, user_id: int) -> datetime | None:
    """该账号最近一次签发该类令牌的时间（用于重发冷却判断）。"""
    return db.scalar(
        select(func.max(model.created_at)).where(model.user_id == user_id)
    )


def issue_email_token(db: Session, user: User) -> str:
    """为账号签发新的验证令牌，明文只在本返回值中出现一次。

    同一账号此前未消费的令牌会被作废，避免多链接并存；过期时间由
    ``settings.email_verification_token_ttl_seconds`` 决定。
    """
    return _issue_token(
        db,
        EmailVerificationToken,
        user.id,
        settings.email_verification_token_ttl_seconds,
    )


def latest_token_created_at(db: Session, user_id: int) -> datetime | None:
    """该账号最近一次签发验证令牌的时间（用于重发冷却判断）。"""
    return _latest_token_created_at(db, EmailVerificationToken, user_id)


def consume_email_token(db: Session, token: str) -> User | None:
    """校验并消费验证令牌：成功返回账号并标记邮箱已验证，失败返回 None。

    库中只比对哈希；令牌不存在、已消费或已过期一律返回 None。
    """
    record = _lookup_token(db, EmailVerificationToken, token)
    if record is None:
        return None
    user = db.get(User, record.user_id)
    if user is None:
        return None
    record.consumed_at = datetime.now()
    return mark_email_verified(db, user)


def issue_password_reset_token(db: Session, user: User) -> str:
    """签发找回密码令牌（有效期比邮箱验证更短），明文只出现一次。"""
    return _issue_token(
        db, PasswordResetToken, user.id, settings.password_reset_token_ttl_seconds
    )


def latest_password_reset_created_at(db: Session, user_id: int) -> datetime | None:
    """该账号最近一次签发重置令牌的时间（用于重发冷却判断）。"""
    return _latest_token_created_at(db, PasswordResetToken, user_id)


def mark_email_verified(db: Session, user: User) -> User:
    """将账号标记为邮箱已验证并记录验证时间（邮件确认 / 找回密码 / 管理员放行共用）。"""
    now = datetime.now()
    user.email_verified = True
    user.email_verified_at = now
    db.commit()
    db.refresh(user)
    return user


def verify_password_reset_token(db: Session, token: str) -> User | None:
    """只校验重置令牌，不消费：用于渲染改密表单时先确认链接有效。

    令牌不存在、已消费或已过期返回 None。真正改密时由 ``set_user_password``
    统一消费，避免「打开表单」就把链接用掉。
    """
    record = _lookup_token(db, PasswordResetToken, token)
    if record is None:
        return None
    return db.get(User, record.user_id)


def set_user_password(db: Session, user: User, password: str, token: str) -> bool:
    """消费重置令牌并改密；成功后让该用户此前签发的会话全部失效。

    返回 False 表示令牌无效/已过期，此时不改动任何数据。改密成功后同时
    作废该用户所有未消费的重置令牌，防止同一链接被重复使用。
    """
    record = _lookup_token(db, PasswordResetToken, token)
    if record is None or record.user_id != user.id:
        return False
    now = datetime.now()
    user.password_hash = hash_password(password)
    user.password_changed_at = now
    for row in db.scalars(
        select(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.consumed_at.is_(None),
        )
    ):
        row.consumed_at = now
    db.commit()
    return True


def set_password(db: Session, user: User, password: str) -> User:
    """重置账号密码（密码只存哈希）。"""
    user.password_hash = hash_password(password)
    db.commit()
    db.refresh(user)
    return user


def ensure_content_favorite_content_index(engine: Engine) -> list[str]:
    """为 content_favorites 补 (content_id, favorited) 索引，供「收藏最多」排序。

    模型里只有 user_id 索引（个人空间按人查）；按作品维度聚合计数时没有
    可用索引，1.2 万部作品逐行 count 会明显拖慢排序。create_all 不会给
    已有表补索引，历史库必须显式 CREATE INDEX IF NOT EXISTS。
    """
    inspector = inspect(engine)
    if "content_favorites" not in inspector.get_table_names():
        return []

    name = "ix_content_favorites_content_fav"
    existing = {index["name"] for index in inspector.get_indexes("content_favorites")}
    if name in existing:
        return []
    with engine.begin() as connection:
        connection.execute(
            text(
                f"CREATE INDEX IF NOT EXISTS {name} "
                "ON content_favorites (content_id, favorited)"
            )
        )
    return [name]


def ensure_default_users(db: Session) -> int:
    """users 表为空时创建初始管理员与普通用户，返回创建个数（幂等）。

    已有账号时直接跳过，不会覆盖或清空任何既有账号。
    """
    if count_users(db) > 0:
        return 0
    create_user(
        db,
        username=settings.default_admin_username,
        password=settings.default_admin_password,
        role=ROLE_ADMIN,
    )
    create_user(
        db,
        username=settings.default_user_username,
        password=settings.default_user_password,
        role=ROLE_USER,
    )
    return 2


# ---------- 注册邀请码（公开注册关闭后的准入控制） ----------
#
# 数据模型借鉴 LunaTV 邀请码系统（过期时间 / 使用痕迹 / 追溯），按本站
# 「单表 + 弱关联」风格落地：code 明文存储（管理员要在列表页分发），
# 单次有效，created_by 不设外键。字符集去掉 0/O/1/I 等易混淆字符，
# 避免邀请码口头转抄时出错。

# 邀请码字符集：去掉易混淆字符（0/O、1/I），8 位，空间 32^8 足够。
INVITE_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
INVITE_CODE_LENGTH = 8
# 单次批量生成上限（管理页表单与 CLI 共用，防止一次生成太多不好分发）。
INVITE_CODE_MAX_BATCH = 20

INVITE_STATUS_AVAILABLE = "available"
INVITE_STATUS_USED = "used"
INVITE_STATUS_EXPIRED = "expired"
INVITE_STATUS_REVOKED = "revoked"
INVITE_STATUSES = (
    INVITE_STATUS_AVAILABLE,
    INVITE_STATUS_USED,
    INVITE_STATUS_EXPIRED,
    INVITE_STATUS_REVOKED,
)
INVITE_STATUS_LABELS = {
    INVITE_STATUS_AVAILABLE: "可用",
    INVITE_STATUS_USED: "已使用",
    INVITE_STATUS_EXPIRED: "已过期",
    INVITE_STATUS_REVOKED: "已作废",
}


def invite_code_status(row: InviteCode) -> str:
    """派生展示状态：已作废 > 已使用 > 已过期 > 可用（互斥，优先级递减）。"""
    if row.revoked_at is not None:
        return INVITE_STATUS_REVOKED
    if row.used_at is not None:
        return INVITE_STATUS_USED
    if row.expires_at is not None and row.expires_at < datetime.now():
        return INVITE_STATUS_EXPIRED
    return INVITE_STATUS_AVAILABLE


def create_invite_codes(
    db: Session,
    *,
    count: int = 1,
    expires_at: datetime | None = None,
    note: str = "",
    created_by: int | None = None,
    role: str = ROLE_USER,
) -> list[InviteCode]:
    """批量生成邀请码，返回明文码行列表（新的在前由调用方决定排序展示）。

    逐个提交 + 唯一索引冲突重试：单个码碰撞只影响该码，不影响同批已生成的；
    数量超限抛 ValueError，由路由层 / CLI 回显。

    ``role`` 为该邀请码登记的目标角色（仅限 user / admin，不含 owner——站长邀请码
    不通过此通道发放）：消费时注册流程以**码内 role** 建号，前端传什么角色都不认。
    """
    if count < 1 or count > INVITE_CODE_MAX_BATCH:
        raise ValueError(f"单次生成数量需在 1-{INVITE_CODE_MAX_BATCH} 之间")
    if role not in (ROLE_USER, ROLE_ADMIN):
        raise ValueError("邀请码目标角色只能是普通用户或管理员")
    cleaned_note = (note or "").strip() or None
    rows: list[InviteCode] = []
    for _ in range(count):
        for _attempt in range(5):
            code = "".join(
                secrets.choice(INVITE_CODE_ALPHABET) for _ in range(INVITE_CODE_LENGTH)
            )
            row = InviteCode(
                code=code,
                note=cleaned_note,
                expires_at=expires_at,
                created_by=created_by,
                role=role,
            )
            db.add(row)
            try:
                db.commit()
            except IntegrityError:  # 碰撞：换一个码重试（不影响已提交的行）
                db.rollback()
                continue
            db.refresh(row)
            rows.append(row)
            break
        else:
            raise RuntimeError("邀请码生成多次碰撞，请重试")
    return rows


def get_invite_code(db: Session, code: str) -> InviteCode | None:
    """按明文码查询；空串 / 不存在返回 None。"""
    text_code = (code or "").strip()
    if not text_code:
        return None
    return db.scalar(select(InviteCode).where(InviteCode.code == text_code))


def list_invite_codes(db: Session, *, limit: int = 200) -> list[InviteCode]:
    """全部邀请码（新的在前），供管理页与 CLI 展示。"""
    return list(
        db.scalars(select(InviteCode).order_by(InviteCode.id.desc()).limit(limit))
    )


def check_invite_code(db: Session, code: str) -> tuple[InviteCode | None, str]:
    """校验邀请码是否可用；返回 ``(码行, 错误信息)``，错误信息为空串表示可用。

    与 consume_invite_code 分开两步：先做便宜的存在性 / 状态校验，把准确原因
    回显给注册者；真正消费时再用条件 UPDATE 兜并发（见 consume_invite_code）。
    """
    row = get_invite_code(db, code)
    if row is None:
        return None, "邀请码不存在，请向管理员索取有效邀请码"
    status = invite_code_status(row)
    if status == INVITE_STATUS_USED:
        return None, "邀请码已被使用"
    if status == INVITE_STATUS_EXPIRED:
        return None, "邀请码已过期"
    if status == INVITE_STATUS_REVOKED:
        return None, "邀请码已被管理员作废"
    return row, ""


def consume_invite_code(db: Session, code: str, user_id: int) -> tuple[bool, str]:
    """消费邀请码（落使用者），返回 ``(是否成功, 错误信息)``。

    条件 UPDATE（``WHERE used_at IS NULL``）兜住并发：两个请求同时提交同一个
    码时只有一个能改成功；失败方由注册流程删除刚建的账号并回显原因。
    """
    row = get_invite_code(db, code)
    if row is None:
        return False, "邀请码不存在，请向管理员索取有效邀请码"
    result = db.execute(
        update(InviteCode)
        .where(InviteCode.id == row.id, InviteCode.used_at.is_(None))
        .values(used_by=user_id, used_at=datetime.now())
    )
    db.commit()
    if not result.rowcount:
        return False, "邀请码已被使用"
    return True, ""


def revoke_invite_code(db: Session, invite_id: int) -> tuple[bool, str]:
    """作废邀请码（仅未使用的可作废）；返回 ``(是否成功, 错误信息)``。"""
    row = db.get(InviteCode, invite_id)
    if row is None:
        return False, "邀请码不存在"
    if row.used_at is not None:
        return False, "邀请码已被使用，无需作废"
    if row.revoked_at is not None:
        return False, "邀请码已作废"
    row.revoked_at = datetime.now()
    db.commit()
    return True, ""


def revoke_invite_codes(db: Session, ids) -> int:
    """批量作废邀请码（管理端多选作废），返回实际作废条数。

    只作废「未使用且未作废」的码：已用 / 已作废的跳过，不算成功数，
    这样前端提示的数量与真实变化一致。ids 去重后一次执行，避免重复统计。
    """
    cleaned = sorted({int(item) for item in ids if str(item).strip().isdigit()})
    if not cleaned:
        return 0
    result = db.execute(
        update(InviteCode)
        .where(
            InviteCode.id.in_(cleaned),
            InviteCode.used_at.is_(None),
            InviteCode.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now())
    )
    db.commit()
    return result.rowcount or 0


def delete_user(db: Session, user: User) -> None:
    """删除账号（单表按主键，不做级联）。

    目前唯一调用方是注册流程的并发兜底：邀请码条件消费失败时，把刚创建的
    账号删掉，保证「一个邀请码只换一个账号」。
    """
    db.delete(user)
    db.commit()


# ---------- 测试用例管理 ----------


def list_cases(db: Session) -> list[TestCase]:
    """全部用例，按 id 排序。"""
    return list(db.scalars(select(TestCase).order_by(TestCase.id)))


def get_case(db: Session, case_id: int) -> TestCase | None:
    """按主键查询用例，不存在返回 None（由路由层转 404）。"""
    return db.get(TestCase, case_id)


def find_case(db: Session, method: str, path: str) -> TestCase | None:
    """按「方法 + 路径」查用例（自动生成用来判重，同路径不同方法是两条用例）。"""
    return db.scalars(
        select(TestCase).where(TestCase.method == method.upper(), TestCase.path == path)
    ).first()


def set_case_enabled(db: Session, case: TestCase, enabled: bool) -> TestCase:
    """启停用例：接口下线时只停用，不删除（历史执行记录靠 case_id 关联）。"""
    case.enabled = enabled
    db.commit()
    db.refresh(case)
    return case


def set_cases_enabled(db: Session, ids: list[int], enabled: bool) -> tuple[int, int]:
    """批量启停用例，返回 (实际变更条数, 跳过条数)。

    启用只作用于 case_status 为 active 的用例：待确认 / 探测中 / 已驳回的用例
    即使 enabled=True 也不会进批次，跳过它们并在页面上告知，避免「显示启用却不执行」。
    停用对全部选中用例生效。
    """
    wanted = set(ids)
    if not wanted:
        return 0, 0
    changed = 0
    skipped = 0
    for case in list_cases(db):
        if case.id not in wanted:
            continue
        if enabled and (case.case_status or "active") != CASE_STATUS_ACTIVE:
            skipped += 1
            continue
        if case.enabled != enabled:
            case.enabled = enabled
            changed += 1
    db.commit()
    return changed, skipped


def create_case(db: Session, data: TestCaseCreate, source: str = CASE_SOURCE_MANUAL,
                identity: str = "staff", case_status: str = CASE_STATUS_ACTIVE,
                expect_range: str | None = None) -> TestCase:
    """新建用例；字段已由 TestCaseCreate 完成校验。source 默认人工录入。

    identity 由自动生成按路由的 owner-only 守卫决定（方案 6.6），人工录入默认 staff。
    case_status / expect_range 供自动生成写入探测结果（方案 6.3）：探测出来的用例
    先进 pending_review，确认后才转 active，避免一次错的首次探测被固化成期望值。
    """
    case = TestCase(
        name=data.name,
        method=data.method,
        path=data.path,
        expected_status=data.expected_status,
        enabled=data.enabled,
        source=source,
        identity=identity,
        case_status=case_status,
        expect_range=expect_range,
        assert_field=data.assert_field,
        assert_op=data.assert_op,
        assert_value=data.assert_value,
    )
    db.add(case)
    db.commit()
    db.refresh(case)
    return case


def update_case(db: Session, case: TestCase, data: TestCaseCreate) -> TestCase:
    """整体编辑用例（PUT 语义：提交完整字段）。"""
    case.name = data.name
    case.method = data.method
    case.path = data.path
    case.expected_status = data.expected_status
    case.enabled = data.enabled
    case.assert_field = data.assert_field
    case.assert_op = data.assert_op
    case.assert_value = data.assert_value
    db.commit()
    db.refresh(case)
    return case


def delete_case(db: Session, case: TestCase) -> None:
    """删除用例。"""
    db.delete(case)
    db.commit()


# ---------- 执行记录 ----------


def list_runs(db: Session, case_id: int | None = None,
              batch_id: int | None = None) -> list[ExecutionRecord]:
    """执行记录，按 id 倒序（最新在前）；可按用例/批次过滤。

    用例被删除后记录仍在，按 case_id 过滤依旧可查（历史不丢失）。
    """
    stmt = select(ExecutionRecord).order_by(ExecutionRecord.id.desc())
    if case_id is not None:
        stmt = stmt.where(ExecutionRecord.case_id == case_id)
    if batch_id is not None:
        stmt = stmt.where(ExecutionRecord.batch_id == batch_id)
    return list(db.scalars(stmt))


def get_run(db: Session, run_id: int) -> ExecutionRecord | None:
    """按主键查询执行记录，不存在返回 None（由路由层转 404）。"""
    return db.get(ExecutionRecord, run_id)


def add_run(db: Session, record: ExecutionRecord) -> ExecutionRecord:
    """保存执行记录并返回含主键的实例。"""
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def list_runs_for_batch(db: Session, batch_id: int) -> list[ExecutionRecord]:
    """某批次内的全部执行记录，按记录 id 升序（执行顺序）。"""
    return list(db.scalars(
        select(ExecutionRecord)
        .where(ExecutionRecord.batch_id == batch_id)
        .order_by(ExecutionRecord.id)
    ))


def list_batches(db: Session) -> list[ExecutionBatch]:
    """全部批次，按 id 倒序（最新在前）。"""
    return list(db.scalars(select(ExecutionBatch).order_by(ExecutionBatch.id.desc())))


def get_batch(db: Session, batch_id: int) -> ExecutionBatch | None:
    """按主键查询批次，不存在返回 None（由路由层转 404）。"""
    return db.get(ExecutionBatch, batch_id)


def get_previous_valid_batch(db: Session, batch_id: int) -> ExecutionBatch | None:
    """该批次之前最近一个有用例数的批次作为对比基线；空批次不作基线。"""
    return db.scalars(
        select(ExecutionBatch)
        .where(ExecutionBatch.id < batch_id, ExecutionBatch.total > 0)
        .order_by(ExecutionBatch.id.desc())
    ).first()


# ---------- 新番档期（数据由 scripts/sync_yuc_schedule.py 写入） ----------

# 档期分类标识 -> 站点展示名。季度档期 category 为 NULL/空；
# 特殊分类使用固定码，源站 Atom 条目名在此统一改写为本站点名。
# 与 scripts/sync_yuc_schedule.SPECIAL_CATEGORIES 保持同源（码/名一致）。
SCHEDULE_CATEGORY_LABELS = {
    "unreleased": "未上线新番",
    "ova_sp": "剧场版ova与特别篇",
    "cn_movie": "大陆引进剧场版",
}


def schedule_display_label(season_code: str | None) -> str:
    """档期码 -> 展示名：特殊分类给中文点名，季度档期原样返回。

    特殊分类的 season_code 就是分类码（unreleased 等），直接展示会是一串
    英文代号；这里统一换成 SCHEDULE_CATEGORY_LABELS 里的点名。
    """
    if not season_code:
        return ""
    return SCHEDULE_CATEGORY_LABELS.get(season_code, season_code)

# 同步时参与“有变化才更新”比对的源站字段；source_key/season_code 是身份键不参与。
SCHEDULE_COMPARE_FIELDS = (
    "title_main",
    "title_cn",
    "title_jp",
    "weekday",
    "broadcast_time",
    "broadcast_note",
    "air_date",
    "box_office",
    "work_type",
    "work_tags",
    "image_url",
    "platforms",
    "source_url",
)


def upsert_schedule(db: Session, data: dict) -> tuple[AnimeSchedule, str]:
    """按 (season_code, source_key) 幂等写入一条档期记录。

    - 不存在 -> 新增（added）；
    - 存在且源字段有变化 -> 更新相应字段（updated）；
    - 存在且无变化 -> 保持字段不动（unchanged）。
    三种情况都会刷新 last_synced_at（表示“最近一次被同步确认的时间”）。
    返回 (记录, 动作)；由同步脚本负责提交统计，本函数自带提交保证逐条落库。
    """
    record = db.scalar(
        select(AnimeSchedule).where(
            AnimeSchedule.season_code == data["season_code"],
            AnimeSchedule.source_key == data["source_key"],
        )
    )
    now = datetime.now()
    if record is None:
        record = AnimeSchedule(last_synced_at=now, **data)
        db.add(record)
        db.commit()
        return record, "added"

    changed = [
        field
        for field in SCHEDULE_COMPARE_FIELDS
        if getattr(record, field) != data.get(field)
    ]
    record.last_synced_at = now
    for field in changed:
        setattr(record, field, data.get(field))
    db.commit()
    return record, ("updated" if changed else "unchanged")


# ---------- 档期 ↔ 作品库 关联 ----------

# 档期译名并入作品别名时的别名总量上限：作品别名服务搜索召回，
# 与 import_bangumi 的 MAX_ALIASES_PER_SUBJECT 同量级即可，
# 档期每条最多贡献 3 个译名（中/日/主标题），留足余量。
MAX_CONTENT_ALIASES = 20


def normalize_title_key(text: str | None) -> str:
    """标题归一化（去空白与标点、转小写），用于标题比对。

    与 scripts/fill_schedule_works.py 的 normalize_title 同口径：
    两边的标题来自不同站点（Yuc 档期页 / Bangumi），只有去掉空白、
    标点、大小写差异后才有可比性。

    NFKC（全半角统一）是必需的一步：档期侧写「転生したら剣でしたⅡ」，
    Bangumi 侧写「転生したら剣でしたII」，不统一就会被当成两个标题。
    """
    if not text:
        return ""
    cleaned = unicodedata.normalize("NFKC", str(text))
    cleaned = re.sub(r"[\s　]+", "", cleaned)
    cleaned = re.sub(
        r"[!！?？。.,，、·・:：;；~〜\-—_'\"“”‘’()（）\[\]【】]", "", cleaned
    )
    return cleaned.lower()


def find_content_by_bangumi_id(db: Session, bangumi_id: int | None) -> Content | None:
    """按 Bangumi 条目 id 查作品（唯一索引 uq_contents_bangumi_id）。

    这是档期与作品库之间唯一可靠的关联键：同一部作品在两边是同一个
    条目 id，译名怎么翻译都不影响。
    """
    if not bangumi_id:
        return None
    return db.scalar(select(Content).where(Content.bangumi_id == bangumi_id))


def merge_content_aliases(db: Session, content: Content, names: list[str]) -> list[str]:
    """把给定译名并入作品的 aliases（JSON 数组），去重且限长。

    - 与作品自身 title / title_original 重复的译名跳过（搜索已覆盖）；
    - 与已有别名重复的跳过（按归一化标题比对，中英标点差异不算重复项）；
    - 超过 MAX_CONTENT_ALIASES 时截断尾部（保留先到的）；
    - 有变化才写库并提交，返回最终别名列表。
    """
    existing = list(content.aliases or [])
    seen = {normalize_title_key(item) for item in existing}
    reserved = {
        normalize_title_key(content.title),
        normalize_title_key(content.title_original),
    }
    merged = list(existing)
    changed = False
    for name in names:
        text = (name or "").strip()
        if not text:
            continue
        key = normalize_title_key(text)
        if not key or key in reserved or key in seen:
            continue
        seen.add(key)
        merged.append(text)
        changed = True
    if len(merged) > MAX_CONTENT_ALIASES:
        merged = merged[:MAX_CONTENT_ALIASES]
        changed = True
    if changed:
        content.aliases = merged
        db.commit()
    return merged


def link_schedule_to_content(
    db: Session,
    schedule: AnimeSchedule,
    content: Content,
    *,
    subject_id: int | None = None,
    alias_names: list[str] | None = None,
) -> bool:
    """把档期条目关联到站内作品，并把档期译名并入作品别名。

    - 写回 anime_schedules.content_id（跳转目标）与 bangumi_subject_id
      （关联基准；未给定时取作品的 bangumi_id）；
    - alias_names 里的译名（通常是档期的中/日标题）并入作品 aliases，
      这样全站搜索用任意译名都能搜到这部作品；
    - 返回是否真的产生了变更（无变更不写库）。
    """
    changed = False
    if schedule.content_id != content.id:
        schedule.content_id = content.id
        changed = True
    resolved_subject = subject_id if subject_id is not None else content.bangumi_id
    if resolved_subject and schedule.bangumi_subject_id != resolved_subject:
        schedule.bangumi_subject_id = resolved_subject
        changed = True
    if changed:
        db.commit()
    if alias_names:
        merge_content_aliases(db, content, alias_names)
    return changed


def link_schedules_by_subject_id(
    db: Session, subject_id: int | None, content: Content
) -> list[AnimeSchedule]:
    """反查：把 subject_id 命中的档期条目全部关联到该作品。

    用于「将来收录自动连通」——新作品入库后，档期表里已解析出同一
    Bangumi 条目 id 的那些条目自动补上 content_id，无需再跑回填。
    返回被关联的档期条目。
    """
    if not subject_id:
        return []
    rows = list(
        db.scalars(
            select(AnimeSchedule).where(AnimeSchedule.bangumi_subject_id == subject_id)
        )
    )
    linked: list[AnimeSchedule] = []
    for row in rows:
        if row.content_id == content.id:
            continue
        link_schedule_to_content(
            db,
            row,
            content,
            subject_id=subject_id,
            alias_names=[row.title_main, row.title_cn, row.title_jp],
        )
        linked.append(row)
    return linked


def build_schedule_title_index(db: Session) -> dict[str, dict[str, int]]:
    """构建「归一化标题 → content_id」索引，供档期条目按译名找作品。

    分三类收录（各自独立，冲突只在类内判定）：

    - ``original``：Content.title_original（日文原名）——最强信号，
      与档期的 title_jp 同语种，翻译差异不影响命中；
    - ``title``：Content.title（主标题，中文名优先）——与档期的
      title_main / title_cn 比对；
    - ``alias``：Content.aliases（其它译名）——兜底。

    只收录 ``type == "anime"`` 的作品：档期页全是新番动画，库里同名的
    轻小说 / 游戏 / 漫画是另一部作品，挂上去会把用户带到错误页面。

    同一类里同一归一化标题对应多部作品时整键丢弃（有歧义就不连，
    宁缺勿错）。返回 ``{"original": {...}, "title": {...}, "alias": {...}}``。
    """
    rows = db.execute(
        select(Content.id, Content.title, Content.title_original, Content.aliases).where(
            Content.type == "anime"
        )
    ).all()

    def build(pairs: Iterable[tuple[str | None, int]]) -> dict[str, int]:
        index: dict[str, int] = {}
        ambiguous: set[str] = set()
        for raw, content_id in pairs:
            key = normalize_title_key(raw)
            if not key or key in ambiguous:
                continue
            current = index.get(key)
            if current is None:
                index[key] = content_id
            elif current != content_id:
                index.pop(key, None)
                ambiguous.add(key)
        return index

    return {
        "original": build(
            (row.title_original, row.id) for row in rows if row.title_original
        ),
        "title": build((row.title, row.id) for row in rows if row.title),
        "alias": build(
            (alias, row.id)
            for row in rows
            for alias in (row.aliases or [])
            if alias
        ),
    }


def match_content_for_schedule(
    db: Session, entry: AnimeSchedule, index: dict[str, dict[str, int]]
) -> Content | None:
    """按档期条目的各语种标题在作品库里找对应作品（不联网）。

    命中顺序（先命中先返回，同一优先级内出现多部作品则视为有歧义、
    继续往下一档试）：

    1. title_jp ↔ 作品日文原名；
    2. title_jp ↔ 作品主标题（作品没有中文名时主标题即日文原名）；
    3. title_main / title_cn ↔ 作品主标题；
    4. 三个标题 ↔ 作品别名。

    找不到返回 None（调用方再走 Bangumi 解析那条路）。
    """
    jp = normalize_title_key(entry.title_jp)
    cn_keys = [
        normalize_title_key(entry.title_main),
        normalize_title_key(entry.title_cn),
    ]
    cn_keys = [key for key in cn_keys if key]

    # (索引类别, 档期标题键) 按置信度从高到低排列。
    attempts: list[tuple[str, str]] = []
    if jp:
        attempts.append(("original", jp))
        attempts.append(("title", jp))
    for key in cn_keys:
        attempts.append(("title", key))
    if jp:
        attempts.append(("alias", jp))
    for key in cn_keys:
        attempts.append(("alias", key))

    for kind, key in attempts:
        bucket = index.get(kind) or {}
        content_id = bucket.get(key)
        if content_id is None:
            continue
        content = db.get(Content, content_id)
        if content is not None:
            return content
    return None


def _schedule_filter_stmt(
    season: str | None,
    keyword: str | None,
    weekday: int | None,
    category: str | None = None,
):
    """档期查询的共享过滤构造：档期、分类、星期、关键词（标题/播出说明）。

    分页查询（list_schedules）与整季/整分类查询（list_all_schedules）共用，
    避免两套过滤实现漂移。category 与 season 互斥：给定 category 时忽略 season
    （特殊分类的 season_code 即分类码，但语义上以 category 列为准）。
    """
    stmt = select(AnimeSchedule)
    if category:
        stmt = stmt.where(AnimeSchedule.category == category)
    elif season:
        stmt = stmt.where(AnimeSchedule.season_code == season)
    if weekday is not None:
        stmt = stmt.where(AnimeSchedule.weekday == weekday)
    if keyword:
        pattern = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(
                AnimeSchedule.title_main.like(pattern),
                AnimeSchedule.title_cn.like(pattern),
                AnimeSchedule.title_jp.like(pattern),
                AnimeSchedule.broadcast_note.like(pattern),
            )
        )
    return stmt


def list_all_schedules(
    db: Session,
    *,
    season: str | None = None,
    keyword: str | None = None,
    weekday: int | None = None,
    category: str | None = None,
) -> list[AnimeSchedule]:
    """整季/整分类档期作品（不分页）：页面默认视图按星期/日期分组展示使用。

    排序与 list_schedules 一致：季度档期按星期升序、无星期最后、同星期按主标题；
    特殊分类按 air_date 倒序（新的在前）、无日期最后。
    """
    stmt = _schedule_filter_stmt(season, keyword, weekday, category=category)
    return list(
        db.scalars(
            stmt.order_by(*_schedule_order_clauses(category))
        )
    )


def list_schedules(
    db: Session,
    *,
    season: str | None = None,
    keyword: str | None = None,
    weekday: int | None = None,
    category: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[int, list[AnimeSchedule]]:
    """分页查询档期作品：可按档期、分类、星期、关键词（标题/播出说明）筛选。

    排序分两种维度：
    - 季度档期：星期几升序（便于按周一到周日浏览），未解析出星期的排在最后，
      同星期内按主标题排序；
    - 特殊分类：按 air_date 倒序（最新播出/上映在前），无日期的（仅季度描述
      如「2027冬」）排最后，同日按主标题。
    """
    stmt = _schedule_filter_stmt(season, keyword, weekday, category=category)

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = list(
        db.scalars(
            stmt.order_by(*_schedule_order_clauses(category))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return total, items


def _schedule_order_clauses(category: str | None) -> tuple:
    """按查询维度给出排序子句：特殊分类按日期倒序，季度档期按星期升序。"""
    if category:
        return (
            AnimeSchedule.air_date.is_(None),  # 有日期的排前（SQLite False 在前）
            AnimeSchedule.air_date.desc(),
            AnimeSchedule.title_main.asc(),
        )
    return (
        AnimeSchedule.weekday.is_(None),
        AnimeSchedule.weekday.asc(),
        AnimeSchedule.title_main.asc(),
    )


def get_schedule(db: Session, schedule_id: int) -> AnimeSchedule | None:
    """按主键查询档期作品；不存在返回 None（由路由层转 404）。"""
    return db.get(AnimeSchedule, schedule_id)


def list_schedule_seasons(db: Session) -> list[dict]:
    """已同步的档期列表：档期码、作品数、最近同步时间，按档期新到旧排序。

    只返回季度档期（category 为空）；特殊分类（未上线新番/剧场版ova与特别篇/
    大陆引进剧场版）由 list_schedule_categories 单独给出，避免混进季度导航。
    """
    rows = db.execute(
        select(
            AnimeSchedule.season_code,
            func.count().label("count"),
            func.max(AnimeSchedule.last_synced_at).label("last_synced_at"),
        )
        .where(AnimeSchedule.category.is_(None))
        .group_by(AnimeSchedule.season_code)
        .order_by(AnimeSchedule.season_code.desc())
    ).all()
    return [
        {
            "season_code": row.season_code,
            "count": row.count,
            "last_synced_at": row.last_synced_at.isoformat(sep=" ", timespec="seconds")
            if row.last_synced_at
            else None,
            "category": None,
        }
        for row in rows
    ]


def list_schedule_categories(db: Session) -> list[dict]:
    """特殊档期分类列表（固定三项），带各自已同步作品数；无数据的分类 count 为 0。

    展示顺序与 SCHEDULE_CATEGORY_LABELS 保持一致；季度档期不在此列。
    """
    rows = db.execute(
        select(AnimeSchedule.category, func.count().label("count"))
        .where(AnimeSchedule.category.isnot(None))
        .group_by(AnimeSchedule.category)
    ).all()
    counts = {row.category: row.count for row in rows}
    return [
        {"code": code, "label": label, "count": counts.get(code, 0)}
        for code, label in SCHEDULE_CATEGORY_LABELS.items()
    ]


def latest_schedule_season(db: Session) -> str | None:
    """最新已同步档期码（档期码本身按年月递增，字符串倒序即新到旧）。

    只取季度档期（category 为空）：特殊分类的码（unreleased 等）按字典序会
    排在 YYYYMM 之前/之后造成误判，必须排除。
    """
    return db.scalar(
        select(AnimeSchedule.season_code)
        .where(AnimeSchedule.category.is_(None))
        .order_by(AnimeSchedule.season_code.desc())
        .limit(1)
    )


def create_sync_run(db: Session, *, season_code: str | None, mode: str) -> ScheduleSyncRun:
    """开始一次同步运行记录（dry-run 与 apply 都会记录）。"""
    run = ScheduleSyncRun(season_code=season_code, mode=mode, started_at=datetime.now())
    db.add(run)
    db.commit()
    return run


def finish_sync_run(db: Session, run: ScheduleSyncRun, *, summary: dict) -> ScheduleSyncRun:
    """写入一次同步的统计结果并结束运行记录。

    summary 允许只包含部分统计键，未提供的保持原值。
    """
    for field in (
        "pages_fetched",
        "parsed",
        "valid",
        "added",
        "updated",
        "unchanged",
        "duplicates",
        "skipped",
        "failed",
    ):
        if field in summary:
            setattr(run, field, summary[field])
    run.message = summary.get("message")
    run.finished_at = datetime.now()
    db.commit()
    return run


def list_sync_runs(db: Session, limit: int = 50) -> tuple[int, list[ScheduleSyncRun]]:
    """同步运行记录：最新在前，返回 (总数, 截断后的记录)。"""
    total = db.scalar(select(func.count()).select_from(ScheduleSyncRun)) or 0
    runs = list(
        db.scalars(
            select(ScheduleSyncRun).order_by(ScheduleSyncRun.id.desc()).limit(limit)
        )
    )
    return total, runs


# ---------- 统一「数据同步」任务运行记录（数据管理 → 数据同步） ----------
#
# 与上面的 ScheduleSyncRun（档期同步专用）并存、互不影响：
# 这里记录的是管理端「数据同步」页发起的三类数据源同步（预览与正式都记录）。

# finish_sync_task_run 允许写入的计数列；未提供的列保持原值。
_SYNC_TASK_COUNT_FIELDS = (
    "added",
    "updated",
    "unchanged",
    "duplicates",
    "skipped",
    "pending",
    "failed",
)


def create_sync_task_run(
    db: Session,
    *,
    task_key: str,
    source_label: str,
    scope: str,
    mode: str,
    trigger: str = "manual",
    actor_id: int | None = None,
) -> SyncTaskRun:
    """开始一次同步任务运行记录（预览与正式都会记录），status 初始为 running。"""
    run = SyncTaskRun(
        task_key=task_key,
        source_label=source_label,
        scope=scope,
        mode=mode,
        trigger=trigger,
        status="running",
        started_at=datetime.now(),
        actor_id=actor_id,
    )
    db.add(run)
    db.commit()
    return run


def get_sync_task_run(db: Session, run_id: int) -> SyncTaskRun | None:
    """按主键查询运行记录；不存在返回 None（由路由层决定如何提示）。"""
    return db.get(SyncTaskRun, run_id)


def has_running_sync_task_run(
    db: Session, task_key: str, *, stale_after_seconds: int = 600
) -> bool:
    """该数据源是否已有未结束的同步在跑（用于拒绝重复发起）。

    超过 stale_after_seconds 仍未结束的记录视为僵死（进程异常退出遗留），
    不再拦截，避免一次异常把该数据源永久锁死。
    """
    cutoff = datetime.now() - timedelta(seconds=stale_after_seconds)
    stmt = (
        select(SyncTaskRun.id)
        .where(
            SyncTaskRun.task_key == task_key,
            SyncTaskRun.status == "running",
            SyncTaskRun.started_at >= cutoff,
        )
        .limit(1)
    )
    return db.scalar(stmt) is not None


def finish_sync_task_run(
    db: Session,
    run: SyncTaskRun,
    *,
    status: str,
    counts: dict | None = None,
    message: str | None = None,
    details: list | None = None,
) -> SyncTaskRun:
    """写入一次同步的最终状态与统计，并结束运行记录。

    counts 允许只包含部分计数键，未提供的保持原值；details 为逐条结果快照。
    """
    for field in _SYNC_TASK_COUNT_FIELDS:
        if counts and field in counts:
            setattr(run, field, int(counts[field] or 0))
    run.status = status
    run.message = message
    if details is not None:
        run.details = list(details)
    run.finished_at = datetime.now()
    db.commit()
    return run


def list_sync_task_runs(
    db: Session, *, limit: int = 20, task_key: str | None = None
) -> tuple[int, list[SyncTaskRun]]:
    """同步任务历史：最新在前，可按数据源筛选，返回 (总数, 截断后的记录)。"""
    conditions = []
    if task_key:
        conditions.append(SyncTaskRun.task_key == task_key)
    total = db.scalar(select(func.count()).select_from(SyncTaskRun).where(*conditions)) or 0
    rows = list(
        db.scalars(
            select(SyncTaskRun)
            .where(*conditions)
            .order_by(SyncTaskRun.id.desc())
            .limit(limit)
        )
    )
    return total, rows


# ---------- 管理端数据维护（作品 / 资讯 / 新番档期） ----------
#
# 面向「测试管理平台 → 数据管理」的查询与删除。
# 只做单表按主键删除，不做跨表级联清理，也不触碰其它模块的数据。
# 既有只读查询（list_contents / list_articles / list_schedules 等）保持不变。


def count_contents(db: Session) -> int:
    """作品（内容）总条数。"""
    return db.scalar(select(func.count()).select_from(Content)) or 0


def count_schedules(db: Session) -> int:
    """新番档期条目总条数。"""
    return db.scalar(select(func.count()).select_from(AnimeSchedule)) or 0


def count_schedule_seasons(db: Session) -> int:
    """已同步的季度档期数量（不同 season_code 的个数）。

    只数季度档期（category 为空）：特殊分类的 season_code 是分类码
    （unreleased 等），不是“档期”，混进来会让「覆盖 N 个档期」虚高。
    """
    return db.scalar(
        select(func.count(func.distinct(AnimeSchedule.season_code))).where(
            AnimeSchedule.category.is_(None)
        )
    ) or 0


def count_schedule_categories(db: Session) -> int:
    """已同步的特殊档期分类数量（有数据的分类个数，最多 3）。"""
    return db.scalar(
        select(func.count(func.distinct(AnimeSchedule.category))).where(
            AnimeSchedule.category.isnot(None)
        )
    ) or 0


def _delete_by_ids(db: Session, model, ids) -> int:
    """按主键批量删除，返回实际删除行数；ids 为空时不做任何写操作。

    ids 先去重再删除，避免同一 id 重复提交导致行数统计偏差。
    """
    cleaned = sorted({int(item) for item in ids})
    if not cleaned:
        return 0
    result = db.execute(sa_delete(model).where(model.id.in_(cleaned)))
    db.commit()
    return result.rowcount or 0


# 作品被删除时要一起清理的弱关联表（都没有外键级联，见各模型注释）。
# 刻意不含 content_submissions：词条申请是独立生命周期的审核记录，
# 它的 content_id 是「通过后写入的作品」，删作品不该吞掉审核历史。
_CONTENT_WEAK_ASSOCIATIONS = (
    ContentTag,
    ContentStudio,
    ContentFact,
    ContentCast,
    ContentCredit,
    ContentEntityLink,
    ContentFavorite,
    ContentViewHistory,
    UserSiteImport,
    ArticleContentLink,
)


def delete_contents(db: Session, ids) -> int:
    """删除作品条目及其弱关联（数据管理 → 作品数据）。返回删除行数。

    弱关联（标签 / 公司 / 信息 / 声优 / 制作 / 作者关联 / 收藏 / 浏览记录 /
    同步记录 / 资讯关联）一并清掉：否则标签计数会长期虚高（线上曾出现点 `TV`
    出 2974 条、可见作品远少于此），「按标签反查」也会列出空壳。

    ids 先去重再删除，避免同一 id 重复提交导致行数统计偏差。
    """
    cleaned = sorted({int(item) for item in ids})
    if not cleaned:
        return 0
    for model in _CONTENT_WEAK_ASSOCIATIONS:
        db.execute(sa_delete(model).where(model.content_id.in_(cleaned)))
    result = db.execute(sa_delete(Content).where(Content.id.in_(cleaned)))
    db.commit()
    return result.rowcount or 0


def delete_articles(db: Session, ids) -> int:
    """删除资讯条目（数据管理 → 资讯数据）。返回删除行数。"""
    return _delete_by_ids(db, Article, ids)


def delete_schedules(db: Session, ids) -> int:
    """删除新番档期条目（数据管理 → 新番档期）。返回删除行数。"""
    return _delete_by_ids(db, AnimeSchedule, ids)


def search_articles_page(
    db: Session,
    *,
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
    published_only: bool = False,
) -> tuple[int, list[Article]]:
    """管理端资讯分页查询：标题/摘要/正文包含匹配（不区分大小写）。

    默认包含未发布文章（管理视角），排序与列表页一致：发布时间新到旧。
    """
    stmt = select(Article)
    if published_only:
        stmt = stmt.where(Article.is_published.is_(True))
    if keyword:
        pattern = f"%{keyword.lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Article.title).like(pattern),
                func.lower(Article.summary).like(pattern),
                func.lower(Article.body).like(pattern),
            )
        )
    stmt = stmt.order_by(Article.published_at.desc(), Article.id.desc())

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = list(
        db.scalars(stmt.offset((page - 1) * page_size).limit(page_size))
    )
    return total, items


# ---------- 上传目录容量护栏的反查（app/media.enforce_storage_caps 用） ----------


def list_cover_reference_names(db: Session) -> set[str]:
    """contents 引用的本站封面文件名集合（/covers/<名> 的「名」）。

    容量清理的「免死名单」：集合内的原图绝不被清理；派生图（thumbs/full）
    本就可再生，不进名单。
    """
    rows = db.execute(
        select(Content.image_url).where(Content.image_url.is_not(None))
    ).all()
    # 待审核提案里暂存的封面也算「被引用」，否则容量巡检会把它当孤儿文件清掉。
    pending_covers = db.execute(
        select(ContentSubmission.cover_image_url).where(
            ContentSubmission.cover_image_url.is_not(None),
            ContentSubmission.status == SUBMISSION_STATUS_PENDING,
        )
    ).all()
    names: set[str] = set()
    for (url,) in list(rows) + list(pending_covers):
        if url and url.startswith("/covers/"):
            name = url.rpartition("/")[2]
            if name:
                names.add(name)
    return names


def list_avatar_reference_names(db: Session) -> set[str]:
    """users 引用的本站头像文件名集合（/avatars/<名> 的「名」）。"""
    rows = db.execute(
        select(User.avatar_url).where(User.avatar_url.is_not(None))
    ).all()
    names: set[str] = set()
    for (url,) in rows:
        if url and url.startswith("/avatars/"):
            name = url.rpartition("/")[2]
            if name:
                names.add(name)
    return names
