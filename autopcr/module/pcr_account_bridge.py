"""pcr-account 适配层：autopcr 的登录凭据统一来自共享的 ``pcr_account``。

autopcr 仍保留自己的账号配置（昵称、日常配置、结果文件）以及自己的
``core.pcrclient`` / ``DataMgr``；这里只负责账号凭据这一层：

- 把 autopcr 的 owner（数字 QQ/vuin，或 ``g<群号>``）映射到 pcr_account 的
  ``user_id``；
- 从 pcr_account 的账号库读取凭据（B 服有续期账密时优先用续期账密，否则用
  uid/access_key；渠道服用 login_id/token）；
- web 绑定 / 修改账号时调用 pcr_account 的绑定接口，写回同一份账号库；
- 兼容旧版 autopcr 账号文件：免登录 / 渠道服凭据可以直接导入 pcr_account，
  B 站账密在首次 B 站登录成功后回写。

pcr_account 只在运行时按需 import，避免在 Hoshino 加载顺序里于 import 阶段
触发 ``configure_service()``；未安装 pcr-account 时旧版本地凭据仍可使用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Tuple

from ..constants import BSDK, BSDKNOLOGIN, CHANNEL_OPTION, QSDK
from ..core.sharedsession import SharedSessionBinding
from ..util.logger import instance as logger


class BridgeError(Exception):
    """适配层错误，调用方会转换成各自的业务异常。"""


class PcrAccountUnavailable(BridgeError):
    """当前环境没有可用的 pcr-account 包。"""


@dataclass
class Credentials:
    channel: str
    username: str
    password: str
    source: str  # "pcr" | "legacy"
    pcr_account_id: Optional[int] = None


def is_group_qid(qid: str) -> bool:
    return str(qid).startswith("g")


def user_id_for(qid: str) -> int:
    """autopcr 的账号 owner 转成 pcr_account 的 ``user_id``。

    群账号使用负的群号，和真实用户的正数 QQ/vuin 区分开；pcr-account 插件
    的绑定指令只操作正数用户，不会碰到这些群账号。
    """
    qid = str(qid)
    if is_group_qid(qid):
        if not qid[1:].isdigit():
            raise BridgeError(f"无效的群账号标识：{qid}")
        return -int(qid[1:])
    try:
        return int(qid)
    except ValueError as exc:
        raise BridgeError(f"无效的账号标识：{qid}") from exc


async def get_service():
    """取 pcr_account 进程级单例（Hoshino 里由 pcr-account 插件壳初始化）。"""
    try:
        from pcr_account import get_ready_service
    except ImportError as exc:
        raise PcrAccountUnavailable(
            "未安装 pcr-account，无法共享账号；请先在 HoshinoBot 的虚拟环境安装 "
            "pcr-account（或启用 pcr-account 插件）"
        ) from exc
    return await get_ready_service()


async def list_accounts(qid: str):
    service = await get_service()
    return await service.list_accounts(user_id_for(qid))


async def find_account(qid: str, pcr_account_id: Optional[int]):
    if not pcr_account_id:
        return None
    for account in await list_accounts(qid):
        if account.id == pcr_account_id:
            return account
    return None


async def find_account_for_data(qid: str, data: Any):
    """按 autopcr 账号文件里的 ``pcr_account_id`` 取共享账号记录。"""
    return await find_account(qid, getattr(data, "pcr_account_id", 0))


def channel_of(row: Any) -> str:
    """pcr_account 记录对应 autopcr 的哪个平台选项。"""
    if row.platform == 0:
        return BSDK if row.refresh else BSDKNOLOGIN
    if row.platform == 1:
        return QSDK
    return ""


def display_credentials(row: Any) -> Tuple[str, str, bool]:
    """返回 ``(username, channel, has_password)``，供网页端展示。"""
    if row.platform == 0:
        if row.refresh:
            return row.refresh, BSDK, bool(row.password or row.refresh)
        return row.account or "", BSDKNOLOGIN, bool(row.password)
    if row.platform == 1:
        return row.account or "", QSDK, bool(row.password)
    # 台服不在 autopcr 的平台选项里
    return row.account or "", channel_of(row), bool(row.password)


async def resolve_credentials(qid: str, data: Any) -> Credentials:
    """解析 autopcr 账号记录当前可用的登录凭据。

    已关联 pcr_account 的账号只从 pcr_account 取凭据；尚未迁移的旧账号回退到
    账号文件里的本地字段，保证升级后旧文件仍能跑，直到迁移或重新保存。
    """
    pcr_account_id = getattr(data, "pcr_account_id", 0) or 0
    if pcr_account_id:
        service = await get_service()
        row = await find_account(qid, pcr_account_id)
        if row is None:
            legacy_username = getattr(data, "username", "")
            legacy_password = getattr(data, "password", "")
            if legacy_username and legacy_password:
                return _legacy_credentials(data)
            raise BridgeError("关联的 pcr-account 账号已不存在，请在网页端重新填写账号密码")
        return await _credentials_from_row(service, row)

    legacy_username = getattr(data, "username", "")
    legacy_password = getattr(data, "password", "")
    if legacy_username and legacy_password:
        return _legacy_credentials(data)
    raise BridgeError("账号尚未配置登录凭据，请在网页端填写账号密码")


async def shared_session_for(qid: str, data: Any) -> Optional[SharedSessionBinding]:
    """为已关联 pcr-account 的账号构造共享登录会话绑定。

    未关联的旧账号、pcr-account 不可用、旧版 pcr-account 没有共享会话接口或
    关联记录已不存在时返回 ``None``，调用方据此完全沿用原来的登录流程。
    这里任何失败都不应阻止用旧凭据路径登录。
    """
    pcr_account_id = getattr(data, "pcr_account_id", 0) or 0
    if not pcr_account_id:
        return None
    try:
        service = await get_service()
    except PcrAccountUnavailable:
        return None
    except Exception as exc:  # noqa: BLE001 - 共享会话不可用时回退旧登录流程
        logger.warning(f"读取 pcr-account 共享会话失败，沿用旧登录流程：{exc}")
        return None
    try:
        shared = getattr(service, "shared_sessions", None)
        if shared is None:
            # 旧版 pcr-account（例如 0.2.0）没有共享登录会话接口。
            return None
        if not all(
            hasattr(shared, name)
            for name in ("key", "pending_key", "request", "login")
        ):
            return None
        user_id = user_id_for(qid)
        row = None
        for account in await service.list_accounts(user_id):
            if account.id == pcr_account_id:
                row = account
                break
        if row is None:
            return None
        platform = getattr(row, "platform", None)
        if platform not in (0, 1):
            # 台服等不在 autopcr 共享会话范围内。
            return None
        try:
            from pcr_account import expires_at_from_daily_reset as expires_at
        except Exception:  # noqa: BLE001 - 旧版/精简接口时用等价实现
            expires_at = None
        identifier = getattr(row, "account", None) or (
            f"user:{getattr(row, 'user_id', user_id)}:"
            f"{getattr(row, 'id', pcr_account_id)}"
        )
        return SharedSessionBinding(
            shared,
            platform=platform,
            viewer_id=getattr(row, "viewer_id", None),
            pending_identifier=identifier,
            login_uid=identifier,
            expires_at_from_daily_reset=expires_at,
        )
    except Exception as exc:  # noqa: BLE001 - 共享会话不可用时回退旧登录流程
        logger.warning(f"共享登录会话接口不可用，沿用旧登录流程：{exc}")
        return None


def _legacy_credentials(data: Any) -> Credentials:
    channel = getattr(data, "channel", BSDK)
    if channel not in CHANNEL_OPTION:
        channel = BSDK
    return Credentials(
        channel=channel,
        username=getattr(data, "username", ""),
        password=getattr(data, "password", ""),
        source="legacy",
        pcr_account_id=None,
    )


async def _credentials_from_row(service: Any, row: Any) -> Credentials:
    if row.platform == 0:
        if row.refresh:
            refresh = await service.store.query_refresh(row.refresh)
            if refresh is not None and refresh.password:
                return Credentials(
                    channel=BSDK,
                    username=row.refresh,
                    password=refresh.password,
                    source="pcr",
                    pcr_account_id=row.id,
                )
        if row.account and row.password:
            return Credentials(
                channel=BSDKNOLOGIN,
                username=row.account,
                password=row.password,
                source="pcr",
                pcr_account_id=row.id,
            )
        raise BridgeError("pcr-account 中的 B 服账号缺少可用凭据，请重新绑定")
    if row.platform == 1:
        if row.account and row.password:
            return Credentials(
                channel=QSDK,
                username=row.account,
                password=row.password,
                source="pcr",
                pcr_account_id=row.id,
            )
        raise BridgeError("pcr-account 中的渠道服账号缺少可用凭据，请重新绑定")
    raise BridgeError("autopcr 暂不支持台服账号")


async def bind_account(qid: str, username: str, password: str, channel: str):
    """按 autopcr 的平台选项把凭据绑定到 pcr_account，返回账号记录。"""
    if channel not in CHANNEL_OPTION:
        raise BridgeError(f"未知服务器：{channel}")
    service = await get_service()
    user_id = user_id_for(qid)
    try:
        if channel == BSDK:
            outcome = await service.bind_by_password(user_id, username, password)
        elif channel == BSDKNOLOGIN:
            outcome = await service.bind_by_access_key(user_id, username, password)
        else:
            outcome = await service.bind_by_channel(user_id, username, password)
    except BridgeError:
        raise
    except Exception as exc:  # noqa: BLE001 - 把 pcr_account / pcr_client 的异常转成可读提示
        message = str(exc) or exc.__class__.__name__
        logger.warning(f"pcr-account 绑定失败：{message}")
        raise BridgeError(message or "绑定失败，请检查账号密码和网络后重试") from exc
    return outcome.account


async def delete_binding(qid: str, pcr_account_id: Optional[int]) -> None:
    """解绑并清理 pcr_account 里的账号记录与登录缓存。"""
    if not pcr_account_id:
        return
    service = await get_service()
    user_id = user_id_for(qid)
    target = None
    for account in await service.list_accounts(user_id):
        if account.id == pcr_account_id:
            target = account
            break
    if target is None:
        return
    await service.store.delete_account(user_id, pcr_account_id)
    try:
        service.session.forget(target)
    except Exception:  # noqa: BLE001 - 清缓存失败不影响解绑
        logger.exception("清理 pcr-account 登录缓存失败")


async def set_default_binding(qid: str, pcr_account_id: Optional[int]) -> None:
    if not pcr_account_id:
        return
    service = await get_service()
    user_id = user_id_for(qid)
    await service.store.set_default_account(user_id, pcr_account_id)


async def remember_game_profile(
    qid: str,
    pcr_account_id: Optional[int],
    viewer_id: Any,
    user_name: Any,
) -> None:
    """登录成功后把游戏 ID / 昵称回写共享账号库，补全旧账号迁移缺失的资料。"""
    if not pcr_account_id or not viewer_id:
        return
    try:
        viewer_id = int(viewer_id)
    except (TypeError, ValueError):
        return
    service = await get_service()
    user_id = user_id_for(qid)
    values = {
        "id": pcr_account_id,
        "viewer_id": viewer_id,
    }
    if user_name:
        values["name"] = str(user_name)
    await service.store.add_account(user_id, values)


async def remember_bili_login(
    qid: str,
    uid: str,
    access_key: str,
    bili_account: str,
    bili_password: str,
    pcr_account_id: Optional[int] = None,
) -> Optional[int]:
    """记录 B 站账密登录得到的最新 ``uid`` / ``access_key``。

    - 已关联的账号按 id 更新 access_key；
    - 旧版本地账号首次登录成功后创建/匹配 pcr_account 记录，供后续共享。
    """
    from pcr_account import RefreshAccount

    service = await get_service()
    user_id = user_id_for(qid)
    values = {
        "platform": 0,
        "account": str(uid),
        "password": access_key,
        "refresh": bili_account,
    }
    target_id = pcr_account_id or None
    if target_id is None:
        for existing in await service.list_accounts(user_id):
            if existing.platform != 0:
                continue
            if existing.refresh == bili_account or existing.account == str(uid):
                target_id = existing.id
                break
    if target_id is not None:
        values["id"] = target_id

    saved = await service.store.add_account(user_id, values)
    if saved is None and target_id is not None:
        saved = await find_account(qid, target_id)
    if saved is None:
        raise BridgeError("写入 pcr-account 账号库失败")

    await service.store.add_refresh(RefreshAccount(account=bili_account, password=bili_password))
    return saved.id
