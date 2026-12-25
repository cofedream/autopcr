# 名字需要斟酌一下

import asyncio
from dataclasses import dataclass, field
from dataclasses_json import dataclass_json
from werkzeug.exceptions import Forbidden
from copy import copy

from ..core.sdkclient import account, platform
from .modulemgr import ModuleManager, TaskResult, ModuleResult, eResultStatus, TaskResultInfo, ModuleResultInfo, ResultInfo
import os, re, shutil, time
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union
from ..constants import CLAN_BATTLE_FORBID_PATH, CONFIG_PATH, OLD_CONFIG_PATH, RESULT_DIR, BSDK, BSDKNOLOGIN, CHANNEL_OPTION, QSDK, SUPERUSER
from asyncio import Lock
import json
from copy import deepcopy
import hashlib
from ..db.database import db
import datetime
import traceback
from ..core.clientpool import instance as clientpool, PoolClientWrapper
from ..sdk.sdkclients import create
from ..util.logger import instance as logger
from . import pcr_account_bridge as pcr_bridge

class AccountException(Exception):
    pass
class UserException(Exception):
    pass
class PermissionLimitedException(Forbidden):
    pass
class UserDisabledException(Forbidden):
    pass

@dataclass_json
@dataclass
class AccountData:
    # username/password 只保留给旧版本地账号文件兼容与首次迁移；
    # 关联到 pcr_account 后凭据以共享账号库为准，这两个字段会被清空。
    username: str = ""
    password: str = ""
    channel: str = BSDK
    pcr_account_id: int = 0
    config: Dict[str, Any] = field(default_factory=dict)
    daily_result: List[TaskResultInfo] = field(default_factory=list)
    single_result: Dict[str, List[ModuleResultInfo]] = field(default_factory=dict)
    batch_accounts: List[str] = field(default_factory=list)

@dataclass_json
@dataclass
class UserData:
    password: str = ""
    default_account: str = ""
    clan: bool = False
    admin: bool = False
    disabled: bool = False

BATCHINFO = "BATCH_RUNNER"

