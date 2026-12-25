"""复用共享会话跳过 SDK 登录时，客户端池仍要登记账号 uid 并防重复请求。"""

import unittest
from types import SimpleNamespace

from autopcr.core.clientpool import PoolClientWrapper, PreRequestHandler
from autopcr.model.sdkrequests import ToolSdkLoginRequest

from tests._fakes import GameRequest


class FakePool:
    def __init__(self):
        self.calls = []

    def _on_sdk_login(self, client):
        self.calls.append((client.uid, id(client)))


class FakeSession:
    def __init__(self, logged, login_uid=None):
        self._logged = logged
        self.login_uid = login_uid


class RecordingChain:
    def __init__(self):
        self.requests = []

    async def request(self, request):
        self.requests.append(request)
        return SimpleNamespace()


def make_client(session, uid=None):
    client = PoolClientWrapper.__new__(PoolClientWrapper)
    client.uid = uid
    client.last_access = 0
    client.session = session
    return client


class PreRequestHandlerSharedSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_reused_shared_session_registers_uid_with_pool(self):
        pool = FakePool()
        client = make_client(FakeSession(logged=True, login_uid="uid-from-binding"))
        handler = PreRequestHandler(pool)
        handler.register_to(client)
        chain = RecordingChain()

        await handler.request(GameRequest(), chain)

        # 复用共享会话时没有 ToolSdkLoginRequest；仍按原逻辑登记 uid，恢复
        # active_uids 防重复请求与客户端池复用。
        self.assertEqual(client.uid, "uid-from-binding")
        self.assertEqual(pool.calls, [("uid-from-binding", id(client))])
        self.assertEqual(len(chain.requests), 1)

    async def test_not_logged_request_does_not_register_pool_uid(self):
        pool = FakePool()
        client = make_client(FakeSession(logged=False, login_uid="uid-from-binding"))
        handler = PreRequestHandler(pool)
        handler.register_to(client)

        await handler.request(GameRequest(), RecordingChain())

        self.assertIsNone(client.uid)
        self.assertEqual(pool.calls, [])

    async def test_tool_sdk_login_request_keeps_original_registration(self):
        pool = FakePool()
        client = make_client(FakeSession(logged=False, login_uid="uid-from-binding"))
        handler = PreRequestHandler(pool)
        handler.register_to(client)
        request = ToolSdkLoginRequest(
            uid="bili-uid", access_key="key", platform="2", channel_id="1"
        )

        await handler.request(request, RecordingChain())

        self.assertEqual(client.uid, "bili-uid")
        self.assertEqual(pool.calls, [("bili-uid", id(client))])

    async def test_already_registered_client_is_not_registered_again(self):
        pool = FakePool()
        client = make_client(
            FakeSession(logged=True, login_uid="uid-from-binding"), uid="uid-from-binding"
        )
        handler = PreRequestHandler(pool)
        handler.register_to(client)

        await handler.request(GameRequest(), RecordingChain())

        self.assertEqual(pool.calls, [])


if __name__ == "__main__":
    unittest.main()
