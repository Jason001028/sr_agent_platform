#!/usr/bin/env bash
# sr_agent_platform offline release: CentOS 7 + systemd + nginx
# Usage: ./deploy_v1.3_logo.sh [--check|--training-only|--check-training]
# In the maintenance window, pause submissions and verify SR is idle,
# then use CONFIRM_SR_IDLE=1 ./deploy_v1.3_logo.sh.
# CLEAN_STALE_SR_BATCHES=1 previews stale review batches in --check
# and pauses them via the running API before a deploy.
set -Eeuo pipefail
umask 027

APP=${APP:-/run/media/root/SSD/workspace/wangrz/sr-agent-platform}
ARCHIVE_DIR=${ARCHIVE_DIR:-$PWD}
SERVICE=${SERVICE:-sr-api}
API_PY=${API_PY:-/opt/sr-venv/bin/python}
API_HEALTH_URL=${API_HEALTH_URL:-http://127.0.0.1:8000/openapi.json}
FRONTEND_URL=${FRONTEND_URL:-}      # Optional same-origin nginx URL, e.g. http://server/
LOGO_SOURCE=${LOGO_SOURCE:-}        # Optional trusted local logo.png if both archive and old dist lack one
DB_PATH=${DB_PATH:-/DiskArray/tmp/wangrz/sr_agent_db/sr_agent.db}
DB_BACKUP=${DB_BACKUP:-1}
RELOAD_NGINX=${RELOAD_NGINX:-0}      # Static dist replacement needs no nginx reload.
CONFIRM_SR_IDLE=${CONFIRM_SR_IDLE:-0}
CLEAN_STALE_SR_BATCHES=${CLEAN_STALE_SR_BATCHES:-0} # 1: pause stale review batches through the API.
MODE=${1:-deploy}

say()  { printf '[%s] %s\n' "$1" "$2"; }
fail() { say ERROR "$*" >&2; exit 1; }

STAGE='' BACKUP='' STOPPING=0 CHANGING=0 SR_CHANGING=0
SR_PATH=SR_code/variants
SR_NAMES=(repair_sr.py verify_sr_run.py repair_samples.py repair_tuning.py repair_effect_metrics.py repair_quality.py experiment_sr.py code_0817_prod_slurm.py)
SR_TARGETS=() SR_TEMPS=() SR_BEFORE=()
STARTED_AT=$(date '+%Y-%m-%d %H:%M:%S')

sha() {
  local result
  result=$(sha256sum < "$1") || return
  printf '%s\n' "${result%% *}"
}

ready() {
  local n=${1:-20} i
  for ((i=0; i<n; i++)); do
    if systemctl is-active --quiet "$SERVICE" &&
       curl --noproxy '*' -fsS --max-time 2 -o /dev/null "$API_HEALTH_URL" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# Training is activated last, after all application checks. No model is loaded.
stage_training() {
  local packages=("$ARCHIVE_DIR"/training-*.tar.gz)
  (("${#packages[@]}" == 1)) || fail 'Expected exactly one training-*.tar.gz'
  if [[ -n "${1:-}" ]]; then
    [[ "$(sha "${packages[0]}")" == "$(cat "$1")" ]] || fail 'Training/backend package mismatch'
  fi
  [[ ! -L "$APP/training-runtime" ]] || fail 'Refusing symlinked training-runtime'
  if [[ -e "$APP/training-runtime" ]]; then
    [[ -f "$APP/training-runtime/SHA256SUMS" ]] || fail 'Unmanaged training-runtime directory'
  fi
  "$API_PY" - "${packages[0]}" "$STAGE/training-runtime" <<'PYTRAIN'
import hashlib, re, sys, tarfile
from pathlib import Path
dest = Path(sys.argv[2])
dest.mkdir()
required = {'COMMIT','training/__init__.py','weekend_v5.py','weekend_rollout.py',
            'rescore_v3.py','rescore_weekend.py','recover_weekend.py','requirements-report.txt',
            'training/tasks/train_v1.jsonl','training/benchmarks/repair_v1.jsonl'}
required.update('training/'+n+'.py' for n in ('analytics','figures','report_assets','verifier',
    'rollout','unified','dataset','label_audit','finetune','gpu_monitor','compare_eval'))
hashes = {}
with tarfile.open(sys.argv[1], 'r:gz') as archive:
    for item in archive:
        name = item.name
        if not item.isfile() or not re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:[.][A-Za-z0-9]+)?', name):
            raise SystemExit('Unsafe training archive member: '+name)
        path = dest/name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = archive.extractfile(item).read()
        if name.endswith('.py'):
            compile(data, name, 'exec')
        with path.open('xb') as out:
            out.write(data)
        if name != 'SHA256SUMS':
            hashes[name] = hashlib.sha256(data).hexdigest()
expected = {line[66:]:line[:64] for line in (dest/'SHA256SUMS').read_text().splitlines()}
# Pre-3D archives have no single-run chart imports or report launcher.
if 'report.sh' in hashes or any(b'from .single_trace import' in (dest/name).read_bytes()
                                for name in ('training/figures.py', 'training/report_assets.py')
                                if name in hashes):
    required.add('training/single_trace.py')
if 'report.sh' in hashes:
    required.add('docs/planning/phase3c.md')
if 'training/encoded_dataset.py' in hashes or b'training.swift_compat' in (dest/'training/finetune.py').read_bytes():
    required.update({'training/encoded_dataset.py', 'training/swift_compat.py', 'training/doctor.py',
                     'training/profiles/lora_4b_10k.yaml', 'docs/planning/offline-sft-compat.md'})
if hashes != expected or not required <= hashes.keys():
    raise SystemExit('Training checksum mismatch or missing entry point')
print('Training verified:',len(hashes),'files, source HEAD:',(dest/'COMMIT').read_text().strip())
PYTRAIN
  if [[ -f "$STAGE/training-runtime/report.sh" ]]; then
    bash -n "$STAGE/training-runtime/report.sh"
    say INFO "Report environment check after deployment: bash $APP/training-runtime/report.sh --check"
  fi
}

activate_training() {
  local target="$APP/training-runtime" previous
  [[ -d "$STAGE/training-runtime" ]] || return 0
  previous=$(mktemp -d "$APP/.training-backup.XXXXXX")
  if [[ -d "$target" ]]; then
    mv -T -- "$target" "$previous/training-runtime"
    say INFO "Previous training code: $previous/training-runtime"
  fi
  if ! mv -T -- "$STAGE/training-runtime" "$target"; then
    if [[ -d "$previous/training-runtime" ]]; then mv -T -- "$previous/training-runtime" "$target"; fi
    fail 'Training activation failed'
  fi
}

on_exit() {
  local status=$? part i temp restored=1
  trap - EXIT
  trap '' INT TERM
  if ((status != 0)); then
    say FAIL "Deployment stopped (exit=$status)." >&2
    if ((STOPPING)); then
      if ((CHANGING)); then
        say WARN 'Restoring previous dist/backend and SR scripts. SQLite requires separate recovery.' >&2
        if ! systemctl stop "$SERVICE"; then
          say ALERT "Could not stop $SERVICE for rollback. Backup: $BACKUP" >&2
          exit "$status"
        fi
        if ((SR_CHANGING)); then
          for i in "${!SR_TARGETS[@]}"; do
            if [[ "${SR_BEFORE[i]}" == absent ]]; then
              rm -f -- "${SR_TARGETS[i]}" || restored=0
            elif cp -a -- "$BACKUP/sr-$i/${SR_NAMES[i]}" "${SR_TEMPS[i]}" &&
                 mv -fT -- "${SR_TEMPS[i]}" "${SR_TARGETS[i]}" &&
                 [[ "$(sha "${SR_TARGETS[i]}")" == "${SR_BEFORE[i]}" ]]; then
              say OK "Restored ${SR_TARGETS[i]} (SHA256 ${SR_BEFORE[i]})"
            else
              restored=0
            fi
          done
        fi
        mkdir -p "$BACKUP/failed-release" || restored=0
        for part in dist backend; do
          if [[ -d "$BACKUP/$part" ]]; then
            if [[ -e "$APP/$part" ]]; then
              mv -T -- "$APP/$part" "$BACKUP/failed-release/$part" || restored=0
            fi
            mv -T -- "$BACKUP/$part" "$APP/$part" || restored=0
          fi
        done
      fi
      if ((restored)) && systemctl start "$SERVICE" && ready 10; then
        say OK 'Previous application code restored and API responding.'
      else
        say ALERT 'Rollback cannot be verified. Investigate sr-api immediately.' >&2
      fi
    fi
    [[ "$MODE" == --*training* ]] || journalctl -u "$SERVICE" --since "$STARTED_AT" -n 80 --no-pager || true
  fi
  for temp in ${SR_TEMPS[@]+"${SR_TEMPS[@]}"}; do rm -f -- "$temp" || true; done
  if [[ -n "$STAGE" && -d "$STAGE" ]]; then rm -rf -- "$STAGE"; fi
  exit "$status"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ "$MODE" == deploy || "$MODE" == --check || "$MODE" == --training-only || "$MODE" == --check-training ]] || fail 'Usage: bash deploy_v1.3_logo.sh [--check|--training-only|--check-training]'
