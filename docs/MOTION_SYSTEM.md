# Purify 动效系统与交互架构（v1.2.2）

> 实际技术栈：**Python 3.11 + Tkinter Canvas + Pillow + psutil**（Windows 桌面）。
> 本项目没有引入 Web/React/Motion 运行时；下述 token、调度器与原语均为这套 Tkinter 桌面应用重新实现。

## 1. 目标与边界

- 常驻加速球必须**一碰就有反馈**：鼠标移入当帧出现按压/悬停视觉，点击抬起当帧展开面板。
- 交互**可中断、可重定向**：快速连点、反向拖拽、吸附中途再按下都能从当前状态继续，不锁 UI。
- 常驻态**不做无意义重绘**：静止球没有呼吸定时器，面板隐藏后不参与动效调度。
- 先保证正确与流畅，再谈装饰：没有粒子、闪烁、大面积模糊/阴影。

Tkinter 的限制需要如实说明：

- Tk 没有 GPU 合成器，`Canvas` 帧更新是主线程重绘；因此实现成“少量 canvas item + 预渲染帧 + 合并 tag 操作”，不能宣称等同浏览器 `transform/opacity` 的 GPU 合成。
- 加速球和面板是两个**持久化的无边框透明 Toplevel**，不是同一个原生窗口里的 container transform；面板开合时**不改变窗口尺寸**，只移动窗口位置与调节透明度，避免每帧 `setBounds`。
- 位置/尺寸/透明度是平台窗口属性，单独作为“窗口级动效”处理；不受 compositor-only 红线约束。
- 多显示器、负坐标、DPI、全屏覆盖由 Win32 API 读取；**非 Windows 仅安全降级为逻辑坐标**，不承诺跨平台原生体验（详见 §7 局限）。

## 2. 集中式 Motion System（`purify/motion.py`）

所有时长、缓动、弹簧来自唯一模块；业务层不写 `after(123)`、easing 名称或弹簧参数。

### 2.1 Spatial Tokens — `SPRINGS`

| token | 参数 | 收敛时间（0→1，0.001 阈值） | 使用场景 |
|---|---|---|---|
| `snappy` | k=1600, ζ=1.0, ω=40 rad/s | ~230 ms（视觉 ~100 ms 到位） | 悬停/按压、数字过渡、面板透明度、面板位移 |
| `standard` | k=900, ζ=1.0, ω=30 rad/s | ~310 ms | 面板位置（像素阈值 0.5px / 14px·s⁻¹） |
| `bouncy` | k=600, ζ=0.55 | 轻微过冲（约 13%） | token 保留给少量需要触感的弹出；当前业务未滥用 |

`SpringValue` 用阻尼谐振子的**解析解**推进（临界/欠阻尼/过阻尼三分支），任意 `dt` 数值稳定；`set_target()` 保留当前位置和速度，因此反向/打断是连续的；`snap()` 立即到位、速度归零；`settled` 为位置与速度双阈值。

### 2.2 Effects Tokens — `EFFECTS` 与 `EASINGS`

- `EASINGS["emphasized"] = CubicBezier(0.2, 0, 0, 1)`（纯 Python 牛顿迭代 + 二分兜底）。
- `EASINGS` 还包含 `ease_out / ease_in / ease_in_out / overshoot` 等曲线定义；**业务动效不使用 CSS 的 `ease` / `linear`**，面板/吸附统一挂 `emphasized`，提示淡入用 `ease_out`。
- 弹簧本身无缓动；`linear` 仅作为 `EasingFn` 恒等函数供数值测试/调度器低层使用，不用于界面动效。

| token | 时长 | 缓动 | 用途 |
|---|---|---|---|
| `micro` | 90 ms | ease_out | Tooltip/Toast 淡出、按压高亮 |
| `fast` | 160 ms | emphasized | 小状态淡入 |
| `panel` | 280 ms | emphasized | 面板开合预算（位置由 standard spring，透明度由 snappy spring 驱动） |
| `snap` | 220 ms | emphasized | 拖拽松手后的吸附位移 |
| `stagger` | 36 ms | emphasized（仅作为错峰间隔） | 列表逐项错峰预算 |
| `tooltip` | 120 ms | ease_out | 悬停提示淡入 |
| `toast` | 260 ms | emphasized | 轻提示淡入 |

