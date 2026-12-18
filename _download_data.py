"""兼容入口：数据下载已迁移到共享的 ``pcr-data``。

等价于 ``python -m pcr_data download``；数据目录由 ``PCR_DATA_DIR`` 决定
（默认 ``~/.pcr_data``），首次运行会把旧 ``cache/`` 里的数据迁移合并进来。
"""

import asyncio

from autopcr.db import pcr_data_bridge


async def main():
    service = await pcr_data_bridge.get_service()
    summary = await service.download_all()
    print(summary.text())


if __name__ == "__main__":
    asyncio.run(main())
