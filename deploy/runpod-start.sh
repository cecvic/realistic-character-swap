#!/usr/bin/env bash
# RunPod Pod entrypoint: clone/update this repo onto the persistent
# /workspace volume, install everything there, and start all services.
# Set on a Pod template as the start command, or run manually over SSH:
#   bash deploy/runpod-start.sh
# Useful env: REPO_URL, WORKSPACE, INSTALL_ROOT, WITH_CHARACTER_GEN=1,
# OPENJUTSU_PASSWORD=... (required if you expose the frontend port publicly
# beyond RunPod's authenticated proxy).
set -euo pipefail

WORKSPACE="${WORKSPACE:-/workspace}"
REPO_URL="${REPO_URL:-https://github.com/cecvic/realistic-character-swap.git}"
REPO_DIR="${REPO_DIR:-$WORKSPACE/realistic-character-swap}"
export INSTALL_ROOT="${INSTALL_ROOT:-$WORKSPACE/cs-install}"
export COMFY_DIR="${COMFY_DIR:-$INSTALL_ROOT/ComfyUI}"
export MODELS_DIR="${MODELS_DIR:-$COMFY_DIR/models}"

if [[ -d "$REPO_DIR/.git" ]]; then
  git -C "$REPO_DIR" pull --ff-only || true
else
  git clone --depth 1 "$REPO_URL" "$REPO_DIR"
fi

ARGS=(--start-services)
[[ "${WITH_CHARACTER_GEN:-0}" == "1" ]] && ARGS+=(--with-character-gen)
bash "$REPO_DIR/deploy/bootstrap.sh" "${ARGS[@]}"

sleep 5
echo
echo "[runpod] services started. Logs: $INSTALL_ROOT/logs"
if [[ -n "${RUNPOD_POD_ID:-}" ]]; then
  echo "[runpod] Frontend: https://${RUNPOD_POD_ID}-3000.proxy.runpod.net"
  echo "[runpod] (ComfyUI :8188 and backend :7860 stay internal to the pod.)"
else
  echo "[runpod] Open http://<pod-ip>:3000 or tunnel: ssh -L 3000:127.0.0.1:3000 ..."
fi
