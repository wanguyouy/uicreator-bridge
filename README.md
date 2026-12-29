# uicreator-bridge

非官方的 **Synwit UICreator** MCP 服务（stdio / NDJSON），用于在 Windows 上自动化 UICreator 的界面操作与工程文件编辑：

- **窗口/鼠标/消息级自动化**：查找窗口、截图、点击、拖拽、输入、发送 `WM_COMMAND` / Win32 消息、读取控件树等（20 个工具）
- **`.suiproj` 工程直接编辑**（免鼠标）：读写页面/控件/图片/ID、SVG 转 PNG、按 spec 批量加页面和控件（5 个工具）
- **代码生成与同步**：点击「测试窗体」生成 `ui.bin` 和 `ui_src/`，再把 `appkit` 同步到固件工程的 `src/apps/ui_src/`（2 个工具）
- **操作指南**：`uicreator_workflow_guide` 返回完整流程与踩坑记录（1 个工具）

> 本项目与 Synwit 官方无关，也不包含任何 Synwit 的二进制、字体或素材。详见文末「免责声明」。

## 环境要求

- Windows 10 / 11
- Python 3.10+（在 Python 3.13 上验证）
- 本机已安装 Synwit UICreator（在 **v6.3.0**、150% 缩放、中文界面下验证）
- Microsoft Edge（Windows 自带，用于 `uicreator_svg2png` 的 headless 渲染）

安装依赖：

```bash
pip install -r requirements.txt
```

依赖说明：

| 包 | 用途 |
| --- | --- |
| `pillow` | 截图、SVG 转 PNG 后的缩放 |
| `uiautomation` | UIA 控件树、定位「测试窗体」按钮 |
| `zstandard` | 解压/打包 `.suiproj`（SREZ 容器） |

## 配置

### 环境变量

| 变量 | 是否必需 | 说明 |
| --- | --- | --- |
| `UICREATOR_EXE` | `uicreator_launch` 需要 | `UICreator.exe` 的完整路径。默认值 `C:\Program Files\Synwit\UICreator\UICreator.exe`，若安装位置不同请设置为实际路径 |
| `UICREATOR_SUI_PYTHON` | 可选 | 当运行 MCP 服务的 Python 没装 `zstandard` 时，指定一个装了的 Python 解释器路径，`suiproj_*` 工具会改用子进程调用它 |

### 接入 MCP 客户端

在客户端的 MCP 配置中添加（以 Qoder / Claude Desktop 等常见的 `mcpServers` 格式为例）：

```json
{
  "mcpServers": {
    "uicreator-bridge": {
      "command": "python",
      "args": ["C:\\path\\to\\uicreator-bridge\\server.py"],
      "env": {
        "UICREATOR_EXE": "C:\\Program Files\\Synwit\\UICreator\\UICreator.exe"
      }
    }
  }
}
```

`command` 建议写安装了 `requirements.txt` 依赖的那个 Python 的完整路径。

## 工具一览（28 个）

### 界面自动化

| 工具 | 说明 |
| --- | --- |
| `uicreator_status` | 检查 UICreator 进程与主窗口状态 |
| `uicreator_launch` | 启动 UICreator（已运行则不重复启动） |
| `uicreator_windows` | 列出桌面顶层窗口 |
| `uicreator_tree` | 枚举窗口内的子控件（名称/类名/控件 ID/矩形） |
| `uicreator_screenshot` | 截图保存 PNG（默认只截 UICreator 主窗口） |
| `uicreator_click` | 按屏幕坐标点击鼠标 |
| `uicreator_click_element` | 按名称/类名/控件 ID 查找并点击子控件 |
| `uicreator_type` | 输入文本（默认剪贴板粘贴，支持中文） |
| `uicreator_hotkey` | 发送快捷键（如 `^s`、`^o`、`{ENTER}`） |
| `uicreator_drag` | 按屏幕坐标拖拽鼠标 |
| `uicreator_focus` | 激活 UICreator 主窗口到前台 |
| `uicreator_wait` | 等待若干秒 |
| `uicreator_command` | 直发 `WM_COMMAND` 执行菜单命令（名称或命令 ID） |
| `uicreator_send_message` | 直发 Win32 消息到控件（`WM_SETTEXT` / `WM_GETTEXT` / `BM_CLICK` 等） |
| `uicreator_ui_tree` | 用 UIA 极速读取工程树节点名 |
| `uicreator_command_reference` | 返回已提取的菜单命令 ID、工具栏相对锚点与对话框控件 ID |
| `uicreator_create_screen` | 新建界面并填写名称/描述 |
| `uicreator_add_picture_at` | 在画布坐标添加图像控件 |
| `uicreator_property_row` | 按属性名或行号读写当前选中控件的属性字段 |
| `uicreator_bind_picture` | 通过文件对话框把图片绑定到当前选中的图像控件 |

