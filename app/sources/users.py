"""站内用户检索（可选）：对应旧项目 UserDataSource，直连 MySQL。

默认不启用；需要 `uv sync --extra legacy` 安装 pymysql，并配置 MYSQL_DSN。
"""

import asyncio
from typing import List

from ..core.config import Settings
from ..core.models import ResultItem
from .base import SourceError


def _query_sync(parts: dict, text: str, limit: int) -> List[ResultItem]:
    try:
        import pymysql
    except ImportError as exc:
        raise SourceError(
            "未安装 pymysql，请执行 `uv sync --extra legacy` 后重启服务"
        ) from exc

    conn = pymysql.connect(
        host=parts["host"],
        port=parts["port"],
        user=parts["user"],
        password=parts["password"],
        database=parts["database"],
        charset="utf8mb4",
        connect_timeout=5,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cursor:
            like = f"%{text}%"
            cursor.execute(
                "SELECT id, `userName`, `userAccount`, `userProfile`, `userAvatar` "
                "FROM `user` WHERE `isDelete` = 0 "
                "AND (`userName` LIKE %s OR `userProfile` LIKE %s) LIMIT %s",
                (like, like, limit),
            )
            rows = cursor.fetchall()
    finally:
        conn.close()

    return [
        ResultItem(
            title=(row.get("userName") or row.get("userAccount") or "匿名用户")[:60],
            url="",
            snippet=(row.get("userProfile") or "").strip()[:200],
            source="站内用户",
            kind="user",
            extra={
                "account": row.get("userAccount") or "",
                "avatar": row.get("userAvatar") or "",
            },
        )
        for row in rows
    ]


async def search(settings: Settings, text: str, limit: int = 5) -> List[ResultItem]:
    parts = settings.mysql_parts
    if not parts:
        raise SourceError("未配置 MYSQL_DSN")
    try:
        return await asyncio.to_thread(_query_sync, parts, text, limit)
    except SourceError:
        raise
    except Exception as exc:  # pymysql 的异常种类较多，统一转成可展示的错误
        raise SourceError(f"MySQL 查询失败：{exc}") from exc