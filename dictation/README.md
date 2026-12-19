# Dictation

本地离线的 Push-to-Talk 语音输入，支持 Linux (CachyOS + Hyprland / Wayland) 和 macOS。按住快捷键说话，松开即打字上屏。Linux 上由 Hyprland 触发，守护进程不读 `/dev/input`，也不写 `/dev/uinput`，用户不需要加入 `input` 组。

## macOS

需要 `uv` 和 Xcode Command Line Tools (`xcode-select --install`)。如果之前在 Terminal 启动过守护进程，先按 `Ctrl+C`，并退出旧版菜单栏程序。然后从仓库根目录安装：

```bash
bash dictation/macos/install.sh
```

安装器会准备 Python 环境并打开 `~/Applications/Dictate.app`。此后直接从 Finder 打开即可，退出应用会停止后台识别。移动仓库或遇到 Python 无法启动时，重新运行安装器。使用自定义模型目录时，安装前设置 `SENSEVOICE_MODEL_DIR`。

如果 PyPI 下载超时，安装 `aria2c` 后运行 `python3 dictation/macos/fetch-wheels.py FILE.whl`，传入报错中的文件名，再重跑安装器。

1. 首次启动时允许使用麦克风。从菜单选择 `Request Accessibility Access`，在「隐私与安全性 → 辅助功能」中允许 Dictate。重新安装后可能需要重新授权。无需「输入监控」。
2. 在「键盘」设置中把单按 `Fn/🌐` 的动作设为「不执行任何操作」。授权后可在菜单重试 `Enable Fn`。如果系统设置已允许 Dictate，但悬停仍提示授权或 `Fn` 不可用，请退出并重开 Dictate，不用重复授权。
3. 按住 `Fn` 说话，松开上屏。检测到 `Fn` 组合键时会丢弃录音，不拦截按键。可在菜单关闭 `Fn`，改用 `Option+Space`；显示 `⌥Space unavailable` 时，检查 Raycast 等应用是否占用。

底部提示条显示录音和识别进度，不抢焦点或显示转写。菜单栏橙点表示录音，蓝点表示处理，红点表示故障；悬停可看详情。焦点变化导致跳过上屏时，只短暂提示，不亮红点。`Restart Recognition` 可重启卡住的后台；`Open Log` 会打开不含转写和剪贴板内容的 `~/Library/Logs/Dictate.log`。

macOS 只使用本地模型，忽略云端 API 密钥，不记录转写。Dictate 上屏前会核对原应用和窗口；应用没暴露窗口时，只核对应用。同一窗口内可以换输入框。系统明确标记为安全的输入框不录音、不上屏；Dictate 不读取输入框内容。剪贴板会暂存听写文字约半秒，剪贴板历史工具可能保留它。需要随登录启动时，在系统「登录项」中添加 Dictate。

