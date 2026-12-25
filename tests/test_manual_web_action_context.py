"""手动网页动作的显式请求上下文标记。

do_daily / do_single 这类手动动作在启动时允许在共享会话因顶号失效后强制
重登；只读/元数据网页请求与普通后台请求不能被误标为显式动作。
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import autopcr.http_server.httpserver as httpserver
from autopcr.core.sharedsession import (
    explicit_session_action,
    is_explicit_session_action,
)


class FakeUser:
    def __init__(self, auth_id="12345"):
        self.auth_id = auth_id

    @property
    def is_authenticated(self):
        async def _true():
            return True

        return _true()


class FakeRequest:
    def __init__(self, payload=None):
        self.payload = payload or {}

    async def get_json(self):
        return dict(self.payload)


class RecordingAccount:
    def __init__(self):
        self._parent = SimpleNamespace(secret=SimpleNamespace(clan=False))
        self.config = {}
        self.calls = []

    def _record(self, name):
        self.calls.append((name, is_explicit_session_action()))

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def do_daily(self, *args):
        self._record("do_daily")
        return None

    async def do_from_key(self, config, key, *args):
        self._record("do_from_key")
        return None

    async def generate_info(self):
        self._record("generate_info")
        return {}

    async def generate_result_info(self):
        self._record("generate_result_info")
        return {}

    def get_single_result_list(self, order):
        return []


class FakeAccountManager:
    def __init__(self, account):
        self.account = account
        self.qid = "12345"
        self.secret = SimpleNamespace(disabled=False, clan=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def sync_pcr_accounts(self):
        return None

    def load(self, acc, readonly=False, use_client=True):
        return self.account


class FakeUserManager:
    def __init__(self, manager):
        self.manager = manager

    def load(self, qid, readonly=False):
        return self.manager


class ManualWebActionContextTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = httpserver.HttpServer()

    def _view(self, name):
        return self.server.quart.view_functions[name]

    async def _call(self, name, account, payload=None):
        manager = FakeAccountManager(account)
        patches = [
            patch.object(httpserver, "current_user", FakeUser()),
            patch.object(httpserver, "usermgr", FakeUserManager(manager)),
        ]
        if payload is not None:
            patches.append(patch.object(httpserver, "request", FakeRequest(payload)))
        with patches[0], patches[1]:
            if len(patches) == 3:
                with patches[2]:
                    return await self._view(name)(acc="alias")
            return await self._view(name)(acc="alias")

    async def test_do_daily_marks_explicit_action(self):
        account = RecordingAccount()
        await self._call("app.api.do_daily", account)
        self.assertEqual(account.calls[0], ("do_daily", True))
        self.assertFalse(is_explicit_session_action())

    async def test_do_single_marks_explicit_action(self):
        account = RecordingAccount()
        await self._call("app.api.do_single", account, payload={"order": "x"})
        self.assertEqual(account.calls[0], ("do_from_key", True))
        self.assertFalse(is_explicit_session_action())

    async def test_readonly_account_metadata_request_is_not_explicit(self):
        account = RecordingAccount()
        await self._call("app.api.get_account", account)
        self.assertEqual(account.calls, [("generate_info", False)])
        self.assertFalse(is_explicit_session_action())

    async def test_explicit_action_context_propagates_to_child_tasks(self):
        async def check():
            return is_explicit_session_action()

        with explicit_session_action():
            child = asyncio.create_task(check())
        self.assertTrue(await child)
        self.assertFalse(is_explicit_session_action())


if __name__ == "__main__":
    unittest.main()
