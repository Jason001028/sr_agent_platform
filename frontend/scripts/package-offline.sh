#!/usr/bin/env bash
# Offline update: matching dist, backend and training archives.
# Run with build for a fresh UI or training for a standalone training release.
# 用法（在 frontend/ 下，即 npm script）：
#   npm run package:offline          # 用现有 dist（不存在则报错）
#   npm run package:offline -- training  # standalone training
#   npm run package:offline -- build # 先 vite build 再打包
#
# 依赖：tar（GNU tar，Windows git bash / CentOS 都自带；Python 3 标准库生成 ZIP）。
set -euo pipefail
cd "$(dirname "$0")/.."   # 保证从 frontend/ 出发

DO_BUILD="${1:-}"
if [ "$DO_BUILD" = "build" ]; then
  npm run build
fi

REPO_ROOT="$(cd .. && pwd)"
OUT_DIR="${REPO_ROOT}/release"

VERSION="$(git describe --tags --always 2>/dev/null || echo dev)"
STAMP="$(date +%Y%m%d)-$(date +%H%M)"
DIST_PKG="dist-${STAMP}-${VERSION}.tar.gz"
BACK_PKG="backend-${STAMP}-${VERSION}.tar.gz"
if [[ "${2:-}" == isolated ]]; then OUT_DIR="$OUT_DIR/bundle-$STAMP-$VERSION"; fi
TRAIN_PKG="training-${STAMP}-${VERSION}.tar.gz"
if [[ "$DO_BUILD" == training ]]; then OUT_DIR="$OUT_DIR/training-only"; fi
mkdir -p "$OUT_DIR"
OUT_DIR=$(cd "$OUT_DIR" && pwd)
DEPLOY="$REPO_ROOT/release/deploy_v1.3_logo.sh"
[[ -s "$DEPLOY" && -s "$REPO_ROOT/deploy/report.sh" ]] || { echo "Missing deployment/report launcher" >&2; exit 1; }
bash -n "$DEPLOY"
bash -n "$REPO_ROOT/deploy/report.sh"
ZIP_PY=""
for candidate in python python3; do
  if "$candidate" -c 'import sys,zipfile; sys.exit(sys.version_info < (3,6))' 2>/dev/null; then
    ZIP_PY=$candidate
    break
  fi
