"""autopcr 测试用假对象：假 SDK、假共享会话、假容器与假请求传输。

都不联网、不访问真实账号库或游戏服。假共享会话只实现 autopcr 用到的
``SharedSessions`` 公开接口（``key`` / ``pending_key`` / ``login`` / ``request``
与租约），用来验证 autopcr 是否按约定采用、发布与失效。
"""

from __future__ import annotations

import inspect
import tempfile
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

# 一个足够远的每日重置时间（2100-01-01 UTC），测试里当作「未过期」。
FUTURE_RESET = 4102444800

# pcr-account 共享会话负责的请求头（与 pcr_account.shared_session 一致）。
SESSION_HEADER_NAMES = (
    "SID",
    "REQUEST-ID",
    "DEVICE-ID",
    "APP-VER",
    "MANIFEST-VER",
    "RES-KEY",
)

SHARED_HEADERS = {
    "SID": "sid-shared",
    "REQUEST-ID": "req-shared",
    "DEVICE-ID": "device",
    "APP-VER": "11.7.2",
    "MANIFEST-VER": "manifest-shared",
    "RES-KEY": "res-key",
    "Not-A-Session-Header": "ignored",
}

UNSET = object()
NO_RESULT = object()


class GameRequest:
    """顶层的普通游戏请求（sessionmgr 不关心具体类型）。"""


class FakeSessionState:
    def __init__(
        self,
        viewer_id=None,
        platform=0,
        headers=None,
        expires_at=None,
        invalidated=False,
    ):
        self.viewer_id = viewer_id
        self.platform = platform
        self.headers = dict(headers or {})
        self.expires_at = expires_at
        self.invalidated = invalidated

    def is_expired(self, now=None):
        if self.expires_at is None:
            return False
        return (time.time() if now is None else now) >= self.expires_at

    def is_valid(self, now=None):
        if self.invalidated or self.is_expired(now):
            return False
        if self.viewer_id is None:
            return False
        return bool(self.headers.get("SID"))

    def copy(self):
        return FakeSessionState(
            viewer_id=self.viewer_id,
            platform=self.platform,
            headers=dict(self.headers),
            expires_at=self.expires_at,
            invalidated=self.invalidated,
        )


def _key_parts(key):
    if key[0] == "viewer":
        return key[1], key[2], False
    return None, key[1], True


class FakeLease:
    def __init__(self, sessions, key, state, kind):
        self._sessions = sessions
        self._key = key
        self._state = state
        self._kind = kind

    @property
    def key(self):
        return self._key

    @property
    def session(self):
        return None if self._state is None else self._state.copy()

    @property
    def headers(self):
        return {} if self._state is None else dict(self._state.headers)

    @property
    def viewer_id(self):
        return None if self._state is None else self._state.viewer_id

    @property
    def expires_at(self):
        return None if self._state is None else self._state.expires_at

    @property
    def invalidated(self):
        return False if self._state is None else self._state.invalidated

    def adopt(self, target):
        if self._state is None:
            return
        for name in SESSION_HEADER_NAMES:
            value = self._state.headers.get(name)
            if value:
                target[name] = value

    def _ensure_state(self):
        if self._state is None:
            viewer_id, platform, _ = _key_parts(self._key)
            self._state = FakeSessionState(viewer_id=viewer_id, platform=platform)
            self._sessions.states[self._key] = self._state
        return self._state

    def publish(
        self,
        headers=None,
        *,
        viewer_id=UNSET,
        expires_at=UNSET,
        replace=False,
        clear_invalidated=None,
    ):
        state = self._ensure_state()
        selected = None
        if headers is not None:
            selected = {
                name: str(headers[name])
                for name in SESSION_HEADER_NAMES
                if headers.get(name) not in (None, "")
            }
            if replace:
                state.headers = dict(selected)
            else:
                state.headers.update(selected)
        if viewer_id is not UNSET and viewer_id is not None:
            state.viewer_id = int(viewer_id)
        if expires_at is not UNSET:
            state.expires_at = expires_at
        if clear_invalidated is None:
            clear_invalidated = self._kind == "login"
        if clear_invalidated:
            state.invalidated = False
        self._merge_pending()
        self._sessions.publishes.append(
            {
                "kind": self._kind,
                "key": self._key,
                "published_headers": dict(selected or {}),
                "headers": dict(state.headers),
                "viewer_id": state.viewer_id,
                "expires_at": state.expires_at,
                "replace": replace,
                "clear_invalidated": clear_invalidated,
            }
        )
        return state.copy()

    def _merge_pending(self):
        if self._key[0] != "pending" or self._state.viewer_id is None:
            return
        formal = self._sessions.key(self._state.viewer_id, self._key[1])
        self._sessions.redirects[self._key] = formal
        if self._sessions.states.get(self._key) is self._state:
            self._sessions.states.pop(self._key, None)
        self._sessions.states[formal] = self._state
        self._key = formal

    def invalidate(self, *, expires_at=UNSET):
        state = self._ensure_state()
        state.invalidated = True
        if expires_at is not UNSET and expires_at is not None:
            state.expires_at = expires_at
        self._sessions.invalidations.append(
            {"key": self._key, "expires_at": state.expires_at}
        )


