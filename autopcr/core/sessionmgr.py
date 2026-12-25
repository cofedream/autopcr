from .base import Component, RequestHandler
from .apiclient import apiclient, ApiException
from .sdkclient import sdkclient
from .sharedsession import is_explicit_session_action, is_session_expired_error
import json, os, random
from ..model.models import *
from ..constants import CACHE_DIR
from ..util.logger import instance as logger
import hashlib


class _SharedSessionReuseFailed(Exception):
    """复用共享会话做初始化时服务端返回会话失效，需要回退完整登录。"""


class sessionmgr(Component[apiclient]):
    def __init__(self, sdk: sdkclient):
        super().__init__()
        self.cacheDir = os.path.join(CACHE_DIR, 'token')
        self.sdk = sdk
        self._logged = False
        self.auto_relogin = True
        self._sdkaccount = None
        self.session_expire_time = 0
        self._viewer_id = None
        # 一次任务（定时任务或手动网页动作）的启动检查状态：
        # _task_active 表示当前处于 begin_task 与 end_task 之间；_task_ready
        # 表示本次任务已经通过启动检查；_startup_relogin_allowed 只在启动阶段
        # 为真。任务通过启动阶段后中途检测到任何会话失效/过期/掉线都停止任务，
        # 不在本次任务内重新登录。
        self._task_active = False
        self._task_ready = False
        self._startup_relogin_allowed = False
        self.id = hashlib.md5(self.sdk.account.encode('utf-8')).hexdigest()
        if not os.path.exists(self.cacheDir):
            os.makedirs(self.cacheDir)

    @property
    def cacheFile(self):
        return os.path.join(self.cacheDir, self.sdk.id)

    @property
    def shared_session(self):
        """当前 SDK 绑定的共享登录会话；未关联 pcr-account 或不可用时为 None。"""
        return getattr(self.sdk, 'shared_session', None)

    @property
    def login_uid(self):
        """共享会话绑定对应的登录账号标识；没有绑定时为 None。

        完整登录时这个值来自 ``ToolSdkLoginRequest.uid``；复用共享会话跳过
        SDK 登录时，``clientpool.PreRequestHandler`` 用它完成同样的 uid 登记。
        """
        binding = self.shared_session
        if binding is None:
            return None
        uid = getattr(binding, 'login_uid', None)
        return uid or None

    def begin_task(self):
        """开始一次任务：重置共享会话的启动检查状态。

        定时任务与手动网页动作只在启动时检查一次共享会话；后续请求（包括
        自动重试与会话清理）不再拥有启动时的重登许可。
        """
        self._task_active = True
        self._task_ready = False
        self._startup_relogin_allowed = False

    def end_task(self):
        """结束一次任务：之后的请求恢复为普通（非任务）自动请求的规则。"""
        self._task_active = False
        self._task_ready = False
        self._startup_relogin_allowed = False

    def _container_is_cron_run(self) -> bool:
        checker = getattr(self._container, 'is_cron_run', None)
        if not callable(checker):
            return False
        try:
            return bool(checker())
        except Exception:
            return False

    def _startup_context_allows_relogin(self) -> bool:
        """当前是否处于「到点定时任务」或「显式手动动作」的启动上下文。"""
        if self._task_ready or not self._task_active:
            return False
        return self._container_is_cron_run() or is_explicit_session_action()

    @property
    def _task_executing(self) -> bool:
        """当前是否处于已经通过启动阶段的任务执行中。"""
        return self._task_active and self._task_ready

    def _shared_session_snapshot(self):
        binding = self.shared_session
        if binding is None:
            return None
        snapshot = getattr(binding, 'snapshot', None)
        if not callable(snapshot):
            return None
        try:
            return snapshot()
        except Exception:
            return None

    async def _bililogin(self):
        uid, access_key = await self.sdk.login()
        self._sdkaccount = {
                'uid': uid,
                'access_key': access_key
        }
        with open(self.cacheFile, 'w') as fp:
            json.dump(self._sdkaccount, fp)

    async def _ensure_token(self, next: RequestHandler):
        try:
            for _ in range(5):
                if self._sdkaccount and self._sdkaccount['access_key']:
                    try:
                        req = ToolSdkLoginRequest(
                            uid=self._sdkaccount['uid'],
                            access_key=self._sdkaccount['access_key'],
                            platform=str(self.sdk.platform_id),
                            channel_id=str(self.sdk.channel)
                        )
                        if not (await next.request(req)).is_risk:
                            break
                        else:
                            for _ in range(5):
                                captch_done = await self.sdk.do_captcha()
                                req = ToolSdkLoginRequest(
                                    uid=self._sdkaccount['uid'],
                                    access_key=self._sdkaccount['access_key'],
                                    platform=str(self.sdk.platform_id),
                                    channel_id=str(self.sdk.channel),
                                    challenge=captch_done['challenge'],
                                    validate_=captch_done['validate'],
                                    seccode=captch_done['validate']+"|jordan",
                                    captcha_type='1',
                                    image_token='',
                                    captcha_code='',
                                )
                                if not (await next.request(req)).is_risk:
                                    break
                            else:
                                raise PanicError("登录失败，帐号存在风险")
                    except ApiException:
                        pass
                
                self._sdkaccount = None
                await self._bililogin()
            else:
                raise PanicError("登录失败")
        except Exception as e:
            logger.exception(e)
            raise PanicError(f"登录出错: {e}")
        finally:
            await self.sdk.invoke_post_login()

    def _viewer_id_from_index(self, index_resp) -> int:
        user_info = getattr(index_resp, 'user_info', None)
        value = getattr(user_info, 'viewer_id', None)
        if value is None:
            value = getattr(self._container, 'viewer_id', None)
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        return value or None

    async def _login(self, next: RequestHandler, *, reuse: bool = False):
        """登录流程。

        ``reuse=True`` 是共享登录会话有效时的路径：不执行 B 站 / SDK 完整
        登录（跳过 ``_ensure_token``），但仍执行填充 ``datamgr`` 所需的初始化
        请求（``CheckGameStart`` / ``LoadIndex`` / ``HomeIndex`` 等）。
        """
        self._viewer_id = None
        if not reuse and os.path.exists(self.cacheFile):
            with open(self.cacheFile, 'r') as fp:
                self._sdkaccount = json.load(fp)
        for _ in range(5):
            try:
                current = self._container.servers[self._container.active_server]
                self._container.servers = [f'https://{server}'.replace('\t', '') for server in (await next.request(SourceIniIndexRequest())).server]
                try:
                    self._container.active_server = self._container.servers.index(current)
                except ValueError:
                    self._container.active_server = 0
                manifest = await next.request(SourceIniGetMaintenanceStatusRequest())
                self._container._headers['MANIFEST-VER'] = manifest.required_manifest_ver
                
                if reuse:
                    # 共享会话已经由其他客户端登录并发布：不再做 B 站 / SDK 登录，
                    # 但仍保留登录完成回调（手动过码页面据此结束等待）。
                    await self.sdk.invoke_post_login()
                else:
                    await self._ensure_token(next)
                
                req = CheckGameStartRequest()
                req.apptype = 0
                req.campaign_data = ''
                req.campaign_user = random.randint(0, 100000) & ~1
                
                if not (await next.request(req)).now_tutorial:
                    raise PanicError("账号未过完教程")
                
                # await next.request(CheckAgreementRequest())

                req = LoadIndexRequest()
                req.carrier = "OPPO"
                index_resp = await next.request(req)
                self.session_expire_time = index_resp.daily_reset_time
                self._viewer_id = self._viewer_id_from_index(index_resp)

                req = HomeIndexRequest()
                req.message_id = 1
                req.gold_history = 0
                req.is_first = 1
                req.tips_id_list = []
                resp = await next.request(req)

                if resp.quest_list and any(1 for quest in resp.quest_list if quest.quest_id == 11008001 and quest.result_type == eMissionStatusType.AlreadyReceive): # clear normal 8-1 and unlock daily task
                    req = DailyTaskTopRequest()
                    req.setting_alchemy_count = 1
                    req.is_check_by_term_normal_gacha = 0
                    await next.request(req)

                req = UnitRoleGachaIndexRequest()
                resp = await next.request(req)

                self._logged = True
                try:
                    user_info = getattr(index_resp, 'user_info', None)
                    if user_info is not None:
                        await self.sdk.invoke_post_game_login(
                            getattr(user_info, 'viewer_id', None),
                            getattr(user_info, 'user_name', None),
                        )
                except Exception as e:
                    logger.exception(e)
                break
            except ApiException as e:
                if "维护" in str(e):
                    raise PanicError(str(e))
                if reuse and is_session_expired_error(e):
                    # 共享会话看起来有效但游戏服已拒绝：交给调用方标记失效，
                    # 由启动策略决定是否回退到完整登录。
                    raise _SharedSessionReuseFailed() from e
                pass
        else:
            raise PanicError("登录失败")

    async def _publish_login(self, binding, lease):
        viewer_id = self._viewer_id
        if viewer_id is None:
            viewer_id = getattr(self._container, 'viewer_id', None)
        if viewer_id is None:
            viewer_id = lease.viewer_id
        try:
            viewer_id = int(viewer_id) if viewer_id else None
        except (TypeError, ValueError):
            viewer_id = None
        publish_args = {
            'expires_at': binding.expires_at_from_daily_reset(self.session_expire_time),
            'replace': True,
        }
        if viewer_id:
            publish_args['viewer_id'] = viewer_id
        lease.publish(self._container._headers, **publish_args)

    def _allow_relogin_after_invalidated(self, state) -> bool:
        """共享会话因顶号失效（未到每日重置）时是否允许重新登录。

        只有到点定时任务（``cron_run`` 标记）或手动网页动作的启动阶段允许；
        启动之后（含自动重试、会话清理后的下一次登录）一律快速失败。
        """
        return bool(self._startup_relogin_allowed)

    def _handle_shared_session_invalid(self, lease, ex) -> None:
        """游戏请求返回会话失效时调用。

        顶号导致会话失效：标记共享会话失效，并立即通过现有任务错误通道
        停止当前任务/请求；不会退出登录后重试，也不会重新登录。任务已经
        通过启动阶段后，任何会话失效（含每日重置过期）都立即停止；只有
        非任务自动请求在每日重置过期时仍沿用原来的重试/重登流程。
        """
        state = lease.session
        was_expired = bool(state is not None and state.is_expired())
        lease.invalidate()
        if self._task_executing or not was_expired:
            # 任务执行中途（含每日重置过期）检测到掉线一律立即停止；
            # 非任务自动请求只有顶号（未到每日重置）才快速失败。
            raise PanicError("当前账号已在其他设备登录，请稍后重试") from ex

    def can_relogin_after_session_loss(self) -> bool:
        """本地会话过期（PreSessionHandler 清理）时是否允许退出登录后重登。

        任务通过启动阶段后一律不允许（含每日重置过期）；顶号失效且未到
        每日重置时不允许；没有共享会话、会话不存在/已过期或处于定时任务/
        手动动作启动阶段时按原流程处理。
        """
        binding = self.shared_session
        if binding is None:
            return True
        if self._task_executing:
            # 任务执行中途的本地过期清理同样立即停止，不再重登。
            return False
        state = self._shared_session_snapshot()
        if state is None or state.is_expired() or not state.invalidated:
            return True
        return self._startup_relogin_allowed or self._startup_context_allows_relogin()

    def can_relogin_after_session_error(self, error) -> bool:
        """会话错误响应（SessionErrorHandler / auto_relogin）是否允许重登。

        任务通过启动阶段后一律不允许（含每日重置过期）；非任务自动请求在
        顶号失效后不允许退出登录再重试，每日重置后的过期会话重登是安全的。
        """
        if not is_session_expired_error(error):
            return True
        binding = self.shared_session
        if binding is None:
            return True
        if self._task_executing:
            # 任务执行中途的任何会话错误都不退出登录再重试/重登。
            return False
        state = self._shared_session_snapshot()
        if state is None:
            return True
        return bool(state.is_expired())

    async def _ensure_login(self, next: RequestHandler):
        binding = self.shared_session
        if binding is None:
            # 未关联 pcr-account 的旧账号、pcr-account 不可用或缺少共享接口：
            # 完全保持原来的登录流程。
            await self._login(next)
            return
        if self._task_executing:
            # 任务已经通过启动阶段：本次任务内不再登录，直接以现有错误通道停止。
            raise PanicError("当前任务执行中会话已失效，已停止任务")
        async with binding.login_scope() as lease:
            state = lease.session
            if state is not None and state.is_valid():
                # 共享会话有效：采用当前会话头，跳过完整 B 站 / SDK 登录，
                # 只执行初始化请求填充 datamgr。
                lease.adopt(self._container._headers)
                if lease.viewer_id is not None:
                    self._container.viewer_id = lease.viewer_id
                try:
                    await self._login(next, reuse=True)
                except _SharedSessionReuseFailed:
                    lease.invalidate()
                    if not self._allow_relogin_after_invalidated(state):
                        raise PanicError("当前账号已在其他设备登录，请稍后重试")
                    await self._login(next)
                await self._publish_login(binding, lease)
            else:
                if (state is not None and state.invalidated and not state.is_expired()
                        and not self._allow_relogin_after_invalidated(state)):
                    # 顶号失效且不在定时任务/手动动作的启动阶段：快速失败。
                    raise PanicError("当前账号已在其他设备登录，请稍后重试")
                # 没有共享会话、已过期（每日重置）或启动阶段允许重登的顶号失效：
                # 完整登录成功后发布会话。
                await self._login(next)
                await self._publish_login(binding, lease)
            binding.follow(lease)

    @property
    def is_session_expired(self):
        return self._logged and self._container.time >= self.session_expire_time

    async def _send_request(self, request: Request[TResponse], next: RequestHandler) -> TResponse:
        try:
            return await next.request(request)
        except ApiException as ex:
            if ex.status == 3 and self.auto_relogin:
                # 顶号失效后不能把本地会话清成未登录再自动重登；每日重置后的
                # 过期会话与未接入共享会话的旧账号保持原行为。
                if self.can_relogin_after_session_error(ex):
                    self._logged = False
            raise

    async def _prepare_startup_session(self):
        """任务启动时检查本地已登录的客户端是否还能复用共享会话。

        本地客户端可能来自客户端池（``_logged`` 仍为真），但共享会话可能已
        被顶号失效、每日重置过期或被清理。有效则采用最新会话；否则丢弃本地
        登录态，交给正常的登录/快速失败路径处理。
        """
        binding = self.shared_session
        if binding is None:
            return
        async with binding.request_scope() as lease:
            state = lease.session
            if state is not None and state.is_valid():
                lease.adopt(self._container._headers)
                if lease.viewer_id is not None:
                    self._container.viewer_id = lease.viewer_id
                binding.follow(lease)
                return
        await self.clear_session()

    async def request(self, request: Request[TResponse], next: RequestHandler) -> TResponse:
        if not self._task_ready:
            self._startup_relogin_allowed = (
                self._task_active and self._startup_context_allows_relogin()
            )
            try:
                if self._logged:
                    await self._prepare_startup_session()
                if not self._logged:
                    await self._ensure_login(next)
            finally:
                self._startup_relogin_allowed = False
                self._task_ready = True
        elif not self._logged:
            await self._ensure_login(next)
        binding = self.shared_session
        if binding is None:
            return await self._send_request(request, next)
        # 每次游戏请求都在共享锁内「采用 → 发送 → 回写」；与登录锁共用同一
        # 把锁，不会和其他客户端交错改写会话头。
        async with binding.request_scope() as lease:
            had_session = lease.session is not None
            state = lease.session
            if self._task_executing:
                # 任务通过启动阶段后，任何会话失效/过期/缺失都立即停止任务，
                # 连游戏服都不再请求，更不会在本次任务内重新登录。
                if state is None or not state.is_valid():
                    raise PanicError("当前任务执行中会话已失效，已停止任务")
            elif (state is not None and state.invalidated and not state.is_expired()):
                # 顶号后的非任务自动请求直接快速失败，连游戏服都不再请求，
                # 更不会重新登录。
                raise PanicError("当前账号已在其他设备登录，请稍后重试")
            lease.adopt(self._container._headers)
            if lease.viewer_id is not None:
                self._container.viewer_id = lease.viewer_id
            try:
                return await self._send_request(request, next)
            except ApiException as ex:
                if had_session and is_session_expired_error(ex):
                    self._handle_shared_session_invalid(lease, ex)
                raise
            finally:
                if lease.session is not None:
                    # 包括业务错误响应带回的新会话头；顶号后的快速失败与
                    # 任务中途掉线停止由上面的失效处理与重试层策略完成。
                    lease.publish(self._container._headers, replace=True)
                binding.follow(lease)

    async def clear_session(self):
        self._logged = False
