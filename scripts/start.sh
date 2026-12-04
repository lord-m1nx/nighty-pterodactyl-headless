#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export HOME="${HOME:-/home/container}"
export NIGHTY_HOME="${NIGHTY_HOME:-$HOME/.local/share/nighty}"
export WINEPREFIX="${WINEPREFIX:-$NIGHTY_HOME/prefix}"
export WINEUSER="${WINEUSER:-$(whoami)}"
export NIGHTY_DIAG_DIR="${NIGHTY_DIAG_DIR:-$ROOT/diagnostics}"
export NIGHTY_EXE="${NIGHTY_EXE:-$ROOT/Nighty.exe}"
export NIGHTY_STUB="${NIGHTY_STUB:-$ROOT/Nighty_stub.exe}"
export BRIDGE_HOST="0.0.0.0"
export BRIDGE_PORT="${SERVER_PORT:-${BRIDGE_PORT:-8088}}"
export WEBUI_HOST="127.0.0.1"
export WEBUI_PORT="${WEBUI_PORT:-8090}"
export STUB_PORT="${STUB_PORT:-8765}"
export NIGHTY_STUB_PORT="$STUB_PORT"
export QT_QPA_PLATFORM="offscreen"
export QT_OPENGL="software"
export WINEDEBUG="${WINEDEBUG:--all}"
if [ -z "${WINEDLLOVERRIDES:-}" ] || [ "${WINEDLLOVERRIDES:-}" = "mscoree,mshtml=" ]; then
    export WINEDLLOVERRIDES="mscoree=d;mshtml=d;winemenubuilder.exe=d"
fi
export PATH="$HOME/.local/bin:$PATH"

mkdir -p "$NIGHTY_HOME" "$WINEPREFIX" "$NIGHTY_DIAG_DIR"

echo "=========================================================="
echo "  Nighty Headless — Pterodactyl 24/7 Edition"
echo "  Bridge Port : ${BRIDGE_PORT}"
echo "  Wine Prefix : ${WINEPREFIX}"
echo "=========================================================="

# 1. Verify Nighty.exe is uploaded
if [ ! -f "$NIGHTY_EXE" ]; then
    echo "[ERROR] Nighty.exe not found in $ROOT"
    echo "        Upload your licensed Nighty.exe to the server root and restart."
    exit 1
fi

# 2. Ensure uv is available (rootless install into ~/.local/bin)
if ! command -v uv >/dev/null 2>&1; then
    echo "[setup] Installing Astral uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

# 3. Check Wine version (Nighty Python 3.14 + Qt requires Wine >= 11.5 with ICU support on x86_64)
_resolve_static_wine() {
    local wdir="$1"
    if [ -x "$wdir/bin/wine" ]; then
        printf '%s' "$wdir/bin/wine"
    elif [ -x "$wdir/bin/wine64" ]; then
        printf '%s' "$wdir/bin/wine64"
    fi
}

_has_icuuc_dll() {
    local wine_bin="$1" real_bin wine_root
    real_bin="$(readlink -f "$wine_bin" 2>/dev/null || printf '%s' "$wine_bin")"
    wine_root="$(cd "$(dirname "$real_bin")/.." 2>/dev/null && pwd || true)"
    [ -n "$wine_root" ] || return 1
    [ -f "$wine_root/lib/wine/x86_64-windows/icuuc.dll" ] \
        || [ -f "$wine_root/lib64/wine/x86_64-windows/icuuc.dll" ] \
        || [ -f "$wine_root/lib/x86_64-linux-gnu/wine/x86_64-windows/icuuc.dll" ]
}

_install_static_wine() {
    local wdir="$NIGHTY_HOME/wine" ver="${WINE_VERSION:-11.5}"
    local url="https://github.com/Kron4ek/Wine-Builds/releases/download/${ver}/wine-${ver}-amd64-wow64.tar.xz"
    local tgz="$NIGHTY_HOME/.wine-dl.tar.xz"
    local staging
    echo "[setup] Downloading static x86-64 Wine ${ver} (WoW64 + ICU support)..."
    if ! curl -fSL --retry 3 --connect-timeout 20 -o "$tgz" "$url"; then
        echo "[WARN] Failed to download static Wine ${ver}; falling back to system Wine."
        rm -f "$tgz"
        return 1
    fi
    staging="$(mktemp -d "$NIGHTY_HOME/.wine-install.XXXXXX")"
    echo "[setup] Extracting static Wine ${ver}..."
    if command -v xz >/dev/null 2>&1 && tar -xf "$tgz" -C "$staging" --strip-components=1 2>/dev/null; then
        :
    elif python3 - "$tgz" "$staging" <<'PY'
import os, sys, tarfile

archive, dest = sys.argv[1], sys.argv[2]
dest_real = os.path.realpath(dest)
with tarfile.open(archive, "r:xz") as tf:
    for member in tf.getmembers():
        parts = member.name.split("/", 1)
        if len(parts) < 2 or not parts[1]:
            continue
        member.name = parts[1]
        if member.issym() or member.islnk():
            target_path = os.path.realpath(os.path.join(dest_real, member.name))
            if not (target_path == dest_real or target_path.startswith(dest_real + os.sep)):
                raise RuntimeError(f"unsafe link path: {member.name}")
        else:
            out_path = os.path.realpath(os.path.join(dest_real, member.name))
            if not (out_path == dest_real or out_path.startswith(dest_real + os.sep)):
                raise RuntimeError(f"unsafe member path: {member.name}")
        tf.extract(member, dest_real)
PY
    then
        :
    else
        echo "[WARN] Failed to extract static Wine ${ver}; falling back to system Wine."
        rm -rf "$staging" "$tgz"
        return 1
    fi
    rm -f "$tgz"
    if [ ! -f "$staging/lib/wine/x86_64-windows/icuuc.dll" ] && [ ! -f "$staging/lib64/wine/x86_64-windows/icuuc.dll" ]; then
        echo "[WARN] Downloaded Wine ${ver} lacks icuuc.dll; falling back to system Wine."
        rm -rf "$staging"
        return 1
    fi
    if [ -e "$wdir" ]; then
        mv "$wdir" "$wdir.backup.$(date +%s)" 2>/dev/null || rm -rf "$wdir"
    fi
    mv "$staging" "$wdir"
    return 0
}

