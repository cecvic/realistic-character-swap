#!/usr/bin/env bash
# One-shot installer for a fresh GPU VM (Ubuntu 22.04+, NVIDIA driver present):
# ComfyUI + swap custom nodes + models + swap backend + OpenJutsu frontend.
#
#   bash deploy/bootstrap.sh [--skip-models] [--with-character-gen]
#                            [--systemd] [--start-services] [--skip-frontend-build]
#
# Environment overrides: INSTALL_ROOT, COMFY_DIR, MODELS_DIR, COMFY_REF,
# COMFY_PORT, BACKEND_PORT, FRONTEND_PORT, BIND_FRONTEND, OPENJUTSU_PASSWORD.
# Re-running is safe: existing clones/pulls and model files are skipped/resumed.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_ROOT="${INSTALL_ROOT:-/opt/character-swap}"
COMFY_DIR="${COMFY_DIR:-$INSTALL_ROOT/ComfyUI}"
MODELS_DIR="${MODELS_DIR:-$COMFY_DIR/models}"
COMFY_REF="${COMFY_REF:-v0.46.0}"
COMFY_PORT="${COMFY_PORT:-8188}"
BACKEND_PORT="${BACKEND_PORT:-7860}"
FRONTEND_PORT="${FRONTEND_PORT:-3000}"
BIND_FRONTEND="${BIND_FRONTEND:-127.0.0.1}"
SKIP_MODELS=0; WITH_CHARACTER_GEN=0; WITH_SYSTEMD=0; START_SERVICES=0; SKIP_FRONTEND_BUILD=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-models) SKIP_MODELS=1 ;;
    --with-character-gen) WITH_CHARACTER_GEN=1 ;;
    --systemd) WITH_SYSTEMD=1 ;;
    --start-services) START_SERVICES=1 ;;
    --skip-frontend-build) SKIP_FRONTEND_BUILD=1 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then SUDO="sudo"; fi
log() { echo "[bootstrap] $*"; }

if command -v nvidia-smi >/dev/null 2>&1; then
  log "GPU: $(nvidia-smi -L | head -1)"
else
  echo "[bootstrap] WARNING: nvidia-smi not found - install the NVIDIA driver first." >&2
fi

if command -v apt-get >/dev/null 2>&1; then
  log "installing OS packages"
  $SUDO apt-get update -y
  $SUDO apt-get install -y git curl ffmpeg aria2 python3 python3-venv python3-pip build-essential libgl1 || true
fi

if ! command -v node >/dev/null 2>&1 || [[ "$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)" -lt 22 ]]; then
  log "installing Node 22"
  curl -fsSL https://deb.nodesource.com/setup_22.x | $SUDO bash -
  for attempt in 1 2 3; do
    $SUDO apt-get install -y nodejs && break || { log "nodejs install attempt $attempt failed, retrying"; sleep 5; }
  done
  command -v node >/dev/null || { echo "[bootstrap] ERROR: Node.js install failed" >&2; exit 1; }
fi

log "ComfyUI ($COMFY_REF) -> $COMFY_DIR"
if [[ -d "$COMFY_DIR/.git" ]]; then
  git -C "$COMFY_DIR" fetch --depth 1 origin tag "$COMFY_REF" || true
  git -C "$COMFY_DIR" checkout "$COMFY_REF" || true
else
  for attempt in 1 2 3; do
    git clone --depth 1 --branch "$COMFY_REF" https://github.com/Comfy-Org/ComfyUI.git "$COMFY_DIR" && break || { rm -rf "$COMFY_DIR"; log "ComfyUI clone attempt $attempt failed, retrying"; sleep 5; }
  done
  [[ -d "$COMFY_DIR/.git" ]] || { echo "[bootstrap] ERROR: ComfyUI clone failed" >&2; exit 1; }
fi
python3 -m venv "$COMFY_DIR/venv"
"$COMFY_DIR/venv/bin/pip" install --retries 10 --timeout 120 -U pip
"$COMFY_DIR/venv/bin/pip" install --retries 10 --timeout 120 -r "$COMFY_DIR/requirements.txt"
"$COMFY_DIR/venv/bin/pip" install --retries 10 --timeout 120 av -r "$REPO_DIR/backend/requirements.txt"

for repo in \
  "https://github.com/D3voz/comfyui-h3-oneclick-swap.git" \
  "https://github.com/Adudeguyman/ComfyUI-Fantastic-MiniMaxH3-PromptBuilder.git"; do
  name="$(basename "$repo" .git)"
  dest="$COMFY_DIR/custom_nodes/$name"
  if [[ -d "$dest/.git" ]]; then
    git -C "$dest" pull --ff-only || true
  else
    for attempt in 1 2 3; do
      git clone --depth 1 "$repo" "$dest" && break || { rm -rf "$dest"; log "clone attempt $attempt failed for $name, retrying"; sleep 5; }
    done
    [[ -d "$dest/.git" ]] || { echo "[bootstrap] ERROR: failed to clone $repo" >&2; exit 1; }
  fi
done

