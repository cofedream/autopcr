from . import pcr_data_bridge
from .database import db
from .dbmgr import instance as dbmgr
from .imagemgr import instance as imagemgr


async def db_start():
    """确保数据库可用并挂到 autopcr 的 ORM 上。

    数据库的版本选择、下载与表名还原统一由 pcr-data 负责；这里只把
    pcr-data 准备好的数据库路径交给 autopcr 自己的 ``dbmgr`` 使用。
    """
    service = await pcr_data_bridge.get_service()
    db_path = await service.ensure_database(load_manifest=False)
    version = int(service.database.ver)
    dbmgr.open_database(db_path, version)
    db.update(dbmgr)
    imagemgr.ver = version

async def do_update_database() -> int:
    """检查线上最新版本并更新数据库（由 pcr-data 完成下载与表名还原）。"""
    service = await pcr_data_bridge.get_service()
    await service.ensure_database(force_update=True, load_manifest=False)
    return int(service.database.ver)