WINE_BIN="$(command -v wine64 || command -v wine || true)"
STATIC_WINE="$(_resolve_static_wine "$NIGHTY_HOME/wine" || true)"

if [ -n "$STATIC_WINE" ] && _has_icuuc_dll "$STATIC_WINE"; then
    WINE_BIN="$STATIC_WINE"
    echo "[setup] Using local static Wine: $WINE_BIN"
else
    if [ -z "$WINE_BIN" ]; then
        echo "[setup] System Wine not found; attempting static Wine install..."
        if _install_static_wine; then
            WINE_BIN="$(_resolve_static_wine "$NIGHTY_HOME/wine" || true)"
        fi
    else
        WINE_VER="$("$WINE_BIN" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' | head -n1 || echo "0.0")"
        echo "[setup] Detected system Wine: $WINE_VER ($WINE_BIN)"
        MAJOR="${WINE_VER%%.*}"
        MINOR="${WINE_VER#*.}"
        NEED_STATIC=0
        if [ "${MAJOR:-0}" -lt 11 ] || { [ "${MAJOR:-0}" -eq 11 ] && [ "${MINOR:-0}" -lt 5 ]; }; then
            NEED_STATIC=1
            echo "[WARN] System Wine ($WINE_VER) is older than 11.5; Nighty (Python 3.14 + Qt) requires Wine >= 11.5."
        elif ! _has_icuuc_dll "$WINE_BIN"; then
            # Only force-replace if we can inspect the Wine lib dir and icuuc.dll is absent
            REAL_WINE="$(readlink -f "$WINE_BIN" 2>/dev/null || printf '%s' "$WINE_BIN")"
            WINE_ROOT_DIR="$(cd "$(dirname "$REAL_WINE")/.." 2>/dev/null && pwd || true)"
            if [ -n "$WINE_ROOT_DIR" ] && { [ -d "$WINE_ROOT_DIR/lib/wine" ] || [ -d "$WINE_ROOT_DIR/lib64/wine" ]; }; then
                NEED_STATIC=1
                echo "[WARN] System Wine ($WINE_VER) lacks icuuc.dll; Nighty requires Wine >= 11.5 with ICU support."
            fi
        fi
        if [ "$NEED_STATIC" -eq 1 ] && [ "$(uname -m)" = "x86_64" -o "$(uname -m)" = "amd64" ]; then
            if _install_static_wine; then
                NEW_STATIC="$(_resolve_static_wine "$NIGHTY_HOME/wine" || true)"
                if [ -n "$NEW_STATIC" ]; then
                    WINE_BIN="$NEW_STATIC"
                    echo "[setup] Switched to static Wine: $WINE_BIN"
                fi
            fi
        fi
    fi
fi

if [ -z "$WINE_BIN" ]; then
    echo "[ERROR] Wine not found in container image and static Wine fallback failed."
    exit 1
fi
export WINE_BIN

# 4. Sync .env dynamically from Pterodactyl environment variables
if [ ! -f "$ROOT/.env" ] && [ -f "$ROOT/.env.example" ]; then
    cp "$ROOT/.env.example" "$ROOT/.env"
fi
touch "$ROOT/.env"

python3 - "$ROOT/.env" <<'PY'
import os, re, sys

