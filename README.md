# 售后技术支持工作台

用 AI 重塑有数 & 知数的售后技术支持流程：把企业微信、钉钉、飞书群里的客户问题集中到一个工作台，AI 预处理并给出回复建议；AI 解答不了的转给技术支持，处理结果沉淀进知识库，同类问题下次自动解决；同时支持内部建工单和技术支持积分排名。

## 技术栈

| 层 | 选型 |
| --- | --- |
| 后端 | Python 3.12、FastAPI、SQLAlchemy 2 |
| 数据库 | PostgreSQL 16 + pgvector（知识库向量检索） |
| 前端 | React 18 + TypeScript（Vite） |
| 部署 | docker-compose |

## 目录

```
backend/
  app/
    main.py          FastAPI 入口
    models.py        统一消息模型 Message
    schemas.py       接口入参/出参
    api/messages.py  消息写入、查询、渠道回调入口
    ingest.py        消息入库统一入口（去重 + 触发 AI 建议）
    send_queue.py    自动发送队列（确认发送 → 电脑端发送程序领取 → 回报结果）、频率限制
    ai/              AI 回复建议：llm.py 模型接口（可切换）、suggest.py 提示词、knowledge.py 查售后数字人知识、worker.py 后台生成；
                     similar.py 相似历史问答（向量检索）、refine.py 和 AI 对话润色、reflow.py 采纳情况与回流判断
    api/suggestions.py  AI 建议：采纳 / 修改 / 忽略 / 重新生成 / 改回待回复
    api/assist.py    和 AI 对话润色回复
    api/candidates.py   候选知识：确认 / 审核 / 停用；待补知识（AI 没答上的问题）；给同步脚本用的纠错卡
    api/stats.py     AI 建议采纳情况（按人按周）
    ai/evaluate.py、api/evaluation.py  回复建议评测：导入题库、后台一键跑一轮、打分、按块统计、和上一轮对比
    cli/、api/cli.py  命令行工具 wb（只能查客户版本、变更、负责人）：个人令牌、查询接口、客户端脚本 cli/wb.py
    cards.py         审核通过的知识转成售后数字人的 BI 纠错卡
    cards_sync.py    每天定时把这些卡写进数字人的卡库（数字人卡库目录挂进后端容器）
    api/conversations.py 会话：群列表、聊天记录、在会话里发文字 / 图片 / 文件
    api/attachments.py  图片、文件上传和下载（客户发来的也会下载保存）
    api/sending.py   自动发送：发送程序心跳 / 领取 / 回报，工作台重发 / 取消 / 改为手动
    auth.py、api/staff.py  登录（配了公司单点登录后只用网易账号，sso.py、api/sso.py）、成员、角色（管理员 / 技术支持）、分组（BI 组 / 中台组）
    routing.py       会话分流（群负责人 → 同组在线、手上会话最少的人 → 都不在线还给负责人）和可见范围
    reach.py         企业微信群里有没有接入的发送号（会话存档消息的收件人名单 + 企业微信群成员名单）；没有的群不显示、不分配
    customers.py、api/customers.py  客户档案：从售后系统、运维门户只读同步客户资料和服务记录，群对应客户，团队补充，带给 AI
    channels/        各 IM 渠道适配器（wecom 已实现：会话内容存档；dingtalk / feishu 待实现）
  tests/
windows-agent/       电脑端发送程序：在常开的 Windows 电脑上操作官方企业微信客户端发消息
web/                 React 工作台（登录；会话：群列表 + 聊天记录 + AI 建议 + 和 AI 对话 + 输入框 + 右边的客户档案；知识库：候选知识确认和审核、待补知识；
                     采纳统计；评测；团队设置：成员、群负责人；工单/积分排名占位）
docker-compose.yml
```

## 会话分流

群里的一次会话：客户发来要处理的消息、这个群又没有进行中的会话时开始，技术支持结束会话时结束。
新会话先给群负责人；负责人不在线（设成离开，或 2 分钟内没打开工作台），给同组里在线、手上会话最少的人；
同组都不在线，还是给负责人，负责人打开工作台时提醒。没有负责人的群进「待分配」，由管理员分。
群负责人在「团队设置 → 群负责人」里指定，群属于负责人所在的组。
企业微信群里接入工作台的发送号（发送电脑上登录的号，如数帆小易、平台-小数）一个都不在时，工作台回不了：
消息照常存，但不开会话、不分给人、不生成 AI 建议，列表里也不显示；把号接成发送号或拉进群后照常（`reach.py`）。