class Account(ModuleManager):
    _account_locks: Dict[str, Lock] = dict()

    def __init__(self, parent: 'AccountManager', qid: str, account: str, readonly: bool = False, use_client: bool = True):
        self._filename = parent.path(account)
        self._lck = Account._account_locks.setdefault(self._filename, Lock())
        self._parent = parent
        self.readonly = readonly
        self.use_client = use_client
        self._lock_acquired = False
        self.client = None
        self._id = hashlib.md5(account.encode('utf-8')).hexdigest()

        if not os.path.exists(self._filename):
            if account == BATCHINFO:
                with open(self._filename, 'w') as f:
                    f.write(AccountData().to_json())
            else:
                raise AccountException("账号不存在")

        with open(self._filename, 'r') as f:
            self.data: AccountData = AccountData.from_json(f.read())
            self.old_data: AccountData = deepcopy(self.data)

        self.qq = qid
        self.alias = account
        self.token = f"{self.qq}_{self.alias}"
        super().__init__(deepcopy(self.data.config))

    async def _do_aenter(self):
        if not self.readonly:
            logger.debug(f"Acquire lock {self._filename}")
            await self._lck.acquire()
            self._lock_acquired = True
            try:
                # 只读写账号元数据（保存凭据/配置）时跳过 SDK 客户端初始化：
                # 新账号尚无凭据，初始化客户端必然失败，不能反过来阻塞凭据保存。
                if self.use_client:
                    await super().__aenter__()
            except BaseException:
                # __aenter__ 失败时 Python 不会调用 __aexit__，这里必须释放锁
                self._lck.release()
                self._lock_acquired = False
                logger.debug(f"Release lock {self._filename} after enter failure")
                raise
        return self

    async def __aenter__(self):
        return await self._do_aenter()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if not self.readonly:
            try:
                if self.client is not None:
                    await super().__aexit__(exc_type, exc_val, exc_tb)
            finally:
                try:
                    if self.data != self.old_data:
                        await self.save_data()
                finally:
                    if self._lock_acquired:
                        self._lck.release()
                        self._lock_acquired = False
                        logger.debug(f"Release lock {self._filename}")

    async def save_data(self):
        with open(self._filename, 'w') as f:
            f.write(self.data.to_json())

    async def push_result(self, result_list: List[Any], result: ResultInfo) -> List[Any]:
        while len(result_list) >= 4:
            result_list.pop().delete_result()
        return [result] + result_list

    async def save_daily_result(self, result: TaskResult, status: eResultStatus) -> TaskResultInfo:
        now = datetime.datetime.now()
        time_safe = db.format_time_safe(now)
        file = os.path.join(RESULT_DIR, f"{self.token}_daily_{time_safe}.json")

        item = TaskResultInfo(alias = self.alias, key=time_safe, path = file, time = db.format_time(now), status = status)
        item.save_result(result)
        self.data.daily_result = await self.push_result(self.data.daily_result, item)
        return item

    async def save_single_result(self, module: str, result: ModuleResult) -> ModuleResultInfo:
        now = datetime.datetime.now()
        time_safe = db.format_time_safe(now)
        file = os.path.join(RESULT_DIR, f"{self.token}_{module}_{time_safe}.json")

        item = ModuleResultInfo(alias = self.alias, key = time_safe, path = file, time = db.format_time(now), status = result.status)
        item.save_result(result)
        self.data.single_result[module] = await self.push_result(self.data.single_result.get(module, []), item)
        return item

    async def get_daily_result_from_id(self, id: int = 0) -> Union[None, TaskResult]:
        try:
            return self.data.daily_result[id].get_result()
        except Exception as e:
            logger.exception(e)
            return None

    async def get_single_result_from_id(self, module, id: int = 0) -> Union[None, ModuleResult]:
        try:
            return self.data.single_result[module][id].get_result()
        except Exception as e:
            logger.exception(e)
            return None

    async def get_daily_result_from_key(self, key: str) -> Union[None, TaskResult]:
        try: # 为何不用dict？因为先前就用的list，不好更改，以及结果数不多，直接遍历也无所谓
            result = next(filter(lambda x: x.key == key, self.data.daily_result))
            return result.get_result()
        except Exception as e:
            logger.exception(e)
            return None

    async def get_single_result_from_key(self, module, key: str) -> Union[None, ModuleResult]:
        try:
            result = next(filter(lambda x: x.key == key, self.data.single_result[module]))
            return result.get_result()
        except Exception as e:
            logger.exception(e)
            return None

    @property
    def id(self) -> str:
        return self._id

    def get_last_daily_clean(self) -> TaskResultInfo:
        daily_result = self.get_daily_result_list()
        if daily_result:
            return daily_result[0]
        else:
            return TaskResultInfo()

    def get_daily_result_list(self) -> List[TaskResultInfo]:
        ret = self.data.daily_result
        return ret

    def get_single_result_list(self, module: str) -> List[ModuleResultInfo]:
        ret = self.data.single_result.get(module, [])
        return ret

    async def get_client(self) -> PoolClientWrapper:
        return await self.get_android_client()

    async def _post_bili_login(self, creds: pcr_bridge.Credentials, uid: str, access_key: str):
        try:
            pcr_id = await pcr_bridge.remember_bili_login(
                self.qq,
                uid,
                access_key,
                creds.username,
                creds.password,
                pcr_account_id=creds.pcr_account_id,
            )
        except Exception as e:
            # 游戏登录已经成功，回写共享账号库失败不应中断本次任务
            logger.exception(e)
            return
        if pcr_id and self.data.pcr_account_id != pcr_id:
            self.data.pcr_account_id = pcr_id
            # 旧版本地 B 站账密已经写入 pcr_account，清掉避免继续保存明文
            self.data.username = ""
            self.data.password = ""

    async def _post_game_login(self, viewer_id, user_name):
        pcr_id = self.data.pcr_account_id
        if not pcr_id:
            return
        try:
            await pcr_bridge.remember_game_profile(self.qq, pcr_id, viewer_id, user_name)
        except Exception as e:
            # 游戏登录已经成功，回写共享账号库失败不应中断本次任务
            logger.exception(e)

    async def _make_client(self, platform_type) -> PoolClientWrapper:
        try:
            creds = await pcr_bridge.resolve_credentials(self.qq, self.data)
        except pcr_bridge.BridgeError as e:
            raise AccountException(str(e)) from e
        sdk = create(creds.channel, account(
            creds.username,
            creds.password,
            platform_type,
            self._parent.farmer
        ))
        # 已关联 pcr-account 且共享会话接口可用时，让 sessionmgr 在锁内采用/
        # 发布共享登录会话；否则 sdk 上没有该绑定，完全沿用旧登录流程。
        shared_session = await pcr_bridge.shared_session_for(self.qq, self.data)
        if shared_session is not None:
            sdk.shared_session = shared_session
        if creds.channel == BSDK:
            async def on_bili_login(uid: str, access_key: str):
                await self._post_bili_login(creds, uid, access_key)
            sdk.append_post_login_result(on_bili_login)
        async def on_game_login(viewer_id, user_name):
            await self._post_game_login(viewer_id, user_name)
        sdk.append_post_game_login(on_game_login)
        return await clientpool.get_client(sdk)

    async def get_ios_client(self) -> PoolClientWrapper: # Header TODO
        return await self._make_client(platform.IOS)

    async def get_android_client(self) -> PoolClientWrapper:
        return await self._make_client(platform.Android)

    async def _display_credentials(self) -> Tuple[str, str, bool]:
        if self.alias == BATCHINFO:
            return "", self.data.channel, False
        if self.data.pcr_account_id:
            row = None
            try:
                row = await pcr_bridge.find_account_for_data(self.qq, self.data)
            except pcr_bridge.PcrAccountUnavailable:
                row = None
            if row is not None:
                return pcr_bridge.display_credentials(row)
        if self.data.username or self.data.password:
            return self.data.username, self.data.channel, bool(self.data.password)
        return "", self.data.channel, False

    async def generate_info(self):
        username, channel, has_password = await self._display_credentials()
        return {
            'alias': self.alias,
            'username': username,
            'password': 8 * "*" if has_password else "",
            'channel': channel,
            'channel_option': CHANNEL_OPTION,
            'area': super().generate_tab(clan = self._parent.secret.clan)
        }

    async def update_credentials(self, username: str, password: str, channel: str):
        """把网页端填写的账号密码写入共享 pcr_account，并关联到当前别名。"""
        if channel not in CHANNEL_OPTION:
            raise AccountException(f"未知服务器：{channel}")
        old_id = self.data.pcr_account_id
        try:
            row = await pcr_bridge.bind_account(self.qq, username, password, channel)
        except pcr_bridge.BridgeError as e:
            raise AccountException(str(e)) from e
        for other_alias in self._parent.accounts():
            if other_alias == self.alias:
                continue
            try:
                other = self._parent._read_data(other_alias)
            except Exception:
                continue
            if other.pcr_account_id == row.id:
                raise AccountException(f"该账号已绑定到昵称【{other_alias}】，请先删除或修改那个昵称")
        if old_id and old_id != row.id:
            try:
                await pcr_bridge.delete_binding(self.qq, old_id)
            except pcr_bridge.BridgeError as e:
                logger.warning(f"清理旧 pcr-account 绑定失败：{e}")
        self.data.pcr_account_id = row.id
        self.data.username = ""
        self.data.password = ""
        self.data.channel = channel

    async def generate_result_info(self):
        ret = {
            'name': self.alias,
            'daily_clean_time': self.get_last_daily_clean().to_dict(),
            'clan_forbid': await self.is_clan_battle_forbidden() and not self._parent.secret.clan and not self._parent.is_admin()
            }
        return ret

    def generate_modules_info(self, key: str):
        info = super().generate_modules_info(key)
        return info

    async def delete(self):
        await self._parent.delete(self.alias)

    async def is_clan_battle_forbidden(self):
        username, _, _ = await self._display_credentials()
        if not username:
            return False
        return self._parent._parent.is_clan_battle_forbidden(username.lower())

