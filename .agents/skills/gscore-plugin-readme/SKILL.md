---
name: gscore-plugin-readme
description: >-
  早柚核心（gsuid_core）插件产品优先风格 README 编写与改写指南（承袭 GenshinUID 视觉排版规范）。
  当用户要求新建、重写、精简或按 GenshinUID / 早柚插件风格优化 README.md 时使用。
---

# GsCore 插件产品优先 README 指南

本技能用于为早柚核心（`gsuid_core`）生态插件编写**视觉统一（GenshinUID 系排版）且产品优先（面向用户与部署者）**的 `README.md`。

## 一、核心原则（产品优先）

1. **受众定位**：默认读者是「想安装和使用该插件的用户或管理员」，而非读源码的贡献者。
2. **篇幅克制**：主体控制在 **60–90 行**，保证 30 秒内读完「它能做什么 → 怎么装 → 怎么用」。
3. **说人话，写价值**：围绕用户场景、核心收益、易用性与安全边界展开；每个条目先讲结果，不讲内部机制。
4. **严格去除工程实现细节**：
   - **禁止出现**：内部类名/函数名/私有模块名（如 `CoreBridge`、`AsyncRWLock`、`_Bot._process`）、底层协议帧名与错误码、并发队列/锁实现、加解密算法细节、脱敏/缓存清理内部策略、代码目录结构、单测说明。
   - 如确需记录架构或二次开发规范，移至 `docs/` 或独立开发文档，不在根 `README.md` 展开。
5. **事实对齐**：版本号、协议、仓库地址、前置依赖、命令前缀与别名必须从项目文件核实，严禁编造或沿用过时内容。

## 二、标准结构与排版规范

按以下顺序组织文档，二级标题统一使用汉字竖线前缀 `## 丨`（Unicode `U+4E28`）：

### 1. 顶部居中头图与导航栏

```markdown
<p align="center">
  <a href="https://github.com/<owner>/<repo>"><img src="ICON.png" width="256" height="256" alt="<PluginName>"></a>
</p>
<h1 align="center"><PluginName> <Version></h1>
<h4 align="center">✨<一句话产品定位与核心卖点>✨</h4>
<div align="center">
        <a href="https://docs.sayu-bot.com/" target="_blank">安装文档</a> &nbsp; · &nbsp;
        <a href="#丨快速开始">快速开始</a> &nbsp; · &nbsp;
        <a href="#丨管理指令">管理指令</a> &nbsp; · &nbsp;
        <a href="https://docs.sayu-bot.com/FAQ/" target="_blank">常见问题</a>
</div>
```

- **Logo**：优先引用仓库根目录真实存在的 `ICON.png`（256×256）；若无图则省略 `<p>`，不放无效占位图。
- **Badge**：仅当仓库实际存在对应 GitHub Actions workflow 时才展示 CI Badge，不虚构徽章。
- **版本号**：与 `pyproject.toml` 和 `<Plugin>/version.py` 严格一致。
- **导航栏**：3–4 项为宜，使用 `&nbsp; · &nbsp;` 分隔；页面内锚点需与下文标题精确匹配（如 `#丨快速开始`、`#丨管理指令`）。

### 2. 框架归属提示块

紧跟导航栏之后，使用 GitHub Alert 语法声明归属早柚核心：

```markdown
> [!WARNING]
> 本插件为 [早柚核心（gsuid_core）](https://github.com/Genshin-bots/gsuid_core) 专用扩展，并非 NoneBot2 或其他 Bot 框架的独立插件，核心部署请参考[文档](https://docs.sayu-bot.com/)。
```

### 3. `## 丨核心功能`

提炼 **3–4 个用户视角模块**，每模块 1–2 句或精简子列表：

- 说清「接入方式 / 解决什么问题 / 支持哪些高频能力 / 安全或可视化体验亮点」。
- 游戏类或视觉类插件可搭配 `<details><summary>功能名 - 命令: xxx</summary>...</details>` 折叠展示实机效果图（仅放已有实图，不写“还没有图”占位）。

### 4. `## 丨快速开始`

- 如有外部运行前提（Python 版本、Node.js、第三方 CLI 或特殊权限），先放一条简洁的 `> [!TIP]`。
- 用 **3–4 个编号步骤**写清最短跑通路径：**安装插件 → 填写核心凭据/配置 → 可选扩展能力 → 权限核对/首次验证**。
- 涉及后台页面操作时直接写清 WebConsole 入口路径（如 `WebConsole → 插件配置 → <PluginName>`）。

### 5. `## 丨常用指令` / `## 丨管理指令`

- 先用一句话标明触发前缀、别名与权限门槛（如「以下指令仅限主人使用，支持前缀 `xxx`（别名：`...`）」）。
- 用简洁 Markdown 表格列出核心高频命令（指令 | 说明），避免塞入生僻调试参数。

### 6. `## 丨感谢`

- 使用 `-` 无序列表致谢早柚核心、上游项目、官方 SDK/CLI、数据/图源或贡献者。

### 7. `## 丨其他`

保留早柚生态统一页脚（使用 `+` 无序列表）：

```markdown
## 丨其他

+ 如果对本插件有功能建议&Bug报告，欢迎提Issue & Pr，每一条都会详细看过
+ 如果本插件对你有帮助，不要忘了点个Star~
+ 本项目仅供学习使用，请勿用于商业用途
+ [爱发电](https://afdian.com/a/KimigaiiWuyi)
+ <License> ©[@<Author>](https://github.com/<Author>)
```

- 协议名称以 `pyproject.toml` 或仓库 `LICENSE` 文件为准；仅当仓库实际存在 `LICENSE` 文件时才加超链接，否则纯文本写明协议（如 `MIT License ©[@KimigaiiWuyi](https://github.com/KimigaiiWuyi)`）。
- 若非 KimigaiiWuyi 维护的仓库，按实际维护者替换作者署名与赞助链接。

## 三、编写工作流

1. **采集项目真实信息**（单轮并行读取）：
   - `pyproject.toml` 与 `<Plugin>/version.py`：确认插件名、版本号、Python 要求、开源协议。
   - 入口 `__init__.py`：确认 `Plugins(name=..., force_prefix=..., alias=...)`。
   - 命令模块与 WebConsole 页面：提取面向用户的真实指令与管理页名称。
   - 根目录文件与 `git remote -v`：确认 `ICON.png`、`LICENSE`、GitHub 仓库 URL 及 CI workflow 是否存在。
2. **提炼产品信息架构**：
   - 将源码级能力翻译成 3–4 条用户收益，删掉所有实现细节。
   - 将部署步骤压缩为 3–4 步可执行的快速开始。
3. **成文并执行自检**。

## 四、交付前自检清单

- [ ] 顶部包含居中 Logo（若存在 `ICON.png`）、居中 `插件名 版本号`、`✨...✨` 标语与 `·` 分隔导航栏。
- [ ] `README.md` 版本号与 `pyproject.toml`、`version.py` 完全一致。
- [ ] 所有二级标题统一以 `## 丨` 开头，页面内锚点与标题一致。
- [ ] 顶部包含 `> [!WARNING]` 早柚核心说明。
- [ ] 正文面向用户，无内部类名、函数名、协议帧名、并发/锁/加解密实现细节。
- [ ] 总行数精炼（通常 60–90 行），无占位图、无死链（特别是 `LICENSE` 与 CI Badge）。
- [ ] 页脚 `## 丨感谢` 与 `## 丨其他` 完整且开源协议与项目配置一致。
