"""Deployment preflight and isolated update archive contract checks."""
from contextlib import closing, nullcontext
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import zipfile
from threading import Thread
import time
from unittest.mock import patch

import pytest

from backend import check_runtime

SR_FILES = ('repair_sr.py', 'verify_sr_run.py', 'repair_samples.py', 'repair_tuning.py',
            'repair_effect_metrics.py', 'repair_quality.py', 'experiment_sr.py', 'code_0817_prod_slurm.py')

REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("missing", ["jsonschema", "tifffile"])
def test_missing_dependency_reports_correct_interpreter_and_install_command(capsys, missing):
    with patch.object(check_runtime.importlib.util, 'find_spec',
                      side_effect=lambda module: None if module == missing else object()):
        assert check_runtime.main() == 1
    output = capsys.readouterr()
    assert missing in output.err
    assert check_runtime.sys.executable in output.err
    assert '-m pip install -r' in output.err
    assert 'requirements-api.txt' in output.err
    assert 'Traceback' not in output.err


def test_installed_modules_pass_preflight(capsys):
    with patch.object(check_runtime.importlib.util, 'find_spec', return_value=object()):
        assert check_runtime.main() == 0
    assert 'modules found' in capsys.readouterr().out


def test_visible_tifffile_with_broken_import_fails_preflight(capsys):
    with patch.object(check_runtime.importlib.util, 'find_spec', return_value=object()), \
         patch.object(check_runtime.importlib, 'import_module',
                      side_effect=ImportError('NumPy ABI mismatch')):
        assert check_runtime.main() == 1
    output = capsys.readouterr()
    assert 'tifffile: ImportError: NumPy ABI mismatch' in output.err
    assert check_runtime.sys.executable in output.out


def bash_executable():
    bash = shutil.which('bash')
    if bash:
        return bash
    git = shutil.which('git')
    if git:
        candidate = Path(git).resolve().parents[1] / 'bin' / 'bash.exe'
        if candidate.is_file():
            return str(candidate)
    pytest.skip('Git Bash / Bash unavailable for archive integration test')


