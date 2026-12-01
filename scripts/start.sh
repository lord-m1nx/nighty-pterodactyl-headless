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

# 3. Check Wine version (Nighty Python 3.14 requires Wine >= 11.5 on x86_64)
WINE_BIN="$(command -v wine64 || command -v wine || true)"
if [ -z "$WINE_BIN" ]; then
    echo "[ERROR] Wine not found in container image."
    exit 1
fi

WINE_VER="$("$WINE_BIN" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' | head -n1 || echo "0.0")"
echo "[setup] Detected system Wine: $WINE_VER ($WINE_BIN)"

# If system Wine is older than 11.5 and upstream's static Wine helper is present or already installed, prefer it
if [ -x "$NIGHTY_HOME/wine/bin/wine" ]; then
    WINE_BIN="$NIGHTY_HOME/wine/bin/wine"
    echo "[setup] Using local static Wine: $WINE_BIN"
elif [ -x "$NIGHTY_HOME/wine/bin/wine64" ]; then
    WINE_BIN="$NIGHTY_HOME/wine/bin/wine64"
    echo "[setup] Using local static Wine: $WINE_BIN"
else
    MAJOR="${WINE_VER%%.*}"
    MINOR="${WINE_VER#*.}"
    if [ "${MAJOR:-0}" -lt 11 ] || { [ "${MAJOR:-0}" -eq 11 ] && [ "${MINOR:-0}" -lt 5 ]; }; then
        echo "[WARN] System Wine ($WINE_VER) is older than 11.5; Nighty (Python 3.14) may need Wine 11.5+."
        echo "       If Nighty fails to start, download a Wine 11.5+ WoW64 tarball into $NIGHTY_HOME/wine"
        echo "       or switch the Pterodactyl egg image to a Wine 11.5+ yolks image."
    fi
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
    return '"' + val.replace('\\', '\\\\').replace('"', '\\"') + '"'

with open(env_path, "r", encoding="utf-8") as f:
    lines = f.read().splitlines()

seen = set()
out = []
for line in lines:
    matched = None
    for k in updates:
        if re.match(rf"^#?\s*{re.escape(k)}\s*=", line):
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
    WINEARCH=win64 "$WINE_BIN" wineboot -u >/dev/null 2>&1 || true
    "$WINE_BIN" reg add "HKCU\\Software\\Wine" /v Version /t REG_SZ /d win10 /f >/dev/null 2>&1 || true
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
echo "=========================================================="
echo "  Running 24/7 Headless on port ${BRIDGE_PORT}"
echo "  Open: http://<NODE_IP>:${BRIDGE_PORT}/"
echo "=========================================================="

exec bash "$ROOT/scripts/run.sh" --run
