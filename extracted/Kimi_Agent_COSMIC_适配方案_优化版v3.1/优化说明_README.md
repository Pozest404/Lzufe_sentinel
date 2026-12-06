# COSMIC 适配方案 · 优化版 v3.2

在 v3.1 基础上做了**第四轮真机事实修正**，重点解决“看起来能跑、实际在 COSMIC 上必然失败”的问题。

## 结论先说

- **Pop!_OS 22.04 是 GNOME/Wayland：直接用 `gnome` 后端即可，不需要本补丁的 COSMIC 路径。**
- **Pop!_OS 24.04 是 COSMIC：只能“镜像一个已有显示器 + 手机输入”，无法新增第二屏。** 这是 cosmic-comp 的能力边界：不提供 headless/虚拟输出，也不支持 `wlr-screencopy`。
- 本补丁在 COSMIC 上使用它自己的 ScreenCast portal（会弹出显示器选择框）来获得 PipeWire 流，这是唯一实际可用的捕获路径。

## 第四轮修复的真实 bug

1. `wlr-randr --json` 在 0.2.0（22.04）/ 0.3.0（24.04）不存在 → 原代码永远返回空，模式 A/指针/布局全部失效。现在自动回退解析稳定文本输出。
2. 0.4+ 的 JSON schema 不是 `mode`/`x`/`y`，而是 `modes[]` + `position{x,y}`。已按真实 schema 规范化。
3. 默认输出 `EXT-1` 对 COSMIC 无意义；现在优先选择已启用的 `HEADLESS-*`。
4. `apply_live()` 用 `valid_scale()` 算位置却把原始 scale 传给 `wlr-randr`；已统一。
5. `_position_for()` 把布局坐标又除一次新 scale，right/down 放置内缩；已修复。
6. 模式 A 的 `WxH@fps` 被拒时自动去掉 `@fps` 重试。
7. `wf-recorder` 因 `wlr-screencopy` 不支持而失败时，不再报误导性的 “no working encoder”，而是明确指出 COSMIC 限制并引导 `--pipewire-portal`。

## 新增

- `linux/backends/portal_cast.py`：COSMIC `org.freedesktop.impl.portal.desktop.cosmic` ScreenCast 同步会话（CreateSession → SelectSources → Start），返回 PipeWire node；`Start` 会阻塞等待用户选屏，超时 120s。
- `--pipewire-portal`：TUI 默认开启；在 COSMIC 上优先弹 portal 选择框。
- 模式 B 指针/触控沿用 uinput；portal 会话在 `teardown()` 关闭。

## 基线状态

- 优化前（v3.1）：145 个测试通过。
- 现在：**162 个测试全部通过**（test_cosmic 40 个）。
- patch 从纯净上游 `git apply` 验证通过；在应用后的干净工作树中全套测试通过。

## 文件清单

| 文件 | 用途 |
|------|------|
| `tandem-cosmic.patch` | 完整补丁（纯净上游 → 优化后源码，可直接 `git apply`） |
| `tandem-cosmic实施说明.md` | Pop!_OS 22.04 / 24.04 分别可执行的方案与限制 |
| `tandem-cosmic源码.tar.gz` | 优化后的完整源码 |
| `tandem-src/` | 优化后的源码目录 |
| `优化说明_README.md` | 本文件 |

## 验证方式

```bash
cd tandem-src
python3 -m py_compile linux/backends/cosmic.py linux/backends/portal_cast.py \
    linux/backends/__init__.py linux/core.py linux/tandemd.py linux/libei_input.py
PYTHONPATH=linux:tests python3 -m unittest -v \
    test_cosmic test_backends_registry test_core_dispatch \
    test_tui_log_and_encoder test_gstreamer test_hyprland_encoders \
    test_keyboard test_pointer
```

## 手动运行

```bash
# Pop!_OS 24.04 COSMIC：会弹出显示器选择框
python3 linux/tandemd.py --backend cosmic --pipewire-portal \
    --width 1920 --height 1080 --fps 60

# 使用已有 PipeWire 节点（不弹窗）
python3 linux/tandemd.py --backend cosmic --pipewire-node <node-id>
```