class AccountBatch(Account):
    def __init__(self, parent: 'AccountManager', qid: str, accounts: str = BATCHINFO, readonly: bool = False, force_use_all: bool = False, use_client: bool = True):
        super().__init__(parent, qid, accounts, readonly, use_client)
        if force_use_all:
            self.enable_account = sorted(list(self._parent.accounts()))
        else:
            self.enable_account = sorted(set([x for x in self.data.batch_accounts]) & set(self._parent.accounts()))

    async def generate_info(self):
        accounts = list(self.enable_account)
        all_accounts = sorted(list(self._parent.accounts()))
        return {
            'alias': self.alias,
            'batch_accounts': accounts,
            'all_accounts': all_accounts,
            'area': super().generate_tab(clan = self._parent.secret.clan, batch = True)
        }

    async def do_from_key(self, config: dict, key: str, isAdminCall: bool = False) -> List[ModuleResultInfo]:
        async def do_from_key_pre(alias: str):
            async with self._parent.load(alias) as acc:
                res = await acc.do_from_key(config, key, isAdminCall)
                return res

        loop = asyncio.get_event_loop()
        alias = []
        task = []
        for acc in self.enable_account:
            alias.append(acc)
            task.append(loop.create_task(do_from_key_pre(acc)))

        resps = await asyncio.gather(*task, return_exceptions=True)

        if resps:
            ret_list = [x.get_result() for x in resps]
            ret = copy(ret_list[0])
            ret.log = '\n'.join(f"==={name}===\n{x.log}" for name, x in zip(alias, ret_list) if x.log)
            ret.status = eResultStatus.ERROR if any(x.status == eResultStatus.ERROR for x in ret_list) else eResultStatus.WARNING if any(x.status == eResultStatus.WARNING for x in ret_list) else eResultStatus.SUCCESS
            if any(r.table.header for r in ret_list):
                ret.table.header = next(r.table.header for r in ret_list)
                ret.table.header = ["昵称", '状态'] + ret.table.header
                ret.table.data = [
                    {**d, '昵称': name, '状态': f"#{x.status.value}"}
                    for name, x in zip(alias, ret_list)
                    if x.table
                    for d in x.table.data
                ]
            else:
                ret.table.header = ["昵称", "状态", "结果"]
                ret.table.data = [
                    {
                     '昵称': name, 
                     '状态': f"#{x.status.value}",
                     '结果': x.log
                    }
                    for name, x in zip(alias, ret_list)
                ]
            all = await self.save_single_result(key, ret)
            resps = [all] + resps
        self.data.single_result[key] = resps
        return resps

    async def do_daily(self):
        raise NotImplementedError
    async def do_task(self):
        raise NotImplementedError