@pytest.mark.parametrize('with_manifest', [True, False])
def test_update_archive_carries_dependencies_without_machine_templates(tmp_path, with_manifest):
    # Execute the real packaging script only in a new isolated tree. Its release
    # cleanup can therefore never touch the developer's release archives.
    fixture = tmp_path / 'package-fixture'
    for directory in ('frontend/scripts', 'frontend/dist', 'backend/api', 'deploy', 'SR_code/variants'):
        (fixture / directory).mkdir(parents=True, exist_ok=True)
    script = fixture / 'frontend/scripts/package-offline.sh'
    shutil.copyfile(REPO / 'frontend/scripts/package-offline.sh', script)
    for pattern in ('training/*.py', 'training/*/*.yaml', 'training/*/*.jsonl', 'weekend*.py',
                    'recover_weekend.py', 'rescore*.py', 'requirements-report.txt',
                    'docs/planning/phase3c.md', 'docs/planning/sft-experiments.md', 'docs/planning/offline-sft-compat.md', 'deploy/sft/*.*', 'deploy/report.sh', 'release/deploy_v1.3_logo.sh'):
        for src in REPO.glob(pattern):
            target = fixture / src.relative_to(REPO)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
    (fixture / 'frontend/dist/index.html').write_text('test', encoding='utf-8')
    (fixture / 'backend/api/app.py').write_text('# test', encoding='utf-8')
    for name in SR_FILES:
        (fixture / 'SR_code/variants' / name).write_text('# test', encoding='utf-8')
    (fixture / 'SR_code/variants/unrelated.py').write_text('# excluded', encoding='utf-8')
    (fixture / 'backend/sr_agent.db').write_bytes(b'local only')
    manifest = (REPO / 'deploy/requirements-api.txt').read_bytes()
    if with_manifest:
        (fixture / 'deploy/requirements-api.txt').write_bytes(manifest)
    (fixture / 'deploy/nginx.conf').write_text('machine template', encoding='utf-8')
    (fixture / 'deploy/sr-api.service').write_text('machine template', encoding='utf-8')
    result = subprocess.run([bash_executable(), script.as_posix()], cwd=fixture,
                            capture_output=True, encoding='utf-8', errors='replace', timeout=45)
    if not with_manifest:
        assert result.returncode != 0
        assert not list(fixture.glob('release/*.tar.gz'))
        return
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(fixture / 'release/platform.zip') as delivery:
        assert delivery.testzip() is None
        assert {'deploy_v1.3_logo.sh', 'SOP.md', 'SFT-SOP.md', 'requirements-report.txt'} <= set(delivery.namelist())
        assert len([n for n in delivery.namelist() if n.endswith('.tar.gz')]) == 3
        assert delivery.read('deploy_v1.3_logo.sh') == (REPO/'release/deploy_v1.3_logo.sh').read_bytes().replace(b'\r\n',b'\n')
    train, = (fixture / 'release').glob('training-*.tar.gz')
    with tarfile.open(train) as bundle:
        assert {'training/verifier.py', 'training/report_assets.py', 'weekend_v5.py',
                'training/unified.py', 'training/encoded_dataset.py', 'training/swift_compat.py',
                'COMMIT', 'SHA256SUMS'} <= set(bundle.getnames())
        assert not any('work/' in n or '__pycache__' in n for n in bundle.getnames())
    packages = list((fixture / 'release').glob('backend-*.tar.gz'))
    assert len(packages) == 1
    with tarfile.open(packages[0]) as archive:
        assert archive.extractfile('backend/training.sha256').read().decode().strip() == hashlib.sha256(train.read_bytes()).hexdigest()
        assert 'backend/sr_agent.db' not in archive.getnames()
        assert archive.extractfile('backend/requirements-api.txt').read() == manifest
        assert 'jsonschema>=4.17,<4.18' in manifest.decode('utf-8')
        assert 'PyYAML' in manifest.decode('utf-8')
        names = archive.getnames()
        assert 'backend/api/app.py' in names
        assert {name for name in names if name.startswith('SR_code/')} == {
            'SR_code/variants/' + name for name in SR_FILES
        }
        for name in SR_FILES:
            path = 'SR_code/variants/' + name
            assert archive.extractfile(path).read() == (fixture / path).read_bytes()
        assert not any(name.endswith(('nginx.conf', 'sr-api.service')) for name in names)

    driver = fixture / 'test.sh'
    code = (REPO / 'release/deploy_v1.3_logo.sh').read_text(encoding='utf8')
    code = code.replace('((EUID == 0)) || fail', 'true || fail')
    code = code.replace('/var/lock/sr-agent-platform.deploy.lock', '"$ARCHIVE_DIR/deploy.lock"')
    driver.write_bytes(b"flock() { return 0; }\n" + code.encode())
    app = fixture / 'app'
    for name in ('backend', 'dist', 'work'):
        (app / name).mkdir(parents=True)
    (app / 'work/results.jsonl').write_bytes(b'original')
    env = dict(os.environ, APP=app.as_posix(), API_PY=Path(sys.executable).as_posix(),
               ARCHIVE_DIR=train.parent.as_posix())

    def invoke(flag):
        return subprocess.run([bash_executable(), driver.as_posix(), flag], env=env,
                              cwd=fixture, capture_output=True, timeout=30)

    target = app / 'training-runtime'
    check = invoke('--check-training')
    assert check.returncode == 0, check.stderr
    assert not target.exists()
    for _ in range(2):
        result = invoke('--training-only')
        assert result.returncode == 0, result.stderr
    for name in ('training/finetune.py','training/single_trace.py','training/figures.py','training/report_assets.py'):
        assert (target/name).read_bytes() == (REPO/name).read_bytes()
    assert (target/'report.sh').is_file()
    subprocess.run([bash_executable(), script.as_posix(), 'training'], cwd=fixture, check=True, timeout=45)
    with zipfile.ZipFile(fixture/'release/training-only/training-only.zip') as delivery:
        assert delivery.testzip() is None
        archives = [n for n in delivery.namelist() if n.endswith('.tar.gz')]
        assert len(archives) == 1 and archives[0].startswith('training-')
    assert next(app.glob('.training-backup.*/training-runtime/COMMIT')).exists()
    with tarfile.open(train, 'w:gz') as bundle:
        bundle.add(script, arcname='../escape')
    assert invoke('--training-only').returncode != 0
    assert not (app / 'escape').exists()
    assert (target / 'training/finetune.py').is_file()
    assert (app / 'work/results.jsonl').read_bytes() == b'original'