class FakeSharedSessions:
    """内存里的假共享登录会话集合，接口与 pcr_account.SharedSessions 对应。"""

    def __init__(self):
        self.states = {}
        self.redirects = {}
        self.publishes = []
        self.invalidations = []
        self.login_keys = []
        self.request_keys = []
        self.adopt_calls = []

    def key(self, viewer_id, platform):
        return ("viewer", int(viewer_id), int(platform))

    def pending_key(self, platform, identifier):
        return ("pending", int(platform), str(identifier))

    def resolve_key(self, key):
        seen = set()
        while key in self.redirects and key not in seen:
            seen.add(key)
            key = self.redirects[key]
        return key

    def seed(
        self,
        key,
        *,
        viewer_id=None,
        headers=None,
        expires_at=None,
        invalidated=False,
    ):
        _, platform, _ = _key_parts(key)
        state = FakeSessionState(
            viewer_id=viewer_id,
            platform=platform,
            headers=headers,
            expires_at=expires_at,
            invalidated=invalidated,
        )
        self.states[key] = state
        return state

    def snapshot_key(self, key):
        state = self.states.get(self.resolve_key(key))
        return None if state is None else state.copy()

    def snapshot(self, viewer_id, platform):
        return self.snapshot_key(self.key(viewer_id, platform))

    def is_valid(self, viewer_id, platform):
        state = self.snapshot(viewer_id, platform)
        return bool(state is not None and state.is_valid())

    @asynccontextmanager
    async def request(self, key):
        key = self.resolve_key(key)
        self.request_keys.append(key)
        yield FakeLease(self, key, self.states.get(key), "request")

    @asynccontextmanager
    async def login(self, key):
        key = self.resolve_key(key)
        self.login_keys.append(key)
        yield FakeLease(self, key, self.states.get(key), "login")


class FakeSdk:
    def __init__(
        self,
        *,
        account="test-account",
        sdk_id=None,
        platform_id="2",
        channel="1",
        headers=None,
        shared_session=None,
    ):
        self.account = account
        self.id = sdk_id or f"id-{account}"
        self.platform_id = platform_id
        self.channel = channel
        self.login_calls = 0
        self.captcha_calls = 0
        self.post_login_calls = 0
        self.post_game_login_calls = []
        self._headers = dict(
            headers
            or {
                "APP-VER": "11.7.2",
                "DEVICE-ID": "device",
                "RES-KEY": "res-key",
            }
        )
        if shared_session is not None:
            self.shared_session = shared_session

    async def login(self):
        self.login_calls += 1
        return ("bili-uid", "bili-access-key")

    async def do_captcha(self):
        self.captcha_calls += 1
        return {"challenge": "challenge", "validate": "validate"}

    async def invoke_post_login(self):
        self.post_login_calls += 1

    async def invoke_post_game_login(self, viewer_id, user_name):
        self.post_game_login_calls.append((viewer_id, user_name))

    def header(self):
        return dict(self._headers)


