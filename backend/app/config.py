import os

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # APP_ENV_FILE 设为空字符串时不读 .env（测试用，避免本机配置影响测试结果）
    model_config = SettingsConfigDict(env_file=os.environ.get("APP_ENV_FILE", ".env") or None, extra="ignore")

    database_url: str = "postgresql+psycopg://support:support@localhost:5432/support"
    # 数据库连接池要比「同时处理请求的线程数（40）+ 后台线程」大，不然连接被占满时请求线程互相等、整个后台卡死（12-03 白屏）
    db_pool_size: int = 20
    db_max_overflow: int = 40
    db_pool_timeout: float = 10  # 等连接最多几秒，拿不到就报错，不让请求一直挂着
    db_pool_recycle: int = 1500
    db_lock_wait_seconds: int = 50
    # 相似问答的向量整份重读的间隔：新增、本进程改动按指纹随时跟上，这里只兜别的进程原地改向量的底。
    # 整份重读要在后台进程里占一两秒 CPU，期间所有人切群、加载都跟着慢（12-18 实测），不用太勤
    vector_cache_max_age_seconds: float = 1800
    cors_origins: list[str] = ["http://localhost:5173"]

    # ---- AI 回复建议 ----
    ai_duty_enabled: bool = True
    ai_suggest_enabled: bool = True
    # 模型来源：claude（Anthropic，密钥读 ANTHROPIC_API_KEY）或 openai_compatible（自有模型网关）
    llm_provider: str = "claude"
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "medium"
    llm_base_url: str = ""  # 如 https://llm.example.com/v1
    llm_api_key: str = ""
    llm_model: str = ""
    llm_json_mode: bool = True  # 接口不支持 response_format 时设为 false
    llm_timeout: float = 60
    ai_sol_routes: str = ""  # 按场景显式开启，all_text 不含原图或识图
    ai_sol_protocol: str = "json"  # json 或 tool
    ai_round_wait_seconds: float = 8
    ai_round_media_wait_seconds: float = 60  # 客户只发了图片、文件，还没说话：多等一会儿，多半接着就发文字
    ai_round_window_minutes: int = 30
    ai_fast_wecom_rounds: bool = False
    ai_fast_wecom_groups: frozenset[str] = frozenset()  # 还须明确列出试点会话，空集不启用
    # 待回复收敛：一个群攒了好几轮待回复时，AI 看前面几轮是不是同一件事、已过时，是的并到最新一轮
    ai_converge_enabled: bool = True
    ai_context_messages: int = 20  # 生成建议时带上的群内最近消息条数
    ai_workers: int = 4
    ai_suggest_max_age_minutes: int = 120  # 超过这个时间的旧消息（如首次导入的历史记录）不生成建议

    # ---- 客户图片和文件识别 ----
    media_extract_enabled: bool = True
    vision_base_url: str = ""
    vision_api_key: str = ""
    vision_model: str = ""
    vision_fallback_model: str = ""
    vision_timeout: float = 60
    vision_max_tokens: int = 8000  # deepseek-flash 看密集截图有时先思考 4000 多 token，给少了只有思考没有正文
    # 思考用完了 vision_max_tokens 还没写出正文时，同一个模型换这么多再试一次（12-01~12-08 这样失败了 97 次）；不大于上面的就不重试
    vision_retry_max_tokens: int = 16000
    media_wait_seconds: float = 25
    media_text_max_chars: int = 2000
    media_prompt_max_chars: int = 1500  # 每张图的识别文字带进提示词的最大长度（密集截图 600 字会把报错截掉）
    # 写建议时把这一轮客户刚发的原图直接交给模型看（模型要能收图）；更早的图只用识别出的文字
    media_direct_images: bool = True
    media_direct_max_images: int = 3
    media_direct_max_side: int = 1600
    video_frames: int = 6  # 视频抽几帧拼成一张图交给识图

    # ---- 售后数字人知识检索（自建实例的检索服务，MCP 接口） ----
    # 如 http://host.docker.internal:<本机端口>/messages，留空表示生成建议时不查知识库
    knowledge_mcp_url: str = ""
    knowledge_product: str = "bi"  # 查哪个产品的知识：bi（有数，检索服务会自动带上知数）、zs（只查知数）
    knowledge_top: int = 6  # 带给模型的手册、FAQ、工单篇数（纠错卡另算，最多 3 张）
    knowledge_read_full: int = 3  # 前几篇把全文带给模型，其余只带摘要
    knowledge_article_chars: int = 1500  # 每篇全文最多带多少字
    knowledge_timeout: float = 15

    # ---- 知识库向量检索（embedding，OpenAI 兼容的 /v1/embeddings 接口） ----
    embedding_base_url: str = ""  # 如 http://host.docker.internal:<端口>/v1，留空表示未配置
    embedding_api_key: str = ""  # 接口不需要鉴权时留空
    embedding_model: str = ""
    embedding_dim: int = 1024  # 向量维度，pgvector 列按这个长度建；换模型后维度变了要重建向量
    embedding_timeout: float = 10
    embedding_batch_size: int = 10  # 一次请求最多几条，超过分批；公司网关 text-embedding-v4 上限 10

    # ---- 相似历史问答（工作台自己的向量检索：技术支持发出过的回复、审核通过的工作台知识） ----
    similar_qa_top: int = 3  # 两类各最多带几条给模型
    # 相似度下限（余弦）。bge-m3 实测同义问法 0.67～0.92、无关句 0.42～0.46；上线后用真实问答再校准
    similar_qa_min_score: float = 0.72

    # ---- 回复发出后的回流：AI 判断是否通用问题，客服确认后进候选知识，审核通过才写入 ----
    reflow_enabled: bool = True
    # 审核通过的知识每天写进售后数字人的 BI 纠错卡库（app/cards_sync.py）：数字人 case-cards 目录挂进后端容器的路径，留空不自动同步
    cards_sync_dir: str = ""
    cards_sync_time: str = "18:30"  # 每天几点同步（北京时间）；当天到点后没同步成的会接着补跑
    cards_sync_retry_minutes: int = 10  # 同步出错后隔多久再试
    # 别处的同步脚本经接口取纠错卡用的口令（/api/digital-human/cards），留空表示接口不开放
    cards_sync_token: str = ""
    # 分级审核：检查都没问题的，回复发出后观察这么久，客户没再追问（或确认解决了）就自动收录；关掉则全部人工确认、审核
    auto_review_enabled: bool = True
    auto_review_observe_minutes: int = 120
    auto_review_sweep_seconds: int = 300  # 多久检查一次观察到期的
    # 自动判为「无需回复」的消息最长多少字（去掉标点、@ 后），更长的只提示、不自动标记，避免漏回客户
    auto_dismiss_max_chars: int = 40

    # ---- 回复建议评测（评测页一键跑题库，不发到群里）：一轮里同时跑几道题，每道题调两次模型（起草 + 打分） ----
    eval_workers: int = 2
    eval_rolling_enabled: bool = True
    eval_rolling_set: str = "滚动"
    eval_rolling_cap_bi: int = 120
    eval_rolling_cap_ed: int = 120
    eval_rolling_cap_general: int = 60
    eval_refresh_hour: int = 2
    eval_daily_max_new: int = 20
    eval_new_protect_days: int = 7
    eval_easy_streak: int = 3
    eval_dup_score: float = 0.92
    eval_dup_check_score: float = 0.80
    eval_weekly_enabled: bool = True
    eval_weekly_weekday: int = 0
    eval_weekly_hour: int = 3

    # ---- 客户档案：从售后系统、运维门户的数据库只读同步 ----
    # 数据库连接文件（JSON：host、port、username、password），留空表示不同步、档案卡只显示团队补充。
    # 只读事务、只查固定的表和列，账号密码、地址、金额等一律不取
    customer_db_config_file: str = ""
    customer_sync_minutes: int = 60  # 多久同步一次；服务记录按更新时间增量取
    customer_records_in_prompt: int = 5  # 生成建议时带上这个群最近几条服务记录

    # ---- 钉钉：用一个专用钉钉账号本人身份收发（官方命令行 dws），默认关 ----
    # 两个白名单填测试群 cid（逗号分隔）：SEND 只往这些群发，RECEIVE 只收这些群；留空表示不限
    dingtalk_enabled: bool = False
    dingtalk_dws_bin: str = "dws"
    dingtalk_home: str = "/data/dingtalk"
    dingtalk_profile: str = ""
    dingtalk_listen: bool = True
    # dws event +listen-im --events；all-group 模式不支持 recall（12-02 实测），撤回靠定时补拉发现；留空用 dws 默认
    dingtalk_listen_events: str = "message"
    dingtalk_poll_seconds: int = 60
    dingtalk_reconcile_minutes: int = 10
    dingtalk_backfill_hours: int = 72
    # 找撤回：消息列表会直接拿掉撤回了的消息（12-07 实测，没有任何标记），库里有、列表里没有的就是撤回了。
    # 每分钟回看有人说话的群最近这么多分钟；每轮对账（dingtalk_reconcile_minutes）回看所有群这么多小时（钉钉 24 小时内能撤回）
    dingtalk_recall_recent_minutes: int = 30
    dingtalk_recall_window_hours: int = 24
    # 刚进来不到这么多秒的消息不判（列表可能还没有它）
    dingtalk_recall_grace_seconds: int = 45
    dingtalk_send_allow_chats: str = ""
    dingtalk_receive_chats: str = ""
    dingtalk_cmd_timeout: int = 30

    # ---- 飞书机器人 ----
    # 最多三个机器人应用（比如 BI 一个、中台一个）。同一个群里有两个机器人时，用先发现它的那个收发。
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_app_id_2: str = ""
    feishu_app_secret_2: str = ""
    feishu_app_id_3: str = ""
    feishu_app_secret_3: str = ""
    feishu_domain: str = "https://open.feishu.cn"
    # True：所有机器人都用长连接实时收事件（要把每个应用的事件订阅方式改成长连接，原来推给七鱼的就收不到了）。
    # False（默认）：不动应用的事件配置，按 feishu_poll_seconds 轮询各群历史消息，和七鱼并行。
    feishu_listen: bool = False
    # 只让这些机器人（填 App ID，多个用逗号隔开）走长连接实时收，其余机器人照旧轮询；要先在飞书开发者后台把它们的事件订阅改成长连接。
    # 填了就不看 feishu_listen。长连接连上但还没收到过事件时（后台没改长连接、改了没发版）照旧轮询，不漏消息。
    feishu_listen_app: str = ""
    feishu_poll_seconds: int = 60  # 只有收不到实时推送的机器人才轮询。每轮每个群一次接口调用，15 秒一轮、9 个群一天就是 5 万次
    feishu_backfill_hours: int = 72
    feishu_reconcile_minutes: int = 15  # 多久补一次漏：重新拉机器人所在的群列表、回看 24 小时内的消息和撤回
    feishu_monthly_quota: int = 1_000_000  # 飞书企业每月接口调用上限（基础免费版 100 万），照现在的用法撑不到月底就告警；0=不管
    feishu_usage_base: str = ""  # 开始计数之前、或别的应用已经用掉的，写「2026-12:905000」，只对那个月有效
    feishu_send_allow_chats: str = ""  # 测试期：只往这些群发（逗号分隔 chat_id），空=都能发
    feishu_receive_chats: str = ""  # 测试期：只收这些群的消息（逗号分隔 chat_id），空=机器人在的群都收

    # ---- 企业微信 会话内容存档 ----
    wecom_corp_id: str = ""
    wecom_archive_secret: str = ""  # 「会话内容存档」应用的 Secret
    # 消息加密私钥，按 publickey_ver 映射到 PEM 文件路径，JSON 格式：{"2": "/opt/wecom/archive_v2.pem"}
    # 更换公钥后企业微信的版本号加 1，新旧版本的私钥都可以配在这里
    wecom_archive_private_key_files: dict[str, str] = {}
    # 没有私钥、直接跳过的公钥版本，JSON 格式：["1"]。
    # 用于明知解不开的旧消息（如旧版本私钥只在七鱼手里）；没配私钥也没列在这里的版本会停止拉取，避免悄悄丢消息
    wecom_archive_skip_key_versions: list[str] = []
    wecom_sdk_lib_path: str = "/opt/wecom/libWeWorkFinanceSdk_C.so"
    wecom_archive_proxy: str = ""
    wecom_archive_proxy_password: str = ""
    wecom_archive_batch_size: int = 100
    # 秒，0 表示只靠回调通知触发拉取。企业微信限制拉取接口每分钟 4000 次，3 秒一次（每分钟 20 次）远低于上限
    wecom_archive_poll_interval: float = 3
    # 存档应用「接收事件服务器」配置，收到 msgaudit_notify 时立即拉取
    wecom_callback_token: str = ""
    wecom_callback_aes_key: str = ""
    # 「客户联系」Secret，可选：用于查询外部客户群名称。新企业没有单独的客户联系 Secret 时，
    # 用「客户联系 → 客户 → API → 可调用接口的应用」里那个自建应用的 Secret
    wecom_contact_secret: str = ""
    # 查外部客户群名称走的代理，如 socks5://host.docker.internal:18968（本机 ssh -D 经有可信 IP 的服务器出网）。
    # 自建应用的企业可信 IP 不收第三方服务商的 IP，本机出口 IP 加不进去时用；留空表示直连
    wecom_contact_proxy: str = ""
    # 多久从企业微信同步一次发送号的好友名单（发起会话能选还没聊过的好友）；0 表示不同步。要配了客户联系 Secret
    wecom_friends_sync_minutes: int = 10

    # ---- 智能客服运营看板（留空时关闭对应数据源） ----
    ops_support_db_config_file: str = ""
    ops_task_db_config_file: str = ""
    # 多久按任务表给新进来的群补一次群负责人；0 表示不自动补（要配了 ops_task_db_config_file）
    ops_team_name: str = "中台运维"  # 按任务表里中台运维任务给群绑运维负责人时，绑到工作台的这个组
    owner_autofill_minutes: int = 5
    ops_data_dir: str = "/data/ops"
    ops_support_check_seconds: int = 600
    ops_repurchase_db_config_file: str = ""
    ops_repurchase_scope_file: str = ""
    ops_repurchase_refresh_seconds: int = 600
    ops_popo_relay_url: str = ""

    upgrade_sync_seconds: int = 300  # 升级申请同步间隔，0 表示关闭
    ticket_sweep_seconds: int = 60
    ticket_duplicate_threshold: float = 0.80
    ticket_holidays: str = ""
    ticket_workdays: str = ""

    # ---- 运营看板、客户问题清单 ----
    blind_review_enabled: bool = True
    blind_review_size: int = 50
    metrics_exclude_groups: str = "测试1群"  # 群名里有这些词的不统计，多个用逗号隔开
    metrics_label_seconds: int = 300  # 每隔多少秒整理一次会话，0 表示关闭
    metrics_label_batch: int = 30
    metrics_match_batch: int = 60
    report_issuer: str = "网易数帆 · 售后技术支持团队"

    # ---- 旧运维门户（售后发布中心、客户环境）：工作台重做界面，转发到旧系统后台 ----
    portal_base_url: str = ""  # 旧系统后台地址，如 http://10.0.0.8:8080；为空表示还没接
    portal_exchange_key: str = ""  # 旧系统 WORKBENCH_EXCHANGE_KEY，换取本人凭证用
    portal_exchange_url: str = ""  # 换凭证的完整地址；旧系统还没合入换凭证接口、由单独的小服务换时填，为空走旧系统自己的
    portal_verify_tls: bool = True
    portal_timeout_seconds: float = 20

    ep_base_url: str = "https://overmind-project.netease.com"
    ep_app_key: str = ""
    ep_transport: str = "off"
    ep_proxy: str = ""
    ep_timeout_seconds: float = 30
    ep_claim_seconds: float = 15
    ep_ping_path: str = ""

    # ---- 泡泡机器人（智能客服运营）：工单提给研发后给研发发卡片 ----
    # 机器人凭据文件（JSON，含 appKey、appSecret），只读挂载服务器上卡片推送用的那份；留空表示不发泡泡通知
    popo_robot_file: str = ""
    popo_robot_app_id: str = "860826508"  # 取到的令牌必须属于这个机器人，防止挂错凭据
    popo_base_url: str = "https://open.popo.netease.com/open-apis/robots/v1"
    popo_card_template: str = ""  # 消息卡片模板编号（变量 title/body/source/options/state/result）；留空发文字消息
    popo_ticket_card_template: str = ""  # 工单专用卡片模板（变量 title/body/result/url/linkText，带「打开 EP 工单」按钮）；填了优先用它
    popo_email_domain: str = "corp.netease.com"  # 只填了邮箱前缀时补上的域名
    # 机器人事件订阅的 token 和 aesKey（文件，只读挂载中转那两份）；都配了才自己解群里 @ 机器人的事件
    popo_event_token_file: str = ""
    popo_event_aes_file: str = ""
    # 收 bug 和建议的泡泡群号（逗号分隔）：这些群里 @ 机器人的消息记下来、回一句「收到」，等 Claude 处理
    popo_feedback_groups: str = ""
    # 私聊机器人也收的人（公司邮箱，逗号分隔）：同样记下、回「收到」，不再转给中转；其他人的私聊照旧转给中转
    popo_feedback_people: str = ""
    popo_feedback_ack: str = "收到"  # 留空不回

    # ---- 泡泡渠道：同事向公用账号「有数支持」提的问题进工作台，回复也由它发 ----
    popo_channel_enabled: bool = False
    popo_account: str = "grp.youdata@corp.netease.com"
    popo_account_name: str = "有数支持"  # 它在泡泡里显示的名字：去掉提问里的「@有数支持」、界面上显示
    popo_open_url: str = "https://open.popo.netease.com/open-apis"
    popo_app_file: str = ""  # 邮件申请到的接口账号（JSON，含 appId、appSecret），只读挂载
    # 消息订阅的 token 和 32 位 aesKey（文件，自己定），配置订阅时交给泡泡，收到推送时验签解密
    popo_channel_event_token_file: str = ""
    popo_channel_event_aes_file: str = ""
    popo_receive_groups: str = "none"  # 收哪些群（群号，逗号分隔）；none 都不收，留空是收到的都要
    popo_p2p_enabled: bool = False
    popo_p2p_allow: str = ""  # 测试期只收、只回这些人的私聊（邮箱，逗号分隔）；留空不限
    popo_send_allow_groups: str = ""  # 测试期只往这些群发；留空不限
    popo_hourly_group_cap: int = 1000
    popo_hourly_p2p_cap: int = 5000

    # ---- 通道监控：各渠道、发送电脑、AI、定时任务出问题时，用上面的泡泡机器人私聊通知接收人（app/monitor.py） ----
    monitor_enabled: bool = True
    monitor_interval_seconds: int = 60  # 多久检查一次
    # 下面三项是默认值，管理员在「团队设置 · 告警」里改了以页面为准
    monitor_after_minutes: int = 5  # 持续多久才报（短暂抖一下不报）
    monitor_repeat_minutes: int = 30  # 没恢复时多久再提醒一次，之后每次间隔加倍
    monitor_repeat_max_minutes: int = 240  # 再提醒的间隔最长多少分钟
    monitor_receivers: str = ""  # 默认接收人（公司邮箱，逗号分隔）
    monitor_probe_minutes: int = 5  # 多久主动查一次售后数字人检索服务
    monitor_popo_quiet_hours: int = 48  # 泡泡渠道工作日无事件提醒阈值
    monitor_wecom_quiet_minutes: int = 45  # 工作日 9:30–18:00 企业微信多久没进新消息算异常；0 不查
    # 工作台对外地址（泡泡卡片上「打开工作台」按钮用，要 https）。留空时取单点登录回调地址的域名
    public_url: str = ""

    # ---- 登录 ----
    login_days: int = 30  # 登录一次保持多少天
    cookie_secure: bool = False  # 部署到 https 后设为 true，Cookie 只走加密连接
    staff_online_seconds: int = 120  # 超过这个时间没打开工作台，视为不在线
    colleague_auto_minutes: int = 5  # 多久自动认一次同事的个人微信（名字带「网易」、在好几家客户群里说过话的）；0 关闭
    waiting_assign_seconds: int = 60  # 多久把还没分出去的会话按分流规则再分一次（如没负责人的群来消息时没人在线）
    # 按产品线（bi=有数/知数，含 BI 运维；ed=数据中台）：工作日这个时间前（北京时间）进来的消息留给负责人等他上线，
    # 不分给先到的同事；过了这个时间负责人还不在，才交给同组在线的人。没写的线不分时间，负责人不在就转。
    # 12-17 泡泡 #60 用户和王松定：BI 9:30 上班、10:00 前留给负责人；数据中台 8:30–10:00 有值班，不分时间。空 = 都不分时间
    routing_owner_until: str = "bi=10:00"
    # 下班时间（工作日这段以外、周末节假日全天）数据中台的那一份：负责人不在线先给旧系统值班排班里当天值班的人
    # （技术支持班给中台组、运维班给中台运维），值班的人也不在线再给同组在线的人，组里都不在线给值班的人。
    # 12-18 泡泡 #74 魏璐璐，用户卡片定。空 = 不看排班
    routing_duty_hours: str = "08:30-18:30"
    duty_roster_email: str = ""  # 用谁的身份读旧系统排班；空 = 工作台第一个登记了邮箱的管理员

    # ---- 公司单点登录（网易 OpenID Connect）----
    # 在 https://login.netease.com/sitemgnt/ 登记站点、开通 OpenID Connect 后得到。三项都填了，登录页才显示「用网易账号登录」，
    # 并且只能用网易账号登录（账号密码登录关掉，见下面 password_login_enabled）
    sso_client_id: str = ""
    sso_client_secret: str = ""
    # 登记时填的回调地址，必须一字不差，如 http://localhost:5173/api/auth/sso/callback。换了访问地址（搬到服务器）要重新登记
    sso_redirect_uri: str = ""
    sso_issuer: str = "https://login.netease.com/connect"
    sso_scope: str = "openid nickname fullname email"  # 工号、部门等要二级部门总监审批，不申请
    # 站点设了「跳过二步确认」时设为 true：退出工作台时一起退出公司登录，不然再点登录会直接进来
    sso_upstream_logout: bool = False
    sso_timeout: float = 10
    # 应急开关：公司登录出故障、大家都进不去时，在 backend.env 加 PASSWORD_LOGIN_ENABLED=true 再重启后台，
    # 登录页会重新出现账号密码；没密码的人在服务器上 `python -m app.set_password 账号` 设临时密码。恢复后删掉这行再重启。
    # 没配单点登录（本机开发、新装）时账号密码登录一直能用，不用开它
    password_login_enabled: bool = False

    # ---- 附件（图片、文件） ----
    attachment_dir: str = "./data/attachments"
    attachment_max_mb: int = 20  # 后台下载客户在群里发的图片、文件的单个上限
    # 同事在工作台上传、要发到群里（或附到工单）的单个文件上限。前面的网页容器 nginx 的 client_max_body_size 要比它大
    upload_max_mb: int = 100
    video_max_mb: int = 100  # 客户群里发的视频下载上限（企业微信视频通常比图片、文件大）

    # ---- 自动发送（电脑端发送程序操作企业微信客户端） ----
    send_agent_token: str = ""  # 发送程序的访问口令，留空表示不启用自动发送
    send_min_interval_seconds: float = 5  # 两次发送之间至少间隔
    send_group_max_per_hour: int = 50  # 每个群每小时最多自动发送条数
    send_queue_timeout_minutes: int = 10  # 排队超过这个时间仍未被领取则取消，避免很久以后才发出过时的回复
    send_result_timeout_minutes: int = 3  # 发送中超过这个时间没回报结果，标记为结果未知
    send_agent_forget_days: int = 7
    send_agent_offline_seconds: int = 60  # 超过这个时间没有心跳视为离线
    # 确定什么都没发出的失败（窗口被挡、没认出标题等），同组又没有别的号能发时，隔一会儿自动再试几次
    send_auto_retries: int = 2
    send_auto_retry_seconds: float = 20  # 第 n 次重试前等 n 倍这么久

    @field_validator("wecom_archive_skip_key_versions", mode="before")
    @classmethod
    def _versions_as_str(cls, v):
        # 允许写成 [1] 或 ["1"]
        return [str(x) for x in v] if isinstance(v, (list, tuple, set)) else v

    @property
    def sso_enabled(self) -> bool:
        return bool(self.sso_client_id and self.sso_client_secret and self.sso_redirect_uri)

    @property
    def password_login(self) -> bool:
        """能不能用工作台账号密码登录：配了单点登录就只留网易账号登录，除非打开了应急开关。"""
        return self.password_login_enabled or not self.sso_enabled

    @property
    def site_url(self) -> str:
        """工作台对外地址（不带末尾斜杠）：PUBLIC_URL，没填时取单点登录回调地址的域名。"""
        if self.public_url.strip():
            return self.public_url.strip().rstrip("/")
        from urllib.parse import urlsplit

        parts = urlsplit(self.sso_redirect_uri.strip())
        return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""

    @property
    def wecom_archive_enabled(self) -> bool:
        return bool(self.wecom_corp_id and self.wecom_archive_secret and self.wecom_archive_private_key_files)


settings = Settings()