### 2.3 Timing & Choreography — `TIMING` / `IMMEDIATE_RESPONSE` / `TK_TICKER_FPS`

`TIMING` 为只读 `MappingProxyType`：

| key | 值 | 含义 |
|---|---|---|
| `tooltip_delay` | 550 ms | 悬停意图延迟，避免扫过即弹提示 |
| `tooltip_hold` | 3600 ms | Tooltip 停留后自动淡出 |
| `toast_hold` | 1800 ms | Toast 停留 |
| `confirm` | 3000 ms | “结束所选”两段确认超时，超时即取消 |
| `drag_threshold` | 6 px（按 DPI 换算） | 小于该位移视为点击 |
| `poll_ms` | 120 ms | 主线程收后台结果的节奏 |
| `fullscreen_poll` | 1200 ms | 全屏前台检测节奏 |
| `focus_out_check` | 90 ms | 面板失焦后等待焦点落定的检查延迟 |
| `petal_tick` | 33 ms | 氛围飞雪/落梅的约 30fps 更新间隔（仅面板可见时运行） |

另有：

- `IMMEDIATE_RESPONSE = 0.12`：悬停/按压进入时**同步**应用的最小归一化进度，再交给弹簧从该值连续接管，避免先动后回退。
- `TK_TICKER_FPS = 70`：Windows 上 Tk `after()` 实测受 ~15.6 ms 计时粒度影响，直接预约 17 ms 会落到 ~31 ms（约 32fps）；预约 14 ms 可稳定命中每个 ~15.6 ms tick。实测悬停帧间隔平均 16.4 ms / 最大 18.2 ms（约 61fps），时长仍按真实 `dt` 推进。这是对 Tk 计时器的适配，不是加快动效时长。

### 2.4 调度器 — `MotionScheduler`

- API：`track(spring, on_frame, on_done=None, *, ...)` → `MotionHandle`；`play(effect, on_frame, on_done=None)` → `MotionHandle`；`handle.cancel()` 幂等；`scheduler.active_count` / `ticker_scheduled` 可观测。
- 单 ticker：所有任务共享一个 `root.after`；任务清空自动停表；空闲态不再挂 after。
- 用 `perf_counter` 测真实 `dt` 并夹到 `max_dt=0.1s`，卡顿后不会瞬移；回调异常仅终止该任务，其余任务继续。
- `reduced_motion=True`：下一次 tick 直接到终态（仍在事件循环内，不重入）。
- `detect_preferences()` 读取 Windows “动画效果”、高对比度；`PURIFY_REDUCED_MOTION=1/0` 可强制覆盖。高对比度时切换调色板并使用更粗正文。

## 3. 交互原语（`purify/components/`）

| 原语 | 文件 | 说明 |
|---|---|---|
| `FloatingOrb` | `orb.py` | 预渲染 8 帧推近立绘 + 4 帧玻璃盘淡出；悬停/按压由 `snappy` spring 驱动；数据盘 5 个 item 加公共 tag `orb_overlay`，每帧一次 `move(tag)`、一次 `itemconfigure(tag)`；悬停环仅在可见/按压状态变化时配置；无空闲重绘。缺图时降级深色椭圆 + 浅色文字。 |
| `PressFeedback` | `feedback.py` | 0..1 按压弹簧；按下同步给出即时步进，再交给调度器；可快速连点/取消。 |
| `DragSnapController` | `drag.py` | 抓取点记录、`after_idle` 合并移动、`drag_position` 越界橡皮筋、`VelocityTracker` 最近 ~100 ms 速度、`snap_position` 速度吸附、`snap` 效果动画；吸附中按下立即取消并从当前位置接管；未过阈值算点击。 |
| `MorphingPanel` | `morph.py` | 固定尺寸 Toplevel 的显隐控制：x/y 用 standard spring、opacity 用 snappy spring，目标可随时反转；**收起以透明度收敛为准立即 withdraw**，避免透明窗口残留拦截鼠标；`on_open` 仅在完全展开时触发一次；`hide_now()` 供拖拽/缩放等即时场景。 |
| `AnimatedNumber` | `number.py` | 数值 target 变化经 `snappy` spring 到等宽文本；只在格式化结果变化时回调；可重新定目标保留速度。 |
| `StatusBadge` | `feedback.py` | 圆点 + 文本状态，tone = neutral/accent/success/warning/danger；用于进度、成功、失败、取消反馈。 |
| `Tooltip` / `Toast` | `feedback.py` | 无边框、置顶、`WS_EX_NOACTIVATE`、`-transparentcolor` 圆角气泡；淡入淡出与停留全部来自 token；靠近屏幕边缘自动翻到下方；隐藏后 withdraw。 |
| `MorphingPanel` 面板内容 | `app.py`/`panel.py` | 面板常驻但初始 `withdraw`，内容预构建；点击抬起当帧 deiconify，不等待任何动画；固定摘要宽度、固定按钮宽度、等宽数字保证零布局位移。 |
| `PetalField` | `petals.py` | 古风氛围层：9 枚暖白六出雪花（带暖灰压印投影）+ 2 枚淡梅瓣，约 30fps 缓慢旋转/飘落；均为非交互 Canvas item，创建在行背景/文字之前；`stop()` 立即取消 after。减弱动态效果保留静态飞雪，高对比度不绘制。 |

