"""与 pcr-account 真实 SharedSessions 的集成测试（纯内存，不联网）。

验证 autopcr 发布的会话能被另一个假客户端（模拟 kanna）采用、反过来也能采用
其他客户端刷新的会话，以及登录锁与请求锁不会让两个客户端交错。

需要 pcr-account 集成分支提供的共享登录会话接口；未安装该接口时整个模块跳过。
"""

import asyncio
import unittest

try:  # pcr-account 0.2.0 没有共享登录会话接口
    from pcr_account import SharedSessions as PcrSharedSessions
    from pcr_account import (
        expires_at_from_daily_reset as pcr_expires_at_from_daily_reset,
    )
except Exception:  # pragma: no cover - 旧版 pcr-account 下跳过
    PcrSharedSessions = None
    pcr_expires_at_from_daily_reset = None

from autopcr.core.sharedsession import SharedSessionBinding
from autopcr.model.error import PanicError
from autopcr.model.models import CheckGameStartRequest

from tests._fakes import (
    FUTURE_RESET,
    NO_RESULT,
    FakeContainer,
    FakeNext,
    FakeSdk,
    GameRequest,
    make_binding as make_fake_binding,
    make_sessionmgr,
)


def make_binding(shared, *, viewer_id=None, pending_identifier="uid-shared"):
    return make_fake_binding(
        shared,
        viewer_id=viewer_id,
        pending_identifier=pending_identifier,
        expires_at_from_daily_reset=pcr_expires_at_from_daily_reset,
    )


