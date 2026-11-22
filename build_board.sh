#!/usr/bin/env bash
# Build the openTPU YPCB-00338 image on this host.
#
# Two host-specific pieces:
#   * the stock XDMA 4.2 in Vivado 2025.1 cannot customize for Kintex-7
#     ("Unrecognized device query 'DeviceData.PS_TYPE'"), so the project is
#     pointed at the patched catalog shared with projects/dma;
#   * python3 must be the project venv so `opentpu.target` can compute the
#     arch hash (otherwise the script falls back to defaults, CFG_HASH 0).
#
# The patch is kept as a file and applied to the pinned submodule only for the
# build; the recorded submodule commit stays pristine.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
up="$here/external/openTPU"
ip_repo="$here/../dma/examples/pcie-xdma/ip_repo"
hook="$up/boards/ypcb-00338/vivado/create_project.tcl"

if [ ! -d "$up/boards/ypcb-00338" ]; then
    echo "missing submodule; run: git submodule update --init --recursive" >&2
    exit 1
fi
if ! grep -q OTPU_XDMA_IP_REPO "$hook"; then
    git -C "$up" apply "$here/patches/0001-xdma-k7-ip-repo.patch"
    echo "applied patches/0001-xdma-k7-ip-repo.patch"
fi

export OTPU_XDMA_IP_REPO="$(cd "$ip_repo" && pwd)"
export PATH="$here/venv/bin:$PATH"

cd "$up"
exec make -C boards/ypcb-00338 bit JOBS="${JOBS:-4}"
