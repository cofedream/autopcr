"""sessionmgr 接入共享登录会话：复用、登录发布与共享锁内的请求回写。"""

import unittest
from types import SimpleNamespace

from autopcr.core.apiclient import ApiException
from autopcr.core.sharedsession import SharedSessionBinding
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
    make_sessionmgr,
)


def login_publishes(shared):
    return [publish for publish in shared.publishes if publish["kind"] == "login"]


class SessionLoginSharedSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_shared_session_skips_full_login_but_runs_init_requests(
        self,
    ):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer(headers={"SID": "stale-sid"})
        mgr = make_sessionmgr(sdk, container)
        nxt = FakeNext(container, viewer_id=12345)

        result = await mgr.request(GameRequest(), nxt)

        self.assertIsInstance(result, SimpleNamespace)
        # 共享会话有效：不做 B 站 / SDK 完整登录，也不触发验证码。
        self.assertEqual(sdk.login_calls, 0)
        self.assertEqual(sdk.captcha_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        # 初始化请求照常执行，用来填充本地 datamgr。
        for name in (
            "CheckGameStartRequest",
            "LoadIndexRequest",
            "HomeIndexRequest",
            "UnitRoleGachaIndexRequest",
        ):
            self.assertIn(name, nxt.names())
        self.assertEqual(nxt.count("LoadIndexRequest"), 1)
        self.assertEqual(nxt.count("HomeIndexRequest"), 1)
        # 初始化请求采用共享会话的会话头。
        self.assertEqual(
            nxt.headers_for("CheckGameStartRequest").get("SID"), "sid-shared"
        )
        # 本地登录标记与每日重置时间被正确设置。
        self.assertTrue(mgr._logged)
        self.assertEqual(mgr.session_expire_time, FUTURE_RESET)
        self.assertEqual(sdk.post_game_login_calls, [(12345, "tester")])
        self.assertEqual(mgr.login_uid, "acct")
        # 复用后把刷新过的会话头、viewer_id 与每日重置时间写回共享会话。
        published = login_publishes(shared)[-1]
        self.assertEqual(published["viewer_id"], 12345)
        self.assertEqual(published["expires_at"], FUTURE_RESET)
        self.assertTrue(published["replace"])
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertIsNotNone(state)
        self.assertTrue(state.is_valid())
        self.assertEqual(state.headers["SID"], "sid-after-login")
        self.assertEqual(state.headers["REQUEST-ID"], "req-after-login")

    async def test_missing_shared_session_logs_in_and_publishes(self):
        shared = FakeSharedSessions()
        binding = SharedSessionBinding(
            shared, platform=0, pending_identifier="acct-uid"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        nxt = FakeNext(container, viewer_id=777, user_name="player")

        await mgr.request(GameRequest(), nxt)

        # 没有共享会话：按 autopcr 原有流程完整登录。
        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        self.assertIn("LoadIndexRequest", nxt.names())
        self.assertTrue(mgr._logged)
        self.assertEqual(sdk.post_login_calls, 1)
        # 登录成功后发布 viewer_id、每日重置时间与会话头（临时键合并到正式键）。
        published = login_publishes(shared)[-1]
        self.assertEqual(published["viewer_id"], 777)
        self.assertEqual(published["expires_at"], FUTURE_RESET)
        self.assertTrue(published["replace"])
        state = shared.snapshot_key(shared.key(777, 0))
        self.assertIsNotNone(state)
        self.assertTrue(state.is_valid())
        self.assertEqual(state.viewer_id, 777)
        self.assertEqual(state.expires_at, FUTURE_RESET)
        self.assertEqual(state.headers["SID"], "sid-after-login")
        # 之后的顶层请求采用刚发布的会话。
        self.assertEqual(
            nxt.headers_for("GameRequest").get("SID"), "sid-after-login"
        )
        # 本地键跟着临时键合并到正式键。
        self.assertEqual(binding.viewer_id, 777)
        self.assertEqual(binding.key, shared.key(777, 0))

    async def test_account_without_shared_session_binding_keeps_old_login_flow(self):
        sdk = FakeSdk()  # 未关联 pcr-account 的旧账号：sdk 上没有共享会话绑定
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        nxt = FakeNext(container, viewer_id=888)

        await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        self.assertIn("LoadIndexRequest", nxt.names())
        self.assertIn("HomeIndexRequest", nxt.names())
        self.assertTrue(mgr._logged)
        self.assertIsNone(mgr.shared_session)
        self.assertIsNone(mgr.login_uid)

    async def test_expired_shared_session_logs_in_again(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=1,  # 每日重置时间已过
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        nxt = FakeNext(container, viewer_id=12345)

        await mgr.request(GameRequest(), nxt)

        self.assertEqual(sdk.login_calls, 1)
        self.assertIn("ToolSdkLoginRequest", nxt.names())
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.is_valid())
        self.assertEqual(state.expires_at, FUTURE_RESET)
        self.assertEqual(state.headers["SID"], "sid-after-login")

    async def test_invalidated_session_fails_fast_for_automatic_request(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
            invalidated=True,
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        nxt = FakeNext(container, viewer_id=12345)

        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        # 工单 03：顶号失效后非定时、非显式的自动请求快速失败，不重新登录，
        # 也不清除共享会话的失效标记。
        self.assertEqual(sdk.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", nxt.names())
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.invalidated)
        self.assertEqual(login_publishes(shared), [])

    async def test_request_adopts_and_publishes_updated_headers(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer(headers={"SID": "stale-sid"})
        mgr = make_sessionmgr(sdk, container)
        mgr._logged = True  # 已经登录过，只验证普通请求的采用与回写

        def handler(next_obj, request):
            # 模拟响应里的新会话头由 apiclient 写回客户端。
            container._headers["SID"] = "sid-refreshed"
            container._headers["REQUEST-ID"] = "req-refreshed"
            return NO_RESULT

        nxt = FakeNext(container, handler=handler)

        await mgr.request(GameRequest(), nxt)

        self.assertEqual(nxt.headers_for("GameRequest")["SID"], "sid-shared")
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertEqual(state.headers["SID"], "sid-refreshed")
        self.assertEqual(state.headers["REQUEST-ID"], "req-refreshed")
        # 普通请求的发布不应清除 invalidated 标记（默认保留）。
        self.assertEqual(shared.publishes[-1]["kind"], "request")
        self.assertFalse(shared.publishes[-1]["clear_invalidated"])

    async def test_business_error_response_still_publishes_new_headers(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        mgr._logged = True

        def handler(next_obj, request):
            # 业务错误响应也带回了新的会话头。
            container._headers["SID"] = "sid-from-error"
            container._headers["REQUEST-ID"] = "req-from-error"
            raise ApiException("业务错误", 1, 123)

        nxt = FakeNext(container, handler=handler)

        with self.assertRaises(ApiException):
            await mgr.request(GameRequest(), nxt)

        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertEqual(state.headers["SID"], "sid-from-error")
        self.assertEqual(state.headers["REQUEST-ID"], "req-from-error")
        self.assertFalse(state.invalidated)

    async def test_session_invalid_response_marks_invalidated_and_stops(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        mgr._logged = True

        def handler(next_obj, request):
            container._headers["SID"] = "sid-session-error"
            raise ApiException("会话失效", None, 6002)

        nxt = FakeNext(container, handler=handler)

        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.invalidated)
        # 错误响应里带的新会话头仍被回写。
        self.assertEqual(state.headers["SID"], "sid-session-error")
        self.assertEqual(len(shared.invalidations), 1)

    async def test_reuse_session_invalid_during_init_fails_fast_for_automatic_request(self):
        shared = FakeSharedSessions()
        shared.seed(
            shared.key(12345, 0),
            viewer_id=12345,
            headers=SHARED_HEADERS,
            expires_at=FUTURE_RESET,
        )
        binding = SharedSessionBinding(
            shared, platform=0, viewer_id=12345, pending_identifier="acct"
        )
        sdk = FakeSdk(shared_session=binding)
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        attempts = {"load": 0}

        def handler(next_obj, request):
            if isinstance(request, LoadIndexRequest) and attempts["load"] == 0:
                attempts["load"] += 1
                raise ApiException("会话失效", None, 6002)
            return NO_RESULT

        nxt = FakeNext(container, viewer_id=12345, handler=handler)

        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), nxt)

        # 工单 03：自动请求复用共享会话时发现会话已失效，视为顶号并快速失败；
        # 不再回退完整登录（定时任务/手动动作启动时的回退由工单 03 测试覆盖）。
        self.assertEqual(sdk.login_calls, 0)
        self.assertEqual(nxt.count("ToolSdkLoginRequest"), 0)
        self.assertEqual(nxt.count("LoadIndexRequest"), 1)
        state = shared.snapshot_key(shared.key(12345, 0))
        self.assertTrue(state.invalidated)


if __name__ == "__main__":
    unittest.main()