if [[ "$SKIP_MODELS" -eq 0 ]]; then
  log "downloading models -> $MODELS_DIR (see deploy/models.tsv)"
  while IFS=$'\t' read -r file folder url kind; do
    [[ -z "$file" || "$file" == \#* ]] && continue
    if [[ "$kind" == "optional" && "$WITH_CHARACTER_GEN" -eq 0 ]]; then continue; fi
    mkdir -p "$MODELS_DIR/$folder"
    dest="$MODELS_DIR/$folder/$file"
    if [[ -s "$dest" ]]; then
      log "exists, skipping: $folder/$file"
      continue
    fi
    log "downloading $folder/$file"
    # aria2 with 16 connections first: HF CDN throttles single connections hard
    # on some hosts (observed ~1 MB/s curl vs ~260 MB/s aria2 on the same VM).
    if command -v aria2c >/dev/null 2>&1; then
      aria2c -c -x16 -s16 -k1M --file-allocation=none --retry-wait=5 --max-tries=10 \
        --dir="$MODELS_DIR/$folder" --out="$file" "$url"
    else
      curl -fL --retry 20 --retry-all-errors --retry-delay 5 -C - -o "$dest" "$url"
    fi
  done < "$REPO_DIR/deploy/models.tsv"
else
  log "skipping model downloads (--skip-models)"
fi

log "writing frontend .env.local"
{
  echo "SWAP_BACKEND_URL=http://127.0.0.1:${BACKEND_PORT}"
  echo "COMFYUI_URL=http://127.0.0.1:${COMFY_PORT}"
  echo "COMFY_BASE_URL=http://127.0.0.1:8189"
  echo "COMFY_API_KEY="
  echo "OPENJUTSU_PASSWORD=${OPENJUTSU_PASSWORD:-}"
} > "$REPO_DIR/frontend/openjutsu/.env.local"

if [[ "$SKIP_FRONTEND_BUILD" -eq 0 ]]; then
  log "building frontend"
  (cd "$REPO_DIR/frontend/openjutsu" && npm ci && npm run build) || \
  (cd "$REPO_DIR/frontend/openjutsu" && npm ci && npm run build)
fi

mkdir -p "$INSTALL_ROOT/logs"

if [[ "$WITH_SYSTEMD" -eq 1 ]]; then
  log "installing systemd units"
  for unit in comfyui swap-backend openjutsu; do
    sed -e "s|__COMFY_DIR__|$COMFY_DIR|g" \
        -e "s|__REPO_DIR__|$REPO_DIR|g" \
        -e "s|__INSTALL_ROOT__|$INSTALL_ROOT|g" \
        -e "s|__COMFY_PORT__|$COMFY_PORT|g" \
        -e "s|__BACKEND_PORT__|$BACKEND_PORT|g" \
        -e "s|__FRONTEND_PORT__|$FRONTEND_PORT|g" \
        -e "s|__BIND_FRONTEND__|$BIND_FRONTEND|g" \
        "$REPO_DIR/deploy/systemd/$unit.service" \
      | $SUDO tee "/etc/systemd/system/character-swap-$unit.service" >/dev/null
  done
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable --now character-swap-comfyui character-swap-swap-backend character-swap-openjutsu
elif [[ "$START_SERVICES" -eq 1 ]]; then
  log "starting services (logs in $INSTALL_ROOT/logs)"
  nohup "$COMFY_DIR/venv/bin/python" "$COMFY_DIR/main.py" --listen 127.0.0.1 \
    --port "$COMFY_PORT" --max-upload-size 1024 --disable-auto-launch \
    >>"$INSTALL_ROOT/logs/comfyui.log" 2>&1 &
  echo $! >"$INSTALL_ROOT/logs/comfyui.pid"
  SWAP_COMFY_INPUT_DIR="$COMFY_DIR/input" nohup "$COMFY_DIR/venv/bin/python" "$REPO_DIR/backend/app.py" --comfy "http://127.0.0.1:$COMFY_PORT" serve --port "$BACKEND_PORT" \
    >>"$INSTALL_ROOT/logs/swap-backend.log" 2>&1 &
  echo $! >"$INSTALL_ROOT/logs/swap-backend.pid"
  (cd "$REPO_DIR/frontend/openjutsu" && nohup ./node_modules/.bin/next start \
    --hostname "$BIND_FRONTEND" --port "$FRONTEND_PORT" \
    >>"$INSTALL_ROOT/logs/openjutsu.log" 2>&1 & echo $! >"$INSTALL_ROOT/logs/openjutsu.pid")
fi

cat <<SUMMARY

[bootstrap] done.
  ComfyUI:    http://127.0.0.1:${COMFY_PORT}   ($COMFY_DIR)
  Backend:    http://127.0.0.1:${BACKEND_PORT}  ($REPO_DIR/backend/app.py)
  Frontend:   http://${BIND_FRONTEND}:${FRONTEND_PORT}  ($REPO_DIR/frontend/openjutsu)
If the frontend binds beyond loopback, OPENJUTSU_PASSWORD must be set
(re-run with OPENJUTSU_PASSWORD=... or edit frontend/openjutsu/.env.local).
SUMMARY