@pytest.mark.parametrize('case', ['check', 'missing-sr-module', 'locked-db-precheck', 'success', 'second-sr-rename',
                                  'post-start-failure', 'active-after-stop',
                                  'active-production-batch', 'inspection-precheck', 'control-group-success',
                                  'control-group-child', 'mixed-precheck-child',
                                  'stale-preview', 'stale-cleanup', 'stale-default',
                                  'stale-recent-item', 'stale-approved', 'stale-reserved'])
def test_sr_release_switch_and_rollback(tmp_path, case):
    app = tmp_path / 'app'
    bundle = tmp_path / 'bundle'
    work = tmp_path / 'work'
    new = tmp_path / 'new'
    proc = tmp_path / 'proc'
    for path in (app / 'dist', app / 'backend/api', app / 'SR_code/variants',
                 bundle, work, new / 'dist', new / 'backend/api', new / 'SR_code/variants',
                 proc):
        path.mkdir(parents=True, exist_ok=True)

    release_paths = ('dist/index.html', 'backend/api/app.py',
                     *('SR_code/variants/' + name for name in SR_FILES))
    for path in release_paths:
        (app / path).write_bytes(b'# old ' + path.encode())
        (new / path).write_bytes(b'# new ' + path.encode())
    (new / 'dist/logo.png').write_bytes(bytes.fromhex('89504e470d0a1a0a'))
    (app / 'SR_code/variants/unrelated.py').write_bytes(b'untouched')
    bundle_verifier = bundle / 'verify_sr_run.py'
    old_files = {app / path: (app / path).read_bytes() for path in release_paths}
    absent_modules = []
    if case == 'post-start-failure':
        absent_modules = [app / 'SR_code/variants' / name for name in SR_FILES[2:]]
        for module in absent_modules:
            module.unlink()
            del old_files[module]
    if case != 'post-start-failure':
        bundle_verifier.write_bytes(b'# old bundle verifier')
        old_files[bundle_verifier] = bundle_verifier.read_bytes()
    with tarfile.open(tmp_path / 'dist-fixture.tar.gz', 'w:gz') as archive:
        archive.add(new / 'dist', arcname='dist')
    with tarfile.open(tmp_path / 'backend-fixture.tar.gz', 'w:gz') as archive:
        archive.add(new / 'backend', arcname='backend')
        for path in release_paths[2:]:
            if case == 'missing-sr-module' and path.endswith('/repair_samples.py'):
                continue
            archive.add(new / path, arcname=path)

    script = (REPO / 'release/deploy_v1.3_logo.sh').read_text(encoding='utf-8')
    # Stub OS-specific boundaries for a portable isolated Bash test. The actual
    # archive, checksums, queue validation, renames and EXIT rollback still run.
    script = script.replace('((EUID == 0)) || fail', 'true || fail')
    script = script.replace('/var/lock/sr-agent-platform.deploy.lock', '"$ARCHIVE_DIR/deploy.lock"')
    start = script.index('runtime_paths() {')
    end = script.index('\nRUNTIME=$(runtime_paths)', start)
    script = script[:start] + '''runtime_paths() {
  printf '%s\n' "$APP/SR_code/variants" "$TEST_BUNDLE" "$TEST_WORK" "$API_PY" "$TEST_WORK/sr_agent.db"
}
''' + script[end:]
    script = script.replace("if sys.version_info[:2] != (3, 6):",
                            "if False:")  # Production uses its real Python 3.6.
    script = script.replace("proc_root = Path('/proc')",
                            "proc_root = Path(os.environ['TEST_PROC'])")
    if case == 'locked-db-precheck':
        script = script.replace('db_timeout = 15', 'db_timeout = 0.1')
    driver = tmp_path / 'deploy-fixture.sh'
    driver.write_bytes(('''#!/usr/bin/env bash
systemctl() {
  case "$1" in
    show) printf '%s\n' "KillMode=$TEST_KILL_MODE" "ControlGroup=/system.slice/sr-api.service" "MainPID=8123" ;;
    stop)
      echo stop >> "$ARCHIVE_DIR/service.log"
      if [[ "$TEST_CASE" == active-after-stop ]]; then
        cp "$ARCHIVE_DIR/active.json" "$TEST_WORK/.local_jobs.json"
      fi ;;
    start) echo start >> "$ARCHIVE_DIR/service.log" ;;
  esac
  return 0
}
nginx() { :; }
flock() { :; }
chown() { :; }
curl() {
  [[ "$TEST_CASE" != post-start-failure || "${@: -1}" != http://fixture/ ]]
}
journalctl() { :; }
sleep() { :; }
mv() {
  if [[ "$TEST_CASE" == second-sr-rename &&
        "${@: -1}" == "$APP/SR_code/variants/verify_sr_run.py" &&
        ! -e "$ARCHIVE_DIR/failure-injected" ]]; then
    touch "$ARCHIVE_DIR/failure-injected"
    return 73
  fi
  command mv "$@"
}
''' + script).encode('utf-8'))
    (tmp_path / 'active.json').write_text(json.dumps({
        'version': 1, 'jobs': [{'job_id': 123, 'state': 'running'}],
    }), encoding='utf-8')
    stale_case = case.startswith('stale-')
    db = work / 'sr_agent.db'
    if stale_case or case in ('active-production-batch', 'inspection-precheck', 'locked-db-precheck'):
        checkpoint = {'mode': 'production'}
        if case == 'inspection-precheck':
            checkpoint['pipeline'] = 'inspection'
        with sqlite3.connect(db) as conn:
            conn.execute('CREATE TABLE agent_goals (goal_id, kind, status, phase, created_at, checkpoint)')
            status, phase = ('WAITING_EXTERNAL', 'waiting_review') if stale_case else ('QUEUED', 'queued')
            old = time.time() - 25 * 3600
            conn.execute('INSERT INTO agent_goals VALUES (?, ?, ?, ?, ?, ?)',
                         ('goal-1', 'batch', status, phase, old, json.dumps(checkpoint)))
            if stale_case:
                conn.execute('CREATE TABLE agent_goal_steps '
                             '(goal_id, kind, status, updated_at, capacity_reserved, checkpoint)')
                item = {'mask': {'sha256': 'abc'}, 'review_required': True}
                if case == 'stale-approved':
                    item['review'] = {'decision': 'approve', 'mask_sha256': 'abc'}
                conn.execute('INSERT INTO agent_goal_steps VALUES (?, ?, ?, ?, ?, ?)', (
                    'goal-1', 'batch_item', 'MASK_READY', time.time() if case == 'stale-recent-item' else old,
                    int(case == 'stale-reserved'), json.dumps(item)))
    kill_mode = 'process'
    if case.startswith(('control-group-', 'mixed-')):
        kill_mode = 'mixed' if case.startswith('mixed-') else 'control-group'
        group = '/system.slice/sr-api.service'
        # Exercise CentOS 7's named v1 hierarchy and the unified v2 layout.
        version = '1:name=systemd:' if kill_mode == 'control-group' else '0::'
        members = [('8123', group)]
        if case.endswith('-child'):
            members.append(('8124', group + '/worker'))
        for pid, membership in members:
            (proc / pid).mkdir()
            (proc / pid / 'cgroup').write_text(version + membership + '\n', encoding='utf-8')
            (proc / pid / 'cmdline').write_bytes(b'python\0worker.py\0')
    env = dict(os.environ, APP=app.as_posix(), ARCHIVE_DIR='.',
               API_PY=Path(sys.executable).as_posix(), TEST_WORK=work.as_posix(),
               TEST_BUNDLE=bundle.as_posix(), TEST_CASE=case,
               TEST_KILL_MODE=kill_mode, TEST_PROC=proc.as_posix(),
               DB_BACKUP='0', CONFIRM_SR_IDLE='1', FRONTEND_URL='http://fixture/')
    command = [bash_executable(), driver.as_posix()]
    if case in ('check', 'mixed-precheck-child', 'inspection-precheck', 'stale-preview', 'locked-db-precheck'):
        command.append('--check')
    if stale_case:
        env['CLEAN_STALE_SR_BATCHES'] = '0' if case == 'stale-default' else '1'

    class BatchAPI(BaseHTTPRequestHandler):
        def reply(self, body):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            self.reply({'goal': {'goal_id': 'goal-1', 'mode': 'production', 'phase': 'waiting_review',
                                 'status': 'WAITING_EXTERNAL', 'control_revision': 0}, 'active_jobs': []})

        def do_POST(self):
            if (self.path != '/api/goals/goal-1/pause' or
                    json.loads(self.rfile.read(int(self.headers['Content-Length']))) != {'expected_version': 0}):
                self.send_error(400)
                return
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE agent_goals SET status='PAUSED' WHERE goal_id='goal-1'")
            self.reply({'goal': {'status': 'PAUSED'}})

    with HTTPServer(('127.0.0.1', 0), BatchAPI) as api:
        server = Thread(target=api.serve_forever)
        server.start()
        try:
            env['API_HEALTH_URL'] = f'http://127.0.0.1:{api.server_port}/openapi.json'
            lock = closing(sqlite3.connect(db)) if case == 'locked-db-precheck' else nullcontext()
            with lock as conn:
                if conn is not None:
                    conn.execute('BEGIN EXCLUSIVE')
                result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True,
                                        encoding='utf-8', errors='replace', timeout=45)
        finally:
            api.shutdown()
            server.join()
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (
        case in ('check', 'success', 'control-group-success', 'inspection-precheck',
                 'stale-preview', 'stale-cleanup')), output
    assert (app / 'SR_code/variants/unrelated.py').read_bytes() == b'untouched'
    service_log = tmp_path / 'service.log'
    if case in ('success', 'control-group-success', 'stale-cleanup'):
        for path in release_paths:
            assert (app / path).read_bytes() == (new / path).read_bytes()
        assert bundle_verifier.read_bytes() == (new / release_paths[3]).read_bytes()
        for i, path in enumerate((*release_paths[2:], release_paths[3])):
            assert 'after ' + hashlib.sha256((new / path).read_bytes()).hexdigest() in output
            assert next(app.glob(f'.deploy-backups/*/sr-{i}/{Path(path).name}')).read_bytes() == (
                old_files[app / path] if i < len(SR_FILES) else old_files[bundle_verifier])
        assert service_log.read_text().splitlines() == ['stop', 'start']
    else:
        assert all(path.read_bytes() == contents for path, contents in old_files.items()), output
    if case == 'second-sr-rename':
        assert result.returncode == 73, output
        assert 'Previous application code restored' in output
        assert service_log.read_text().splitlines() == ['stop', 'stop', 'start']
    elif case == 'post-start-failure':
        assert 'Frontend HTTP check failed' in output
        assert 'Previous application code restored' in output
        assert not bundle_verifier.exists()
        assert not any(module.exists() for module in absent_modules)
        assert service_log.read_text().splitlines() == ['stop', 'start', 'stop', 'start']
    elif case == 'missing-sr-module':
        assert 'Missing SR archive files: SR_code/variants/repair_samples.py' in output
        assert not service_log.exists()
    elif case == 'active-after-stop':
        assert 'Local SR job 123 is running' in output
        assert service_log.read_text().splitlines() == ['stop', 'start']
    elif case == 'active-production-batch':
        assert 'Production batch can still submit or verify SR: goal-1 (status=QUEUED, phase=queued)' in output
        assert not service_log.exists()
    elif case == 'locked-db-precheck':
        assert 'Cannot verify SR is idle: SQLite database is locked or busy:' in output
        assert 'sr_agent.db' in output
        assert 'Traceback' not in output
        assert not service_log.exists()
    elif case.endswith('-child'):
        assert 'API service cgroup still has a child process: PID 8124' in output
        assert not service_log.exists()
    elif case in ('check', 'inspection-precheck'):
        assert not service_log.exists()
    if stale_case:
        with sqlite3.connect(db) as conn:
            status = conn.execute('SELECT status FROM agent_goals').fetchone()[0]
        if case == 'stale-cleanup':
            assert status == 'PAUSED'
            assert 'Paused stale SR review batch: goal-1' in output
        else:
            assert status == 'WAITING_EXTERNAL'
            assert not service_log.exists()
        assert ('Stale SR review batch (>24h): goal-1' in output) == (
            case in ('stale-preview', 'stale-default', 'stale-cleanup'))