class SignalingBinding(SharedSessionBinding):
    """在尝试获取登录锁时发信号，测试据此确认第二个客户端已经开始等待。"""

    def __init__(self, *args, on_login=None, on_request=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_login = on_login
        self._on_request = on_request

    def login_scope(self):
        if self._on_login is not None:
            self._on_login()
        return super().login_scope()

    def request_scope(self):
        if self._on_request is not None:
            self._on_request()
        return super().request_scope()


async def fake_kanna_request(shared, *, viewer_id=12345, platform=0):
    """模拟 kanna/其他插件：在共享锁内采用当前会话、发送并回写新会话头。

    返回它发送请求时实际带上的会话头。
    """
    headers = {
        "SID": "kanna-stale-sid",
        "APP-VER": "11.7.2",
        "DEVICE-ID": "device",
        "RES-KEY": "res-key",
    }
    sent = {}
    async with shared.request(shared.key(viewer_id, platform)) as lease:
        lease.adopt(headers)
        sent.update(headers)
        headers["SID"] = "sid-from-kanna"
        headers["REQUEST-ID"] = "req-from-kanna"
        lease.publish(headers, replace=True)
    return sent


@unittest.skipUnless(
    PcrSharedSessions is not None,
    "需要 pcr-account 集成分支的共享登录会话接口 (PYTHONPATH 指向其 lib)",
)
class SharedSessionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_another_client_adopts_autopcr_session_without_logging_in_again(
        self,
    ):
        shared = PcrSharedSessions()

        # autopcr 客户端 A：没有共享会话，按原流程完整登录并发布。
        sdk_a = FakeSdk(
            shared_session=make_binding(shared),
            account="autopcr-a",
            sdk_id="sdk-a",
        )
        container_a = FakeContainer()
        mgr_a = make_sessionmgr(sdk_a, container_a)
        next_a = FakeNext(container_a, viewer_id=12345, new_sid="sid-from-a")
        await mgr_a.request(GameRequest(), next_a)
        self.assertEqual(sdk_a.login_calls, 1)

        state = shared.snapshot(12345, 0)
        self.assertIsNotNone(state)
        self.assertTrue(state.is_valid())
        self.assertEqual(state.headers["SID"], "sid-from-a")
        self.assertEqual(state.expires_at, FUTURE_RESET)

        # 第二个 autopcr 客户端 B（等价于 kanna 这类外部客户端）：viewer_id
        # 尚不可知，用与 A 相同的临时键；它应采用 A 的会话，不再做完整登录。
        sdk_b = FakeSdk(
            shared_session=make_binding(shared),
            account="autopcr-b",
            sdk_id="sdk-b",
        )
        container_b = FakeContainer()
        mgr_b = make_sessionmgr(sdk_b, container_b)
        next_b = FakeNext(container_b, viewer_id=12345, new_sid="sid-from-b")
        await mgr_b.request(GameRequest(), next_b)

        self.assertEqual(sdk_b.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", next_b.names())
        self.assertIn("LoadIndexRequest", next_b.names())
        self.assertTrue(mgr_b._logged)
        # 初始化请求采用的是 autopcr A 发布的会话头。
        self.assertEqual(
            next_b.headers_for("CheckGameStartRequest")["SID"], "sid-from-a"
        )
        # B 刷新后的会话头回写到共享会话，且 viewer_id 合并到正式键。
        state = shared.snapshot(12345, 0)
        self.assertTrue(state.is_valid())
        self.assertEqual(state.headers["SID"], "sid-from-b")

        # 模拟 kanna/其他插件：采用 B 刷新后的会话头，并发布会话。
        sent = await fake_kanna_request(shared)
        self.assertEqual(sent["SID"], "sid-from-b")
        state = shared.snapshot(12345, 0)
        self.assertEqual(state.headers["SID"], "sid-from-kanna")

        # autopcr A 的下一次请求应立刻采用 kanna 刷新的会话头。
        next_a2 = FakeNext(container_a)
        await mgr_a.request(GameRequest(), next_a2)
        self.assertEqual(
            next_a2.headers_for("GameRequest")["SID"], "sid-from-kanna"
        )

    async def test_login_lock_serializes_clients_and_avoids_second_login(self):
        shared = PcrSharedSessions()
        entered_b = asyncio.Event()

        sdk_a = FakeSdk(
            shared_session=make_binding(shared),
            account="lock-a",
            sdk_id="sdk-lock-a",
        )
        container_a = FakeContainer()
        mgr_a = make_sessionmgr(sdk_a, container_a)
        started_a = asyncio.Event()
        release_a = asyncio.Event()

        async def block_init(next_obj, request):
            if isinstance(request, CheckGameStartRequest) and not started_a.is_set():
                started_a.set()
                await release_a.wait()
            return NO_RESULT

        next_a = FakeNext(
            container_a,
            viewer_id=12345,
            new_sid="sid-from-a",
            handler=block_init,
        )

        sdk_b = FakeSdk(
            shared_session=SignalingBinding(
                shared,
                platform=0,
                pending_identifier="uid-shared",
                on_login=entered_b.set,
                expires_at_from_daily_reset=pcr_expires_at_from_daily_reset,
            ),
            account="lock-b",
            sdk_id="sdk-lock-b",
        )
        container_b = FakeContainer()
        mgr_b = make_sessionmgr(sdk_b, container_b)
        next_b = FakeNext(container_b, viewer_id=12345, new_sid="sid-from-b")

        task_a = asyncio.create_task(mgr_a.request(GameRequest(), next_a))
        await asyncio.wait_for(started_a.wait(), 2)
        # A 正持有登录锁进行完整登录；B 此时尝试获取登录权。
        task_b = asyncio.create_task(mgr_b.request(GameRequest(), next_b))
        await asyncio.wait_for(entered_b.wait(), 2)
        await asyncio.sleep(0.05)
        self.assertFalse(task_a.done())
        # B 在 A 登录完成前不得发出任何请求或开始登录，避免交错改写会话头。
        self.assertEqual(next_b.calls, [])
        self.assertEqual(sdk_b.login_calls, 0)

        release_a.set()
        await asyncio.wait_for(asyncio.gather(task_a, task_b), 5)

        self.assertEqual(sdk_a.login_calls, 1)
        # A 已经发布会话：B 拿到登录锁后直接复用，不发生第二次登录。
        self.assertEqual(sdk_b.login_calls, 0)
        self.assertNotIn("ToolSdkLoginRequest", next_b.names())
        self.assertEqual(
            next_b.headers_for("CheckGameStartRequest")["SID"], "sid-from-a"
        )
        state = shared.snapshot(12345, 0)
        self.assertTrue(state.is_valid())
        self.assertEqual(state.headers["SID"], "sid-from-b")

    async def test_other_client_invalidation_fails_fast_until_cron_start(self):
        shared = PcrSharedSessions()
        sdk = FakeSdk(
            shared_session=make_binding(shared),
            account="invalidate-a",
            sdk_id="sdk-invalidate",
        )
        container = FakeContainer()
        mgr = make_sessionmgr(sdk, container)
        next_a = FakeNext(container, viewer_id=12345, new_sid="sid-first")
        await mgr.request(GameRequest(), next_a)
        self.assertEqual(sdk.login_calls, 1)

        # 另一个客户端把会话标成顶号失效。
        async with shared.request(shared.key(12345, 0)) as lease:
            lease.invalidate()
        self.assertTrue(shared.snapshot(12345, 0).invalidated)

        # 顶号后的自动请求快速失败，不重新登录。
        await mgr.clear_session()
        next_b = FakeNext(container, viewer_id=12345, new_sid="sid-second")
        with self.assertRaises(PanicError):
            await mgr.request(GameRequest(), next_b)
        self.assertEqual(sdk.login_calls, 1)
        self.assertNotIn("ToolSdkLoginRequest", next_b.names())
        self.assertTrue(shared.snapshot(12345, 0).invalidated)

        # 到点定时任务启动时允许重新登录并发布新会话（清除 invalidated）。
        container.set_cron_run()
        mgr.begin_task()
        next_c = FakeNext(container, viewer_id=12345, new_sid="sid-cron")
        await mgr.request(GameRequest(), next_c)
        # 走完整登录流程（B 站 token 可来自本地缓存，但仍有 SDK 登录请求）。
        self.assertIn("ToolSdkLoginRequest", next_c.names())
        state = shared.snapshot(12345, 0)
        self.assertTrue(state.is_valid())
        self.assertFalse(state.invalidated)
        self.assertEqual(state.headers["SID"], "sid-cron")

    async def test_request_lock_serializes_clients_and_shares_new_headers(self):
        shared = PcrSharedSessions()
        async with shared.login(shared.key(12345, 0)) as lease:
            lease.publish(
                {
                    "SID": "sid-initial",
                    "APP-VER": "11.7.2",
                    "DEVICE-ID": "device",
                    "RES-KEY": "res-key",
                },
                viewer_id=12345,
                expires_at=FUTURE_RESET,
                replace=True,
            )

        started_a = asyncio.Event()
        release_a = asyncio.Event()

        async def block_request(next_obj, request):
            if not started_a.is_set():
                started_a.set()
                await release_a.wait()
                # 模拟响应把新的会话头写回客户端。
                next_obj.container._headers["SID"] = "sid-from-a-request"
            return NO_RESULT

        sdk_a = FakeSdk(
            shared_session=make_binding(shared, viewer_id=12345),
            account="req-lock-a",
            sdk_id="sdk-req-lock-a",
        )
        container_a = FakeContainer()
        mgr_a = make_sessionmgr(sdk_a, container_a)
        mgr_a._logged = True
        next_a = FakeNext(container_a, handler=block_request)

        entered_b = asyncio.Event()
        sdk_b = FakeSdk(
            shared_session=SignalingBinding(
                shared,
                platform=0,
                viewer_id=12345,
                pending_identifier="uid-shared",
                on_request=entered_b.set,
                expires_at_from_daily_reset=pcr_expires_at_from_daily_reset,
            ),
            account="req-lock-b",
            sdk_id="sdk-req-lock-b",
        )
        container_b = FakeContainer()
        mgr_b = make_sessionmgr(sdk_b, container_b)
        mgr_b._logged = True
        next_b = FakeNext(container_b)

        task_a = asyncio.create_task(mgr_a.request(GameRequest(), next_a))
        await asyncio.wait_for(started_a.wait(), 2)
        # A 正在共享请求锁内等待响应；B 的下一次请求必须排队。
        task_b = asyncio.create_task(mgr_b.request(GameRequest(), next_b))
        await asyncio.wait_for(entered_b.wait(), 2)
        await asyncio.sleep(0.05)
        self.assertFalse(task_a.done())
        self.assertEqual(next_b.calls, [])

        release_a.set()
        await asyncio.wait_for(asyncio.gather(task_a, task_b), 5)

        # A 回写的新会话头在 B 发出请求前被采用。
        self.assertEqual(
            next_b.headers_for("GameRequest")["SID"], "sid-from-a-request"
        )
        state = shared.snapshot(12345, 0)
        self.assertTrue(state.is_valid())
        self.assertEqual(state.headers["SID"], "sid-from-a-request")

if __name__ == "__main__":
    unittest.main()