面板与球的空间连续：面板从“以球心为中心、夹在工作区内”的起点，移动并淡入到球旁边的目标位置；收起反向。它不逐帧改变窗口尺寸，也不重新创建面板控件。

### 3.1 古风视觉系统（v1.2 系列）

- **色板**（`theme._STANDARD`）：宣纸底 `#F7EFE2`、次级底 `#EFE2CF`、墨色文字 `#3A2B23`、墨褐次要文字 `#6F5B4A`、朱砂强调 `#9A3B2A`、深朱砂按压 `#742A1E`、青铜描边 `#C9B28A`、暖金轨道 `#DECBB1`、选中底色 `#EAD7BE`、墨绿成功 `#3F6B4F`、赭金警告 `#8A5A1F`。
- **装裱**：卡片外描边 + `6px` 内层细线 + 四角云纹弧线；标题区「净」字朱砂印 + 楷体“应用看板” + “澄心 · 清尘”题签；控件、进度条、行悬停/选中、Toast/Tooltip 全部改用暖色令牌。
- **字体**：`typography` 在运行时探测本机字体：标题/按钮/印章/球内题字优先 **华文楷体→楷体→STKaiti**，正文优先 **Noto Serif SC→华文中宋→宋体**，路径与辅助说明用雅黑；数字继续用 Consolas 等宽。找不到时安全回退到系统 UI 字体。
- **对比度**：标准色板中 `accent/surface`、`on_accent/accent`、`on_accent/danger`、`danger/surface`、`success/surface`、`warning/surface`、`text_dim/surface`、`text_dim/selected`、`pill_text/pill_bg` 均 ≥ 4.5:1，测试有断言。
- **飞雪与落梅**：为不让装饰干扰操作，雪花/梅瓣只是列表 Canvas 的背景 item：不绑定事件、不拦截鼠标；未选中行背景透明以透出氛围层，悬停/选中行铺暖色高亮盖住该行装饰；面板收起、隐藏、销毁都会立即停止氛围定时器，键盘/滚轮/点击路径完全不变。实测面板打开时氛围更新平均 0.47 ms/帧，悬停单帧平均 0.82 ms。

## 4. 显式交互状态机（`purify/state.py`）

`OrbState`：`idle / hover / pressed / dragging / snapping / expanding / expanded / accelerating / error`。
`OrbStateMachine` 提供 `.state`、`.history`（最近 64 条）、`.subscribe(old, new)`、`.can_transition(new)`、`.set(new)`；`VALID_TRANSITIONS` 记录合法迁移，`set()` 为软校验（极端时序不会让 UI 崩溃）。

当前映射：

- 悬停：`<Enter>` → `hover`；`<Leave>` 且无其它活动 → `idle`。
- 按压/拖拽/吸附：`pressed` → `dragging` → `snapping` → 落位后 `hover`/`idle`。
- 点击展开：`expanding` → 完全展开（`on_open`）→ `expanded`；收起中/收完后回到 `hover`/`idle`。
- 结束进程进行中：`accelerating`；失败：`error`（保留到下一次交互）；成功且面板仍开：`expanded`。
- 清理进行中保持 `accelerating`，按压/拖拽不会写出非法迁移。

