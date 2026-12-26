# 🐾 豆包喵喵 (CatDB)

**把手机变成电脑的语音输入键盘。** 手机上说话/打字，文字实时出现在电脑当前光标处。

> **v2.3.0 起只提供 Windows 桌面客户端 + 手机浏览器 / PWA，不再提供安卓原生 App。**
> 手机无需安装任何应用：扫二维码或打开桌面端给出的链接即可使用。

## 📦 下载安装

- **最新 GitHub Release（v2.5.7）**：<https://github.com/loeissu/CatDB/releases/latest>
- **v2.5.7（GitHub 已发布）**：<https://github.com/loeissu/CatDB/releases/tag/v2.5.7>
  - 直接下载 Windows 单文件：`CatDB_Windows_v2.5.7.exe`（由 GitHub Actions 在 `windows-latest` 自动跑测试并构建，见 `.github/workflows/build.yml`）。
- **v2.5.7 更新**：在 v2.5.6 基础上让 Windows 原生标题栏跟随 CatDB 自己的深浅色与 4 套配色（Windows 11 与本体同色、Windows 10 回退深色模式），切换即时生效且不被系统主题覆盖；同时修复已保存深色主题启动回填与启动闪白问题。
- **v2.5.6（上一版）**：修复深色模式 Snackbar 提示条发白；v2.6.0 的共享草稿/整段替换功能已按用户要求撤回，未包含在 Release 中。

---

## ✨ 功能

- **实时同步**：WebSocket 局域网传输（`TCP_NODELAY`），手机输入边识别边流式上屏（默认 120ms 合并间隔，首个输入立即发出，停顿/切走立即补齐）；支持中文、换行、emoji；拼音候选期不泄露未确认字母。
- **不占用剪贴板（v2.4.0 起）**：Windows 默认用 `SendInput(KEYEVENTF_UNICODE)` 直接向光标注入文字，不读也不写系统剪贴板，不再出现「同步前先粘出旧剪贴板内容」，也不会破坏图片/文件剪贴板；拼音等输入法候选组合态不会提前发送未确认字母；中文语音听写中间态会边识别边流式同步。
- **Smart Rebase 电脑介入**：在电脑上敲键盘或点鼠标后自动切断上下文，回到手机继续输入时作为新段落发送，不会回退删改你在电脑上改过的内容。
- **不拖慢系统鼠标**（v2.3.1 起）：左键监测用 `GetAsyncKeyState` 轮询，不安装 `WH_MOUSE_LL` 全局低级鼠标钩子；输入回调只投递事件、不做任何阻塞操作。
- **输入历史（v2.5.2 起，v2.5.3 长内容增强）**：手机端底部新增「历史」按钮，清空/发送/自动清空/电脑清屏时先在**手机本地独立保存**当前全文，点「清空」也不丢；条目支持复制与填回输入框。**单条文本不截断**（几万字 AI 提示词完整保存），按总容量预算（30 万字符）+ 100 条兜底在每次保存/加载时自动清理最旧完整记录，最新一条始终保留；手机离线独立保存并联网合并同步到电脑 `input_history.json`（多台手机同步显示）；清空全部历史需两步确认。
- **深色模式提示条（v2.5.6 起）**：手机/桌面底部「已清空 / 撤销」Snackbar 在深色主题下改用深色容器表面（不再使用深色主题下反而发白的 inverse-surface），文字与操作按钮保持清晰对比。
- **触控板 / 快捷键 / 图片**：手机可当无线触控板、发送自定义快捷键、把照片直接粘贴到电脑光标处。
- **桌面常驻**：系统托盘、关闭最小化到托盘、开机自启、深浅色主题、运行日志（唯一分割条拖拽 / 双击复位 / 键盘可调）、防火墙一键放行。
- **原生标题栏同步（v2.5.7 起）**：Windows 10/11 下标题栏不再只跟随系统主题，而是跟随 CatDB 自己的深浅色与 4 套配色（深色标题栏 + 同色标题文字，Windows 11 标题栏与本体 `#101417` 等 seamless 同色；Windows 10 自动回退深色模式；系统主题变化时不被覆盖），同时保留原生拖动/贴边/最大化/最小化能力。
- **Material 3 设计**（v2.5.0 起）：配色由 Google 官方 `material-color-utilities`（HCT `SchemeTonalSpot`）生成，4 套种子色（远山蓝（默认，v2.5.5 起）/ 山茶 / 鸢尾紫 / 青岚绿）× 明暗主题；保留原棕色猫猫吉祥物与原始图标。桌面端采用 M3 Supporting pane（主窗格 + 360dp 辅助窗格，默认窗口 1040×780 自适应、矮窗口整体滚动），手机端采用 Compact 布局 + Modal bottom sheet（48dp 可拖拽吸顶手柄）+ Filled text field / Slider / Switch / FAB / Assist chips，平板/桌面浏览器下自动收束为居中 560dp 窄壳。
- **连接码鉴权**：首次启动自动生成连接码，二维码与地址自带连接码，手机无感连接；未授权设备无法控制键鼠。

## 🚀 使用

1. 双击 `CatDB.exe`（或源码运行 `python server.py`）。
2. 桌面窗口主卡片中出现二维码；也可点地址栏「复制」拿到**完整地址**（含连接码）。
3. 手机与电脑连同一 Wi-Fi，扫码或用手机浏览器打开该地址即可输入。
4. 首次使用若手机打不开网页，点托盘菜单「🛡️ 防火墙放行」（会弹一次 UAC），完成后手机立即可连。

> 手动填地址时请粘贴桌面端复制的**完整地址**。只填 `IP:端口` 会因缺少连接码被拒绝，页面会提示「连接码无效」。

## 🔧 从源码运行 / 打包

```bash
pip install -r requirements.txt
python server.py                      # 桌面 GUI
python server.py --minimized          # 开机静默（预创建隐藏原生窗口 + 托盘；双击桌面图标/托盘「打开面板」唤起原生窗口）
python -m unittest discover -s tests -v    # 跑测试（CI 打包前强制通过）
pyinstaller CatDB.spec --noconfirm    # 或双击 build_portable.bat
```

GitHub Actions 在推送 `v*` tag 时自动跑测试并打包 `CatDB_Windows_<tag>.exe` 到 Release。
版本号统一用 `python tools/bump_version.py <x.y.z>` 更新。

## 🔒 安全说明

- WebSocket 与本地 HTTP 控制接口都需要连接码 / 仅允许本机访问；不再对任意来源开放 CORS。
- 桌面端二维码/连接引导页含连接码，仅本机回环访问；控制 API 额外校验 Host/Origin 并要求 JSON 请求体，防跨站 POST 与 DNS Rebinding。
- 手机端发送的组合键经过白名单校验，且不再允许拉起 `cmd.exe` / `powershell.exe`。
- 防火墙放行规则只覆盖 **专用/域网络** 且端口范围固定为 5000–5010（与服务端口探测范围一致）。
- 连接码保存在 `%APPDATA%/CatDB/config.json`，换码后手机需重新扫码。

## 📁 结构

```
server.py            # 服务端 + 桌面 GUI + 托盘（单文件核心）
www/index.html       # 手机浏览器页面
www/desktop.html     # 桌面窗口页面
CatDB.spec           # 唯一打包配置
tests/               # 标准库 unittest 回归测试
tools/               # 版本号工具
```

`doc/`、`PROJECT_*.md` 与「项目构建任务书」为历史设计文档，其中关于安卓客户端的内容仅作存档。

---
*Created with ❤️ by Claude & Gemini*
