#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
sha256sum -c SHA256SUMS
dest=/run/media/root/SSD/workspace/wangrz/sr-sft/envs/swift
mkdir -p "$(dirname "$dest")"
mkdir "$dest"
tar -xzf swift-el7.tar.gz -C "$dest"
unset PYTHONPATH PYTHONHOME LD_LIBRARY_PATH
export PATH="$dest/bin:/usr/bin:/bin" PYTHONNOUSERSITE=1 HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1
export CUDA_VISIBLE_DEVICES="${1:-3}"
"$dest/bin/python" "$dest/bin/conda-unpack"
"$dest/bin/python" check.py --gpu
"$dest/bin/swift" sft --help >/dev/null
echo "PyCharm interpreter: $dest/bin/python"