快速连点不被状态机锁住：每次事件都照常执行，FSM 只记录当前主状态；视觉动画由可取消 spring 单独接管。

## 5. 性能与工程策略

### 5.1 扫描线程的 GIL 修复（关键）

- 旧实现 `psutil.process_iter([...6 attrs])` 全量扫描实测 **1.3–1.5 s/次**，每 3 s 一次，导致 GIL 被持续抢占；主线程悬停单帧从 ~2 ms 退化到 73–131 ms/帧（hover 单次 >1.2 s 仍未完成），表现为桌面球卡顿/抖动。
- 新实现：先用 `EnumWindows` 取“当前用户有可见窗口”的少量候选 PID，再仅对候选调用 `psutil.Process(pid)` 读取 name/username/exe/memory/create_time。输出字段、四层过滤、按创建时间倒序保持不偏。
- 实测扫描：首次约 9–19 ms（填文件说明缓存），稳定 **~1.8–2.9 ms/次**；3 个应用字段与旧实现一致。异常进程（消失/无权限/僵尸）逐项安全跳过。
- 实测悬停（`start_worker=True`，后台扫描同时运行）：14 帧，帧间隔平均 16.4 ms / 最大 18.2 ms，单帧处理平均 1.77 ms / 最大 3.27 ms；结束后 `active_jobs=0`。

### 5.2 渲染与布局

- 常驻球：没有呼吸定时器；只在悬停/按压/数字变化时调度。静止时 scheduler 停表。
- 面板：常驻隐藏，不重建控件；列表 PID 结构不变时只原地改内存数字和勾选，不整版重画；行文本按像素宽裁切防重叠。
- 不逐帧 resize：用户缩放档位只在 0.75 / 1.0 / 1.25 / 1.5 之间离散切换，一次性重建球（美术按尺寸 LRU 缓存）；跨屏 DPI 改变在拖拽落位后重建一次 UI；极短工作区在展开前一次性收缩面板高度。
- 数字：百分比/内存用等宽字体（Consolas）、右对齐，摘要宽度固定 24 字符、按钮宽度固定，数值变化不挤动其它控件。
- 滚动：列表滚轮只滚动 canvas；面板隐藏或指针不在列表内不吞滚轮。

### 5.3 窗口与系统集成

- 透明无边框置顶、`overrideredirect`、`-transparentcolor` 色彩键透明；透明区域由系统命中测试穿透，非交互气泡加 `WS_EX_NOACTIVATE` 不抢焦点。
- 拖拽：`after_idle` 合并指针样本；窗口坐标用整数 `+x+y` 移动；越界用 `limit*tanh(resistance*d/limit)` 阻尼；松手按最近 ~100 ms 速度决定吸附左/右边缘，近角或垂直高速甩动吸附角落；始终落在所选显示器 `rcWork` 内。
- 多显示器：Win32 `EnumDisplayMonitors` 的 `rcWork`，支持负坐标；屏幕选择按重叠面积/中心/最近距离。
- 任务栏避让：始终使用工作区而非显示器全屏矩形。
- 全屏避让：每 1.2 s 检测前台窗口是否完整覆盖某显示器（忽略自身进程、桌面/任务栏外壳）；覆盖时收起面板、隐藏球，离开全屏后恢复；可在右键菜单关闭该功能。只覆盖工作区的最大化窗口不算全屏。
- 开机自启：HKCU Run 键，仅当前用户；失败会回滚勾选并给出 warning 状态与 Toast。
- 结束进程：两段式确认（3 s 超时自动取消，状态提示“已取消”）；开始时按钮禁用并显示“正在结束…”，完成后 success/warning 状态 + Toast，失败列出前三个名称并提示管理员运行。线程内异常也会回传，不会让按钮永久停在“结束中”。
- 最小化到托盘：右键菜单「最小化到托盘」或面板右上角 ✕ 调用 `purify.tray.TrayIcon`（纯 ctypes，无新依赖）注册通知区圆脸图标，成功后收起面板并 withdraw 球；左键托盘图标唤回、右键托盘菜单可打开或退出。`Esc`、点击面板外、再次点击球只收起看板，球保持常驻。**托盘图标挂在独立创建的隐藏 Win32 顶层窗口上**（不再子类化 Tk 主窗口过程，因此 `withdraw()/deiconify()` 不会让图标失效）；窗口过程只做 Win32 防御处理并把 `restore/quit` 放入 `queue.SimpleQueue`，由 Tk `after` 每 60 ms 轮询执行，避免在 Win32 回调中重入 Tcl/Tk 造成 GIL/消息泵错误。托盘创建/注册失败时不隐藏球并 Toast 提示；最小化期间暂停全屏避让的显隐动作；退出时销毁托盘窗口并注销类。该能力合并自主分支 `45872f6`。