## 统一消息模型

三个渠道的群消息都归一成 `Message`（`backend/app/models.py`）：

| 字段 | 说明 |
| --- | --- |
| `channel` | 渠道：`wecom` / `dingtalk` / `feishu` |
| `external_id` | 渠道侧消息 ID，与 `channel` 联合唯一，用于回调重试去重 |
| `group_id` / `group_name` | 群 ID / 群名 |
| `is_external_group` | 是否外部群（客户群） |
| `sender_id` / `sender_name` | 发送人 ID / 群里显示的名字 |
| `msg_type` | `text` / `image` / `file` / `other` |
| `content` | 归一后的文本内容 |
| `sent_at` | 渠道侧发送时间 |
| `received_at` | 入库时间 |
| `raw` | 渠道原始报文 |

接入新渠道：在 `backend/app/channels/` 实现 `ChannelAdapter.parse()`，把回调报文转成 `MessageIn`，回调地址为 `POST /webhooks/{channel}`。

## 接口

除了健康检查、登录、渠道回调和发送程序专用接口，其余接口都要先登录（浏览器 Cookie）。处理人一律记登录的人。

- `GET /api/health`
- `GET /api/auth/state`：是否还没有任何账号（第一次使用要先设管理员）、开没开公司单点登录、能不能用账号密码登录
- `POST /api/auth/setup`：第一次使用时设管理员账号；`POST /api/auth/login|logout`、`GET /api/auth/me`
- `GET /api/auth/sso/login|callback`：用网易账号登录（公司单点登录）
- `PUT /api/auth/me/status`（在线 / 离开）、`PUT /api/auth/me/password`

