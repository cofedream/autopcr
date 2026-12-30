# autopcr（HoshinoBot 插件）

[![License](https://img.shields.io/github/license/cc004/autopcr)](LICENSE)

公主连结自动清日常。本仓库**仅作为魔改版 HoshinoBot（nonebot2 + 官方 QQ 适配器）的插件运行**，
不再提供独立 HTTP 服务器 / Docker 部署模式。

- 原项目：<https://github.com/cc004/autopcr>
- bug 反馈 / 意见 / 交流群：885228564

## 目录结构

```
autopcr/                # 插件仓库根目录（作为 hoshino/modules/autopcr 加载）
├── __init__.py
├── server.py           # 自动清日常插件入口（Service + QQ 指令 + Web 服务启动）
├── jjc_server.py       # JJC 模拟插件入口
├── requirements.txt    # 插件依赖（装进 HoshinoBot 的 venv）
├── pytest.ini          # 测试配置
├── tests/              # 不联网的单元测试（假 SDK / 假共享会话 / 假传输）
├── _download_web.py    # 下载 Web 前端资源
├── _download_data.py   # 数据下载兼容入口（实际由 pcr-data 完成）
├── cache/ data/ result/# 运行时数据（随仓库根目录）
└── autopcr/            # 插件实现包
```

## 安装

1. 把本仓库放到任意位置，软链接进 HoshinoBot 的模块目录（与 `kanna_connection_redive_2`、
   `pcr-account`、`pcr-data`、`pcr-query` 相同方式）：

   ```bash
   ln -s /path/to/autopcr /path/to/HoshinoBot/hoshino/modules/autopcr
   ```

   并在 HoshinoBot 的 `.gitignore` 里忽略 `hoshino/modules/autopcr`（外部插件独立版本管理）。

2. 在 **HoshinoBot 的虚拟环境**里安装依赖：

   ```bash
   /path/to/HoshinoBot/.venv/bin/pip install -r /path/to/autopcr/requirements.txt
   ```

3. 下载/安装前端与数据资源（用 HoshinoBot 的 venv python 执行）：

   ```bash
   cd /path/to/autopcr
   PY=/path/to/HoshinoBot/.venv/bin/python

   # 前端默认从 cofedream/AutoPCR_Web 的最新 release 下载
   $PY _download_web.py
   # 也可直接装本地构建产物（先在 AutoPCR_Web 里 pnpm install && pnpm build）
   # 注意：前端构建时的 AUTOPCR_URL_PREFIX 必须与后端配置一致（默认 /autopcr）
   $PY _download_web.py /path/to/AutoPCR_Web
   # 或本地 zip（release 的 web.zip，或自己打的 zip）
   $PY _download_web.py /path/to/web.zip

   # 游戏数据库、角色/装备图标与识别模板（由共享的 pcr-data 下载到其数据目录）
   $PY -m pcr_data download
   # 兼容旧入口，等价于上面的命令
   $PY _download_data.py
   ```

   `_download_web.py` 可用 `AUTOPCR_WEB_REPO=owner/repo`（或 `GITHUB_TOKEN`）换 release 仓库。
   前端构建版本必须满足后端要求：`autopcr/http_server/httpserver.py` 的
   `APP_VERSION_MAJOR/MINOR`（当前 `1.9`）需与 `AutoPCR_Web/package.json` 的
   `major.minor` 一致，否则网页会提示“后端期望前端版本为1.9，请更新”。

4. 在 `hoshino/config/__bot__.py` 的 `MODULES_ON` 里加入插件：

   ```python
   MODULES_ON = {
       ...
       'autopcr',
   }
   ```

5. 配置环境变量（写到 HoshinoBot 根目录的 `.env`，或直接 export），变量说明见
   [`.env.example`](.env.example)：

   | 环境变量 | 描述 | 默认值 |
   |---|---|---|
   | `AUTOPCR_SERVER_HOST` | Web 服务监听地址 | `0.0.0.0` |
   | `AUTOPCR_SERVER_PORT` | Web 服务监听端口 | `13200` |
   | `AUTOPCR_URL_PREFIX` | Web 服务挂载前缀（`/` 表示根路径） | `/autopcr` |
   | `AUTOPCR_SERVER_DEBUG_LOG` | 是否输出 Debug 日志（同时控制 Web 接口访问日志） | `false` |
   | `AUTOPCR_SERVER_ALLOW_REGISTER` | 是否允许网页注册 | `true` |
   | `AUTOPCR_SERVER_SUPERUSER` | 无条件管理员用户（vuin） | 空 |
   | `AUTOPCR_PUBLIC_ADDRESS` | QQ 消息里发送的公网访问地址 | 自动探测本机 IP |
   | `AUTOPCR_USE_HTTPS` | 公网访问链接是否使用 HTTPS | `false` |
   | `AUTOPCR_JJC_SIMULATOR_URL` | 远程 MZQ JJC 模拟器地址 | `http://localhost:8080` |

6. 启动 HoshinoBot。插件会注册两个默认关闭的 Service：`自动清日常`、`jjc模拟`，按需在群里启用。

## Web 服务与身份说明

- 插件启动时会用自带的 Quart 应用在 `AUTOPCR_SERVER_HOST:AUTOPCR_SERVER_PORT` 上**独立起 Web 服务**，
  提供登录、注册、验证码回调与日常配置页面（默认 `/autopcr/login`，前缀由 `AUTOPCR_URL_PREFIX` 配置）；
  不再挂载到 Bot 进程的 ASGI app 上。
- 修改 `AUTOPCR_URL_PREFIX` 时，AutoPCR_Web 前端也必须用相同的 `AUTOPCR_URL_PREFIX`
  （默认 `/autopcr`）重新构建并执行 `_download_web.py` 安装，反向代理路径也要同步。
- 登录 / 注册 / 绑定指令里的“QQ”在魔改 HoshinoBot 下指 **vuin**（Bot 侧稳定虚拟 QQ 号，
  发 `/me` 可查看），不是真实 QQ 号。账号数据仍以该标识为 owner。
- 验证码链接（`check_validate`）依赖 `AUTOPCR_PUBLIC_ADDRESS` 能被手机访问，请确保端口或反向代理可达。

## 账号管理（共享 pcr-account）

游戏的绑定凭据统一放在 [pcr-account](https://github.com/cofedream/pcr-account) 的共享账号库
（`pcr_account.db`）里，autopcr 只保留自己的网页用户（注册 / 登录 / 权限）、账号昵称
（alias）、日常配置与结果文件，以及自己的 `pcrclient` / `datamgr`：

- 通过 pcr-account 插件【绑定账号】/【B绑定账号】/【渠绑定账号】绑定的账号会自动出现在
  autopcr 的账号列表里（首次同步用游戏昵称作为昵称，重名自动加后缀），不需要在网页重复输入；
- 网页端保存 / 修改账号平台与账号密码时，会调用 pcr_account 的绑定接口校验并写入共享账号库，
  成功后同一账号可被 kanna 等插件复用；密码不再保存在 `cache/http_server/` 的账号 JSON 里；
- 网页端切换默认账号会同步到 pcr_account；删除账号（或清空账号 / 删除用户）会同时解绑
  pcr_account 里的对应账号，**会影响共用同一账号库的其它插件**，操作前请确认；
- 登录仍走 autopcr 自己的协议层与验证码流程：B 服账号有续期账密时用 B 站账密登录（登录成功后
  会把最新 uid / access_key 回写共享库），只有 uid / access_key 时使用免登录方式，渠道服用
  login_id / token；
- 兼容旧版本本地账号文件：官服免登录 / 渠道服账号会在同步时自动导入共享账号库并清掉本地明文；
  官服 B 站账密账号在首次登录成功后自动回写，也可以在网页端重新保存一次完成迁移。

首次使用 / 网页端绑定 B 站账密时，过码沿用 pcr-account 的配置（`token.json` 或 pcr-account
插件注入的私聊通知）。多个插件要真正共用同一个账号库，建议在 HoshinoBot 的 `.env` 里统一设置
`PCR_ACCOUNT_DATA_DIR` 指向同一目录（例如 pcr-account 插件的 `data/`）；未设置时跟随
pcr-account 插件壳的默认目录。详细说明见 pcr-account 的 README。

### 共享登录会话与版本要求

已关联 pcr-account 的 B 服/渠道服账号会接入 pcr-account 的**共享登录会话**：共享会话有效时
跳过 B 站/SDK 完整登录，只执行填充本地数据所需的初始化请求；请求与登录在共享锁内串行，
避免和 kanna 等插件互相顶号。顶号保护与定时/手动动作的重登规则见上；未关联的旧本地账号
保持原行为。

`requirements.txt` 固定 `pcr-account v0.3.3`。0.3.1 起提供 `SharedSessions` / `shared_session`
与只读查询接口；0.3.2 将 `clan_battle/top` 这类预期业务错误的日志从 ERROR 降为 WARNING；
0.3.3 把游戏维护响应识别为 `MaintenanceError`，不再误判为会话失效或触发续期/过码。
如果仍使用 0.2.0，autopcr 会自动回退到原来的登录流程（不崩溃，但不会共享会话，也没有顶号保护）。

## 游戏数据（共享 pcr-data）

游戏数据库、资源清单、角色/装备图标与角色识别模板统一交给
[pcr-data](https://github.com/cofedream/pcr-data) 管理，autopcr 仍保留自己的 SQLAlchemy 模型、
识别算法和 `cache/` 下的业务数据（token、账号配置、JJC 记录等）：

- 数据目录由 pcr-data 决定（环境变量 `PCR_DATA_DIR`，默认 `~/.pcr_data`），与 pcr-data 插件壳
  及其它插件共用同一份缓存；运行时会自动把旧版 autopcr `cache/` 里的数据库 / 清单 / 图片 /
  识别模板迁移合并进去（目标已有文件不覆盖，可重复执行），也可以手动执行
  `python -m pcr_data migrate /path/to/autopcr/cache`；
- 下载/更新资源使用 `python -m pcr_data download`（或兼容入口 `python _download_data.py`），
  按需单独更新数据库、图标、识别模板等可用 `python -m pcr_data --help` 查看子命令；
- 首次启动如果数据目录为空且没有可迁移的旧缓存，会自动从官方资源下载当前版本的数据库；
- 多个插件要共用缓存时，建议在 HoshinoBot 的 `.env` 里统一设置 `PCR_DATA_DIR`；未设置时
  默认落在 `~/.pcr_data`。详细说明见 pcr-data 的 README。

## 已移除的能力

- 独立 HTTP 服务器启动入口（原 `_httpserver_test.py` / `autopcr/http_server/httpserver_test.py`）。
- Docker（`Dockerfile`、`docker-compose.yml`）、pixi / uv 工程文件与上游镜像 CI。
- 依赖官方平台不提供的能力：
  - `#查群禁用`（需要群成员列表 API）会直接提示“当前 HoshinoBot 平台不支持获取群成员列表”。
  - `qq_mod` 注册校验改为查身份库：数字标识必须是已知的非群用户 vuin；`g<群号>` 仍校验服务是否在该群启用。
  - 群文件上传导出（`get_group_root_files` / `upload_group_file`）依赖 `HoshinoBot` 兼容层的降级提示，
    在官方平台不可用。

## 测试

测试不联网、不访问真实账号库或游戏服，使用假 SDK、假共享会话与假请求传输：

```bash
cd /path/to/autopcr
# 需要 pcr-account 0.3.3 及以上（或集成分支）的 lib
PYTHONPATH=.:/path/to/pcr-account/lib \
  /path/to/HoshinoBot/.venv/bin/python -m pytest -q
```

旧版 `pcr-account` 0.2.0 下共享会话集成测试会自动跳过，其余旧路径测试仍可运行。

> **注意**：仓库根目录本身也命名为 `autopcr`，并带有 Hoshino 插件入口 `__init__.py`。
> 在名为 `autopcr` 的检出目录里直接运行 `pytest` 时，pytest 会把外层根目录优先解析为
> `autopcr` 包，遮蔽内层真正的 `autopcr/` 实现包，导致 `No module named 'autopcr.core'`。
> 请在本仓库的 git worktree（或改名后的检出目录，如 `autopcr-tests`）中运行上述测试命令。

## Credits

- aiorequests 来自 [HoshinoBot](https://github.com/Ice-Cirno/HoshinoBot)
- 图片绘制改自 [convert2img](https://github.com/SonderXiaoming/convert2img)
- 前端 html 来自 [AutoPCR_Web](https://github.com/Lanly109/AutoPCR_Web)
- 角色 OCR 来自 [arena](https://github.com/watermellye/arena)