## 6. 无障碍

- `PURIFY_REDUCED_MOTION=1` 或系统关闭动画：悬停/按压/面板显隐/吸附**瞬切**（仍在事件循环 tick 内），无 spring 过冲；提示仍停留可读时长。
- 高对比度：调色板切换为黑/白高对比色，正文字重加粗；缺立绘兜底使用浅色文字。
- 标准配色：关键前景/背景对比度均 ≥ 4.5:1（朱砂 `#9A3B2A`、危险 `#9E2B25`、成功 `#3F6B4F`、警告 `#8A5A1F`、胶囊 `#9A3B2A`、墨色 `#3A2B23` 等，测试有断言）。
- 键盘：面板 `Esc` 关闭，`Ctrl+F` 聚焦搜索；列表 `↑/↓` 移动、`Space` 切换勾选、`PgUp/PgDn` 翻页；搜索框可输入过滤；按钮 `takefocus` + 可见 focus ring。
- 不承诺完整屏幕阅读器可访问性：Tkinter 本身没有 Web ARIA 等价语义层，属已知限制。

## 7. 已知局限

1. **非真正 GPU 合成**：Tk Canvas 重绘在主线程；通过预渲染帧、tag 合并与 70Hz 预约做到本机约 60fps，但极端机器/高负载仍可能掉帧。
2. **不是单窗口 morph**：球与面板是两个持久 Toplevel；面板开合为窗口级位移+透明度，非严格意义的同窗口 Container Transform。
3. **非 Windows 未适配**：`enable_dpi_awareness`、工作区枚举、全屏覆盖、自启注册表均为 Windows 路径；其它平台只能安全降级，透明色键也可能表现为纯色背景。
4. **跨屏 DPI**：已在拖拽落位后按 `GetDpiForWindow` 重建一次 UI；未在真实多台不同 DPI 显示器上做长时间人工验证（单屏 125% 本机实测；多屏/负坐标/吸附为纯逻辑 + Win32 API 单测）。
5. **极小屏**：展开前会把面板高度收进工作区（最小逻辑高度 420px×DPI）；若工作区比该最小高度还小，列表/控件可能被压缩。
6. **中止清理**：结束进程是系统调用序列，没有逐进程进度条；只提供“正在结束…”与最终成功/失败列表，不支持在 OS 调用中途取消已发出的 kill。
7. **当前无“暂停加速”**：Purify 的业务是“结束所选进程”，没有常驻加速/内存注入能力；状态机中的 `accelerating` 对应清理进行中。
8. **exe 无代码签名**：已用 PyInstaller 6.22.3 实际构建 v1.2.2 发布包 `dist/Purify-1.2.2.exe`（33,072,022 字节，SHA-256 `008CC12A68EC0350E03AFD76541CE7D5598923D0D5AB7319AB40D6FC80F0D0F2`），并验证启动、透明置顶窗、立绘资源与后台扫描；未做代码签名，SmartScreen 可能提示。
9. **氛围层的 Tk 限制**：Tk Canvas 没有透明度/发光混合，雪花采用暖白线条 + 暖灰压印投影实现柔和轮廓，而不是模糊光晕；在超高对比度模式下为可读性直接关闭装饰。
10. **托盘自动化的边界**：真实 ctypes 托盘图标创建、独立隐藏窗口回调（PostMessage `WM_APP+1`/`WM_LBUTTONUP` 触发唤回）、连续 12 秒驻留与二次最小化/恢复已在本机子进程冒烟通过；物理鼠标点击通知区像素的完整 GUI 自动化未做。