配好公司单点登录（`SSO_CLIENT_ID`、`SSO_CLIENT_SECRET`、`SSO_REDIRECT_URI`）后只能用网易账号登录：`/api/auth/login`、
`/api/auth/me/password` 回 403，管理员加成员、改成员也不能设密码；从 IP 等别的地址打开工作台，网页会自动换到登记的回调网址。
发送程序、纠错卡同步等用口令访问的接口不受影响。
应急（公司登录出故障、大家都进不去）：backend.env 加 `PASSWORD_LOGIN_ENABLED=true` 重启后台，账号密码登录回来；
没密码的人在后端容器里跑 `python -m app.set_password <工作台账号或姓名>`，打印一个随机临时密码（只显示一次）。恢复后删掉那行再重启。
- `GET /api/teams`、`GET /api/staff`：分组、成员；`POST /api/staff`、`PATCH /api/staff/{id}`：添加、修改成员（管理员）
- `POST /api/messages`：写入一条已归一的消息
- `GET /api/messages?channel=&group_id=&since=&limit=`：查询消息
- `POST /webhooks/{channel}`：渠道回调（钉钉、飞书目前返回 501）
- `GET/POST /webhooks/wecom`：企业微信会话存档应用的事件回调（URL 校验、msgaudit_notify）
- `GET /api/groups?view=todo|unassigned|all`：群列表（待处理数、负责人、谁在处理）。管理员看全部，其他人只看自己负责的群和正在替别人处理的群；unassigned 是还没分给人的会话
- `PUT /api/groups/owner`：指定或取消群负责人（管理员）
- `POST /api/conversations/assign`：把进行中的会话转给同事（管理员、群负责人、正在处理的人）；转给同事求助时，还没回复的几轮记为 AI 没答上
- `GET /api/conversation?channel=&group_id=&before=|after=|anchor=`：一个群的聊天记录（含 AI 建议、附件、工作台发出的消息状态）
- `POST /api/attachments`（表单上传）、`GET /api/attachments/{id}`：图片、文件
- `GET /api/conversation/members?channel=&group_id=`：群里能 @ 的人（输入框打 @ 时选）
- `POST /api/conversations/send`：在会话里发文字 + 图片 + 文件（可带 `suggestion_id` 表示回复哪条客户消息，`mentions` 表示文字里要真正 @ 的人）
- `POST /api/send-tasks/{id}/resend|cancel|mark-manual-sent`：发送失败后重发、取消排队、标记已手动发送
- `POST /api/conversations/end`：结束会话（群里没回复的客户消息不再算待处理，没发出去的回复不再发送；客户再发消息时重新回到待处理），记录是谁结束的
- `POST /api/messages/{id}/fetch-media`：重新下载客户发的图片或文件
- `GET /api/inbox?view=todo|done|all&channel=`：按消息列出待处理（旧接口，工作台已不用）
- `POST /api/suggestions/{id}/adopt|dismiss|regenerate|reopen`：处理 AI 建议（reopen：把「无需回复」改回待回复）
- `GET/POST /api/suggestions/{id}/chat`：和 AI 对话润色回复（技术支持说方案或要点，AI 写成发给客户的回复）
- `GET /api/candidates?view=proposed|pending|approved|rejected|skipped`、`GET /api/candidates/counts`：候选知识
- `POST /api/candidates/{id}/confirm|decline|approve|reject|retire`：确认加入候选知识 / 不用 / 审核通过 / 不通过 / 停用
- `GET /api/gaps?view=todo|filled|skipped|all`：待补知识（AI 没答上的问题）及各状态条数
- `GET /api/digital-human/cards`、`POST /api/digital-human/cards/synced`：同步脚本取要写入售后数字人的纠错卡、回报写入结果
- `GET /api/stats/adoption?weeks=8`：AI 建议采纳情况，按人按周
- `GET /api/eval/sets`、`POST /api/eval/sets/{name}/import`（管理员，上传 .jsonl）：评测题库
- `GET /api/eval/runs`、`POST /api/eval/runs`（管理员）、`POST /api/eval/runs/{id}/stop`（管理员）：评测轮次
- `GET /api/eval/runs/{id}`、`GET /api/eval/runs/{id}/results`：一轮的分块统计、和上一轮对比、逐题结果
- `GET /api/customers/card?channel=&group_id=`：一个群的客户档案（对应哪家客户、同步来的资料、只给内部看的提醒、团队补充、最近服务记录、同步状态）
- `GET /api/customers/records?channel=&group_id=&offset=`、`GET /api/customers/search?q=`：这个群的全部服务记录；按简称或签约公司找客户
- `PUT /api/customers/link`：手动指定群、单聊对应的客户（能打开这个会话的人都能选；同步不覆盖）
- `POST /api/customers/notes`、`PATCH|DELETE /api/customers/notes/{id}`：团队补充、资料有误（能看这个群的人都能写；自己写的自己改，管理员都能改）
- `POST /api/customers/sync`：马上同步一次客户档案（管理员）
- `GET /api/send/status`：自动发送程序是否在线
- `POST /api/suggestions/{id}/adopt` 传 `send: true`：确认后交给发送程序自动发到群里
- `POST /api/suggestions/{id}/resend|cancel-send|mark-manual-sent`：自动发送失败后重发、取消排队、标记已手动发送
- `POST /api/agent/heartbeat|claim`、`POST /api/agent/tasks/{id}/result`：发送程序专用，需 `Authorization: Bearer <SEND_AGENT_TOKEN>`
- `POST /api/agent/ep/claim`、`GET /api/agent/ep/jobs/{id}/files/{index}`、`POST /api/agent/ep/jobs/{id}/result`：发送程序转发 EP 请求专用（领请求、取附件、交回结果），口令同上
- `GET /api/ep/status`：EP 对接方式、能不能用、各台发送电脑的转发是否在线、最近一次成功和出错；`POST /api/ep/ping`：用一个只读接口测试 EP 连接（管理员）
- 接口文档：启动后访问 http://localhost:8000/docs

## 本地运行

一键启动：

```bash
docker compose up -d --build
```

三个服务都设置了自动重启：只要 Docker 在运行，电脑重启后工作台会自己起来。
Mac 上不想装 Docker Desktop 的话，可以用 Homebrew 装 Colima：`brew install colima docker docker-compose`，再用 `brew services start colima` 设为开机自启。

工作台在 http://localhost:5173 ，后端在 http://localhost:8000 。第一次打开工作台时先设管理员账号，再在「团队设置」里给大家开账号。
部署到 https 后在 `backend/.env` 设 `COOKIE_SECURE=true`。

分别开发：

```bash
# 后端
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload
pytest

# 前端
cd web
npm install
npm run dev

# 只看界面（内置演示数据，不需要后端和数据库），浏览器打开 http://localhost:5180/demo.html
npm run demo
```

手机版和电脑是同一个网页：屏幕宽不超过 720px（或手机横屏）时 `web/src/phone.ts` 给 `<html>` 加上 `data-phone`，样式在 `styles.css` 末尾「手机版」一段。手机上只放「会话」「工单」两页；AI 建议收成一行，点开从底部弹出，可「直接发送」或「改一改」；回车只换行。