env_path = sys.argv[1]
updates = {
    "NIGHTY_HOME": os.environ.get("NIGHTY_HOME"),
    "WINEPREFIX": os.environ.get("WINEPREFIX"),
    "WINEUSER": os.environ.get("WINEUSER"),
    "WINE_BIN": os.environ.get("WINE_BIN"),
    "NIGHTY_EXE": os.environ.get("NIGHTY_EXE"),
    "NIGHTY_STUB": os.environ.get("NIGHTY_STUB"),
    "NIGHTY_DIAG_DIR": os.environ.get("NIGHTY_DIAG_DIR"),
    "BRIDGE_HOST": os.environ.get("BRIDGE_HOST"),
    "BRIDGE_PORT": os.environ.get("BRIDGE_PORT"),
    "WEBUI_HOST": os.environ.get("WEBUI_HOST"),
    "WEBUI_PORT": os.environ.get("WEBUI_PORT"),
    "STUB_PORT": os.environ.get("STUB_PORT"),
    "WEBUI_USERNAME": os.environ.get("WEBUI_USERNAME"),
    "WEBUI_PASSWORD": os.environ.get("WEBUI_PASSWORD"),
}
updates = {k: v for k, v in updates.items() if v}

def fmt(val):
    if "'" not in val:
        return f"'{val}'"
    if '"' not in val:
        return f'"{val}"'
    return val

with open(env_path, "r", encoding="utf-8") as f:
    lines = f.read().splitlines()

seen = set()
out = []
for line in lines:
    matched = None
    for k in updates:
        if re.match(rf"^\s*{re.escape(k)}\s*=", line) or re.match(rf"^#\s*{re.escape(k)}\s*=\s*$", line):
            matched = k
            break
    if matched:
        if matched not in seen:
            out.append(f"{matched}={fmt(updates[matched])}")
            seen.add(matched)
    else:
        out.append(line)

for k, v in updates.items():
    if k not in seen:
        out.append(f"{k}={fmt(v)}")

tmp = env_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write("\n".join(out) + "\n")
os.replace(tmp, env_path)
PY

# 5. Ensure Wine prefix is initialized as Windows 10 and AppData dir exists
if [ ! -f "$WINEPREFIX/system.reg" ]; then
    echo "[setup] Initializing Windows 10 Wine prefix..."
    env -u DISPLAY WINEARCH=win64 WINEDLLOVERRIDES="$WINEDLLOVERRIDES" "$WINE_BIN" wineboot -u >/dev/null 2>&1 || true
    env -u DISPLAY WINEDLLOVERRIDES="$WINEDLLOVERRIDES" "$WINE_BIN" reg add "HKCU\\Software\\Wine" /v Version /t REG_SZ /d win10 /f >/dev/null 2>&1 || true
    _WS_BIN="${WINE_BIN%64}server"
    [ -x "$_WS_BIN" ] && "$_WS_BIN" -k >/dev/null 2>&1 || true
fi
mkdir -p "$WINEPREFIX/drive_c/users/$WINEUSER/AppData/Roaming/Nighty Selfbot"

# 6. Auto-detect embedded Python version in Nighty.exe and repack if needed
PY_VER="$(python3 - "$NIGHTY_EXE" <<'PY'
import re, struct, sys
data = open(sys.argv[1], "rb").read()
ci = data.rfind(b"MEI\014\013\012\013\016")
if ci < 0:
    print("3.14")
    raise SystemExit(0)
_, _, _, _, pyvers = struct.unpack("!8sIIII", data[ci:ci+24])
pylib = data[ci+24:ci+88].split(b"\x00", 1)[0].decode("ascii", "ignore")
m = re.search(r"python(\d)(\d+)", pylib, re.I)
if m:
    print(f"{m.group(1)}.{m.group(2)}")
elif pyvers >= 100:
    print(f"{pyvers // 100}.{pyvers % 100}")
elif pyvers >= 30:
    print(f"{pyvers // 10}.{pyvers % 10}")
else:
    print("3.14")
PY
)"

STAMP_FILE="$NIGHTY_HOME/.repack.sha256"
CUR_STAMP="$(sha256sum "$NIGHTY_EXE" "$ROOT/scripts/repack.py" | sha256sum | awk '{print $1}')"
OLD_STAMP="$(cat "$STAMP_FILE" 2>/dev/null || true)"

if [ ! -f "$NIGHTY_STUB" ] || [ "$CUR_STAMP" != "$OLD_STAMP" ]; then
    echo "[setup] Repacking Nighty.exe with Python ${PY_VER} via uv..."
    uv python install "$PY_VER"
    uv run --no-project --python "$PY_VER" "$ROOT/scripts/repack.py" "$NIGHTY_EXE" "$NIGHTY_STUB"
    echo "$CUR_STAMP" > "$STAMP_FILE"
else
    echo "[setup] Nighty_stub.exe is up to date (Python ${PY_VER})."
fi

# 7. Launch upstream's orchestrator in foreground (--run)
RESOLVED_URL="$(python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import backend_detector as bd; print(bd.resolve_web_access()['url'])" "$ROOT/scripts" 2>/dev/null || printf 'http://<NODE_IP>:%s/' "$BRIDGE_PORT")"
echo "=========================================================="
echo "  Running 24/7 Headless on port ${BRIDGE_PORT}"
echo "  Open: ${RESOLVED_URL}"
echo "=========================================================="

exec bash "$ROOT/scripts/run.sh" --run
