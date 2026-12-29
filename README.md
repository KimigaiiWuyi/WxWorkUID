# WxWorkUID

适用于早柚核心（`gsuid_core`）的企业微信智能机器人适配器与 `wecom-cli` 全量办公能力插件。

## 核心能力

### 1. 企业微信智能机器人长连接适配器（文档 101833–101839 / 101903）

- **主进程 / 独立子进程双模运行**：`CoreBridge` 通过标准早柚 WS 路由 `/ws/{route_bot_id}` 二进制帧通信，无宿主内部耦合，完整通过 Core 隔离预检（`COMPATIBLE`），可在 WebConsole 一键切换主进程或独立进程运行。
- **成员昵称与群名自动补全**：自动融合 `userid_alias_map` 手动映射、`wecom-cli identity whoami` 授权人姓名与 `message aibot sessions list` 最近会话名称缓存，入站自动填充 `sender["nickname"]` 与 `sender["group_name"]`，并在 WebConsole 展示 `owner_userid` 及最近发言人列表便于核对 `masters`。
- **完整协议周期**：支持 `aibot_subscribe` 鉴权、30 秒 `ping` 心跳、指数退避重连、`disconnected_event` 顶号检测。
- **全类型入站转换**：支持文本、图片、图文混排、语音转文本、文件、视频与六类引用消息；自动执行 AES-256-CBC 多媒体解密与 `msgid` 排重，支持智能助理（`ai_assistant`）多条拆分回调聚合。
- **全形态出站下发**：24 小时内优先走 `aibot_respond_msg`（支持流式 `stream` / `markdown` / `template_card` / 媒体），超期或主动任务自动走 `aibot_send_msg`；兼容 `base64://`、`link://`、`file://` 三态图片与三步分片上传临时素材（`init → chunk → finish`），自动切分超 20480 字节 Markdown，正确处理 `log_*`、`echo` 回执与群管控制包短路。
- **事件回调**：支持 `enter_chat` 欢迎语回复、`template_card_event` 按钮点击入站转发、`feedback_event` 日志记录。

### 2. `wecom-cli` 全量办公能力适配（文档 101750 / 101849）

- **按机器人隔离凭据**：为每个机器人维护独立 `WECOM_CLI_CONFIG_DIR`（位于 `data/WxWorkUID/cli_profiles/`），自动使用 `BotID` / `Secret` 非交互初始化。
- **覆盖全部已授权办公能力与动态扩展命令**：
  - **用户信息**（`identity`）：`whoami`
  - **消息**（`message` / `chat`）：最近会话列表与 Markdown/图片/文件/语音/视频发送
  - **邮件**（`mail`）：搜索、详情读取、发送/回复/转发及日程会议邮件
  - **文档全系**（`doc` / `sheet` / `smartsheet` / `smartpage` / `slide`）：在线文档/脑图/流程图、65+ 在线表格命令、27 个智能表格命令、11 个智能文档命令、8 个 PPT 命令
  - **待办**（`todo`）：列表、详情、创建、更新、完成、删除
  - **日程**（`calendar`）：列表、搜索、详情、创建、更新、取消、多人共同空闲查询
  - **微盘**（`disk`）：最近文件、搜索、元信息、上传、下载、重命名、新建文件夹
  - **素材**（`media`）：本地文件上传获取 `media_id` 与按 `media_id` 下载
  - **会议 / 通讯录**（`meeting` / `contact`）及任意新增服务：通过 `wecom_cli_schema` 与 `wecom_cli_invoke` 全量覆盖。
- **AI 集成与安全权限边界**：
  - 注册 16 个 `@ai_tools`（全量启用 `background=True, background_grace=5.0`、`visible_when=visible_to_master_operator` 与 `check_high_risk_operator`，只认 `core_config["masters"]`）、`wxwork_agent`（`master_only=True`）与 `wxwork-workspace` 运行时 Skill。
  - 外发消息（`wecom_message_send`）、外发邮件（`wecom_mail_send`）及高风险写/删/改权与通用命令（`wecom_cli_invoke`）接入核心审批中心（`approval="master"`），并支持 `ai_require_approval_for_all_writes` 零信任全写审批开关。
  - 私密个人域（邮件/待办/日程/微盘/会话/身份）默认禁止在多人群聊执行（`ai_allow_private_domains_in_group=False`）并开启 `skip_persist=True`，防止群聊旁观者泄露与工具输出持久化污染。
- **运行时防泄露与磁盘清理**：
  - 本地文件上传/导入与出站 `file://` 强制执行敏感路径守卫（阻断 `config.json` / `cli_profiles` / `.env` / `.db` / `.key` / `.pem` 等敏感路径），可选 `cli_upload_allowed_dirs` 进一步收紧白名单目录；出站外链阻断云元数据内网 SSRF 地址。
  - `CoreBridge` 日志与属性自动脱敏 `WS_TOKEN`，`wecom-cli` 结果与异常自动脱敏 `--secret`，`downloads/` 与 `media_cache/` 按 `media_cache_ttl_hours`（默认 24 小时）后台自动清理。

### 3. 全链路并发与排队机制（零主进程阻塞）

- **`wecom-cli` 并发与按资源排队**：只读查询与跨资源写操作并发执行（默认并发上限 `cli_max_concurrency=8`，超限 FIFO 排队）；同一文档/表格/会话/日程/待办/文件的写操作通过 `KeyedSerialQueue` 严格 FIFO 串行防版本冲突；凭据初始化、`853004` 令牌刷新与缓存清理持 `AsyncRWLock` 写锁独占并按 generation 合并（多路同时过期仅刷新一次后全部重放）；并发下载自动隔离每请求子目录防文件锁冲突。
- **长连接与收发管线全异步**：入站回调在独立后台任务中分发，不同会话并发下载解密（默认 `io_max_concurrency=16`）、同一会话严格 FIFO 保序；出站 `__call__` 立即非阻塞入队绝不卡住核心 `_Bot._process`；大文件临时素材分片经线程池编码并多路并发上传；所有加解密、图片转码、大 JSON 编解码与文件操作均经 `asyncio.to_thread` 卸载。

## 安装与配置

1. 将本目录放置于 `gsuid_core/gsuid_core/plugins/WxWorkUID`。
2. 安装企业微信官方 CLI（Node.js >= 18）：

```bash
npm install -g @wecom/cli
```

3. 启动早柚核心，在 WebConsole → 插件配置 → **WxWorkUID** 中填入智能机器人的 `BotID` 与 `Secret`。
4. 在企业微信机器人管理后台勾选所需「可使用权限」（消息、邮件、文档、待办、日程、微盘等）。

## 管理指令（主人 `pm=0`）

| 指令 | 说明 |
| --- | --- |
| `wxwork状态` | 查看当前机器人长连接与 `wecom-cli` 状态 |
| `wxwork重连` | 手动断开并重连企业微信长连接 |
| `wxwork自检` | 运行 `wecom-cli doctor`、身份检查与全量能力授权探测 |
| `wxwork调cli <子命令> [JSON]` | 直接调用任意 `wecom-cli` 子命令 |
| `wxwork推送 <single\|group> <chatid> <内容>` | 经长连接主动推送 Markdown 消息 |