class FakeContainer:
    def __init__(self, headers=None):
        self.servers = ["https://fake-game/"]
        self.active_server = 0
        self._headers = dict(
            headers
            or {
                "APP-VER": "11.7.2",
                "DEVICE-ID": "device",
                "RES-KEY": "res-key",
            }
        )
        self.viewer_id = 0
        self.user_name = "tester"
        self.time = int(time.time())
        self.cron_run = False

    def is_cron_run(self):
        return self.cron_run

    def set_cron_run(self):
        self.cron_run = True


class FakeNext:
    """模拟 sessionmgr 之后的请求链（含真实传输和响应头回写）。"""

    def __init__(
        self,
        container,
        *,
        viewer_id=12345,
        user_name="tester",
        daily_reset_time=FUTURE_RESET,
        new_sid="sid-after-login",
        new_request_id="req-after-login",
        handler=None,
    ):
        self.container = container
        self.viewer_id = viewer_id
        self.user_name = user_name
        self.daily_reset_time = daily_reset_time
        self.new_sid = new_sid
        self.new_request_id = new_request_id
        self.handler = handler
        self.calls = []

    def names(self):
        return [name for name, _ in self.calls]

    def headers_for(self, name):
        for call_name, headers in self.calls:
            if call_name == name:
                return headers
        raise AssertionError(f"没有发出 {name}，实际：{self.names()}")

    def count(self, name):
        return sum(1 for call_name, _ in self.calls if call_name == name)

    async def request(self, request):
        name = type(request).__name__ if request is not None else "None"
        self.calls.append((name, dict(self.container._headers)))
        if self.handler is not None:
            result = self.handler(self, request)
            if inspect.isawaitable(result):
                result = await result
            if result is not NO_RESULT:
                return result
        if name == "SourceIniIndexRequest":
            return SimpleNamespace(server=["https://fake-game/"])
        if name == "SourceIniGetMaintenanceStatusRequest":
            return SimpleNamespace(required_manifest_ver="manifest-1")
        if name == "ToolSdkLoginRequest":
            return SimpleNamespace(is_risk=False)
        if name == "CheckGameStartRequest":
            return SimpleNamespace(now_tutorial=True)
        if name == "LoadIndexRequest":
            # 模拟 apiclient 在响应后回写会话头。
            self.container._headers["SID"] = self.new_sid
            self.container._headers["REQUEST-ID"] = self.new_request_id
            return SimpleNamespace(
                daily_reset_time=self.daily_reset_time,
                user_info=SimpleNamespace(
                    viewer_id=self.viewer_id, user_name=self.user_name
                ),
            )
        if name == "HomeIndexRequest":
            return SimpleNamespace(quest_list=None)
        if name == "UnitRoleGachaIndexRequest":
            return SimpleNamespace()
        return SimpleNamespace()


def make_sessionmgr(sdk, container):
    """构造一个挂到假容器上的 sessionmgr（不经过真实 pcrclient 链）。"""
    from autopcr.core.sessionmgr import sessionmgr

    mgr = sessionmgr(sdk)
    # 隔离 token 缓存，避免测试读写仓库里的 cache/token。
    mgr.cacheDir = tempfile.mkdtemp(prefix="autopcr-sessionmgr-cache-")
    mgr.register_to(container)
    return mgr


def make_binding(
    shared,
    *,
    viewer_id=12345,
    pending_identifier="acct",
    expires_at_from_daily_reset=None,
):
    """构造一个指向假共享会话的绑定；测试里统一的绑定构造入口。"""
    from autopcr.core.sharedsession import SharedSessionBinding

    return SharedSessionBinding(
        shared,
        platform=0,
        viewer_id=viewer_id,
        pending_identifier=pending_identifier,
        expires_at_from_daily_reset=expires_at_from_daily_reset,
    )


def login_publishes(shared):
    """所有登录权作用域发布的记录，用来断言是否发生了重登发布。"""
    return [publish for publish in shared.publishes if publish["kind"] == "login"]


class RecordingChain:
    """按顺序返回/抛出预设结果，并记录收到的请求。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    async def request(self, request):
        self.requests.append(request)
        result = self.responses.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result
