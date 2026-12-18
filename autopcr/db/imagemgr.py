#type: ignore
from pathlib import Path
from PIL import Image

from ..constants import URL_PREFIX
from . import pcr_data_bridge


class imagemgr:
    def __init__(self):
        self.ver = None

    @property
    def path(self) -> Path:
        return pcr_data_bridge.image_dir()

    async def update_image(self, mgr):
        self.ver = getattr(mgr, "ver", None)

    def get_image_path(self, prefix: str, image_name: str) -> Path:
        return self.path / f"{prefix}_{image_name}"

    async def get_image(self, prefix: str, image_name: str) -> Image:
        service = await pcr_data_bridge.get_service()
        return await service.get_image(prefix, image_name)

    def unit_icon_url(self, unit_id: int, star: int = 3) -> str:
        if unit_id > 100000:
            unit_id //= 100
        star = next((s for s in [6, 3, 1] if s <= star), 3)
        unit = unit_id * 100 + star * 10 + 1
        url = f"{URL_PREFIX}/image/unit_icon_unit_{unit}.png"
        return url

    async def unit_icon(self, unit_id: int, star: int = 3) -> Image:
        service = await pcr_data_bridge.get_service()
        return await service.get_unit_icon(unit_id, star)

    async def ex_equip_icon(self, equip_id: int) -> Image:
        service = await pcr_data_bridge.get_service()
        return await service.get_ex_equip_icon(equip_id)


# should lock before use
instance = imagemgr()
