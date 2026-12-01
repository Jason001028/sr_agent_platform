"""Exercise the production Linux cache and worker protocol without CUDA."""
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from SR_code.variants import repair_sr


@unittest.skipUnless(sys.platform.startswith('linux'), 'Uses Linux file locks and Unix sockets')
class AccelerationTests(unittest.TestCase):
    def test_ready_candidate_is_claimable_during_another_scene_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = [root / name for name in ('a.tif', 'b.tif')]
            for source in sources:
                source.write_bytes(b'PAN')
            a, b = sources
            started, release, claimed = (threading.Event() for _ in range(3))
            real_copy = repair_sr.copy_candidate
            target = root / 'claimed.tif'

            def blocked_copy(source, destination):
                if source == a:
                    started.set()
                    release.wait(5)
                return real_copy(source, destination)

            def take_b():
                repair_sr.build_pan_candidate(b, repair_sr.pan_identity(b), target)
                claimed.set()

            with patch.dict(os.environ, {'SR_PAN_CACHE_DIR': str(root / 'cache')}):
                self.assertEqual(repair_sr.prepare_pan_candidate(b, repair_sr.pan_identity(b)), 'ready')
                with patch.object(repair_sr, 'copy_candidate', side_effect=blocked_copy) as copy:
                    thread = threading.Thread(target=repair_sr.prepare_pan_candidate,
                                              args=(a, repair_sr.pan_identity(a)))
                    thread.start()
                    job = None
                    try:
                        self.assertTrue(started.wait(5))
                        job = threading.Thread(target=take_b)
                        job.start()
                        self.assertTrue(claimed.wait(2))
                        self.assertEqual(target.read_bytes(), b'PAN')
                        self.assertEqual(copy.call_count, 1)
                    finally:
                        release.set()
                        thread.join(5)
                        if job is not None:
                            job.join(5)

    def test_adapter_sigkill_reclaims_candidate_and_allows_same_scene_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            debug = Path(directory) / 'Debug'
            debug.mkdir()
            command = [sys.executable, '-c', """
from pathlib import Path
import os, sys, time
from SR_code.variants.repair_sr import repair_run_directory
debug = Path(sys.argv[1])
with repair_run_directory(debug, debug.parent / 'PAN.tif') as work:
    (work / 'PAN_repaired.tif').write_bytes(b'candidate')
    print(work, flush=True)
    time.sleep(30)
""", str(debug)]
            with subprocess.Popen(command, stdout=subprocess.PIPE, start_new_session=True) as adapter:
                try:
                    work = Path(os.fsdecode(adapter.stdout.readline().strip()))
                    candidate = work / 'PAN_repaired.tif'
                    marker = debug / '_SRREPAIR.lock'
                    self.assertTrue(candidate.is_file())
                    with self.assertRaises(BlockingIOError):
                        with repair_sr.repair_run_directory(debug, debug.parent / 'PAN.tif'):
                            self.fail('The active adapter must keep its scene lock')
                finally:
                    os.killpg(adapter.pid, signal.SIGKILL)
            deadline = time.monotonic() + 5
            while marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(candidate.exists())
            self.assertFalse(marker.exists())
            while True:
                try:
                    with repair_sr.repair_run_directory(debug, debug.parent / 'PAN.tif') as retry:
                        self.assertNotEqual(work, retry)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)

    def test_warm_falls_back_only_before_request_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'script.py'
            script.write_text("globals().get('repair_model_cache')", encoding='utf-8')
            config = root / 'job.xml'
            with patch.object(repair_sr, 'warm_socket_path', side_effect=PermissionError('unsafe')):
                self.assertFalse(repair_sr.warm_inference(script, config, [1, 1], 1))
                with repair_sr.gpu_execution_lease():
                    pass
            with socket.socket(socket.AF_UNIX) as endpoint:
                address = root / 'warm.sock'
                endpoint.bind(str(address))
                endpoint.listen()
                count = []

                def close_after_receive():
                    connection, _ = endpoint.accept()
                    with connection, connection.makefile('rb') as incoming:
                        connection.sendall(b'ready\n')
                        count.append(incoming.readline())

                peer = threading.Thread(target=close_after_receive, daemon=True)
                peer.start()
                with patch.object(repair_sr, 'warm_socket_path', return_value=address):
                    with self.assertRaisesRegex(RuntimeError, 'did not complete'):
                        repair_sr.warm_inference(script, config, [1, 1], 1)
                peer.join(5)
                self.assertEqual(len(count), 1)

    def test_next_scene_owner_reclaims_journal_left_by_dead_cleanup_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            scene = Path(directory)
            debug = scene / 'Debug'
            work = debug / '.repair-abandoned'
            work.mkdir(parents=True)
            body = scene / 'PAN.tif'
            body.write_bytes(b'published body')
            candidate = work / 'PAN_repaired.tif'
            candidate.write_bytes(b'unpublished work')
            marker = debug / '_SRREPAIR.lock'
            marker.write_text('{"work":".repair-abandoned","body":"PAN.tif"}', encoding='utf-8')
            with repair_sr.repair_run_directory(debug, body):
                self.assertFalse(candidate.exists())
                self.assertEqual(body.read_bytes(), b'published body')
            marker.write_text('', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'legacy or unrecognized'):
                with repair_sr.repair_run_directory(debug, body):
                    self.fail('The legacy lock has no verifiable owner')
            self.assertTrue(marker.exists())

    def test_pan_cache_takes_one_independent_copy_and_rejects_stale_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / 'cache'
            body = root / 'PAN.tif'
            target = root / 'candidate.tif'
            body.write_bytes(b'original')
            with patch.dict(os.environ, {'SR_PAN_CACHE_DIR': str(cache)}):
                identity = repair_sr.pan_identity(body)
                with patch.object(repair_sr, 'copy_candidate', wraps=repair_sr.copy_candidate) as copy:
                    repair_sr.prepare_pan_candidate(body, identity)
                    repair_sr.prepare_pan_candidate(body, identity)
                    repair_sr.build_pan_candidate(body, identity, target)
                    self.assertEqual(copy.call_count, 1)
                self.assertEqual(target.read_bytes(), body.read_bytes())
                self.assertFalse(target.samefile(body))
                target.unlink()
                repair_sr.prepare_pan_candidate(body, identity)
                body.write_bytes(b'new revision')
                repair_sr.purge_pan_cache()
                self.assertFalse(repair_sr.pan_cache_slot(cache, body, identity).exists())
                repair_sr.build_pan_candidate(body, repair_sr.pan_identity(body), target)
                self.assertEqual(target.read_bytes(), b'new revision')

    def test_worker_retains_cache_then_exits_when_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'utils').mkdir()
            (root / 'utils' / 'util.py').touch()
            (root / 'torch.py').write_text("""
class cuda:
    synchronize = empty_cache = staticmethod(lambda: None)
    memory_allocated = memory_reserved = staticmethod(lambda: 42)
""", encoding='utf-8')
            script = root / 'fake_sr.py'
            script.write_text("""
import os
import sys
from pathlib import Path
cache = globals().get('repair_model_cache')
seen = cache.setdefault('first', sys.argv[-1])
Path(sys.argv[-1]).with_suffix('.result').write_text('{} {}'.format(os.getpid(), seen))
if Path(sys.argv[-1]).stem == 'cancelled':
    import time
    time.sleep(30)
raise SystemExit(0)
""", encoding='utf-8')
            gpu = str(uuid.uuid4().int % 1000000000 + 1000)
            with patch.dict(os.environ, {'CUDA_VISIBLE_DEVICES': gpu}):
                endpoint = repair_sr.warm_socket_path()
                results = []
                for name in ('first', 'second', 'third'):
                    config = root / (name + '.xml')
                    config.write_text('<config><DatarootLQ>{}</DatarootLQ></config>'.format(root),
                                      encoding='utf-8')
                    self.assertTrue(repair_sr.warm_inference(script, config, [1, 1], 1))
                    results.append(config.with_suffix('.result').read_text())
                    if name == 'second':
                        deadline = time.monotonic() + 5
                        while endpoint.exists() and time.monotonic() < deadline:
                            time.sleep(0.05)
                        self.assertFalse(endpoint.exists())
                self.assertEqual(results[0], results[1])
                self.assertNotEqual(results[1], results[2])
                self.assertIn('third.xml', results[2])
                cancelled = root / 'cancelled.xml'
                cancelled.write_text(config.read_text(encoding='utf-8'), encoding='utf-8')
                command = [
                    sys.executable, '-c',
                    'from pathlib import Path; import sys; from SR_code.variants import repair_sr; '
                    'repair_sr.warm_inference(Path(sys.argv[1]), Path(sys.argv[2]), [1, 1], 1)',
                    str(script), str(cancelled),
                ]
                with subprocess.Popen(command, stdout=subprocess.DEVNULL) as client:
                    try:
                        deadline = time.monotonic() + 5
                        while not cancelled.with_suffix('.result').exists() and time.monotonic() < deadline:
                            time.sleep(0.05)
                        self.assertTrue(cancelled.with_suffix('.result').exists())
                    finally:
                        client.terminate()
                self.assertTrue(repair_sr.warm_inference(script, config, [1, 1], 1))
                self.assertNotEqual(results[2], config.with_suffix('.result').read_text())