### `.suiproj` 直接编辑

| 工具 | 说明 |
| --- | --- |
| `uicreator_suiproj_info` | 读取工程：面板尺寸、图片资源、页面/控件 id 与 gb_id、下一个可用 ID |
| `uicreator_svg2png` | SVG 画稿转 PNG（Edge headless 按 dpr 渲染后 LANCZOS 缩放到输出尺寸） |
| `uicreator_suiproj_apply` | 按 spec JSON（`images` + `stages[widgets]`）批量添加资源/页面/控件 |
| `uicreator_suiproj_add_widget` | 给已有页面追加控件（img / label），可 `before` 指定插到某控件前 |
| `uicreator_suiproj_update_widget` | 重建已有页面中的同名控件（保留原 id / gb_id） |

### 代码生成与同步

| 工具 | 说明 |
| --- | --- |
| `uicreator_generate_code` | 点击工具栏「测试窗体」（等价 Ctrl+T）生成 `ui.bin` 与 `ui_src/`，并返回刷新文件与头文件宏 |
| `uicreator_sync_to_firmware` | 备份旧 `appkit` → 用生成的 `appkit` 覆盖 → 只新增目标缺失的根部 `.c`（绝不覆盖已有 `.c`）→ 检查 `.eide/eide.yml` 与 `*.uvprojx` 是否列出新增 `.c` |
| `uicreator_workflow_guide` | 返回 `.suiproj` 编辑 → 代码生成 → 同步固件 的完整步骤与踩坑记录 |

## 典型流程

1. 在 UICreator 中**关闭**要改的 `.suiproj` 工程（否则 UICreator 保存时会覆盖外部修改）。
2. 调用 `uicreator_suiproj_info` 查看现有页面、控件、图片资源和下一个可用 ID。
3. 用 SVG 画背景，`uicreator_svg2png` 转成 PNG。
4. 用 `uicreator_suiproj_apply`（批量）或 `uicreator_suiproj_add_widget` / `uicreator_suiproj_update_widget` 修改工程。
5. 重新打开工程检查渲染，再在 UICreator 中运行 `uicreator_generate_code`（点击「测试窗体」）。
6. 用 `uicreator_sync_to_firmware` 把 `ui_src/appkit` 同步到固件工程；新增的根部 `.c` 需自行加入构建配置（工具会通过 `build_config_missing` 给出缺失项）。
7. 不确定细节时调用 `uicreator_workflow_guide`。

## 注意事项与已知限制

- **仅支持 Windows**：依赖 Win32 API、`ctypes.windll` 和 UIA。
- 工具栏相对锚点（`REL_ANCHORS`）和菜单命令 ID 是在 **UICreator v6.3.0（中文界面、150% 缩放）** 下实测的；其他版本或缩放比例下可能需要重新测量（可先用 `uicreator_command_reference` 查看内置值）。
- 直接编辑 `.suiproj` 前务必先在 UICreator 关闭该工程；工具默认不备份，可传 `backup: true` 生成 `.bak`。
- `uicreator_generate_code` 每次都会把生成目录里 `ui_src/` 根部的 `.c` 重写为空回调桩（这是 UICreator 自身行为），业务代码不要写在这些桩里。
- `uicreator_sync_to_firmware` 只覆盖 `appkit/`，根部 `.c` **只新增不覆盖**；默认把旧 `appkit` 备份到 `server.py` 同级的 `backups/` 目录（已加入 `.gitignore`）。
- `uicreator_screenshot` 未传 `path` 时把截图存到 `server.py` 同级的 `shots/` 目录（已加入 `.gitignore`）。

## 免责声明

- 本项目为非官方项目，与 Synwit（赛元微电子）无任何关联或背书。
- 本仓库不包含 Synwit UICreator 的任何程序、字体、界面素材或文档；使用前需自行安装正版 UICreator。
- 其中的菜单命令 ID、工具栏相对坐标与对话框控件 ID 来自对本机安装的 UICreator 的行为观察与资源分析，仅用于本机自动化互操作。请自行确认你的使用方式符合 UICreator 的许可协议，使用风险自负。

## License

[MIT](LICENSE)
