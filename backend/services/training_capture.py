"""Opt-in offline training archive. No dependency on the chat DB or source imagery."""
import base64
from contextvars import ContextVar
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import tempfile

from backend.services.trajectory import _SENSITIVE_KEYS

current_call = ContextVar("training_call", default=None)
log = logging.getLogger(__name__)
_KEYS = {key.replace('_', '') for key in _SENSITIVE_KEYS} | {'xapikey'}


def _warning(target, exc):
    # Exception messages can include tool payloads. Only report OS-provided errno text.
    reason = os.strerror(exc.errno) if isinstance(exc, OSError) and exc.errno else ''
    log.warning('Training capture failed target=%s error=%s %s', target, type(exc).__name__, reason)


def capture_batch(goal_id, items):
    """One independent serial-number list per confirmed production batch."""
    root = os.getenv('SR_TRAINING_DIR')
    if not root:
        return
    folder = Path(root) / 'batches'
    try:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', goal_id):
            raise ValueError('invalid goal id')
        groups = {}
        for item in items:
            if item['status'] == 'SKIPPED':
                continue
            cp = item['checkpoint']
            sources = (cp.get('land_constraint') or {}).get('sources') or {}
            paths = [cp.get('scene_ref'), (cp.get('target_image') or {}).get('path'),
                     (sources.get('mss') or {}).get('path')]
            for path in filter(None, paths):
                source = Path(path)
                for name in (source.stem, source.parent.name):
                    if re.fullmatch(r'[A-Za-z0-9-]+_[\w.-]+_(PAN|MSS)', name, re.I):
                        groups.setdefault(name.split('_', 1)[0], set()).add(name)
                        break
        if groups:
            sections = ['[' + sat + ']\n' + '\n'.join(sorted(groups[sat])) for sat in sorted(groups)]
            _write(folder / f'{goal_id}.txt', ('\n\n'.join(sections) + '\n').encode())
    except Exception as exc:
        _warning(folder, exc)


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode()


def _blob(root, data):
    key = hashlib.sha256(data).hexdigest()
    path = root / 'assets' / key
    if not path.exists():
        _write(path, data)
    return key


def read_asset(root, key):
    if not re.fullmatch('[0-9a-f]{64}', key):
        raise ValueError('invalid asset reference')
    data = (Path(root) / 'assets' / key).read_bytes()
    if hashlib.sha256(data).hexdigest() != key:
        raise ValueError('asset checksum mismatch')
    return data


def _clean(value, issues):
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if value.get('role') == 'assistant' and k.lower() in ('reasoning', 'reasoning_content', 'thinking'):
                continue
            if re.sub('[-_]', '', k.lower()) in _KEYS:
                issues.add('redacted')
                result[k] = '[REDACTED]'
            else:
                result[k] = _clean(v, issues)
        return result
    if isinstance(value, (tuple, list)):
        return [_clean(v, issues) for v in value]
    if isinstance(value, str):
        scrubbed = re.sub(r'(?i)\b(bearer\s+|(?:(?:x[-_])?api[_-]?key|password|(?:access|refresh)[_-]?token|secret|token)\s*[:=]\s*)[^\s&,;"]+',
                          r'\1[REDACTED]', value)
        if scrubbed != value:
            issues.add('redacted')
            value = scrubbed
        if '[截图不可用' in value:
            issues.add('missing_image')
        if value.lstrip().startswith(('{', '[')):
            try:
                decoded = json.loads(value)
            except ValueError:
                return value
            cleaned = _clean(decoded, issues)
            if cleaned != decoded:
                return _json(cleaned).decode()
    return value


def _images(messages):
    for message in messages:
        content = message.get('content')
        if isinstance(content, list):
            for block in content:
                if block.get('type') == 'image_url':
                    yield block['image_url']


def _folder(root, run_id):
    return Path(root) / 'episodes' / hashlib.sha256(run_id.encode()).hexdigest()


