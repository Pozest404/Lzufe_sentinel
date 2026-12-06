# tandem 适配 COSMIC / wlroots 实施说明（优化版 v3.2）

## 0. 重要事实与边界

- 上游 `saharshbaiju/tandem` 的 Linux 端是 Python 守护进程 `linux/tandemd.py` + 后端模块。本补丁按该架构实现，Android APK 不改，wire 协议、二维码/配对/USB 发现、H.264 NAL 缓存、触控转发均走原路径。
- **标准 `wlr-randr` 不能创建显示器输出，只能配置已存在的输出。** 模式 A 只在输出已由合成器/工具创建时可靠。
- **COSMIC 上模式 A 不可能成功**：cosmic-comp 不提供 headless/虚拟输出，也不实现 `wlr-screencopy`（只有 `ext-image-copy-capture`），而 `wf-recorder` 只会 `wlr-screencopy`。因此 COSMIC 实际上只有模式 B，且必须走 COSMIC 自带的 ScreenCast portal。
- COSMIC 的 portal 会弹出它自己的显示器选择框，并且只能**镜像一个已有显示器**，不会新增第二屏。这是协议层面的固有限制，不是 bug。

## 1. 运行模式（按真实可用性）

| 环境 | 推荐后端 | 捕获方式 | 效果 |
|------|----------|----------|------|
| Pop!_OS 22.04（GNOME/Wayland） | `gnome`（自动检测） | Mutter ScreenCast 虚拟显示器 | 真正的第二屏 |
| Pop!_OS 24.04（COSMIC） | `cosmic` + 模式 B | COSMIC ScreenCast portal → PipeWire → GStreamer | 镜像已有显示器 + 手机输入 |
| 其他 wlroots（sway/river 等） | `cosmic` 模式 A | 已存在的 HEADLESS 输出 + `wf-recorder` | 真正的第二屏 |
| 任意 Wayland（已有屏幕共享流） | `cosmic` 模式 B | 捕获已有 PipeWire 节点 | 镜像已有流 |

后端内部模式：

| 模式 | 触发条件 | 捕获方式 | 显示器 | 指针/触控 |
|------|----------|----------|--------|-----------|
| A（wlroots） | 装有 `wlr-randr`、`wf-recorder`，且目标 HEADLESS 输出已存在 | `wf-recorder -o <output>` | 配置已存在的 headless 输出 | uinput 绝对指针 + 触控 |
| B（PipeWire） | 显式 `--pipewire-node`/`--pipewire-prompt`，缺工具，模式 A 失败，或 `--pipewire-portal` | COSMIC portal 或已有节点 → GStreamer | 不改布局（COSMIC 上为镜像） | uinput 指针（映射到现有桌面）+ 触控 |

模式 B 的节点来源优先级：

1. 显式 `--pipewire-node <id>`；
2. `--pipewire-portal`（TUI 默认开启）或没有任何现成节点时：打开 COSMIC portal，弹窗选择显示器；
3. portal 不可用/被取消时，退回枚举已有 PipeWire 视频节点。

## 2. Pop!_OS / Debian 依赖安装

Pop!_OS 24.04 COSMIC（模式 B，推荐）：

```bash
sudo apt install -y xdg-desktop-portal-cosmic python3-gi \
    gstreamer1.0-tools gstreamer1.0-pipewire gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly pipewire-bin
```

Pop!_OS 22.04 GNOME 直接使用 `gnome` 后端，按原项目依赖安装即可（无需 `wlr-randr`/`wf-recorder`）。

wlroots 模式 A（仅当你自己创建了 HEADLESS 输出）：

```bash
sudo apt install -y wlr-randr wf-recorder \
    gstreamer1.0-tools gstreamer1.0-pipewire gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly pipewire-bin libva-utils vainfo
```

触控一次性授权（TUI 提示按 `t` 时自动写 udev/uaccess 规则）；手动等价命令：

```bash
sudo sh -c 'echo "KERNEL==\"uinput\", SUBSYSTEM==\"misc\", TAG+=\"uaccess\", OPTIONS+=\"static_node=uinput\"" > /etc/udev/rules.d/70-tandem-uinput.rules && echo uinput > /etc/modules-load.d/tandem-uinput.conf && modprobe uinput && udevadm control --reload && udevadm trigger --name-match=/dev/uinput && udevadm settle'
```

## 3. 修改文件清单

| 文件 | 变更 |
|------|------|
| `linux/backends/cosmic.py` | 双模式后端；修复 wlr-randr 版本/JSON schema；新增 portal 捕获接入、默认输出选择、位置/缩放修复、协议失败提示 |
| `linux/backends/portal_cast.py` | 新增：COSMIC `org.freedesktop.impl.portal.desktop.cosmic` ScreenCast 同步会话 |
| `linux/backends/__init__.py` | 注册 `cosmic`；移除硬编码桌面白名单；Wayland 未知会话交给 COSMIC 兼容后端继续探测 |
| `linux/libei_input.py` | 新增：libei/libeis 能力探测与诚实降级诊断（不做假注入） |
| `linux/core.py` | 新增 `pipewire_portal` 配置、`--pipewire-portal` 参数、python3-gi 依赖行 |
| `linux/tandemd.py` | 新增 `--pipewire-node`、`--pipewire-prompt`、`--pipewire-portal` |
| `tests/test_cosmic.py` | 新增 39 个用例：输出解析（JSON/文本）、默认输出、位置/缩放、portal 会话、停止语义等 |

