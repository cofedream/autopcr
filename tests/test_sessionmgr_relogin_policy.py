"""工单 03：autopcr 的顶号保护与定时/手动重登规则。

这些测试只通过 sessionmgr 的请求入口、假共享会话、假 SDK 与假请求传输
验证外部行为：共享会话有效时复用；缺失/每日重置过期时登录；顶号失效时
自动请求快速失败；到点定时任务与手动网页动作在启动时允许重登；任务启动
后中途掉线立即停止且不再重登。
"""

import unittest

from autopcr.core.apiclient import ApiException, NetworkException
from autopcr.core.sharedsession import (
    explicit_session_action,
    is_explicit_session_action,
)
from autopcr.model.error import PanicError
from autopcr.model.models import LoadIndexRequest

from tests._fakes import (
    FUTURE_RESET,
    NO_RESULT,
    SHARED_HEADERS,
    FakeContainer,
    FakeNext,
    FakeSdk,
    FakeSharedSessions,
    GameRequest,
    login_publishes,
    make_binding,
    make_sessionmgr,
)


def make_shared_mgr(shared, *, container=None, viewer_id=12345, logged=False):
    binding = make_binding(shared, viewer_id=viewer_id)
    sdk = FakeSdk(shared_session=binding)
    container = container or FakeContainer()
    mgr = make_sessionmgr(sdk, container)
    mgr._logged = logged
    return mgr, sdk, container, binding


class StartupSessionPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_shared_session_is_reused_for_all_start_contexts(self):
        for context in ("background", "cron", "manual"):
            with self.subTest(context=context):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared)
                if context == "cron":
                    container.set_cron_run()
                if context != "background":
                    mgr.begin_task()
                nxt = FakeNext(container, viewer_id=12345)

                if context == "manual":
                    with explicit_session_action():
                        await mgr.request(GameRequest(), nxt)
                else:
                    await mgr.request(GameRequest(), nxt)

                self.assertEqual(sdk.login_calls, 0)
                self.assertEqual(sdk.captcha_calls, 0)
                self.assertNotIn("ToolSdkLoginRequest", nxt.names())
                self.assertIn("LoadIndexRequest", nxt.names())
                self.assertEqual(
                    nxt.headers_for("CheckGameStartRequest")["SID"], "sid-shared"
                )
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.is_valid())

    async def test_missing_expired_or_daily_reset_session_logs_in_at_start(self):
        scenarios = ("missing", "expired", "invalidated_expired")
        for scenario in scenarios:
            for context in ("cron", "manual"):
                with self.subTest(scenario=scenario, context=context):
                    shared = FakeSharedSessions()
                    if scenario == "expired":
                        shared.seed(
                            shared.key(12345, 0),
                            viewer_id=12345,
                            headers=SHARED_HEADERS,
                            expires_at=1,
                        )
                    elif scenario == "invalidated_expired":
                        shared.seed(
                            shared.key(12345, 0),
                            viewer_id=12345,
                            headers=SHARED_HEADERS,
                            expires_at=1,
                            invalidated=True,
                        )
                    mgr, sdk, container, _ = make_shared_mgr(shared)
                    if context == "cron":
                        container.set_cron_run()
                    mgr.begin_task()
                    nxt = FakeNext(container, viewer_id=12345)

                    if context == "manual":
                        with explicit_session_action():
                            await mgr.request(GameRequest(), nxt)
                    else:
                        await mgr.request(GameRequest(), nxt)

                    self.assertEqual(sdk.login_calls, 1)
                    self.assertIn("ToolSdkLoginRequest", nxt.names())
                    state = shared.snapshot_key(shared.key(12345, 0))
                    self.assertIsNotNone(state)
                    self.assertTrue(state.is_valid())
                    self.assertFalse(state.invalidated)
                    self.assertEqual(state.expires_at, FUTURE_RESET)
                    self.assertEqual(state.headers["SID"], "sid-after-login")

    async def test_takeover_invalidated_automatic_request_fails_fast(self):
        for logged in (False, True):
            with self.subTest(logged=logged):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                    invalidated=True,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared, logged=logged)
                nxt = FakeNext(container, viewer_id=12345)

                with self.assertRaises(PanicError):
                    await mgr.request(GameRequest(), nxt)

                self.assertEqual(sdk.login_calls, 0)
                self.assertNotIn("ToolSdkLoginRequest", nxt.names())
                self.assertNotIn("LoadIndexRequest", nxt.names())
                self.assertNotIn("GameRequest", nxt.names())
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.invalidated)
                self.assertEqual(login_publishes(shared), [])

    async def test_takeover_invalidated_cron_start_relogs_and_runs(self):
        for logged in (False, True):
            with self.subTest(logged=logged):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                    invalidated=True,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared, logged=logged)
                container.set_cron_run()
                mgr.begin_task()
                nxt = FakeNext(container, viewer_id=12345)

                await mgr.request(GameRequest(), nxt)

                self.assertEqual(sdk.login_calls, 1)
                self.assertIn("ToolSdkLoginRequest", nxt.names())
                self.assertIn("LoadIndexRequest", nxt.names())
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.is_valid())
                self.assertFalse(state.invalidated)
                self.assertEqual(state.headers["SID"], "sid-after-login")
                self.assertEqual(
                    nxt.headers_for("GameRequest")["SID"], "sid-after-login"
                )

    async def test_takeover_invalidated_manual_start_relogs_and_runs(self):
        for logged in (False, True):
            with self.subTest(logged=logged):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                    invalidated=True,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared, logged=logged)
                mgr.begin_task()
                nxt = FakeNext(container, viewer_id=12345)

                with explicit_session_action():
                    await mgr.request(GameRequest(), nxt)

                self.assertEqual(sdk.login_calls, 1)
                self.assertIn("ToolSdkLoginRequest", nxt.names())
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.is_valid())
                self.assertFalse(state.invalidated)
                self.assertEqual(state.headers["SID"], "sid-after-login")

    async def test_explicit_action_context_is_scoped(self):
        self.assertFalse(is_explicit_session_action())
        with explicit_session_action():
            self.assertTrue(is_explicit_session_action())
        self.assertFalse(is_explicit_session_action())

    async def test_start_first_real_request_session_error_relogs_for_all_clients(self):
        """任务的首个真实请求在启动窗口内，6002 对池中已登录客户端与新客户端一致。"""
        for logged in (False, True):
            with self.subTest(logged=logged):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared, logged=logged)
                container.set_cron_run()
                mgr.begin_task()
                attempts = {"game": 0}

                def handler(next_obj, request):
                    if isinstance(request, GameRequest) and attempts["game"] == 0:
                        attempts["game"] += 1
                        raise ApiException("会话失效", None, 6002)
                    return NO_RESULT

                nxt = FakeNext(container, viewer_id=12345, handler=handler)
                await mgr.request(GameRequest(), nxt)

                # 首个真实请求遇到顶号失效：在启动窗口内强制重登一次并重试。
                self.assertEqual(sdk.login_calls, 1)
                self.assertIn("ToolSdkLoginRequest", nxt.names())
                self.assertEqual(nxt.count("GameRequest"), 2)
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.is_valid())
                self.assertFalse(state.invalidated)
                self.assertEqual(state.headers["SID"], "sid-after-login")

    async def test_start_first_real_request_daily_reset_expired_response_relogs(self):
        """启动窗口内首个真实请求因每日重置被拒也按原流程登录并重试。"""
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared, logged=True)
        container.set_cron_run()
        mgr.begin_task()
        attempts = {"game": 0}

        def handler(next_obj, request):
            if isinstance(request, GameRequest) and attempts["game"] == 0:
                attempts["game"] += 1
                shared.states[shared.resolve_key(shared.key(12345, 0))].expires_at = 1
                raise ApiException("会话失效", None, 6002)
            return NO_RESULT

        nxt = FakeNext(container, viewer_id=12345, handler=handler)
        await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        self.assertEqual(nxt.count("GameRequest"), 2)
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.is_valid())
        self.assertEqual(state.headers["SID"], "sid-after-login")


class LateSessionPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_mid_task_session_loss_stops_without_relogin(self):
        for context in ("cron", "manual"):
            with self.subTest(context=context):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared)
                if context == "cron":
                    container.set_cron_run()
                mgr.begin_task()

                # 任务启动成功：复用共享会话，不做完整登录。
                first = FakeNext(container, viewer_id=12345)
                if context == "manual":
                    with explicit_session_action():
                        await mgr.request(GameRequest(), first)
                else:
                    await mgr.request(GameRequest(), first)
                self.assertEqual(sdk.login_calls, 0)
                publishes_before = len(login_publishes(shared))

                def session_expired(next_obj, request):
                    raise ApiException("会话失效", None, 6002)

                second = FakeNext(container, viewer_id=12345, handler=session_expired)
                if context == "manual":
                    with explicit_session_action():
                        with self.assertRaises(PanicError):
                            await mgr.request(GameRequest(), second)
                else:
                    with self.assertRaises(PanicError):
                        await mgr.request(GameRequest(), second)

                # 中途掉线立即停止：不重登、不再重试。
                self.assertEqual(sdk.login_calls, 0)
                self.assertEqual(second.count("GameRequest"), 1)
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.invalidated)

                # 任务后续请求也快速失败，不会重新登录。
                third = FakeNext(container, viewer_id=12345)
                if context == "manual":
                    with explicit_session_action():
                        with self.assertRaises(PanicError):
                            await mgr.request(GameRequest(), third)
                else:
                    with self.assertRaises(PanicError):
                        await mgr.request(GameRequest(), third)
                self.assertEqual(sdk.login_calls, 0)
                self.assertEqual(third.calls, [])
                self.assertEqual(len(login_publishes(shared)), publishes_before)

    async def test_mid_task_session_cleanup_cannot_relogin_after_takeover(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)
        container.set_cron_run()
        mgr.begin_task()
        first = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), first)
        self.assertEqual(sdk.login_calls, 0)
        publishes_before = len(login_publishes(shared))

        # 另一个客户端顶号，共享会话标记失效；随后本地会话被清理（类似
        # SessionErrorHandler / auto_relogin 的 logout 路径）。
        async with shared.request(shared.key(12345, 0)) as lease:
            lease.invalidate()
        await mgr.clear_session()

        nxt = FakeNext(container, viewer_id=12345)
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        self.assertEqual(nxt.calls, [])
        self.assertEqual(len(login_publishes(shared)), publishes_before)

    async def test_mid_task_daily_reset_expiry_stops_without_relogin(self):
        for context in ("cron", "manual"):
            with self.subTest(context=context):
                shared = FakeSharedSessions()
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=FUTURE_RESET,
                )
                mgr, sdk, container, _ = make_shared_mgr(shared)
                if context == "cron":
                    container.set_cron_run()
                mgr.begin_task()
                first = FakeNext(container, viewer_id=12345)
                if context == "manual":
                    with explicit_session_action():
                        await mgr.request(GameRequest(), first)
                else:
                    await mgr.request(GameRequest(), first)
                self.assertEqual(sdk.login_calls, 0)
                publishes_before = len(login_publishes(shared))

                # 每日重置：共享会话过期。任务已经通过启动阶段，中途检测到
                # 过期应立即停止，不在本次任务内重新登录。
                shared.seed(
                    shared.key(12345, 0),
                    viewer_id=12345,
                    headers=SHARED_HEADERS,
                    expires_at=1,
                )
                second = FakeNext(container, viewer_id=12345)
                if context == "manual":
                    with explicit_session_action():
                        with self.assertRaises(PanicError):
                            await mgr.request(GameRequest(), second)
                else:
                    with self.assertRaises(PanicError):
                        await mgr.request(GameRequest(), second)

                self.assertEqual(sdk.login_calls, 0)
                self.assertNotIn("ToolSdkLoginRequest", second.names())
                self.assertEqual(second.calls, [])
                self.assertEqual(len(login_publishes(shared)), publishes_before)
                state = shared.snapshot_key(shared.key(12345, 0))
                self.assertTrue(state.is_expired())

    async def test_mid_task_daily_reset_expired_response_does_not_retry(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)
        container.set_cron_run()
        mgr.begin_task()
        first = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), first)
        self.assertEqual(sdk.login_calls, 0)
        publishes_before = len(login_publishes(shared))

        state = shared.states[shared.resolve_key(shared.key(12345, 0))]

        def daily_reset_then_session_error(next_obj, request):
            # 请求发出后服务端已完成每日重置：旧会话过期并返回失效响应。
            state.expires_at = 1
            raise ApiException("会话失效", None, 6002)

        second = FakeNext(
            container, viewer_id=12345, handler=daily_reset_then_session_error
        )
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), second)

        # 任务执行中途检测到掉线（即使原因是每日重置）也立即停止，不重试/重登。
        self.assertEqual(sdk.login_calls, 0)
        self.assertEqual(second.count("GameRequest"), 1)
        self.assertNotIn("ToolSdkLoginRequest", second.names())
        self.assertEqual(len(login_publishes(shared)), publishes_before)
        self.assertTrue(shared.snapshot_key(shared.key(12345, 0)).invalidated)

    async def test_mid_task_cleanup_cannot_relogin_after_daily_reset(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)
        container.set_cron_run()
        mgr.begin_task()
        first = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), first)
        self.assertEqual(sdk.login_calls, 0)
        publishes_before = len(login_publishes(shared))

        # 每日重置后共享会话过期，本地会话被清理（类似 SessionErrorHandler /
        # auto_relogin 的 logout 路径）。任务已启动，不在任务内重新登录。
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=1,
        )
        await mgr.clear_session()
        nxt = FakeNext(container, viewer_id=12345)
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        self.assertEqual(nxt.calls, [])
        self.assertEqual(len(login_publishes(shared)), publishes_before)

    async def test_auto_relogin_status_3_does_not_clear_shared_takeover(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared, logged=True)

        def status_3(next_obj, request):
            raise ApiException("会话过期", 3, 6002)

        nxt = FakeNext(container, viewer_id=12345, handler=status_3)
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        # auto_relogin 不再把已顶号的会话清成未登录后重新登录。
        self.assertTrue(mgr._logged)
        self.assertEqual(sdk.login_calls, 0)
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.invalidated)

    async def test_auto_relogin_status_3_keeps_old_behavior_for_legacy_account(self):
        sdk = FakeSdk()  # 未关联 pcr-account 的旧账号
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        mgr._logged = True

        def status_3(next_obj, request):
            raise ApiException("会话过期", 3, 6002)

        nxt = FakeNext(container, handler=status_3)
        with self.assertRaises(ApiException):
            await mgr.request(GameRequest(), nxt)

        self.assertFalse(mgr._logged)

    async def test_reuse_failure_at_start_fails_fast_for_automatic_request(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)
        attempts = {"load": 0}

        def handler(next_obj, request):
            if isinstance(request, LoadIndexRequest) and attempts["load"] == 0:
                attempts["load"] += 1
                raise ApiException("会话失效", None, 6002)
            return NO_RESULT

        nxt = FakeNext(container, viewer_id=12345, handler=handler)
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.invalidated)

    async def test_reuse_failure_at_cron_start_falls_back_to_full_login(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)
        container.set_cron_run()
        mgr.begin_task()
        attempts = {"load": 0}

        def handler(next_obj, request):
            if isinstance(request, LoadIndexRequest) and attempts["load"] == 0:
                attempts["load"] += 1
                raise ApiException("会话失效", None, 6002)
            return NO_RESULT

        nxt = FakeNext(container, viewer_id=12345, handler=handler)
        await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.is_valid())
        self.assertFalse(state.invalidated)
        self.assertEqual(state.headers["SID"], "sid-after-login")

    async def test_network_error_does_not_invalidate_or_relogin(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared, logged=True)

        def network_error(next_obj, request):
            raise NetworkException("网络错误")

        nxt = FakeNext(container, viewer_id=12345, handler=network_error)
        with self.assertRaises(NetworkException):
            await mgr.request(GameRequest(), nxt)

        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertFalse(state.invalidated)
        self.assertTrue(state.is_valid())
        self.assertEqual(sdk.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        self.assertTrue(mgr._logged)
        self.assertEqual(login_publishes(shared), [])

    async def test_network_error_during_reuse_init_does_not_invalidate_or_relogin(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)

        def network_error(next_obj, request):
            raise NetworkException("网络错误")

        nxt = FakeNext(container, viewer_id=12345, handler=network_error)
        with self.assertRaises(NetworkException):
            await mgr.request(GameRequest(), nxt)

        # 复用共享会话做初始化时网络失败：不标记失效，也不回退完整登录。
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertFalse(state.invalidated)
        self.assertTrue(state.is_valid())
        self.assertEqual(sdk.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        self.assertFalse(mgr._logged)

    async def test_daily_reset_expired_session_still_logs_in_for_non_task_request(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        mgr, sdk, container, _ = make_shared_mgr(shared)
        first = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), first)
        self.assertEqual(sdk.login_calls, 0)

        # 非任务自动请求：每日重置后旧会话过期不是顶号，重新登录是安全的。
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=1,
        )
        await mgr.clear_session()
        nxt = FakeNext(container, viewer_id=12345)
        await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.is_valid())
        self.assertFalse(state.invalidated)


if __name__ == "__main__":
    unittest.main()
