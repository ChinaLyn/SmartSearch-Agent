"""各类数据源。web/picture 默认启用，post/user 为旧项目能力的可选移植。"""

from .base import SourceError, dedupe_key, domain_of

__all__ = ["SourceError", "dedupe_key", "domain_of"]