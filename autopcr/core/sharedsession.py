"""autopcr 对 pcr-account 共享登录会话的适配与判断工具。

autopcr 不依赖 pcr-account 的 ``BCRClient``，只通过
``SharedSessions`` 的公开接口（``key`` / ``pending_key`` / ``login`` /
``request`` 与租约）在锁内采用、发布会话。这个模块本身不 import
``pcr_account``，方便旧版 pcr-account（没有共享会话接口）时直接回退到
autopcr 原来的登录流程，也方便测试替换成假共享会话。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from time import time
from typing import Any, Optional

#: 会话失效的 ``result_code``：201 协议会话失效 / 4 / 6002（B 服实际返回）。
SESSION_EXPIRED_RESULT_CODES = frozenset({201, 4, 6002})
#: ``server_error.status == 3`` 表示会话过期（autopcr 原来据此重登）。
SESSION_EXPIRED_STATUS = 3
#: 服务端要求「回到标题界面」时消息里会带这几个字。
SESSION_EXPIRED_MESSAGE_HINT = "回到标题界面"
#: 需要退出登录并重试的会话失效 result_code；与 autopcr 原有 6002/4 重试
#: 语义一致（201 等其它会话失效信号仍按失败处理）。
SESSION_RETRY_RESULT_CODES = frozenset({4, 6002})
#: 顶号失效后非显式自动请求快速失败时的统一错误消息。
SESSION_TAKEN_OVER_MESSAGE = "当前账号已在其他设备登录，请稍后重试"
#: 任务执行中途检测到会话丢失时停止任务的统一错误消息。
TASK_SESSION_LOST_MESSAGE = "当前任务执行中会话已失效，已停止任务"

#: 手动网页动作（例如 ``do_daily`` / ``do_single``）的请求上下文标记。
#: 只有被显式标记的动作在启动时发现共享会话因顶号失效才允许强制重登；
#: 普通后台请求、只读/元数据网页请求不在这个上下文里。
_EXPLICIT_SESSION_ACTION: ContextVar[bool] = ContextVar(
    "autopcr_explicit_session_action", default=False
)


def is_explicit_session_action() -> bool:
    """当前协程上下文是否处于显式动作（手动网页动作）。"""
    return bool(_EXPLICIT_SESSION_ACTION.get())


@contextmanager
def explicit_session_action():
    """标记当前请求上下文是显式动作，允许启动时忽略顶号失效强制重登。"""
    token = _EXPLICIT_SESSION_ACTION.set(True)
    try:
        yield
    finally:
        _EXPLICIT_SESSION_ACTION.reset(token)


def is_session_expired_error(exc: BaseException) -> bool:
    """判断一次 API 失败是不是「会话失效」，而不是普通业务错误。

    与 pcr-account 的判断保持一致：``result_code`` 为 201 / 4 / 6002、
    ``status`` 为 3，或消息里要求「回到标题界面」。网络错误不在此列。
    """
    result_code = getattr(exc, "result_code", None)
    try:
        if result_code is not None and int(result_code) in SESSION_EXPIRED_RESULT_CODES:
            return True
    except (TypeError, ValueError):
        pass
    status = getattr(exc, "status", None)
    try:
        if status is not None and int(status) == SESSION_EXPIRED_STATUS:
            return True
    except (TypeError, ValueError):
        pass
    return SESSION_EXPIRED_MESSAGE_HINT in str(exc or "")


def is_session_retryable_error(exc: BaseException) -> bool:
    """会话失效响应是否属于原先会退出登录并重试的 6002 / 4。"""
    if not is_session_expired_error(exc):
        return False
    result_code = getattr(exc, "result_code", None)
    try:
        return int(result_code) in SESSION_RETRY_RESULT_CODES
    except (TypeError, ValueError):
        return False


def expires_at_from_daily_reset(value: object) -> Optional[int]:
    """把 ``LoadIndex.daily_reset_time`` 转成共享会话的 ``expires_at``。

    已经过去的时间视为「未知」，避免登录后立刻又被判定为过期重登。
    与 ``pcr_account.shared_session.expires_at_from_daily_reset`` 一致。
    """
    try:
        expires_at = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return expires_at if expires_at > int(time()) else None


# 类构造参数同名会遮蔽模块函数，这里存一份默认实现供回退。
_DEFAULT_EXPIRES_AT_FROM_DAILY_RESET = expires_at_from_daily_reset


def _coerce_viewer_id(value: object) -> Optional[int]:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number or None


class SharedSessionBinding:
    """把一个 autopcr 账号绑定到 pcr-account 的共享登录会话。

    ``viewer_id`` 已知时用正式键 ``(viewer_id, platform)``；否则用临时键
    ``pending_key(platform, identifier)``，登录发布 ``viewer_id`` 后会合并到
    正式键，:meth:`follow` 把本地键跟过去。

    ``sessions`` 只需要提供 pcr-account ``SharedSessions`` 的公开接口；
    ``expires_at_from_daily_reset`` 默认用本模块的等价实现，桥接层可传入
    pcr-account 提供的函数。
    """

    def __init__(
        self,
        sessions: Any,
        *,
        platform: int,
        viewer_id: object = None,
        pending_identifier: object = "",
        login_uid: object = None,
        expires_at_from_daily_reset=None,
    ) -> None:
        self.sessions = sessions
        self.platform = int(platform)
        self.viewer_id = _coerce_viewer_id(viewer_id)
        self.pending_identifier = str(pending_identifier)
        #: 旧完整登录里 ``ToolSdkLoginRequest.uid`` 的值（客户端池用它做
        #: active_uids 防重复请求与池键）。复用共享会话跳过 SDK 登录时用它
        #: 补登记，与完整登录保持一致（B 服为 B 站 uid，渠道服/免登录为
        #: 登录账号）。
        self.login_uid = (
            str(login_uid) if login_uid is not None else self.pending_identifier
        )
        self._expires_at_from_daily_reset = (
            expires_at_from_daily_reset or _DEFAULT_EXPIRES_AT_FROM_DAILY_RESET
        )
        self.key = self._initial_key()

    def _initial_key(self):
        if self.viewer_id is not None:
            return self.sessions.key(self.viewer_id, self.platform)
        return self.sessions.pending_key(self.platform, self.pending_identifier)

    def login_scope(self):
        return self.sessions.login(self.key)

    def request_scope(self):
        return self.sessions.request(self.key)

    def snapshot(self):
        """只读读取当前共享会话快照；共享会话不支持只读查询时返回 ``None``。"""
        snapshot_key = getattr(self.sessions, "snapshot_key", None)
        if snapshot_key is None:
            return None
        resolve_key = getattr(self.sessions, "resolve_key", None)
        key = self.key
        if resolve_key is not None:
            try:
                key = resolve_key(key)
            except Exception:  # noqa: BLE001 - 读取失败按未知处理
                pass
        try:
            return snapshot_key(key)
        except Exception:  # noqa: BLE001 - 读取失败按未知处理
            return None

    def expires_at_from_daily_reset(self, value: object) -> Optional[int]:
        return self._expires_at_from_daily_reset(value)

    def follow(self, lease: Any) -> None:
        """跟随租约的实际键（临时键会合并到正式键）与已知的 ``viewer_id``。"""
        key = getattr(lease, "key", None)
        if key is not None:
            self.key = key
        viewer_id = _coerce_viewer_id(getattr(lease, "viewer_id", None))
        if viewer_id is not None:
            self.viewer_id = viewer_id


__all__ = [
    "SESSION_EXPIRED_MESSAGE_HINT",
    "SESSION_EXPIRED_RESULT_CODES",
    "SESSION_EXPIRED_STATUS",
    "SESSION_RETRY_RESULT_CODES",
    "SESSION_TAKEN_OVER_MESSAGE",
    "TASK_SESSION_LOST_MESSAGE",
    "SharedSessionBinding",
    "explicit_session_action",
    "expires_at_from_daily_reset",
    "is_explicit_session_action",
    "is_session_expired_error",
    "is_session_retryable_error",
]