class AccountManager:
    pathsyntax = re.compile(r'[^\\\|?*/#]{1,32}')
    _user_locks: Dict[str, Lock] = dict()
    _pcr_sync_locks: Dict[str, Lock] = dict()
    _pcr_last_sync: Dict[str, float] = dict()
    _pcr_unavailable_warned: bool = False

    def __init__(self, parent: 'UserManager', qid: str, readonly: bool = False):
        self.qid = qid
        self.root = parent.qid_path(qid)
        self._parent = parent
        self.readonly = readonly
        self._lck = AccountManager._user_locks.setdefault(self.root, Lock())
        
        with open(self.root + '/secret', 'r') as f:
            self.secret: UserData = UserData.from_json(f.read())
            self.old_secret = deepcopy(self.secret)

        self.secret.clan |= self.qid.startswith('g')

    async def __aenter__(self):
        if not self.readonly:
            await self._lck.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if not self.readonly:
            if self.secret != self.old_secret:
                self.save_secret()
            self._lck.release()

    @property
    def farmer(self) -> bool:
        return not self.secret.clan and self.account_count() > 10

    def create_account(self, account: str) -> Account:
        if not AccountManager.pathsyntax.fullmatch(account):
            raise AccountException(f'非法账户名{account}')
        if account in self.accounts():
            raise AccountException('账号已存在')
        with open(self.path(account), 'w') as f:
            f.write(AccountData().to_json())
        return self.load(account)

    def save_secret(self):
        with open(self.root + '/secret', 'w') as f:
            f.write(self.secret.to_json())

    def _read_data(self, alias: str) -> AccountData:
        with open(self.path(alias), 'r') as f:
            return AccountData.from_json(f.read())

    def _write_data(self, alias: str, data: AccountData):
        with open(self.path(alias), 'w') as f:
            f.write(data.to_json())

    @staticmethod
    def _sanitize_alias(name: Any, row_id: int) -> str:
        base = re.sub(r'[\\|?*/#\s]+', '_', str(name or '')).strip(' ._')
        if not base:
            base = f"账号{row_id}"
        base = base[:32]
        if base == BATCHINFO or not AccountManager.pathsyntax.fullmatch(base):
            base = f"账号{row_id}"
        return base

    def _unique_alias_for_row(self, row: Any, existing: set) -> str:
        base = self._sanitize_alias(row.name or row.account or row.viewer_id, row.id)
        candidate = base
        index = 2
        while candidate in existing or candidate == BATCHINFO or not AccountManager.pathsyntax.fullmatch(candidate):
            suffix = f"_{index}"
            candidate = base[:max(1, 32 - len(suffix))] + suffix
            index += 1
        return candidate

    async def sync_pcr_accounts(self, force: bool = False):
        """和共享的 pcr_account 账号库同步。

        - 已被解绑的关联会断开；
        - 旧版本地账号能匹配/可直接导入的迁移到 pcr_account（免登录、渠道服）；
        - pcr-account 插件新绑定的账号自动生成 autopcr 账号配置（昵称取游戏昵称）；
        - autopcr 的默认账号跟随 pcr_account 的默认账号。
        """
        if not force:
            now = time.monotonic()
            if now - AccountManager._pcr_last_sync.get(self.root, 0.0) < 1.0:
                return
        lock = AccountManager._pcr_sync_locks.setdefault(self.root, Lock())
        async with lock:
            if not force:
                now = time.monotonic()
                if now - AccountManager._pcr_last_sync.get(self.root, 0.0) < 1.0:
                    return
            await self._sync_pcr_accounts_locked()
            AccountManager._pcr_last_sync[self.root] = time.monotonic()

    async def _sync_pcr_accounts_locked(self):
        try:
            service = await pcr_bridge.get_service()
            user_id = pcr_bridge.user_id_for(self.qid)
            rows = await service.list_accounts(user_id)
        except pcr_bridge.PcrAccountUnavailable as e:
            if not AccountManager._pcr_unavailable_warned:
                AccountManager._pcr_unavailable_warned = True
                logger.warning(str(e))
            return
        except pcr_bridge.BridgeError as e:
            logger.warning(f"同步 pcr-account 账号失败：{e}")
            return

        supported = [row for row in rows if row.platform in (0, 1)]
        by_id = {row.id: row for row in supported}
        datas: Dict[str, AccountData] = {}
        for alias in list(self.accounts()):
            try:
                datas[alias] = self._read_data(alias)
            except Exception as e:
                logger.exception(f"读取账号文件失败 {alias}: {e}")

        changed = set()
        linked: Dict[int, str] = {}

        # 1. 保留仍然有效的关联，清理已经解绑的关联
        for alias, data in datas.items():
            pid = getattr(data, 'pcr_account_id', 0) or 0
            if not pid:
                data.pcr_account_id = 0
                continue
            if pid in by_id and pid not in linked:
                linked[pid] = alias
                data.pcr_account_id = pid
            else:
                data.pcr_account_id = 0
                changed.add(alias)

        # 2. 处理旧版本地账号：匹配已有共享账号，或直接导入免登录/渠道服
        for alias, data in datas.items():
            if data.pcr_account_id and linked.get(data.pcr_account_id) == alias:
                continue
            if not (data.username and data.password):
                continue
            matched = None
            for row in supported:
                if row.id in linked:
                    continue
                if data.channel == BSDK and row.platform == 0 and row.refresh == data.username:
                    matched = row
                    break
                if data.channel == BSDKNOLOGIN and row.platform == 0 and not row.refresh and row.account == data.username:
                    matched = row
                    break
                if data.channel == QSDK and row.platform == 1 and row.account == data.username:
                    matched = row
                    break
            if matched is None and data.channel in (BSDKNOLOGIN, QSDK):
                platform_id = 0 if data.channel == BSDKNOLOGIN else 1
                try:
                    saved = await service.store.add_account(user_id, {
                        "platform": platform_id,
                        "account": data.username,
                        "password": data.password,
                    })
                except Exception as e:
                    logger.exception(f"迁移旧账号 {alias} 到 pcr-account 失败：{e}")
                    saved = None
                if saved is not None:
                    matched = saved
                    supported.append(saved)
                    by_id[saved.id] = saved
            if matched is None:
                # B 站账密暂时无法离线导入，保留本地凭据，首次登录成功后回写共享账号库
                continue
            data.pcr_account_id = matched.id
            data.username = ""
            data.password = ""
            changed.add(alias)
            linked[matched.id] = alias

        # 3. 共享账号库里新增的账号自动生成一个 autopcr 账号配置
        existing_aliases = set(datas.keys())
        for row in supported:
            if row.id in linked:
                continue
            alias = self._unique_alias_for_row(row, existing_aliases)
            data = AccountData(pcr_account_id=row.id, channel=pcr_bridge.channel_of(row))
            self._write_data(alias, data)
            existing_aliases.add(alias)
            datas[alias] = data
            linked[row.id] = alias

        # 4. 写回发生变化的旧账号文件
        for alias in changed:
            if alias in datas:
                self._write_data(alias, datas[alias])

        # 5. 默认账号跟随 pcr_account 的默认标记
        default_row = next((row for row in supported if row.is_default), None)
        desired = linked.get(default_row.id) if default_row is not None else None
        if desired and self.secret.default_account != desired:
            self.secret.default_account = desired
            self.save_secret()
            self.old_secret = deepcopy(self.secret)
        elif self.secret.default_account not in existing_aliases:
            fallback = next(iter(linked.values()), "")
            if not fallback and existing_aliases:
                fallback = sorted(existing_aliases)[0]
            if fallback and self.secret.default_account != fallback:
                self.secret.default_account = fallback
                self.save_secret()
                self.old_secret = deepcopy(self.secret)

    async def unbind_all_linked(self):
        """删除用户/目录前解绑已关联的共享账号。"""
        for alias in list(self.accounts()):
            try:
                data = self._read_data(alias)
            except Exception:
                continue
            if not data.pcr_account_id:
                continue
            try:
                await pcr_bridge.delete_binding(self.qid, data.pcr_account_id)
            except Exception as e:
                logger.exception(f"解绑 pcr-account 账号失败 {alias}: {e}")

    async def set_default_account(self, account: str):
        if account not in self.accounts():
            raise AccountException('账号不存在')
        self.secret.default_account = account
        try:
            data = self._read_data(account)
            if data.pcr_account_id:
                await pcr_bridge.set_default_binding(self.qid, data.pcr_account_id)
        except pcr_bridge.PcrAccountUnavailable:
            pass
        except Exception as e:
            logger.warning(f"同步默认账号到 pcr-account 失败：{e}")

    def set_password(self, password: str):
        self.secret.password = password

    def validate_password(self, password: str) -> bool:
        return self.secret.password == password

    def load(self, account: str = "", readonly = False, force_use_all: bool = False, use_client: bool = True) -> Account:
        if not AccountManager.pathsyntax.fullmatch(account):
            raise AccountException(f'非法账户名{account}')
        if account == BATCHINFO:
            return AccountBatch(self, self.qid, account, readonly = readonly, force_use_all = force_use_all, use_client = use_client)
        if not account:
            account = self.secret.default_account
        if not account and len(list(self.accounts())) == 1:
            account = list(self.accounts())[0]
        if not account:
            raise AccountException('No default account')
        return Account(self, self.qid, account, readonly, use_client)

    def path(self, account: str) -> str:
        return os.path.join(self.root, account + '.json')

    async def delete(self, account: str):
        if not AccountManager.pathsyntax.fullmatch(account):
            raise AccountException(f'非法账户名{account}')
        path = self.path(account)
        if not os.path.exists(path):
            raise AccountException('账号不存在')
        data = self._read_data(account)
        if data.pcr_account_id:
            try:
                await pcr_bridge.delete_binding(self.qid, data.pcr_account_id)
            except pcr_bridge.BridgeError as e:
                raise AccountException(str(e)) from e
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        if self.secret.default_account == account:
            remaining = list(self.accounts())
            self.secret.default_account = remaining[0] if remaining else ""

    async def delete_all_accounts(self):
        for account in list(self.accounts()):
            await self.delete(account)

    async def delete_mgr(self):
        await self._parent.delete(self.qid)

    @property
    def default_account(self) -> str:
        return self.secret.default_account

    def accounts(self) -> Iterator[str]:
        account_files = sorted(os.listdir(self.root))
        for fn in account_files:
            if fn.endswith('.json') and not fn.startswith(BATCHINFO):
                yield fn[:-5]

    def account_count(self) -> int:
        return sum(1 for _ in self.accounts())

    async def create_accounts_from_tsv(self, tsv: str) -> Tuple[bool, str]:
        acc = []
        ok = True
        exist_accounts = set(self.accounts())
        msg = []
        for line in tsv.splitlines():
            if not line:
                continue
            alias, username, password, *channel = line.split('\t')

            if not AccountManager.pathsyntax.fullmatch(alias):
                ok = False
                msg.append(f'非法昵称{alias}')
            if alias in exist_accounts:
                ok = False
                msg.append(f'昵称重复{alias}')
            channel = channel[0] if channel else BSDK
            if channel not in CHANNEL_OPTION:
                ok = False
                msg.append(f'未知服务器{channel}')

            exist_accounts.add(alias)
            acc.append((alias, username, password, channel))
        if not ok:
            return False, '\n'.join(msg)

        for alias, username, password, channel in acc:
            with open(self.path(alias), 'w') as f:
                f.write(AccountData(username = username, password = password, channel = channel).to_json())
        await self.sync_pcr_accounts(force=True)
        return True, f'成功导入{len(acc)}个账号'

    async def generate_info(self):
        await self.sync_pcr_accounts()
        accounts = []
        for account in self.accounts():
            async with self.load(account, readonly = True) as acc:
                accounts.append(await acc.generate_result_info())
        return {
            'qq': self.qid,
            'default_account': self.default_account,
            'accounts': accounts,
            'clan': self.secret.clan
        }

    async def generate_role(self):
        return {
            'admin': self.is_admin(),
            'super_user': self.is_super_user()
        }

    def is_admin(self):
        return self.secret.admin or self.is_super_user()

    def is_super_user(self):
        return SUPERUSER == self.qid