## 企业微信接入（会话内容存档）

群消息通过企业微信「会话内容存档」获取，内部群和外部客户群都能拿到全部消息：

1. 企业微信管理后台开通会话内容存档（付费功能），记下存档 Secret，配置消息加密公钥并保存对应私钥。
2. 下载官方 Linux C SDK（`libWeWorkFinanceSdk_C.so`），和私钥一起放到项目根目录 `secrets/wecom/`（已在 .gitignore 中），docker-compose 会挂载到容器 `/opt/wecom`。
3. 在 `backend/.env` 填写 `WECOM_CORP_ID`、`WECOM_ARCHIVE_SECRET`、`WECOM_ARCHIVE_PRIVATE_KEY_FILES`（见 `.env.example`）。后端每 3 秒增量拉取一次（`WECOM_ARCHIVE_POLL_INTERVAL`，企业微信限制拉取接口每分钟 4000 次，3 秒一次远低于上限）。新消息入库后工作台页面 2 秒内刷新，AI 建议在后台另外生成，不耽误消息显示。
4. 可选：存档应用「接收事件服务器」填 `https://<域名>/webhooks/wecom` 并配置 `WECOM_CALLBACK_TOKEN` / `WECOM_CALLBACK_AES_KEY`，有新消息时会立即拉取。
5. 可选：填写 `WECOM_CONTACT_SECRET`（客户联系 Secret），工作台可显示外部客户群名称，以及群里每个人的昵称（群昵称优先）。新开通的企业没有单独的客户联系 Secret，用「客户联系 → 客户 → API → 可调用接口的应用」里那个自建应用的 Secret。
   自建应用的「企业可信IP」不收第三方服务商的 IP；本机出口 IP 加不进去时，经一台已在可信 IP 里的服务器转发：
   本机开 `ssh -N -D 127.0.0.1:18968 <服务器>`，`.env` 里填 `WECOM_CONTACT_PROXY=socks5://host.docker.internal:18968`（只有查群名和群成员走它）。
   还是查不到群名的群，技术支持可以在「会话」页群名旁点「填写群名」手动填，要和企业微信里显示的群名一字不差，自动发送靠它找群。

### 消息加密密钥（和七鱼共用）

企业微信用「消息加密公钥」加密存档消息，每条消息带 `publickey_ver`（公钥版本号），每更换一次公钥版本号加 1。
版本 1 的公钥是网易七鱼生成的，私钥只在七鱼手里，所以工作台自己生成一对新密钥，公钥上传到企业微信成为新版本，
私钥同时交给七鱼（七鱼后台「会话存档设置 → 保留已有消息加密公钥，设置解密私钥」），两边都能解新消息。

- 生成（RSA 2048，私钥 PKCS#1，即 `BEGIN RSA PRIVATE KEY`）：
  `openssl genrsa -traditional -out secrets/wecom/archive_v2.pem 2048`（OpenSSL 1.x / LibreSSL 去掉 `-traditional`），
  `openssl rsa -in secrets/wecom/archive_v2.pem -pubout -out secrets/wecom/archive_v2_public.pem`。
- 顺序：先在企业微信管理后台上传公钥，再马上把私钥填进七鱼，中间尽量不超过一分钟，选群里没人说话的时候。
  反过来先改七鱼的话，企业微信还在用旧公钥加密，七鱼换了私钥后可能解不开这段时间的消息。
- `backend/.env`：`WECOM_ARCHIVE_PRIVATE_KEY_FILES={"2": "/opt/wecom/archive_v2.pem"}`，
  `WECOM_ARCHIVE_SKIP_KEY_VERSIONS=["1"]`（版本 1 的旧消息工作台解不开，直接跳过）。
  上传后后台显示的版本号不是 2 的话按实际版本号改。没配私钥、也没列在跳过里的版本会让拉取停住并在日志里提示，不会悄悄丢消息。
- 不要在企业微信后台重置会话存档 Secret，七鱼也在用它。