安装器打包含 [#1175](https://github.com/PortAudio/portaudio/pull/1175) 修复的 PortAudio，不需要 Homebrew。若要跳过源码下载，把 `DICTATE_PORTAUDIO_SOURCE` 指向包含 `1ca0eeedb678` 的本地 Git 仓库。启动日志会显示实际加载的库。

### Apple Silicon 模型

安装器默认使用 Qwen3-ASR-0.6B（权重约 1.88 GB）。已有模型可把完整目录放到 `~/Library/Application Support/Dictate/models/Qwen3-ASR-0.6B`；安装时会复用完整文件，不齐则下载。识别不联网，也不做润色。可在 `Open Log` 确认 `mode=local Qwen3-ASR (MLX)`。

安装好两个引擎后，从菜单栏的 `Recognition Engine` 切换 Qwen3-ASR 和 SenseVoice。应用会记住选择，只重启识别后台，不用重装。仅想安装 SenseVoice、跳过 Qwen 下载时，可运行 `bash dictation/macos/install.sh --sensevoice`。Intel Mac 使用 SenseVoice。

## Linux

### 快捷键（`hypr/hyprland.lua`）

按下发 `start`，松开发 `stop`。`source` 区分来源，只有启动录音的来源才能停止它。`non_consuming` 让右 Ctrl 仍可正常用作 Ctrl；右 Ctrl 的松开事件需要 `ignore_mods`，否则不触发。

```lua
local dictate = "python3 /mnt/storage/dev/codemancer/dictation/toggle.py"
hl.bind("Control_R", hl.dsp.exec_cmd(dictate .. " start kbd"),  { non_consuming = true })
hl.bind("Control_R", hl.dsp.exec_cmd(dictate .. " stop kbd"),   { non_consuming = true, release = true, ignore_mods = true })
hl.bind("mouse:276", hl.dsp.exec_cmd(dictate .. " start mouse"), { non_consuming = true })  -- BTN_EXTRA
hl.bind("mouse:276", hl.dsp.exec_cmd(dictate .. " stop mouse"),  { non_consuming = true, release = true })
```

### 运行

从仓库根目录运行 `bash dictation/install.sh` 安装并启动 systemd 用户服务。如果仓库不在 `/mnt/storage/dev/codemancer`，先更新 `dictation/dictate.service` 的 `ExecStart` 和上方快捷键示例中的路径。用 `journalctl --user -u dictate -f` 查看日志。`bash dictation/uninstall.sh` 会移除用户服务和 SenseVoice 缓存，保留 Qwen 模型和其他文件。

调试时可运行 `uv run --script dictation/dictate.py`，并用 `python3 dictation/toggle.py` 触发或停止录音。已有用户服务在运行时，先执行 `systemctl --user stop dictate`。

默认本地识别。若要使用云端 ASR，在权限为 `600` 的 `~/.config/dictate/env` 中配置密钥和可选参数，然后重启服务：

```bash
mkdir -p ~/.config/dictate
cat > ~/.config/dictate/env << 'EOF'
DICTATE_API_KEY=gsk_xxxxxxxxxxxx
# 可选覆盖以下项（默认即为 Groq whisper-large-v3-turbo）：
# DICTATE_API_BASE=https://api.groq.com/openai/v1
# DICTATE_API_MODEL=whisper-large-v3-turbo
EOF
chmod 600 ~/.config/dictate/env
systemctl --user restart dictate
```

Linux 也会从 `OPENAI_API_KEY` 或 `GROQ_API_KEY` 读取密钥。云端请求失败会提示错误，不会自动改走本地识别。

### 切换识别引擎

前台运行时，用 `--qwen` 选择本地 Qwen，或用 `--sensevoice` 切回本地 SenseVoice。显式选择本地引擎会忽略云端密钥。先停止已有用户服务，再运行其中一条命令：

```bash
uv run --script dictation/dictate.py --qwen
uv run --script dictation/dictate.py --sensevoice
```

使用 systemd 时，在 `~/.config/dictate/env` 中设置 `DICTATE_ASR=qwen` 或 `DICTATE_ASR=sensevoice`，然后运行 `systemctl --user restart dictate`。不设置时保留原行为：有云端密钥则走云端，否则用 SenseVoice。

Linux 的 Qwen 使用 [sherpa-onnx 的 Qwen3-ASR-0.6B int8 版](https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/pretrained.html)，不能复用 Mac 的 MLX 权重。首次选择会下载约 879 MB，之后复用 `~/.local/share/dictate/models` 下的模型。

Linux 用 `hyprctl` 记住录音开始时的窗口，上屏前再确认。焦点窗口不一致或无法确认时会跳过，不在同一窗口内辨认输入框。如果用户服务提示无法确认窗口，在 Hyprland 的终端执行 `systemctl --user import-environment HYPRLAND_INSTANCE_SIGNATURE`，再重启 `dictate`。

上屏优先用 [Fcitx5 插件](fcitx5-commit/README.md) 提交到光标位置。插件不可用或没有输入焦点时，用 `wl-copy` 和 `wtype` 模拟 `Shift+Insert`，仅在剪贴板仍是听写内容时恢复备份。

## 下载模型

首次使用 SenseVoice 时会下载 int8 模型（约 163 MB）。下载慢时可安装 `aria2`（macOS：`brew install aria2`；Arch Linux：`sudo pacman -S aria2`），再重启以使用并行下载和续传。`curl` 的下载进度不能迁移。

无法访问 GitHub 时，把完整的 [模型包](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2) 放到 `$SENSEVOICE_MODEL_DIR`（默认 `~/.local/share/sensevoice`），不用手动解压。已有的旧版 int8 模型会直接复用。

macOS 和 Linux 的共用状态文案保存在 `dictation/status-text.json`；改动后重启应用或服务即可生效。平台独有的权限提示仍由各平台提供。

运行无麦克风的回归检查：`python3 dictation/test_macos_socket.py`。
