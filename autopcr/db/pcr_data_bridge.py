"""pcr-data 适配层：autopcr 的游戏数据、清单、图片与识别模板统一来自共享的 ``pcr_data``。

autopcr 仍保留自己的 SQLAlchemy 模型（``db/database.py`` / ``db/models.py``）、
识别算法（``util/unit_recognizer.py``）和业务缓存（``cache/`` 下的 token、
账号配置、JJC 记录等）；这里只负责把数据获取这一层接到 pcr-data：

- 数据目录由 pcr-data 的进程级单例决定（``PCR_DATA_DIR``，默认 ``~/.pcr_data``），
  与 pcr-data 插件壳、其它插件共用同一份数据库、资源清单、图片和识别模板；
- 首次启动时如果 pcr-data 目录里还没有数据，会把 autopcr 旧 ``cache/`` 里的
  数据库 / 清单 / 图片 / 识别模板迁移合并进去（幂等，不覆盖已有文件）；
- pcr_data 只在运行时按需 import，避免在 Hoshino 加载顺序里于 import 阶段
  触发 ``configure_service()``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..constants import CACHE_DIR
from ..util.logger import instance as logger


class PcrDataUnavailable(Exception):
    """当前环境没有可用的 pcr-data 包。"""


_migration_checked = False


def _import_pcr_data():
    try:
        import pcr_data
    except ImportError as exc:
        raise PcrDataUnavailable(
            "未安装 pcr-data，无法读取游戏数据；请先在 HoshinoBot 的虚拟环境安装 "
            "pcr-data（或启用 pcr-data 插件）"
        ) from exc
    return pcr_data


async def get_service():
    """取 pcr_data 进程级单例，并在首次调用时迁移 autopcr 旧缓存。"""
    pcr_data = _import_pcr_data()
    service = await pcr_data.get_ready_service()
    await _ensure_legacy_cache_migrated(service)
    return service


def get_settings():
    """同步读取当前 pcr-data 数据目录配置（供识别模板路径等使用）。"""
    pcr_data = _import_pcr_data()
    if pcr_data.has_service():
        return pcr_data.get_service().settings
    return pcr_data.DataSettings.load()


def recognizer_path() -> Path:
    return get_settings().recognizer_path


def image_dir() -> Path:
    return get_settings().image_dir


async def _ensure_legacy_cache_migrated(service: Any) -> None:
    global _migration_checked
    if _migration_checked:
        return
    _migration_checked = True

    migrate = getattr(service, "migrate_from_autopcr", None)
    if migrate is None:
        return

    # 只在 pcr-data 目录里还没有数据库时自动迁移旧缓存（与 pcr-account 首次导入旧库一致）；
    # 之后如果还想合并旧缓存里的图片/模板，可以手动执行 python -m pcr_data migrate。
    from pcr_data import latest_cached_version

    if latest_cached_version(service.settings.db_dir) is not None:
        return

    cache_dir = Path(CACHE_DIR).expanduser()
    if not cache_dir.is_dir():
        return
    try:
        if cache_dir.resolve() == Path(service.settings.data_dir).expanduser().resolve():
            return
        if not any(
            (cache_dir / name).exists()
            for name in ("db", "manifest", "image", "unit_recognizer.pkl")
        ):
            return
        summary = await migrate(cache_dir)
    except Exception as exc:  # noqa: BLE001 - 迁移失败不阻断启动，仍可按空缓存重新下载
        logger.warning(f"从 autopcr 旧缓存迁移到 pcr-data 失败：{exc}")
        return

    if (
        summary.db_copied
        or summary.manifest_copied
        or summary.image_copied
        or summary.recognizer_added
    ):
        logger.info(f"已从 autopcr 旧缓存迁移到 pcr-data：\n{summary.text()}")