class Episode:
    def __init__(self, root, run_id, session_id, model):
        self.root = Path(root)
        self.folder = _folder(root, run_id)
        self.hashes = {}
        self.meta = dict(schema_version=2, run_id=run_id, session_id=session_id, model=model)
        self.count = 0
        self.tool_count = 0
        self.failed = False

    def save(self, name, build):
        try:
            raw = _json(build())
            digest = hashlib.sha256(raw).hexdigest()
            if name == 'episode.json':
                _write(self.folder / 'episode.sha256', digest.encode())
            else:
                self.hashes[name] = digest
            _write(self.folder / name, raw)
        except Exception as exc:
            self.failed = True
            _warning(self.folder / name, exc)

    def record(self, turn, kind, messages, tools, out, policy, integrity=None):
        self.count += 1

        def build():
            issues = set()
            assistant = dict(role='assistant', content=out.get('content'))
            if out.get('tool_calls'):
                assistant['tool_calls'] = [
                    dict(id=c['id'], type='function', function=dict(name=c['name'], arguments=c['arguments']))
                    for c in out['tool_calls']]
            if integrity or out.get('response_error') or out.get('finish_reason') not in ('stop', 'tool_calls'):
                issues.add('incomplete_response')
            data = _clean(dict(turn=turn, kind=kind, messages=messages,
                               assistant=assistant, policy=policy, finish_reason=out.get('finish_reason')), issues)
            data['tools_ref'] = _blob(self.root, _json(tools))
            for image in _images(data['messages']):
                header, encoded = image.pop('url').split(',', 1)
                if not re.fullmatch(r'data:image/[a-zA-Z0-9.+-]+;base64', header):
                    raise ValueError('unresolved image')
                raw = base64.b64decode(encoded, validate=True)
                if not raw:
                    raise ValueError('empty image')
                image.update(header=header, sha256=_blob(self.root, raw))
            data['message_refs'] = [_blob(self.root, _json(m)) for m in data.pop('messages')]
            return dict(data, issues=sorted(issues))
        self.save(f'{self.count}.json', build)

    def tool_result(self, turn, call_id, name, result):
        def build():
            issues = set()
            view = _clean(result, issues)
            return dict(turn=turn, tool_call_id=call_id, name=name, result=view, issues=sorted(issues))
        self.tool_count += 1
        self.save(f'tool-{self.tool_count}.json', build)

    def finish(self, status):
        self.save('episode.json', lambda: dict(self.meta, status=status, calls=self.count, tool_count=self.tool_count, failed=self.failed, hashes=self.hashes))


def load_episode(root, run_id, *, allow_legacy=False):
    folder = _folder(root, run_id)
    raw = (folder / 'episode.json').read_bytes()
    meta = json.loads(raw)
    if not isinstance(meta, dict):
        raise ValueError('invalid manifest')
    version = meta.get('schema_version')
    if type(version) is not int or version not in (1, 2):
        raise ValueError('unsupported schema')
    checksum = folder / 'episode.sha256'
    if version == 1:
        if not allow_legacy or checksum.exists():
            raise ValueError('unverified legacy archive')
    elif hashlib.sha256(raw).hexdigest() != checksum.read_text(encoding='ascii'):
        raise ValueError('manifest checksum mismatch')
    if (meta.get('failed') is not False or meta.get('run_id') != run_id
            or type(meta.get('calls')) is not int or meta['calls'] <= 0
            or type(meta.get('tool_count')) is not int or meta['tool_count'] < 0):
        raise ValueError('incomplete capture')
    hashes = meta.get('hashes')
    if version == 2 and (not isinstance(hashes, dict) or len(hashes) != meta['calls'] + meta['tool_count']):
        raise ValueError('invalid file count')

    def record(name):
        raw = (folder / name).read_bytes()
        if version == 2 and hashlib.sha256(raw).hexdigest() != hashes.get(name):
            raise ValueError('record checksum mismatch')
        item = json.loads(raw)
        if not isinstance(item, dict) or item.get('issues') != []:
            raise ValueError(item.get('issues') if isinstance(item, dict) else 'invalid record')
        return item

    results = [record(f'tool-{i}.json') for i in range(1, meta['tool_count'] + 1)]
    steps = []
    for index in range(1, meta['calls'] + 1):
        step = record(f'{index}.json')
        if version == 2:
            step['tools'] = json.loads(read_asset(root, step.pop('tools_ref')))
            step['messages'] = [json.loads(read_asset(root, ref)) for ref in step.pop('message_refs')]
        for image in _images(step['messages']):
            raw = read_asset(root, image.pop('sha256'))
            image['url'] = image.pop('header') + ',' + base64.b64encode(raw).decode()
        steps.append(step)
    return dict(meta, steps=steps, tool_results=results)


def capture_repair(event, windows, flags=None, display=None):
    """Archive committed PAN windows separately from model-visible inputs."""
    root = os.getenv('SR_TRAINING_DIR')
    if not root:
        return
    try:
        import numpy as np

        def asset(array):
            buf = io.BytesIO()
            np.save(buf, array, allow_pickle=False)
            return _blob(Path(root), buf.getvalue())

        data = {k: event.get(k) for k in ('id', 'task_id', 'action', 'parent', 'parameters',
                'polygon', 'blocks', 'region', 'mask_identity', 'result_identity', 'finished_at')}
        data.update(schema_version=1, call=current_call.get(), display=display, windows=[])
        for box, before, after in windows():
            data['windows'].append(dict(box=box, before=asset(before), after=asset(after),
                                        flags=asset(flags) if flags is not None else None))
        _write(Path(root) / 'repairs' / (event['id'] + '.json'), _json(data))
    except Exception as exc:
        _warning(Path(root) / 'repairs' / str(event.get('id')), exc)