done
[[ -n "$ZIP_PY" ]] || { echo 'Python 3.6+ required for ZIP' >&2; exit 1; }
TMP=$(mktemp -d "$OUT_DIR/.pack.XXXXXX")
trap 'rm -rf -- "$TMP"' EXIT
(
  cd "$REPO_ROOT"
  files=(training/*.py training/profiles/*.yaml training/benchmarks/repair_v1.jsonl training/tasks/train_v1.jsonl
         weekend_rollout.py weekend_v5.py rescore_weekend.py rescore_v3.py recover_weekend.py
         requirements-report.txt docs/planning/phase3c.md docs/planning/sft-experiments.md docs/planning/offline-sft-compat.md
         deploy/sft/build.sh deploy/sft/install.sh deploy/sft/check.py)
  for module in analytics figures report_assets single_trace verifier rollout unified dataset label_audit finetune gpu_monitor compare_eval encoded_dataset swift_compat doctor; do
    [[ -s "training/$module.py" ]] || { echo "Missing training/$module.py" >&2; exit 1; }
  done
  for f in "${files[@]}"; do
    [[ -f "$f" && ! -L "$f" && -s "$f" ]] || { echo "Missing training file: $f" >&2; exit 1; }
    cp --parents "$f" "$TMP/"
  done
  sed -i 's/\r$//' "$TMP"/deploy/sft/*.sh
  git rev-parse HEAD > "$TMP/COMMIT" 2>/dev/null || echo unknown > "$TMP/COMMIT"
  cd "$TMP"
  sed 's/\r$//' "$REPO_ROOT/deploy/report.sh" > report.sh
  files+=(report.sh)
  touch training/__init__.py
  sha256sum -- COMMIT training/__init__.py "${files[@]}" > SHA256SUMS
  tar -czf "$TRAIN_PKG" SHA256SUMS COMMIT training/__init__.py "${files[@]}"
  sha256sum "$TRAIN_PKG" | cut -d' ' -f1 > training.sha256
)
publish_training() {
  mv "$TMP/$TRAIN_PKG" "$OUT_DIR/$TRAIN_PKG"
  for old in "$OUT_DIR"/training-*.tar.gz; do
    if [[ -f "$old" && "$old" != "$OUT_DIR/$TRAIN_PKG" ]]; then rm -f -- "$old"; fi
  done
  echo "Training: $OUT_DIR/$TRAIN_PKG"
}
# Snapshot the launcher first: the default output directory also holds its source.
sed 's/\r$//' "$DEPLOY" > "$TMP/deploy_v1.3_logo.sh"
delivery_zip() {
  local zip=$1
  shift
  (
    cd "$OUT_DIR"
    "$ZIP_PY" - "$TMP" "$zip" "$@" <<'PYZIP'
from pathlib import Path
import sys, zipfile
stage = Path(sys.argv[1])
target = stage / sys.argv[2]
with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
    for name in sys.argv[3:]:
        bundle.write(name, name, compress_type=zipfile.ZIP_STORED)
    bundle.write(stage / "deploy_v1.3_logo.sh", "deploy_v1.3_logo.sh")
    bundle.write(stage / "docs/planning/phase3c.md", "SOP.md")
    bundle.write(stage / "docs/planning/offline-sft-compat.md", "SFT-SOP.md")
    bundle.write(stage / "requirements-report.txt", "requirements-report.txt")
with zipfile.ZipFile(target) as bundle:
    if bundle.testzip() is not None:
        raise SystemExit("ZIP verification failed")
PYZIP
    if [[ ! "$DEPLOY" -ef "$OUT_DIR/deploy_v1.3_logo.sh" ]]; then
      mv "$TMP/deploy_v1.3_logo.sh" "$OUT_DIR/deploy_v1.3_logo.sh"
    fi
    mv "$TMP/$zip" "$OUT_DIR/$zip"
    echo "Delivery: $OUT_DIR/$zip"
  )
}
if [[ "$DO_BUILD" == training ]]; then
  publish_training
  delivery_zip training-only.zip "$TRAIN_PKG"
  exit 0
fi

# —— 校验原料 ——
[ -d dist ] || { echo "❌ 没有 dist/。先 npm run build，或 npm run package:offline -- build"; exit 1; }
[ -d ../backend/api ] || { echo "❌ 缺 ../backend/api"; exit 1; }
[ -f ../deploy/requirements-api.txt ] || { echo "❌ 缺 ../deploy/requirements-api.txt"; exit 1; }
SR_FILES=(
  SR_code/variants/repair_sr.py
  SR_code/variants/verify_sr_run.py
  SR_code/variants/repair_samples.py
  SR_code/variants/repair_tuning.py
  SR_code/variants/repair_effect_metrics.py
  SR_code/variants/repair_quality.py
  SR_code/variants/experiment_sr.py
  SR_code/variants/code_0817_prod_slurm.py
)
for source in "${SR_FILES[@]}"; do
  [[ -f "../$source" && ! -L "../$source" && -s "../$source" ]] ||
    { echo "❌ 缺少非空 SR 普通文件: $source" >&2; exit 1; }
  (cd .. && sha256sum -- "$source")
done

# —— 组包 ——
# 先 cd 进输出目录、只给**相对**包名：GNU tar 见到归档名里的 `D:` 会按 `host:path`
# 当成远程主机（`Cannot connect to D`），这是 Windows 上必踩的坑。
cd "$OUT_DIR"
tar -czf "$DIST_PKG" -C "${REPO_ROOT}/frontend" dist
# backend 包排除测试、字节码与本地缓存：跑测试用开发机仓库，内网机只跑服务。
# --exclude 匹配成员名，命中目录即整棵子树一起排除；不含 `/` 的模式按**文件名部分**匹配，
# 所以 `__pycache__` / `.pytest_cache` 各层都排得掉（`backend/tests` 要锚到顶层才写全路径）。
tar -czf "$BACK_PKG" -C "$REPO_ROOT" \
  --exclude='__pycache__' --exclude='.pytest_cache' --exclude='backend/tests' --exclude='backend/sr_agent.db*' \
  backend "${SR_FILES[@]}" \
  -C "${REPO_ROOT}/deploy" \
  --transform='s|^requirements-api\.txt$|backend/requirements-api.txt|' requirements-api.txt \
  -C "$TMP" --transform='s|^training[.]sha256$|backend/training.sha256|' training.sha256
publish_training
delivery_zip platform.zip "$DIST_PKG" "$BACK_PKG" "$TRAIN_PKG"

# —— 清掉 release/ 里同族的旧包（只认这三个前缀，无关文件一律不碰）——
shopt -s nullglob
for f in "$OUT_DIR"/dist-*.tar.gz "$OUT_DIR"/backend-*.tar.gz "$OUT_DIR"/sr-agent-platform-*.tar.gz; do
  base="$(basename "$f")"
  if [ "$base" = "$DIST_PKG" ] || [ "$base" = "$BACK_PKG" ]; then continue; fi
  rm -f "$f"
  echo "   清旧包 $base"
done

echo "✅ 离线包（${VERSION}，release/）："
ls -l "$OUT_DIR/$DIST_PKG" "$OUT_DIR/$BACK_PKG" "$OUT_DIR/$TRAIN_PKG" | awk '{printf "   %-46s %8.1f KB\n", $9, $5/1024}'
echo "   部署/更新：把三个包与 release/deploy_v1.3_logo.sh 拷到内网机同一目录，先运行 bash deploy_v1.3_logo.sh --check。"
echo "   API 依赖清单在 backend/requirements-api.txt，可用现有 API Python 执行 check_runtime.py 和 -m pip check 核对环境。"
echo "   确认维护窗口内无活动 SR 作业及外部提交后，运行 CONFIRM_SR_IDLE=1 bash deploy_v1.3_logo.sh。"