发送人 ID 以 `wm`（微信用户）、`wo` / `lo`（其他企业的企业微信用户）开头的是客户，客户的文字、图片、文件、视频、语音、链接会生成 AI 建议（只发了图片、文件还没写字的多等到 60 秒，接着发的文字并进同一轮）；员工发言也入库，作为上下文。
聊天记录里每条消息显示发送人的昵称和来源（灰色「内」是本企业员工，绿色「@微信」、橙色「@企业微信」是客户）。昵称来自外部群的成员名单，
需要上面的客户联系 Secret；内部群的接口不给名字，显示员工账号；查不到昵称的客户显示「客户 ·ID 末尾 4 位」。
以前入库、没有名字的消息，后台每 10 分钟补一次。
群里的图片和文件会在后台下载，保存在 `ATTACHMENT_DIR`（docker-compose 里是 `attachments` 卷），单个上限 `ATTACHMENT_MAX_MB`（默认 20MB），下载失败可在工作台重试。
同事在工作台上传、要发到群里的文件单个上限是 `UPLOAD_MAX_MB`（默认 100MB）；前面的网页服务器（nginx 的 `client_max_body_size`）要设得比它大，
不然大文件会在 nginx 那里被挡下。各渠道自己还有上限：飞书文件 30MB、图片 10MB（开放平台的限制），超了在会话页加文件时就提示，不用等传完。
会话存档不能通过 API 发消息，所以回复有两种发法（客户群回复都保留人工确认）：

- 复制后手动发送：工作台把回复复制到剪贴板，技术支持粘贴到企业微信发送。
- 自动发送（原型）：一台常开的 Windows 电脑登录专用客服企业微信账号，运行 `windows-agent/` 里的发送程序。
  技术支持在工作台「会话」里写好回复（可加图片、文件）并确认后，发送程序操作官方企业微信客户端：搜索群名、点开、
  截屏识字核对群名、通过剪贴板粘贴（图片、文件、文字依次）、发送，再把成功或失败回报给工作台。详见 [windows-agent/使用说明.md](windows-agent/使用说明.md)。

回复里可以 @ 群成员：输入框打 @ 弹出群成员（外部群用群成员名单，最近说过话的在前，发送电脑上的客服账号自己不列），
用 AI 建议时开头自动 @ 提问的客户（比较采纳情况时不算改动）。发送程序在企业微信里像人一样打 @、输入名字、
在弹出的成员列表里识字点中这个人，对方收到的是真正的 @ 提醒；同名的按来源标签（员工、@微信、@公司名）区分，
分不清、找不到、列表没弹出时按普通文字发出，并在工作台提示谁没 @ 上。内部员工在客服账号眼里显示的可能是内部姓名，
和外部群名单里的名字不一样，这时也会按普通文字发出。

自动发送的安全措施：只通过操作客户端界面发送，不碰通信协议、不注入客户端；群名未知或有同名群时不发；
发送前后三次核对（标题是目标群、内容在输入框里、发送后输入框已清空）；两次发送至少间隔 5 秒、每群每小时最多 50 条；
排队超过 10 分钟自动取消；发送中断时标记「结果未知」，不自动重发。

## AI 回复建议

新的客户消息入库后，后台结合同群最近 20 条聊天记录生成回复建议，给出「可直接回复 / 没把握」和把握程度。
AI 同时判断这条消息需不需要回复：寒暄、致谢、确认收到、测试这类，不超过 `AUTO_DISMISS_MAX_CHARS` 个字、不带问号、也没有 @ 人的，
自动标成「AI 判断无需回复」，不算待处理，聊天记录里可以一键改回待回复；其余只在建议上提示「AI 觉得可能不用回复」。
后台重启时还在生成中的建议，启动后自动补生成（太久以前的消息标为生成失败，可以手动重新生成）。
模型可配置（`LLM_PROVIDER`）：

