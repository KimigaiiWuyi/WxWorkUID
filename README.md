<p align="center">
  <a href="https://github.com/KimigaiiWuyi/WxWorkUID"><img src="ICON.png" width="256" height="256" alt="WxWorkUID"></a>
</p>
<h1 align="center">WxWorkUID 0.0.1</h1>
<h4 align="center">✨早柚核心（gsuid_core）企业微信智能机器人接入与 AI 办公插件✨</h4>
<div align="center">
        <a href="https://docs.sayu-bot.com/" target="_blank">安装文档</a> &nbsp; · &nbsp;
        <a href="#丨快速开始">快速开始</a> &nbsp; · &nbsp;
        <a href="#丨管理指令">管理指令</a> &nbsp; · &nbsp;
        <a href="https://docs.sayu-bot.com/FAQ/" target="_blank">常见问题</a>
</div>

> [!WARNING]
> 本插件为 [早柚核心（gsuid_core）](https://github.com/Genshin-bots/gsuid_core) 专用扩展，并非 NoneBot2 或其他 Bot 框架的独立插件，核心部署请参考[文档](https://docs.sayu-bot.com/)。

## 丨核心功能

- **企业微信机器人无缝接入**
  - 原生对接企业微信智能机器人，支持私聊、群聊与多机器人同时在线。
  - 支持文字、图片、图文、语音、文件、视频、引用回复及卡片点击交互，可选开启流式回复与首次进聊欢迎语。
- **AI 一站式企业微信办公**
  - 基于官方 `wecom-cli` 接入企业微信办公套件，直接对话即可让 AI 协助处理日常事务：
    - **文档协作**：在线文档、智能文档、在线表格、智能表格、PPT、脑图与流程图
    - **待办与日程**：创建/更新/完成待办，管理日程并查询多人共同空闲时段
    - **邮件与微盘**：搜索与收发企业邮件，检索、上传、下载及整理微盘文件
    - **消息与会议**：查看最近会话、发送富媒体消息，并可扩展会议、通讯录等官方能力
- **权限隔离与安全审批**
  - 办公能力仅对核心配置的「主人」开放，外发消息、发邮件及删除/覆写等高风险操作需经主人审批确认。
  - 邮件、待办、日程、微盘等个人隐私内容默认仅限私聊调用，避免群聊信息泄露。
- **可视化控制中心**
  - 内置 WebConsole「企微控制中心」，支持查看机器人在线状态、一键安装与自检 `wecom-cli`、核对授权权限与最近会话，配置修改后自动热更新。

## 丨快速开始

> [!TIP]
> 运行环境需 `Python >= 3.11`；如需使用 AI 办公能力，请同时准备 `Node.js >= 18`。

1. **安装插件**：将本仓库放入 `gsuid_core/gsuid_core/plugins/WxWorkUID` 并启动早柚核心。
2. **填写凭据**：打开 WebConsole → 插件配置 → **WxWorkUID**，填入企业微信智能机器人的 `BotID` 与 `Secret`。
3. **开启办公能力（可选）**：在 WebConsole「企微控制中心」一键安装 `@wecom/cli`（或手动执行 `npm install -g @wecom/cli`），并在企业微信后台勾选需要开放的办公权限。
4. **绑定主人身份**：在早柚核心 `masters` 中填入你的企业微信 `userid`（可在控制中心或发送 `wxwork状态` 查看）。

## 丨管理指令

以下指令仅限主人使用，支持前缀 `wxwork`（别名：`企微`、`企业微信`）：

| 指令 | 说明 |
| --- | --- |
| `wxwork状态` | 查看机器人连接状态、授权信息与 `wecom-cli` 状态 |
| `wxwork重连` | 手动重连企业微信机器人 |
| `wxwork自检` | 检测运行环境与各项办公能力的授权状态 |
| `wxwork推送 <single\|group> <chatid> <内容>` | 主动向指定单聊或群聊发送 Markdown 消息 |
| `wxwork调cli <子命令> [JSON]` | 直接调用任意 `wecom-cli` 子命令进行调试 |

## 丨感谢

- [gsuid_core](https://github.com/Genshin-bots/gsuid_core) - 早柚核心框架
- [企业微信开放平台 & `@wecom/cli`](https://developer.work.weixin.qq.com/) - 智能机器人协议与官方办公 CLI 支持

## 丨其他

+ 如果对本插件有功能建议&Bug报告，欢迎提Issue & Pr，每一条都会详细看过
+ 如果本插件对你有帮助，不要忘了点个Star~
+ 本项目仅供学习使用，请勿用于商业用途
+ [爱发电](https://afdian.com/a/KimigaiiWuyi)
+ [MIT License](LICENSE) ©[@KimigaiiWuyi](https://github.com/KimigaiiWuyi)
