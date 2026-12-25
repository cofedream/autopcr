"""客户端池处理器与任务边界接入顶号保护。

SessionErrorHandler 的 6002/4 重试、auto_relogin 的 status 3 清理与
PreSessionHandler 的本地过期清理，都必须在共享会话因顶号失效时停止，
不退出登录、不重新登录；任务执行中途的每日重置过期同样立即停止。
非任务自动请求与任务启动阶段的每日重置过期保持原来的重登行为。
"""

import unittest
from types import SimpleNamespace

from autopcr.core.apiclient import ApiException
from autopcr.core.clientpool import (
    PoolClientWrapper,
    PreSessionHandler,
    SessionErrorHandler,
)
from autopcr.model.error import PanicError

from tests._fakes import (
    FUTURE_RESET,
    SHARED_HEADERS,
    FakeContainer,
    FakeNext,
    FakeSdk,
    FakeSharedSessions,
    GameRequest,
    RecordingChain,
    make_binding,
    make_sessionmgr,
)


def make_policy_session(*, invalidated=False, expired=False, logged=True):
    shared = FakeSharedSessions()
    shared.seed(
        shared.key(12345, 0),
        viewer_id=12345,
        headers=SHARED_HEADERS,
        expires_at=1 if expired else FUTURE_RESET,
        invalidated=invalidated,
    )
    binding = make_binding(shared)
    sdk = FakeSdk(shared_session=binding)
    container = FakeContainer()
    mgr = make_sessionmgr(sdk, container)
    mgr._logged = logged
    mgr.session_expire_time = 1  # container.time 已超过它，触发本地过期清理
    return mgr, sdk, container, shared


class FakePoolClient(PoolClientWrapper):
    """只需要处理器用到的 session/logout，不启动真实客户端链。"""

    def __init__(self, session):
        self.session = session
        self.logout_calls = 0

    async def logout(self):
        self.logout_calls += 1
        await self.session.clear_session()


class PreSessionHandlerPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_takeover_does_not_logout_or_relogin_on_local_expiry(self):
        mgr, sdk, container, shared = make_policy_session(invalidated=True)
        client = FakePoolClient(mgr)
        handler = PreSessionHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(SimpleNamespace())

        with self.assertRaises(PanicError):
            await handler.request(GameRequest(), chain)

        # 顶号失效时 PreSessionHandler 不退出登录、不继续请求，也不重登。
        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(chain.requests, [])
        self.assertEqual(sdk.login_calls, 0)
        self.assertTrue(shared.snapshot_key(shared.key(12345, 0)).invalidated)

    async def test_daily_reset_expiry_keeps_original_logout_and_continue(self):
        mgr, sdk, container, shared = make_policy_session(expired=True)
        client = FakePoolClient(mgr)
        handler = PreSessionHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(SimpleNamespace())

        await handler.request(GameRequest(), chain)

        # 每日重置后的过期会话不是顶号：按原流程退出本地登录并继续。
        self.assertEqual(client.logout_calls, 1)
        self.assertEqual(len(chain.requests), 1)
        self.assertEqual(sdk.login_calls, 0)

    async def test_cron_start_allows_logout_for_invalidated_at_startup(self):
        mgr, sdk, container, shared = make_policy_session(invalidated=True)
        container.set_cron_run()
        mgr.begin_task()
        client = FakePoolClient(mgr)
        handler = PreSessionHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(SimpleNamespace())

        await handler.request(GameRequest(), chain)

        # 到点定时任务启动阶段允许按原流程清理本地状态，后续由登录路径重登。
        self.assertEqual(client.logout_calls, 1)
        self.assertEqual(len(chain.requests), 1)

    async def test_task_start_daily_reset_expiry_still_allows_logout(self):
        mgr, sdk, container, shared = make_policy_session(expired=True)
        container.set_cron_run()
        mgr.begin_task()
        client = FakePoolClient(mgr)
        handler = PreSessionHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(SimpleNamespace())

        await handler.request(GameRequest(), chain)

        # 任务启动阶段（尚未通过启动检查）仍按原流程清理过期会话。
        self.assertEqual(client.logout_calls, 1)
        self.assertEqual(len(chain.requests), 1)

    async def test_task_mid_daily_reset_expiry_stops_without_logout(self):
        mgr, sdk, container, shared = make_policy_session()
        container.set_cron_run()
        mgr.begin_task()
        # 启动请求通过后，任务进入执行阶段。
        started = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), started)
        self.assertTrue(mgr._logged)

        # 每日重置：共享会话过期，本地会话也到达每日重置时间。
        shared.states[shared.resolve_key(shared.key(12345, 0))].expires_at = 1
        client = FakePoolClient(mgr)
        handler = PreSessionHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(SimpleNamespace())

        with self.assertRaises(PanicError):
            await handler.request(GameRequest(), chain)

        # 任务执行中途的每日重置过期也不能退出登录后重登，立即停止。
        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(chain.requests, [])
        self.assertEqual(sdk.login_calls, 0)

    async def test_task_mid_shared_valid_local_expired_does_not_stop(self):
        mgr, sdk, container, shared = make_policy_session()
        container.set_cron_run()
        mgr.begin_task()
        started = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), started)
        self.assertTrue(mgr._logged)

        # 本地 session_expire_time 旧了，但共享会话已被别的客户端刷新为有效。
        mgr.session_expire_time = 1
        client = FakePoolClient(mgr)
        handler = PreSessionHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(SimpleNamespace())

        await handler.request(GameRequest(), chain)

        # 不能因为本地过期时间错误地停止任务；本地过期时间随采用共享会话同步。
        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(len(chain.requests), 1)
        self.assertEqual(sdk.login_calls, 0)

        nxt = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), nxt)
        self.assertEqual(mgr.session_expire_time, FUTURE_RESET)
        self.assertTrue(mgr._logged)
        self.assertEqual(shared.snapshot_key(shared.key(12345, 0)).headers["SID"], "sid-shared")


class SessionErrorHandlerPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_takeover_6002_does_not_logout_or_retry(self):
        mgr, sdk, container, shared = make_policy_session(invalidated=True)
        client = FakePoolClient(mgr)
        handler = SessionErrorHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(ApiException("会话失效", None, 6002))

        with self.assertRaises(ApiException):
            await handler.request(GameRequest(), chain)

        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(len(chain.requests), 1)
        self.assertEqual(sdk.login_calls, 0)

    async def test_server_session_error_on_still_valid_shared_state_does_not_retry(self):
        mgr, sdk, container, shared = make_policy_session()
        client = FakePoolClient(mgr)
        handler = SessionErrorHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(ApiException("会话失效", None, 6002))

        with self.assertRaises(ApiException):
            await handler.request(GameRequest(), chain)

        # 共享会话状态还没来得及被标记失效时，也按顶号处理：不重试。
        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(len(chain.requests), 1)

    async def test_daily_reset_6002_keeps_original_logout_and_retry(self):
        mgr, sdk, container, shared = make_policy_session(expired=True)
        client = FakePoolClient(mgr)
        handler = SessionErrorHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(
            ApiException("会话失效", None, 6002), SimpleNamespace(ok=True)
        )

        result = await handler.request(GameRequest(), chain)

        self.assertTrue(result.ok)
        self.assertEqual(client.logout_calls, 1)
        self.assertEqual(len(chain.requests), 2)

    async def test_takeover_back_to_title_does_not_logout(self):
        mgr, sdk, container, shared = make_policy_session(invalidated=True)
        client = FakePoolClient(mgr)
        handler = SessionErrorHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(ApiException("请回到标题界面", None, 200))

        with self.assertRaises(ApiException):
            await handler.request(GameRequest(), chain)

        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(len(chain.requests), 1)

    async def test_daily_reset_back_to_title_keeps_original_logout(self):
        mgr, sdk, container, shared = make_policy_session(expired=True)
        client = FakePoolClient(mgr)
        handler = SessionErrorHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(ApiException("请回到标题界面", None, 200))

        with self.assertRaises(ApiException):
            await handler.request(GameRequest(), chain)

        self.assertEqual(client.logout_calls, 1)
        self.assertEqual(len(chain.requests), 1)

    async def test_task_mid_daily_reset_6002_does_not_logout_or_retry(self):
        mgr, sdk, container, shared = make_policy_session()
        container.set_cron_run()
        mgr.begin_task()
        started = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), started)

        shared.states[shared.resolve_key(shared.key(12345, 0))].expires_at = 1
        client = FakePoolClient(mgr)
        handler = SessionErrorHandler(pool=None)
        handler.register_to(client)
        chain = RecordingChain(ApiException("会话失效", None, 6002))

        with self.assertRaises(ApiException):
            await handler.request(GameRequest(), chain)

        # 任务执行中途的每日重置过期响应也不重试/重登。
        self.assertEqual(client.logout_calls, 0)
        self.assertEqual(len(chain.requests), 1)
        self.assertEqual(sdk.login_calls, 0)


class _FakeActivatePool:
    def __init__(self):
        self.required = 0

    async def sema_require(self, client):
        self.required += 1

    def sema_release(self, client):
        pass


class _ActivateClient(PoolClientWrapper):
    @property
    def cache(self):
        return "/nonexistent/autopcr-test-pool-cache"


class TaskBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_activate_starts_a_new_task_for_session_policy(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        binding = make_binding(shared)
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        container.set_cron_run()
        # 先完成一次任务，使 sessionmgr 处于「任务执行中」。
        mgr.begin_task()
        await mgr.request(GameRequest(), FakeNext(container, viewer_id=12345))
        self.assertEqual(sdk.login_calls, 0)
        mgr.end_task()
        async with shared.request(shared.key(12345, 0)) as lease:
            lease.invalidate()

        client = _ActivateClient.__new__(_ActivateClient)
        client.session = mgr
        client.pool = _FakeActivatePool()
        client._sema_acquired = False
        await client.activate()

        # 每次 activate 都视为新任务：重新开启启动窗口，允许顶号失效后强制重登。
        nxt = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), nxt)
        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        self.assertTrue(shared.snapshot_key(shared.key(12345, 0)).is_valid())

        mgr.end_task()
        # end_task 后恢复普通自动请求规则：顶号失效快速失败，不再重登。
        async with shared.request(shared.key(12345, 0)) as lease:
            lease.invalidate()
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), FakeNext(container, viewer_id=12345))
        self.assertEqual(sdk.login_calls, 1)


if __name__ == "__main__":
    unittest.main()