((EUID == 0)) || fail 'Run as root (sudo).'
[[ -d "$APP" && -d "$APP/dist" && -d "$APP/backend" ]] || fail "Missing existing dist/backend in: $APP"
[[ ! -L "$APP/dist" && ! -L "$APP/backend" ]] || fail 'Existing dist/backend must be real directories (not symlinks).'
[[ -x "$API_PY" ]] || fail "API Python not found: $API_PY"
for cmd in flock mktemp mv sha256sum; do
  command -v "$cmd" >/dev/null || fail "Command not found: $cmd"
done
exec 9>/var/lock/sr-agent-platform.deploy.lock
flock -n 9 || fail 'Another deploy.sh instance is already running.'

shopt -s nullglob
if [[ "$MODE" == --training-only || "$MODE" == --check-training ]]; then
  STAGE=$(mktemp -d "$APP/.deploy-stage.XXXXXX")
  stage_training
  if [[ "$MODE" == --training-only ]]; then activate_training; fi
  say OK "$MODE complete. No service restart or training job."
  exit 0
fi
for cmd in tar curl systemctl nginx journalctl install; do
  command -v "$cmd" >/dev/null || fail "Command not found: $cmd"
done
dist_files=("$ARCHIVE_DIR"/dist-*.tar.gz)
backend_files=("$ARCHIVE_DIR"/backend-*.tar.gz)
((${#dist_files[@]} == 1)) || fail "Expected exactly 1 dist-*.tar.gz; found ${#dist_files[@]} in $ARCHIVE_DIR"
((${#backend_files[@]} == 1)) || fail "Expected exactly 1 backend-*.tar.gz; found ${#backend_files[@]} in $ARCHIVE_DIR"
DIST_TAR=${dist_files[0]}
BACKEND_TAR=${backend_files[0]}

say INFO "FastAPI interpreter: $($API_PY --version 2>&1)"
"$API_PY" -c 'import sys; assert sys.version_info >= (3, 9), "FastAPI runtime requires Python >= 3.9"' || fail 'Unsupported API Python.'
# The above checks the real API interpreter, NOT SR_PYTHON (separate Python 3.6).
say INFO "Archives: $(basename "$DIST_TAR") + $(basename "$BACKEND_TAR")"

# Reject archive path traversal, symlinks, hardlinks and device nodes.
SR_HASHES=$("$API_PY" - "$DIST_TAR" dist "$BACKEND_TAR" backend "${SR_NAMES[@]}" <<'PY'
import hashlib
import sys
import tarfile

expected = tuple('SR_code/variants/' + name for name in sys.argv[5:])
hashes = {}
for path, root in ((sys.argv[1], sys.argv[2]), (sys.argv[3], sys.argv[4])):
    file_count = 0
    with tarfile.open(path, 'r:gz') as src:
        for item in src:
            name = item.name
            while name.startswith('./'):
                name = name[2:]
            parts = name.rstrip('/').split('/')
            allowed_roots = {root}
            if root == 'backend' and parts[0] == 'SR_code':
                if name not in expected or not item.isfile() or not item.size or name in hashes:
                    raise SystemExit('Invalid or duplicate SR archive file: ' + item.name)
                hashes[name] = hashlib.sha256(src.extractfile(item).read()).hexdigest()
                continue
            if (not name or name.startswith('/') or not parts or
                parts[0] not in allowed_roots or
                any(p in ('', '.', '..') for p in parts) or
                not (item.isfile() or item.isdir())):
                raise SystemExit('Invalid/unsafe archive entry: %r in %s' % (item.name, path))
            if item.isfile():
                file_count += 1
    if file_count == 0:
        raise SystemExit('Archive contains no regular files: ' + path)
if set(hashes) != set(expected):
    raise SystemExit('Missing SR archive files: ' + ', '.join(set(expected) - set(hashes)))
sys.stdout.buffer.write(''.join(hashes[name] + '\n' for name in expected).encode('ascii'))
PY
)
mapfile -t SR_HASH <<< "$SR_HASHES"

say INFO 'Validating nginx configuration ...'
nginx -t
systemctl is-active --quiet nginx || fail 'nginx is not active.'

# Stage inside APP: directory renames remain on the same filesystem.
STAGE=$(mktemp -d "$APP/.deploy-stage.XXXXXX")
say INFO 'Unpacking dist/backend into isolated staging directory ...'
tar --no-same-owner --no-same-permissions -xzf "$DIST_TAR" -C "$STAGE"
tar --no-same-owner --no-same-permissions -xzf "$BACKEND_TAR" -C "$STAGE"
if [[ -f "$STAGE/backend/training.sha256" ]]; then
  stage_training "$STAGE/backend/training.sha256"
else
  say WARN 'Legacy backend package: training unchanged.'
fi
for i in "${!SR_NAMES[@]}"; do
  source="$STAGE/$SR_PATH/${SR_NAMES[i]}"
  [[ -s "$source" && -f "$source" && ! -L "$source" && "$(sha "$source")" == "${SR_HASH[i]}" ]] ||
    fail "Staged SR file invalid or SHA256 mismatch: $source"
done
[[ -f "$STAGE/dist/index.html" ]] || fail 'dist/index.html not found in the frontend archive.'
[[ -f "$STAGE/backend/api/app.py" ]] || fail 'backend/api/app.py not found in the backend archive.'

# The header expects the fixed URL /logo.png, which nginx serves from dist/logo.png.
# Prefer a new packaged asset; otherwise carry the previous logo forward.
LOGO_ORIGIN='archive'
if [[ -L "$STAGE/dist/logo.png" ]]; then
  fail 'Refusing symlinked stage dist/logo.png.'
fi
if [[ ! -s "$STAGE/dist/logo.png" ]]; then
  if [[ -n "$LOGO_SOURCE" && -f "$LOGO_SOURCE" && -s "$LOGO_SOURCE" && ! -L "$LOGO_SOURCE" ]]; then
    install -m 0644 -- "$LOGO_SOURCE" "$STAGE/dist/logo.png"
    LOGO_ORIGIN='LOGO_SOURCE'
  elif [[ -f "$APP/dist/logo.png" && -s "$APP/dist/logo.png" && ! -L "$APP/dist/logo.png" ]]; then
    install -m 0644 -- "$APP/dist/logo.png" "$STAGE/dist/logo.png"
    LOGO_ORIGIN='previous release'
  else
    fail 'Missing logo.png in new and old dist. Restore a real PNG with LOGO_SOURCE=/absolute/path/logo.png, or package frontend/public/logo.png into dist.'
  fi
fi
# Validate actual PNG signature so a 404 HTML or empty placeholder cannot pass.
"$API_PY" - "$STAGE/dist/logo.png" <<'PYPNG'
import sys
from pathlib import Path
p = Path(sys.argv[1])
with p.open('rb') as f:
    sig = f.read(8)
if sig != bytes.fromhex('89504e470d0a1a0a'):
    raise SystemExit('dist/logo.png is not a valid PNG signature: ' + str(p))
PYPNG
say INFO "Header logo: $LOGO_ORIGIN (dist/logo.png)"

"$API_PY" -m compileall -q "$STAGE/backend" || fail 'Python compileall failed.'
# compileall checks syntax only. The actual app import/startup is checked via HTTP after release switch.
chown -R nginx:nginx "$STAGE/dist" "$STAGE/backend"

# Resolve the configuration actually used by the running API (including
# systemd drop-ins and EnvironmentFile). Repair paths are rooted beside backend;
# the ordinary verifier is resolved from the job's cd into SR_BUNDLE_DIR.
runtime_paths() {
  local pid
  pid=$(systemctl show --property=MainPID "$SERVICE") || return
  "$API_PY" - "$APP" "${pid#MainPID=}" <<'PY'
import os
import sys
from pathlib import Path

app = Path(sys.argv[1]).resolve(strict=True)
pid = int(sys.argv[2])
if pid <= 1:
    raise SystemExit('A running sr-api MainPID is required to verify the deployment paths.')
proc = Path('/proc') / str(pid)
if (proc / 'cwd').resolve(strict=True) != app:
    raise SystemExit('Running sr-api working directory differs from APP.')
env = dict(os.fsdecode(entry).split('=', 1)
           for entry in (proc / 'environ').read_bytes().split(b'\0') if b'=' in entry)
if env.get('SR_EXECUTOR', '').strip().lower() != 'local':
    raise SystemExit('This deployment idle check requires the production local executor.')
bundle = Path(env.get('SR_BUNDLE_DIR') or
              '/DiskArray/ProductionSchedule/exe_CentOS7/SR_bundle/mmsr_bundle/codes')
verifier = Path(env.get('SR_VERIFY_SCRIPT', 'verify_sr_run.py'))
work = Path(env.get('SR_WORK_DIR') or env.get('SR_SLURM_WORK_DIR') or '/tmp/sr_agent_work')
python = Path(env.get('SR_PYTHON', 'python'))
db = app / (env.get('SR_AGENT_DB') or 'sr_agent.db')
if not all(p.is_absolute() for p in (bundle, work, python)):
    raise SystemExit('Set absolute SR_BUNDLE_DIR, SR_WORK_DIR and SR_PYTHON paths in the service.')
bundle = bundle.resolve(strict=True)
verifier = bundle / verifier
if verifier.name != 'verify_sr_run.py' or verifier.parent.resolve() != bundle:
    raise SystemExit('SR_VERIFY_SCRIPT must select verify_sr_run.py directly under SR_BUNDLE_DIR.')
variants = app / 'SR_code/variants'
if variants.resolve() != variants or any(p.is_symlink() for p in (variants, variants.parent)):
    raise SystemExit('Application SR_code/variants must use real directories.')
if not bundle.is_dir() or not work.is_dir() or not os.access(python, os.X_OK):
    raise SystemExit('Invalid live SR_BUNDLE_DIR, work directory or SR_PYTHON.')
for path in (variants, bundle, work.resolve(), python, db.resolve()):
    if '\n' in str(path):
        raise SystemExit('Unexpected newline in SR runtime path.')
    print(path)
PY
}

RUNTIME=$(runtime_paths)
mapfile -t SR_RUNTIME <<< "$RUNTIME"
for name in "${SR_NAMES[@]}"; do
  SR_TARGETS+=("${SR_RUNTIME[0]}/$name")
done
# The bundle can point at the application variants directory on custom setups.
if [[ "${SR_RUNTIME[1]}" != "${SR_RUNTIME[0]}" ]]; then
  SR_TARGETS+=("${SR_RUNTIME[1]}/verify_sr_run.py")
  SR_NAMES+=(verify_sr_run.py)
  SR_HASH+=("${SR_HASH[1]}")
fi

"${SR_RUNTIME[3]}" -I -S - "$STAGE/$SR_PATH" <<'PY'
import runpy
import sys
from pathlib import Path

if sys.version_info[:2] != (3, 6):
    raise SystemExit('Expected production SR_PYTHON 3.6, got ' + sys.version)
variants = Path(sys.argv[1])
for path in variants.glob('*.py'):
    compile(path.read_bytes(), str(path), 'exec')
# Check the entry points without starting SR or requiring GDAL/NumPy in isolated mode.
for name in ('repair_sr.py', 'verify_sr_run.py', 'experiment_sr.py'):
    runpy.run_path(str(variants / name), run_name='sr_deploy_preflight')
print('Production Python 3.6 compiled the SR modules and loaded all three entry points.')
PY

for i in "${!SR_TARGETS[@]}"; do
  target=${SR_TARGETS[i]}
  [[ ! -L "$target" && ( ! -e "$target" || -f "$target" ) ]] ||
    fail "SR target must be a regular file or absent: $target"
  SR_BEFORE[i]=absent
  if [[ -f "$target" ]]; then SR_BEFORE[i]=$(sha "$target"); fi
  say INFO "$BACKEND_TAR:$SR_PATH/${SR_NAMES[i]} -> $target | before ${SR_BEFORE[i]} | staged ${SR_HASH[i]}"
done

check_sr_idle() {
  "$API_PY" - "${SR_RUNTIME[2]}" "${SR_RUNTIME[4]}" "${1:-}" "${2:-strict}" \
    "$API_HEALTH_URL" "${SR_TARGETS[@]}" <<'PY'
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

state = Path(sys.argv[1]) / '.local_jobs.json'
try:
    queue = json.loads(state.read_text(encoding='utf-8'))
except FileNotFoundError:
    queue = {'version': 1, 'jobs': []}
if queue['version'] != 1 or not isinstance(queue['jobs'], list):
    raise SystemExit('Unrecognized local SR queue: ' + str(state))
for job in queue['jobs']:
    if job['state'] not in ('exited', 'cancelled'):
        raise SystemExit('Local SR job %s is %s.' % (job['job_id'], job['state']))

proc_root = Path('/proc')
unit = dict(line.split('=', 1) for line in sys.argv[3].splitlines() if '=' in line)
kill_mode = unit.get('KillMode')
group = unit.get('ControlGroup', '')
main_pid = unit.get('MainPID', '')

def service_group(proc):
    unified = ''
    for line in (proc / 'cgroup').read_text().splitlines():
        hierarchy, controllers, path = line.split(':', 2)
        if controllers == 'name=systemd':
            return path
        if hierarchy == '0' and not controllers:
            unified = path
    return unified

check_group = kill_mode in ('control-group', 'mixed')
if unit and kill_mode not in ('process', 'control-group', 'mixed'):
    raise SystemExit('Unsupported systemd KillMode: ' + str(kill_mode))
if check_group and (not group.startswith('/') or group == '/' or
                    not main_pid.isdecimal() or int(main_pid) <= 1 or
                    service_group(proc_root / main_pid) != group):
    raise SystemExit('Cannot verify the running API service cgroup before stopping it.')

# Detached warm workers can still execute the old adapter after a job exits.
targets = set(map(Path, sys.argv[6:]))
for proc in proc_root.glob('[0-9]*'):
    try:
        if check_group and proc.name != main_pid:
            member = service_group(proc)
            if member == group or member.startswith(group + '/'):
                raise SystemExit('API service cgroup still has a child process: PID ' + proc.name)
        args = (proc / 'cmdline').read_bytes().split(b'\0')
        if len(args) < 2:
            continue
        script = Path(os.fsdecode(args[1]))
        if script.name not in ('repair_sr.py', 'verify_sr_run.py', 'experiment_sr.py'):
            continue
        if not script.is_absolute():
            script = (proc / 'cwd').resolve(strict=True) / script
        if script.resolve() in targets:
            raise SystemExit('SR process still running (including warm workers): PID ' + proc.name)
    except (FileNotFoundError, ProcessLookupError):
        continue

# A production batch can still submit even when the local executor is empty.
# Review polls update the Goal timestamp. Measure inactivity using item writes
# and the last operator action, and require a real unapproved mask.
action = sys.argv[4]
cutoff = time.time() - 24 * 60 * 60
settled = {'SUCCEEDED', 'NO_ISSUE', 'FAILED', 'SKIPPED', 'REVIEW_REJECTED'}

def stale_review(conn, goal_id, status, phase, created, config):
    last_control = (config.get('batch_control') or {}).get('last_action_at') or created
    if (config.get('mode') != 'production' or status != 'WAITING_EXTERNAL'
            or phase != 'waiting_review' or not (created < cutoff and last_control < cutoff)):
        return False
    pending = False
    for state, updated, reserved, checkpoint in conn.execute("""
        SELECT status, updated_at, capacity_reserved, checkpoint FROM agent_goal_steps
        WHERE goal_id=? AND kind='batch_item'
    """, (goal_id,)):
        if reserved != 0 or not updated < cutoff:
            return False
        if state in settled:
            continue
        item = json.loads(checkpoint)
        mask = item.get('mask') or {}
        review = item.get('review') or {}
        if (state != 'MASK_READY' or not item.get('review_required') or not mask.get('sha256')
                or review.get('decision') is not None):
            return False
        pending = True
    return pending

db = Path(sys.argv[2])
candidates = []
if db.exists():
    db_uri = db.resolve().as_uri() + '?mode=ro'
    db_timeout = 15
    try:
        with closing(sqlite3.connect(db_uri, uri=True, timeout=db_timeout)) as conn:
            conn.execute('BEGIN')
            for goal_id, status, phase, created, checkpoint in conn.execute("""
                SELECT goal_id, status, phase, created_at, checkpoint FROM agent_goals WHERE kind='batch'
                AND status IN ('QUEUED','RUNNING','RETRY_WAIT','WAITING_EXTERNAL','VERIFYING')
            """):
                config = json.loads(checkpoint)
                if config.get('mode') == 'demo' or config.get('pipeline') == 'inspection':
                    continue
                suffix = ''
                if stale_review(conn, goal_id, status, phase, created, config):
                    print('[INFO] Stale SR review batch (>24h): ' + goal_id, flush=True)
                    if action in ('plan', 'apply'):
                        candidates.append((goal_id, config.get('control_revision') or 0))
                        continue
                    suffix = ' Run with CLEAN_STALE_SR_BATCHES=1 to pause it before deploy.'
                raise SystemExit('Production batch can still submit or verify SR: '
                                 '%s (status=%s, phase=%s).%s' % (goal_id, status, phase, suffix))
    except sqlite3.OperationalError as exc:
        # Python 3.9 does not expose sqlite_errorcode.
        if 'locked' not in str(exc).lower() and 'busy' not in str(exc).lower():
            raise
        raise SystemExit('[ERROR] Cannot verify SR is idle: SQLite database is locked or busy: %s. '
                         'Check the database users and rerun --check once the lock clears.' % db.resolve()) from exc

if candidates:
    health = urlsplit(sys.argv[5])
    if health.scheme != 'http' or health.hostname not in ('127.0.0.1', '::1', 'localhost') or health.username:
        raise SystemExit('Stale batch cleanup requires a local HTTP API_HEALTH_URL.')
if action == 'apply' and candidates:
    opener = build_opener(ProxyHandler({}))
    for goal_id, revision in candidates:
        base = 'http://' + health.netloc + '/api/goals/' + quote(goal_id, safe='')
        with opener.open(base + '/batch-snapshot', timeout=10) as response:
            snapshot = json.load(response)
        goal = snapshot['goal']
        if (goal['goal_id'] != goal_id or goal['mode'] != 'production'
                or goal['status'] != 'WAITING_EXTERNAL' or goal['phase'] != 'waiting_review'
                or goal['control_revision'] != revision or snapshot['active_jobs']):
            raise SystemExit('Stale SR batch changed during preflight: ' + goal_id)
        request = Request(base + '/pause', method='POST',
                          headers={'Content-Type': 'application/json'},
                          data=json.dumps({'expected_version': revision}).encode('utf-8'))
        with opener.open(request, timeout=10) as response:
            result = json.load(response)
        if result['goal']['status'] != 'PAUSED':
            raise SystemExit('Could not confirm batch is PAUSED: ' + goal_id)
        print('[OK] Paused stale SR review batch: ' + goal_id, flush=True)
PY
}

check_before_stop() {
  local unit
  unit=$(systemctl show -p KillMode -p ControlGroup -p MainPID "$SERVICE") || return
  [[ -n "$unit" ]] || fail 'Unable to read sr-api systemd service properties.'
  check_sr_idle "$unit" "${1:-strict}"
}

SR_IDLE_MODE=strict
if [[ "$CLEAN_STALE_SR_BATCHES" == 1 ]]; then SR_IDLE_MODE=plan; fi
if [[ "$MODE" == --check ]]; then
  check_before_stop "$SR_IDLE_MODE"
  if [[ "$SR_IDLE_MODE" == plan ]]; then
    say INFO 'Preview only. Eligible stale batches will be paused during deployment.'
  fi
  say OK 'PRECHECK PASSED: archives, SR paths and hashes, idle check, logo, syntax, nginx and interpreters.'
  exit 0
fi

[[ "$CONFIRM_SR_IDLE" == 1 ]] ||
  fail 'Pause submissions and confirm SR is idle, then run CONFIRM_SR_IDLE=1 bash deploy_v1.3_logo.sh'
check_before_stop "$SR_IDLE_MODE"

BACKUP="$APP/.deploy-backups/$(date '+%Y%m%d-%H%M%S')-$$"
mkdir -p "$BACKUP"
chmod 700 "$BACKUP"

# Consistent SQLite snapshot even if DB uses WAL; avoid copying a live .db directly.
if [[ "$DB_BACKUP" == 1 && -f "$DB_PATH" ]]; then
  say INFO 'Creating a consistent SQLite backup (will NOT auto-restore on rollback) ...'
  "$API_PY" - "$DB_PATH" "$BACKUP/sr_agent.db" <<'PY'
import sqlite3
import sys
from pathlib import Path

src = Path(sys.argv[1]).resolve().as_uri() + '?mode=ro'
with sqlite3.connect(src, uri=True, timeout=10) as source:
    with sqlite3.connect(sys.argv[2]) as dest:
        source.backup(dest)
PY
fi

say INFO 'Stopping FastAPI and checking for SR jobs before switching release ...'
[[ "$(runtime_paths)" == "$RUNTIME" ]] || fail 'SR service paths changed during preflight.'
if [[ "$SR_IDLE_MODE" == plan ]]; then check_before_stop apply; fi
check_before_stop
STOPPING=1
systemctl stop "$SERVICE"
check_sr_idle

for dir in "$APP/SR_code" "${SR_RUNTIME[0]}"; do
  if [[ ! -d "$dir" ]]; then mkdir -m 0755 -- "$dir"; fi
done
for i in "${!SR_TARGETS[@]}"; do
  target=${SR_TARGETS[i]}
  source="$STAGE/$SR_PATH/${SR_NAMES[i]}"
  mkdir -- "$BACKUP/sr-$i"
  SR_TEMPS[i]=$(mktemp "$(dirname "$target")/.sr-deploy.XXXXXX")
  if [[ "${SR_BEFORE[i]}" == absent ]]; then
    [[ ! -e "$target" && ! -L "$target" ]] || fail "SR target appeared during preflight: $target"
    install -m 0644 -- "$source" "${SR_TEMPS[i]}"
  else
    [[ -f "$target" && ! -L "$target" && "$(sha "$target")" == "${SR_BEFORE[i]}" ]] ||
      fail "SR target changed during preflight: $target"
    cp -a -- "$target" "$BACKUP/sr-$i/${SR_NAMES[i]}"
    [[ "$(sha "$BACKUP/sr-$i/${SR_NAMES[i]}")" == "${SR_BEFORE[i]}" ]] ||
      fail "SR backup hash mismatch: $target"
    cp -a -- "$target" "${SR_TEMPS[i]}"
    cat -- "$source" > "${SR_TEMPS[i]}"
    # Timestamp-based Python bytecode must miss even for same-size updates.
    if [[ "$(stat -c %Y "$target")" == "$(stat -c %Y "${SR_TEMPS[i]}")" ]]; then
      touch -d '2 seconds ago' -- "${SR_TEMPS[i]}"
    fi
  fi
  [[ "$(sha "${SR_TEMPS[i]}")" == "${SR_HASH[i]}" ]] || fail "SR candidate hash mismatch: $target"
done

CHANGING=1
mv -T "$APP/dist" "$BACKUP/dist"
mv -T "$APP/backend" "$BACKUP/backend"
mv -T "$STAGE/dist" "$APP/dist"
mv -T "$STAGE/backend" "$APP/backend"
SR_CHANGING=1
for i in "${!SR_TARGETS[@]}"; do
  mv -fT -- "${SR_TEMPS[i]}" "${SR_TARGETS[i]}"
  after=$(sha "${SR_TARGETS[i]}")
  [[ "$after" == "${SR_HASH[i]}" ]] || fail "Installed SR hash mismatch: ${SR_TARGETS[i]}"
  say OK "${SR_TARGETS[i]} | before ${SR_BEFORE[i]} | after $after"
done

say INFO 'Starting FastAPI and verifying HTTP readiness ...'
systemctl start "$SERVICE"
ready 25 || fail "FastAPI did not become ready: $API_HEALTH_URL"
sleep 3
ready 3 || fail 'FastAPI did not stay ready after startup.'
[[ "$(runtime_paths)" == "$RUNTIME" ]] || fail 'Restarted API is using different SR paths.'
if [[ "$RELOAD_NGINX" == 1 ]]; then
  systemctl reload nginx
fi
systemctl is-active --quiet nginx || fail 'nginx stopped unexpectedly.'
if [[ -n "$FRONTEND_URL" ]]; then
  curl -fsS --max-time 5 -o /dev/null "$FRONTEND_URL" || fail "Frontend HTTP check failed: $FRONTEND_URL"
fi
activate_training
CHANGING=0
STOPPING=0

printf '\n=============================================\n'
printf '  DEPLOY SUCCESS — SR Agent Platform\n'
printf '  FastAPI HTTP  : OK (%s)\n' "$API_HEALTH_URL"
printf '  nginx         : active\n'
printf '  Header logo   : %s\n' "$LOGO_ORIGIN"
printf '  Previous code : %s\n' "$BACKUP"
printf '  DB snapshot   : %s\n' "$([[ -f "$BACKUP/sr_agent.db" ]] && echo saved || echo skipped)"
printf '  Real SR jobs  : NOT exercised by deployment\n'
printf '=============================================\n'