应用补丁或替换源码：

```bash
git apply tandem-cosmic.patch
# 或直接用压缩包 linux/ 替换源码树对应文件
```

## 4. 编译 / 运行 / 测试

**测试目录不是 Python 包（无 `__init__.py`），模块名不带 `tests.` 前缀，需用 `PYTHONPATH=linux:tests`。**

```bash
python3 -m py_compile linux/backends/cosmic.py linux/backends/portal_cast.py \
    linux/backends/__init__.py linux/core.py linux/tandemd.py linux/libei_input.py

PYTHONPATH=linux:tests python3 -m unittest -v \
    test_cosmic test_backends_registry test_core_dispatch \
    test_tui_log_and_encoder test_gstreamer test_hyprland_encoders \
    test_keyboard test_pointer
```

Pop!_OS 24.04 COSMIC 手动运行（会弹出显示器选择框，选择要镜像的屏幕）：

```bash
python3 linux/tandemd.py --backend cosmic --pipewire-portal \
    --width 1920 --height 1080 --fps 60
```

使用已有 PipeWire 节点（不弹窗）：

```bash
pw-dump | jq '.. | objects | select(.type? == "PipeWire:Interface:Node") | {id, props: .info.props}'
python3 linux/tandemd.py --backend cosmic --pipewire-node <node-id> --width 1920 --height 1080 --fps 60
```

能力探测：

```bash
python3 -c "import sys; sys.path.insert(0,'linux'); from backends import cosmic; from types import SimpleNamespace as N; a=N(pipewire_node=9); print(cosmic.CosmicBackend(a).capabilities())"
```

## 5. 优化明细

### 第 1 轮 · 真实 bug 修复
- `_outputs()` 原来无条件调用 `wlr-randr --json`：0.2.0（Ubuntu 22.04）/ 0.3.0（24.04）没有 `--json`，永远返回空，模式 A、指针与布局全部失效。现在先试 `--json`，失败自动解析稳定的文本输出。
- 0.4+ 的 JSON schema 不是 `mode`/`x`/`y`，而是 `modes[]` + `position{x,y}`。已按真实 schema 规范化。
- 默认输出 `EXT-1` 是其他后端的名字；现在若未显式指定，会优先选择已启用的 `HEADLESS-*`。
- `apply_live()` 位置按 `valid_scale()` 计算，但传给 `wlr-randr` 的却是未取的原始 scale；已统一。
- `_position_for()` 把布局坐标又除了一次新输出的 scale，导致 right/down 放置内缩；已改为使用各输出自己的逻辑尺寸，且不再重复缩放。
- 模式 A 的 `WxH@fps` 被拒时自动去掉 `@fps` 重试（部分输出/旧版 wlr-randr 只接受 `WxH`）。
- 记录 `wf-recorder` stderr 尾部；若失败原因是 `wlr-screencopy`/协议不支持，错误会明确指出这是 COSMIC 的限制并引导使用 `--pipewire-portal`，而不是误导性的 “no working encoder”。

### 第 2 轮 · COSMIC portal（唯一实际可用的捕获路径）
- 新增 `linux/backends/portal_cast.py`：直接调用 `org.freedesktop.impl.portal.desktop.cosmic` 的 `CreateSession → SelectSources(types=MONITOR, multiple=false, cursor_mode=EMBEDDED) → Start`，返回 PipeWire node；`Start` 会阻塞等待用户选择显示器，因此超时 120s。
- 模式 B 在无现成节点或指定 `--pipewire-portal` 时打开 portal；会话关闭在 `teardown()` 中完成。
- `unavailable_reason()` 区分 pygobject 缺失、D-Bus 不可用、portal 未安装，并支持 D-Bus 激活。

### 第 3 轮 · 测试、文档与结构清理
- 测试覆盖节点解析容错/去重、模式选择、停止语义、指针几何、libei 探测、能力报告。
- 删除死代码；抽取 `_output_box`/`_layout_box` 复用布局计算。

### 第 4 轮 · 本轮回归与真实验证
- 全套 161 个测试通过（其中 `test_cosmic` 39 个）。
- 新增：真实 wlr-randr JSON/文本解析、默认 HEADLESS 选择、scale 修正、fps 回退、portal 会话创建/关闭、协议失败提示等回归测试。
- 文档改为按 Pop!_OS 22.04（GNOME）与 24.04（COSMIC）分别给出可执行方案。

## 6. 风险点与明确限制

1. **COSMIC 不能新增第二屏**：只能镜像已有显示器；这是 cosmic-comp 的能力边界，不是本补丁能绕过的。
2. **COSMIC portal 会弹选择框**：`Start` 需要用户点选显示器；在 TUI 里看起来像“卡住”，实际是在等待选择。
3. `wlr-randr` 能力：标准版不能创建 headless output；若某构建移除 wlr-output-management，模式 A 不可用。
4. 多 PipeWire 节点时需 `--pipewire-node` 指定；portal 失败会退回已有节点。
5. 触控注入：用通用 `/dev/uinput` 虚拟触屏。COSMIC 是否把触屏限制到目标输出取决于其输入规则；libei 路径目前仅做能力探测与诊断，未做真实注入。
6. 明确未实现：不伪装其他合成器；不声称 `wlr-randr` 能创建输出；不做未经真机验证的 COSMIC RemoteDesktop/EI 输入联动。