- `claude`（默认）：Anthropic Claude，密钥放在 `ANTHROPIC_API_KEY`
- `openai_compatible`：任何兼容 OpenAI Chat Completions 协议的接口，如公司自有模型网关，配置 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`

客户图片和文件下载成功后会在后台识别一次，生成建议时最多等待 `MEDIA_WAIT_SECONDS` 秒，识别结果以文字加入聊天上下文；识别不成功不影响建议生成。`MEDIA_EXTRACT_ENABLED=false` 可关闭识别，默认识图使用 `LLM_MODEL`（公司网关为 `deepseek-flash`）；`VISION_MODEL` 可换成网关里其他能看图的模型，`VISION_BASE_URL` / `VISION_API_KEY` 可指定独立接口。客户截图可能含账号、内网地址，不要配置境外模型。上线前已下载的附件用 `python -m app.extract_media --since <日期>` 补识别。

### 参考售后数字人的知识

生成建议前，工作台先到售后数字人（自建实例，不接生产）的检索服务查这条客户问题的参考知识，
数字人是知识的唯一来源，工作台不另存一份。在 `backend/.env` 配置 `KNOWLEDGE_MCP_URL`（检索服务的 `/messages` 地址），留空表示不查。

- 查什么：BI 纠错卡（技术支持对常答错问题的更正，覆盖度够才用）；产品手册、FAQ、历史工单按「限定手册、限定 FAQ、不限类型」三路检索，
  合并去重后取前 `KNOWLEDGE_TOP` 篇，前 `KNOWLEDGE_READ_FULL` 篇把全文带给模型，其余只带摘要。和知数里售后数字人技能的查法一致。
- 每条标出适用分支（有数 / 知数）。`KNOWLEDGE_PRODUCT=bi` 查有数，检索服务会自动带上知数。
- 模型在建议里列出实际依据的条目，工作台在建议下方显示「依据知识 N 条」，可点开原文；纠错卡还是草稿的会标出来。
- 寒暄、确认类消息（好的、谢谢、收到）不查。检索服务连不上时照常生成建议，只是没有参考资料，并在建议下方提示原因。
- 建议没有依据任何知识时（没查、没查到、查到的都不相关）在建议下方明确标出，提醒发送前核对。
- 检索服务没有登录验证、返回内容含客户工单，只经本机隧道访问，不要对外开放。

接入点在 `app/ai/suggest.py` 的 `retrieve_knowledge()`，检索逻辑在 `app/ai/knowledge.py`。

### 相似历史问答

配好 embedding 后，工作台把每条发出的回复（客户问题 + 技术支持实际发出的回复）存成向量（pgvector），
生成建议时按客户消息查最相似的几条一起交给模型（`SIMILAR_QA_TOP`、相似度下限 `SIMILAR_QA_MIN_SCORE`）：

- 工作台知识：候选知识审核通过的问答，提示词里编号 W1、W2，可信度和纠错卡相当。
- 历史回复：技术支持以前发出的回复，未经审核，编号 H1、H2，只参考思路和口径，不照搬客户特有信息。

寒暄、确认类消息不存也不查。向量模型连不上时照常生成建议，下次启动时补存这期间的回复。检索在 `app/ai/similar.py`。

### 和 AI 对话润色

建议卡分四块：AI 建议（回复谁）、能否直接用（可直接用 / 核对后可用 / 仅供参考 / 可能不用回复，加把握格数和有没有知识依据，
AI 的理由、查的产品、引用的知识收在「详情」里）、客户问题（AI 补全的问题）、建议回复。按钮：「采纳」把建议填进输入框，
可以再改，按发送键走原来的确认发送；「修改」打开小窗，技术支持说自己的方案、要点或修改意见，AI 写成可以直接发给客户的回复，
可以多轮改，满意后点「填入输入框」；什么都不填直接点「换一版」就是整条重新生成；「无需回复」平时是靠右的文字按钮，
AI 判断可能不用回复时变成主按钮。对话只有技术支持能看到，记在 `suggestion_chats` 表。

### 采纳情况和回流（知识自迭代）

回复发出时，工作台把实际发出的内容和 AI 原建议比较，记为原样采纳 / 小改 / 大改 / 未用，以及是否经 AI 对话润色，
「采纳统计」页按人按周看（以后积分排名也用这些数据）。技术支持自己打字回复时，输入框自动关联正在处理的客户消息，发出后记为已回复。

没有原样采纳的回复（改过 AI 建议、经对话润色、自己写的），由 AI 判断是不是通用问题：闲聊、只针对这个客户的个案、
只改了语气称呼的不沉淀。是通用问题就整理成通用问答（问题、通用答案、适用分支、类型），流程是：

1. 回复的人在会话里（或「知识库 → 待我确认」）确认加入候选知识，可以先改；
2. 其他技术支持在「知识库 → 待审核」对照客户实际收到的原话审核，不能审核自己回复或提交的；
3. 审核通过后，工作台生成建议时马上能用上；有数和通用的知识转成售后数字人的 BI 纠错卡（编号 `bi-verified-wb-` 开头，
   状态 confirmed，审核人即工作台审核人），后台每天 18:30 写进数字人自建实例的卡库（`app/cards_sync.py`）。
   知数的结论卡暂不支持，只在工作台里用。通过后发现答案有误可以停用，同步后数字人那边的卡也停用。

### AI 没答上和待补知识

工作台没有「转人工」。下面几种情况自动把这一轮记为「AI 没答上」（记第一次的原因和人），进「知识库 → 待补知识」：
大改了 AI 建议、没用 AI 建议自己写（含 AI 没写出建议）、把会话转给同事求助（分给还没人处理的会话、自己接手的不算）。
转给同事后同事原样用了 AI 建议，也照样让 AI 判断要不要整理成知识。待补知识按整理出的候选知识分成：
待补、已补上（审核通过）、不用补（个案、回复的人觉得不用沉淀、标为无需回复）。「采纳统计」的「AI 没答上」一列按触发的人算。
早期转人工、还没回复的消息，启动时回到待处理，记为 AI 没答上（原因「转人工（旧）」）。

数字人和工作台在同一台服务器上，数字人的卡库目录挂进后端容器（`CARDS_SYNC_DIR`）。后台每天 `CARDS_SYNC_TIME`（北京时间，
默认 18:30）同步一次：读数字人正在用的卡库，替换其中工作台的卡片、其他卡片原样保留，存成新版本，数字人自动重新加载，
再经检索服务核对读到了。没有新变化不写；当天到点后没同步成的（后台重启过、出错）接着补跑，出错隔 10 分钟再试，
连着出错或有卡超过 30 小时没同步，通道监控用泡泡告警。手动跑：后端容器里 `python -m app.cards_sync [--dry-run] [--force]`。
数字人那边以后发布了更高版本的卡库，手动跑一次 `--force` 即可把工作台的卡合进去。

### 回复建议评测

「评测」页拿一批固定的题，在后台直接走一遍生成建议的流程（查售后数字人、相似问答、模型起草），再打分。
题目不入消息表、不生成建议记录、不发到任何群、不算进采纳统计。用来对比改提示词、换模型、补知识前后的效果。

- 题库：管理员在评测页「导入题目」，上传评测集文件（.jsonl，一行一题）。同编号的题覆盖，文件里没有了的题停用。
  评测集由客户问题整理而来（已脱敏），放在本机项目目录，不进代码仓库。每题的字段：`id`、`kind`（题型）、`group`（分块）、
  `question`、`context`（提问前的群聊，每行「客户：…」或「技术支持：…」）、`expected`（期望答案要点）、`must_not`、
  `reference`（期望要点为空时作参照的回答）、`expected_keys`（依据文档或纠错卡编号）、`expect_reply`（是否需要回复题）。
  题目本身有问题的（缺截图、参考答案矛盾等）标 `status: "待复核"` 并写 `review_reason`：照样导入但不参与评测、不算分，
  评测页显示待复核的题数；技术支持改好后把 `status` 改回「可用」重新导入。
- 打分：带依据编号的题看检索有没有查到、排第几；「是否需要回复」题看 AI 的判断；其余由模型对照期望要点判
  对 / 部分对 / 错 / 没答上。知识库没有可靠答案的题，如实说明、追问或转人工算对，编造算错。
- 分块出分：「有数 + 知数」「数据中台」「通用」分开算。数据中台的知识还没接进售后数字人自建实例时，那块单独看。
- 一次只跑一轮，同时跑 `EVAL_WORKERS` 道题（默认 2）。每道题调两次模型（起草 + 打分），几百道题一轮约半小时，按用量计费。
  后台重启时没跑完的一轮会接着跑，已跑完的题不重跑。

### 客户档案

会话页右边显示这个群对应客户的档案，AI 写建议时也会带上（只用于判断，不写进回复）：

- 群对应哪家客户：售后系统的群绑定为主（企业微信群 id 对得上就自动对上），任务表库的企微群对照为辅；对不上或对错了，
  能打开这个会话的人都可以在档案里点「改客户」选，手动选的同步不会覆盖，档案里写着是谁选的
- 签约公司、等级、分组、销售、已购产品（售后系统客户增购表）；商务状态
- 技术支持、运维、按有数BI和数据中台两条线的维保状态和到期日：以任务表里的客户服务任务为准（有进行中的服务任务算在保，
  到期日取任务截止日；没有进行中的、最后一个任务已到期算过期）；任务表里没有的，技术支持和运维用运维门户「客户环境」补，
  维保用售后系统维保总览补。档案上标出每一项来自哪里
- 环境：各产品的生产、测试等环境和版本、集群类型（运维门户「客户环境」、售后系统环境表）
- 最近服务记录：售后系统里按群记的服务小结（七鱼时代起），按更新时间增量同步
- 团队补充、资料有误：写在工作台里，跟着客户走（这家的几个群都看得到）；同步来的资料在工作台里只读，不对就报资料有误，管理员去源头改
- 这个群对应产品线的维保过期或流失时，AI 建议下方提醒「仅内部」，不会写进回复

在 `backend/.env` 配 `CUSTOMER_DB_CONFIG_FILE`（数据库连接文件，JSON：host、port、username、password）后，后台每
`CUSTOMER_SYNC_MINUTES` 分钟（默认 60）只读同步一次：只读事务、只查固定的表和列；运维门户环境表里的账号密码、访问地址、
服务器信息，以及金额、客户联系人一律不取。连接文件放在本机，用 docker-compose.override.yml 只读挂进容器，不进仓库。

### 知识库向量模型（embedding）

使用 OpenAI 兼容的 `/v1/embeddings` 接口，在 `backend/.env` 配置 `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` / `EMBEDDING_DIM`（见 `.env.example`）。
服务只在公司内网时，本机用 SSH 隧道把它转到 127.0.0.1 的某个端口，后端容器通过 `host.docker.internal` 访问该端口；
隧道断了（电脑重启、网络切换）向量检索就不可用，重新打开隧道即可。具体服务器和端口记在本机配置里，不写进仓库。

换模型或换部署后，向量维度和相似度分布可能变化：维度变了要重建已存的向量，知识库「命中」阈值要用实际问答数据重新校准。

## 通道监控和泡泡告警

后台每分钟检查一遍（`backend/app/monitor.py`）：企业微信会话存档拉取、工作时间长时间没进消息、每台发送电脑在不在线和企业微信就没就绪、
各渠道连着 3 条发送失败或排队太久、钉钉账号和实时收消息、飞书每个机器人（长连接 / 轮询）、EP 转发和 EP 接口、AI 模型网关 / 识图 / 向量
（看最近几次调用是不是都失败）、售后数字人检索服务（每 5 分钟主动查一次）、各个定时任务（客户档案同步、补群负责人、会话自动分配、
知识自动审核、工单巡检、滚动题库补题和每周评测、知识同步到数字人、运营看板刷新）。

一项出问题持续 `MONITOR_AFTER_MINUTES`（默认 5）分钟才报，用 `POPO_ROBOT_FILE` 那个泡泡机器人私聊告警接收人；没恢复的 30 分钟后再提醒、
间隔加倍（最长 4 小时）；通知过的恢复时再发一张「已恢复」；同一轮的几项合成一张卡片。状态存在 `alert_states`，后台重启不会重复报。
管理员在「团队设置 · 告警」（`#team/alerts`）看各项状态、设接收人和时间、关掉某一项的提醒、发测试、演练（模拟一项出问题走一遍真流程）。