## 8. 验收对照（本机实测/自动化）

| 验收项 | 实现/证据 | 状态 |
|---|---|---|
| 拖拽 1:1、越界阻尼、速度吸附、反向可中断 | `geometry.py` 81 项单测；`test_ui_regression.test_14` 实测 1:1、左/右吸附、吸附中按下接管；`after_idle` 合并 | 通过 |
| 快速连点不锁 UI、不跳变 | `test_ui_regression.test_03` 开/关/再开/再关后 `active_jobs=0`、`ticker_scheduled=False`、withdrawn | 通过 |
| 悬停即时、~60fps、空闲无重绘 | `<Enter>` 当帧 `presence=0.12`，约 130 ms ≥0.99；本机 14 帧 avg 16.4 ms、单帧 ≤3.27 ms；`test_01` | 通过 |
| 点击当帧展开、不锁 UI | 抬起当帧 `wants_open=True/is_visible=True`，约 270 ms 完全展开；`test_02` | 通过 |
| 缩放档位 | 滚轮/右键菜单 0.75/1.0/1.25/1.5，配置持久化，面板显示尺寸不随用户档位变化；`test_05` | 通过 |
| 全选在“结束所选”左侧 | 同一 footer Frame，125% 下 select x=272 w=74、kill x=356 w=194，间距 10px；`test_06` | 通过 |
| 两个操作确认有取消/进度/成功/失败 | `test_08` 超时取消；`test_09` working→success 与 working→error，均验证文案、按钮态、FSM | 通过（不杀真实进程） |
| 全屏避让 | `foreground_covers_monitor` Win32 单测；`test_10` monkeypatch 验证隐藏/恢复 | 通过（单屏） |
| 多显示器/DPI | 多屏负坐标与吸附单测；`test_12` DPI 重建；`test_15` 短工作区适配 | 逻辑通过；真机多屏未验 |
| 数字零布局抖动 | `AnimatedNumber` + Consolas 等宽 + 固定摘要/按钮宽度；`test_01/05` | 通过 |
| 减弱动态效果 | `test_04` 验证瞬时切换、active_jobs=0；`test_motion` 验证 reduced 调度 | 通过 |
| 高对比度 | `test_11` 调色板/字重；标准配色 ≥4.5 对比度在 `test_13` | 通过 |
| 古风视觉 | 宣纸底 `#F7EFE2`、朱砂印、楷体标题（本机华文楷体）、Noto Serif SC 正文、四角云纹装裱；字体探测失败自动回退 | 通过（本机 125%） |
| 飞雪/落梅不干扰交互 | `test_17`：氛围 item 非交互、先于行创建、开/关正确启停定时器；`test_18`：减弱动态效果静态定格、高对比度不绘制；实测氛围 tick 0.47 ms、悬停单帧 0.82 ms | 通过 |
| 最小化到托盘 / 关闭到托盘 | `test_19`：面板 ✕ 关闭到托盘→withdraw→队列轮询唤回、`Esc` 仅收面板、再次最小化→托盘退出、托盘失败不藏球；真实 ctypes 托盘图标 + 独立隐藏窗口回调 + 12 秒驻留 + 二次恢复烟测通过 | 通过 |
| 全部动效来自 tokens | `test_13` 静态扫描：业务文件无 `after(数字)`、无 sleep、无 transition/backdrop，无真实鼠标 API；`morph.py` 无尺寸动画 | 通过 |
| 资源缺失兜底 | `test_16` 缺立绘时浅色文字可见 | 通过 |
| 打包 | PyInstaller 6.22.3 实际构建 v1.2.2 `dist/Purify-1.2.2.exe`（33,072,022 字节）；冒烟：新进程存活、150×150 置顶窗口位于 (1750,850)，PrintWindow 截取完整球体 7567 种颜色，与源码版一致；PYZ 中确认包含 `purify.tray` | 通过（无签名） |

回归命令：

```powershell
python -m unittest discover -s tests -v
```

业务测试全部在进程内使用 Tk 事件/直接状态调用，不移动真实光标、不结束真实进程、不改注册表。
