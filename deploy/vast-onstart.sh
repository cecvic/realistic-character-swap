#!/bin/bash
# Vast.ai onstart script: clone the repo onto the instance root disk and run
# the bootstrap. Failures propagate (set -e) so BOOTSTRAP_DONE in the log
# means the install actually completed. Whole log: /var/log/character-swap-bootstrap.log
set -euo pipefail
exec >>/var/log/character-swap-bootstrap.log 2>&1
set -x
cd /root
if [[ -d /root/realistic-character-swap/.git ]]; then
  git -C /root/realistic-character-swap pull --ff-only || true
else
  git clone --depth 1 https://github.com/cecvic/realistic-character-swap.git /root/realistic-character-swap
fi
cd /root/realistic-character-swap
INSTALL_ROOT=/root/cs-install COMFY_DIR=/root/cs-install/ComfyUI \
  bash deploy/bootstrap.sh --start-services --with-character-gen
echo BOOTSTRAP_DONE