后台自己挂了、卡死、数据库连不上时，后台里的监控发不出告警：另起一个看门狗容器跑 `python -m app.watchdog`（用后台同一个镜像、
同一份 backend.env 和泡泡凭据挂载，`WATCHDOG_HEALTH_URL` 指向后台的 `/api/health`），它每分钟看后台健康检查、数据库和通道监控是不是还在跑，
连着 3 分钟不对就报，接收人和告警页一样。

## 路线图

- [x] 项目骨架与统一消息模型
- [x] 企业微信群消息接入（会话内容存档）
- [ ] 钉钉、飞书群消息接入
- [x] AI 预处理与回复建议
- [x] 企业微信自动发送原型（电脑端发送程序操作客户端；发文字、图片、文件已在一台真机上测通，和工作台的整条流程待联调）
- [x] 客户档案：群对应客户、签约公司、维保、环境版本、服务记录、团队补充，AI 建议参考档案
- [ ] 转技术支持协助
- [x] 回复建议参考售后数字人的知识（纠错卡、手册、FAQ、工单），并标出引用
- [x] 知识库沉淀与自迭代：AI 判断通用问题 → 回复的人确认 → 工作台审核 → 工作台马上用上，经 BI 纠错卡写入售后数字人
- [x] 和 AI 对话润色回复、AI 判断无需回复、相似历史问答、采纳情况统计
- [ ] 内部工单
- [ ] 技术支持积分排名
