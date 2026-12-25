"""pcr-account 桥接层：只为已关联且可用共享接口的账号构造共享会话绑定。"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from autopcr.core.sdkclient import platform
from autopcr.core.sharedsession import SharedSessionBinding
from autopcr.module import accountmgr
from autopcr.module import pcr_account_bridge as bridge

from tests._fakes import FUTURE_RESET, FakeSharedSessions


class FakeService:
    def __init__(self, rows, shared_sessions):
        self.rows = rows
        self.shared_sessions = shared_sessions
        self.list_calls = []

    async def list_accounts(self, user_id):
        self.list_calls.append(user_id)
        return list(self.rows)


def row(**values):
    defaults = {
        "id": 7,
        "user_id": 12345,
        "platform": 0,
        "viewer_id": None,
        "account": None,
        "refresh": None,
    }
    defaults.update(values)
    return SimpleNamespace(**defaults)


class SharedSessionBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unlinked_legacy_account_does_not_touch_pcr_account(self):
        service_mock = AsyncMock(side_effect=AssertionError("不应调用 pcr-account"))
        with patch.object(bridge, "get_service", new=service_mock):
            result = await bridge.shared_session_for(
                "12345", SimpleNamespace(pcr_account_id=0)
            )
        self.assertIsNone(result)
        service_mock.assert_not_awaited()

    async def test_unavailable_pcr_account_falls_back_to_old_path(self):
        async def unavailable():
            raise bridge.PcrAccountUnavailable("未安装 pcr-account")

        with patch.object(bridge, "get_service", new=unavailable):
            result = await bridge.shared_session_for(
                "12345", SimpleNamespace(pcr_account_id=7)
            )
        self.assertIsNone(result)

    async def test_missing_shared_interface_falls_back_to_old_path(self):
        cases = [
            # pcr-account 0.2.0 没有 shared_sessions。
            FakeService([row()], None),
            # 共享会话对象缺少 request/login 等必要接口。
            FakeService([row()], SimpleNamespace(key=lambda *a: None)),
        ]
        for service in cases:
            with self.subTest(service=service):
                async def get_service():
                    return service

                with patch.object(bridge, "get_service", new=get_service):
                    result = await bridge.shared_session_for(
                        "12345", SimpleNamespace(pcr_account_id=7)
                    )
                self.assertIsNone(result)

    async def test_missing_bound_row_falls_back_to_old_path(self):
        service = FakeService([], FakeSharedSessions())

        async def get_service():
            return service

        with patch.object(bridge, "get_service", new=get_service):
            result = await bridge.shared_session_for(
                "12345", SimpleNamespace(pcr_account_id=7)
            )
        self.assertIsNone(result)

    async def test_linked_account_builds_binding_with_pending_key(self):
        shared = FakeSharedSessions()
        service = FakeService([row()], shared)

        async def get_service():
            return service

        with patch.object(bridge, "get_service", new=get_service):
            binding = await bridge.shared_session_for(
                "12345", SimpleNamespace(pcr_account_id=7)
            )

        self.assertIsInstance(binding, SharedSessionBinding)
        self.assertIs(binding.sessions, shared)
        self.assertEqual(binding.platform, 0)
        self.assertIsNone(binding.viewer_id)
        # 与 pcr-account ClientSession.shared_key 使用同一临时键标识。
        self.assertEqual(
            binding.key, shared.pending_key(0, "user:12345:7")
        )
        self.assertEqual(binding.login_uid, "user:12345:7")
        self.assertEqual(binding.expires_at_from_daily_reset(FUTURE_RESET), FUTURE_RESET)
        self.assertEqual(service.list_calls, [12345])

    async def test_linked_account_with_viewer_id_uses_formal_key(self):
        for platform_id in (0, 1):
            shared = FakeSharedSessions()
            service = FakeService(
                [row(platform=platform_id, viewer_id=999, account="acct-uid")], shared
            )

            async def get_service():
                return service

            with patch.object(bridge, "get_service", new=get_service):
                binding = await bridge.shared_session_for(
                    "g12345", SimpleNamespace(pcr_account_id=7)
                )

            self.assertEqual(binding.platform, platform_id)
            self.assertEqual(binding.viewer_id, 999)
            self.assertEqual(binding.key, shared.key(999, platform_id))
            self.assertEqual(binding.login_uid, "acct-uid")
            # 群账号映射为负的 user_id。
            self.assertEqual(service.list_calls, [-12345])

    async def test_unexpected_error_reading_shared_session_falls_back(self):
        class BrokenService:
            @property
            def shared_sessions(self):
                raise RuntimeError("boom")

        async def get_service():
            return BrokenService()

        with patch.object(bridge, "get_service", new=get_service):
            result = await bridge.shared_session_for(
                "12345", SimpleNamespace(pcr_account_id=7)
            )
        self.assertIsNone(result)


class AccountMakeClientSharedSessionTests(unittest.IsolatedAsyncioTestCase):
    def _fake_account(self, pcr_account_id=7):
        account = accountmgr.Account.__new__(accountmgr.Account)
        account.qq = "12345"
        account.data = SimpleNamespace(
            pcr_account_id=pcr_account_id,
            username="",
            password="",
            channel=bridge.BSDKNOLOGIN,
        )
        account._parent = SimpleNamespace(farmer=False)
        return account

    async def test_make_client_attaches_shared_session_binding_to_sdk(self):
        binding = object()
        captured = {}

        async def fake_get_client(sdk):
            captured["sdk"] = sdk
            return SimpleNamespace()

        async def fake_shared_session_for(qid, data):
            self.assertEqual(qid, "12345")
            self.assertEqual(data.pcr_account_id, 7)
            return binding

        patched_creds = bridge.Credentials(
            channel=bridge.BSDKNOLOGIN,
            username="u",
            password="p",
            source="pcr",
            pcr_account_id=7,
        )
        account = self._fake_account()
        with patch.object(
            bridge, "resolve_credentials", new=AsyncMock(return_value=patched_creds)
        ), patch.object(
            bridge, "shared_session_for", new=fake_shared_session_for
        ), patch.object(accountmgr.clientpool, "get_client", new=fake_get_client):
            await accountmgr.Account._make_client(account, platform.Android)

        self.assertIs(captured["sdk"].shared_session, binding)

    async def test_make_client_without_shared_session_keeps_old_path(self):
        captured = {}

        async def fake_get_client(sdk):
            captured["sdk"] = sdk
            return SimpleNamespace()

        async def no_shared_session(qid, data):
            return None

        patched_creds = bridge.Credentials(
            channel=bridge.BSDKNOLOGIN,
            username="u",
            password="p",
            source="pcr",
            pcr_account_id=7,
        )
        account = self._fake_account()
        with patch.object(
            bridge, "resolve_credentials", new=AsyncMock(return_value=patched_creds)
        ), patch.object(
            bridge, "shared_session_for", new=no_shared_session
        ), patch.object(accountmgr.clientpool, "get_client", new=fake_get_client):
            await accountmgr.Account._make_client(account, platform.Android)

        self.assertIsNone(getattr(captured["sdk"], "shared_session", None))


if __name__ == "__main__":
    unittest.main()