class UserManager:
    pathsyntax = re.compile(r'g?\d{5,12}')

    def __init__(self, root: str):
        self.root = root
        self.clan_battle_forbidden = set()

        # 初始不存在root目录，创建一下
        os.makedirs(self.root, exist_ok=True)
        self.load_clan_battle_forbidden()

    def load_clan_battle_forbidden(self):
        if os.path.exists(CLAN_BATTLE_FORBID_PATH):
            with open(CLAN_BATTLE_FORBID_PATH, "r") as f:
                data = f.read().splitlines()
                self.clan_battle_forbidden = set([x.strip().lower() for x in data])

    def is_clan_battle_forbidden(self, username: str) -> bool:
        return username in self.clan_battle_forbidden

    def get_clan_battle_forbidden(self) -> List[str]:
        return list(self.clan_battle_forbidden)

    def set_clan_battle_forbidden(self, accs: List[str]):
        with open(CLAN_BATTLE_FORBID_PATH, "w") as f:
            f.write('\n'.join(accs))
        self.load_clan_battle_forbidden()

    def validate_password(self, qid: str, password: str) -> bool:
        try:
            if qid not in self.qids():
                return False
            return self.load(qid).validate_password(password)
        except Exception as e:
            logger.exception(e)
            return False

    def check_enabled(self, qid: str) -> bool:
        try:
            if qid not in self.qids():
                return False
            return not self.load(qid, readonly=True).secret.disabled
        except Exception as e:
            logger.exception(e)
            return False

    def qid_path(self, qid: str) -> str:
        return os.path.join(self.root, qid)

    def create(self, qid: str, password: str) -> AccountManager:
        if not UserManager.pathsyntax.fullmatch(qid):
            raise UserException('无效的QQ号')
        if qid in self.qids():
            raise UserException('QQ号已存在')
        os.makedirs(self.qid_path(qid))
        with open(self.qid_path(qid) + '/secret', 'w') as f:
            f.write(UserData(password=password).to_json())
        self.shift_old_accounts(qid)
        logger.info(f"Create user {qid}")
        return AccountManager(self, qid)

    def shift_old_accounts(self, qid: str):
        import glob
        for config in glob.glob(os.path.join(OLD_CONFIG_PATH, "*.json")):
            ok = False
            with open(config, 'r') as f:
                data = json.load(f)
                if str(data.get('qq', '')) == qid:
                    ok = True
            if ok:
                os.rename(config, os.path.join(self.qid_path(qid), data['alian'] + '.json'))

    def load(self, qid: str, readonly: bool = False) -> AccountManager:
        if not UserManager.pathsyntax.fullmatch(qid):
            raise UserException('无效的QQ号')
        return AccountManager(self, qid, readonly)

    async def delete(self, qid: str, account: str = ""):
        if not UserManager.pathsyntax.fullmatch(qid):
            raise AccountException('无效的QQ号')
        if account:
            await self.load(qid).delete(account)
        else:
            try:
                await self.load(qid, readonly=True).unbind_all_linked()
            except Exception as e:
                logger.exception(e)
            shutil.rmtree(self.qid_path(qid))

    def qids(self) -> Iterator[str]:
        for fn in os.listdir(self.root):
            if os.path.isdir(os.path.join(self.root, fn)):
                yield fn

instance = UserManager(os.path.join(CONFIG_PATH))
