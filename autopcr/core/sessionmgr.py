from .base import Component, RequestHandler
from .apiclient import apiclient, ApiException
from .sdkclient import sdkclient
from .sharedsession import is_session_expired_error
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
                    # 共享会话看起来有效但游戏服已拒绝：交给调用方标记失效并回退
                    # 到完整登录（工单 02 保持的旧行为）。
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

        这是给工单 03 的策略接缝：工单 02 保持旧行为，一律允许重新登录；
        工单 03 会在这里按「到点定时任务 ``cron_run`` / 手动网页动作 / 非定时
        自动重试」区分，非显式自动请求应快速失败而不是重新登录。
        """
        return True

    def _handle_shared_session_invalid(self, lease, ex) -> None:
        """游戏请求返回会话失效时调用。

        工单 02 只把共享会话标记失效，其余沿用旧的重试/重登行为；工单 03
        会在这里接入顶号后的非定时自动请求快速失败与任务中途掉线停止。
        """
        lease.invalidate()

    async def _ensure_login(self, next: RequestHandler):
        binding = self.shared_session
        if binding is None:
            # 未关联 pcr-account 的旧账号、pcr-account 不可用或缺少共享接口：
            # 完全保持原来的登录流程。
            await self._login(next)
            return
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
                    await self._login(next)
                await self._publish_login(binding, lease)
            else:
                if (state is not None and state.invalidated and not state.is_expired()
                        and not self._allow_relogin_after_invalidated(state)):
                    # 工单 03 的快速失败路径；工单 02 默认不会走到这里。
                    raise PanicError("当前账号已在其他设备登录，请稍后重试")
                # 没有共享会话、已过期（每日重置）或顶号失效：工单 02 暂时沿用
                # 旧行为，完整登录成功后发布会话。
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
                self._logged = False
            raise

    async def request(self, request: Request[TResponse], next: RequestHandler) -> TResponse:
        if not self._logged:
            await self._ensure_login(next)
        binding = self.shared_session
        if binding is None:
            return await self._send_request(request, next)
        # 每次游戏请求都在共享锁内「采用 → 发送 → 回写」；与登录锁共用同一
        # 把锁，不会和其他客户端交错改写会话头。
        async with binding.request_scope() as lease:
            had_session = lease.session is not None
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
                    # 包括业务错误响应带回的新会话头；工单 03 会在顶号后于
                    # 此处/重试层接入非定时快速失败与中途掉线停止策略。
                    lease.publish(self._container._headers, replace=True)
                binding.follow(lease)

    async def clear_session(self):
        self._logged = False
