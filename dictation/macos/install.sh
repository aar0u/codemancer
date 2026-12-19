#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname -s) != Darwin ]]; then
    echo 'Run this installer on macOS.' >&2
    exit 1
fi
uv_path=$(command -v uv) || { echo 'Install uv before running this installer.' >&2; exit 1; }
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
daemon_script="$(dirname "$script_dir")/dictate.py"
installed_app="$HOME/Applications/Dictate.app"
support_dir="$HOME/Library/Application Support/Dictate"
venv="$support_dir/venv"
python="$venv/bin/python"
model_dir=${SENSEVOICE_MODEL_DIR:-}
if [[ -n "$model_dir" && "$model_dir" != /* ]]; then
    model_dir="$PWD/$model_dir"
fi

if (( $# > 1 )) || [[ $# == 1 && ${1:-} != --sensevoice ]]; then
    echo 'Usage: bash dictation/macos/install.sh [--sensevoice]' >&2
    exit 1
fi
arch=$(uname -m)
use_qwen=false
if [[ "$arch" == arm64 && $# == 0 ]]; then
    use_qwen=true
fi

# Install dependencies in the shell so they use its proxy and Python settings, not Finder's.
mkdir -p "$support_dir"
if ! "$python" -I -c 'import sys' >/dev/null 2>&1; then
    venv_args=(venv --python '>=3.10' --python-preference system)
    if [[ -f "$venv/pyvenv.cfg" && ! -L "$venv" ]]; then
        venv_args+=(--clear)
    fi
    UV_PYTHON_INSTALL_DIR="$support_dir/python" "$uv_path" "${venv_args[@]}" "$venv"
fi
pip_args=(pip install --python "$python" --requirements "$daemon_script")
if [[ "$use_qwen" == true ]]; then
    pip_args+=(mlx-qwen3-asr==0.4.4)
fi
wheelhouse="$HOME/Library/Caches/Dictate/wheels"
if [[ -d "$wheelhouse" ]]; then
    pip_args+=(--find-links "$wheelhouse")
fi
"$uv_path" "${pip_args[@]}"
if [[ "$use_qwen" == true ]]; then
    "$python" "$(dirname "$daemon_script")/qwen_model.py"
fi

# PortAudio 19.7.0 deadlocks in CoreAudio when stopping a recording (#1175).
portaudio_revision=1ca0eeedb678c3cca80f3306c474d69a7a4b5278
portaudio_cache="$HOME/Library/Caches/Dictate/portaudio/$portaudio_revision-$arch"
portaudio_lib="$portaudio_cache/libportaudio.dylib"
stage=$(mktemp -d "${TMPDIR:-/tmp}/dictate-build.XXXXXXXX")
cache_stage=
trap 'rm -rf "$stage"; if [[ -n "$cache_stage" ]]; then rm -rf "$cache_stage"; fi' EXIT

if [[ ! -f "$portaudio_lib" ]]; then
    source_repo=${DICTATE_PORTAUDIO_SOURCE:-}
    if [[ -z "$source_repo" ]]; then
        source_repo="${HOMEBREW_CACHE:-$HOME/Library/Caches/Homebrew}/portaudio--git"
        if ! GIT_ALLOW_PROTOCOL= git -C "$source_repo" cat-file -e "$portaudio_revision^{commit}" 2>/dev/null; then
            echo '==> Fetching the pinned PortAudio source'
            source_repo="$stage/portaudio-git"
            git init -q "$source_repo"
            GIT_TERMINAL_PROMPT=0 git -C "$source_repo" -c http.lowSpeedLimit=1024 -c http.lowSpeedTime=30 \
                fetch --depth=1 https://github.com/PortAudio/portaudio.git "$portaudio_revision"
        fi
    fi

    echo '==> Building PortAudio with the CoreAudio deadlock fix'
    source_dir="$stage/portaudio"
    mkdir -p "$source_dir" "$portaudio_cache"
    if ! GIT_ALLOW_PROTOCOL= git -C "$source_repo" archive "$portaudio_revision" | tar -xf - -C "$source_dir"; then
        echo "Could not extract PortAudio $portaudio_revision from $source_repo." >&2
        exit 1
    fi
    (
        cd "$source_dir"
        ./configure --disable-cxx --disable-static --enable-mac-universal=no
        make lib/libportaudio.la
    )
    cache_stage=$(mktemp -d "$portaudio_cache/build.XXXXXXXX")
    cp -L "$source_dir/lib/.libs/libportaudio.dylib" "$cache_stage/libportaudio.dylib"
    xcrun install_name_tool -id @rpath/libportaudio.dylib "$cache_stage/libportaudio.dylib"
    mv -f "$cache_stage/libportaudio.dylib" "$portaudio_lib"
fi

app="$stage/Dictate.app"
plist="$app/Contents/Info.plist"
resources="$app/Contents/Resources"
iconset="$stage/Dictate.iconset"
frameworks="$app/Contents/Frameworks"
mkdir -p "$app/Contents/MacOS" "$resources" "$iconset" "$frameworks"
cp "$portaudio_lib" "$frameworks/libportaudio.dylib"
cp "$script_dir/Info.plist" "$plist"
plutil -insert DictatePython -string "$python" "$plist"
plutil -insert DictateScript -string "$daemon_script" "$plist"
if [[ -n "$model_dir" ]]; then
    plutil -insert DictateModelDir -string "$model_dir" "$plist"
fi
if [[ "$use_qwen" == true ]]; then
    plutil -insert DictateHasQwen -bool true "$plist"
fi

icon_png="$script_dir/Dictate.png"
for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$icon_png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
    retina=$((size * 2))
    sips -z "$retina" "$retina" "$icon_png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$iconset" -o "$resources/Dictate.icns"
xcrun swiftc -swift-version 5 "$script_dir/Dictate.swift" -o "$app/Contents/MacOS/Dictate"
codesign --force --sign - "$frameworks/libportaudio.dylib"
codesign --force --sign - "$app"
mkdir -p "$(dirname "$installed_app")"
ditto "$app" "$installed_app"
open "$installed_app"
