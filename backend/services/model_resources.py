"""Cross-instance admission for bounded model requests sharing one endpoint."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import sqlite3
import time
import uuid
from urllib.parse import urlsplit, urlunsplit
from backend.agent.request_budget import DeadlineExceeded
from backend.services.async_work import run_sync

SCHEMA = '''
CREATE TABLE IF NOT EXISTS model_resource_leases (
 resource_key TEXT PRIMARY KEY, token TEXT NOT NULL, kind TEXT NOT NULL, lease_until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS model_resource_waiters (
 token TEXT PRIMARY KEY, resource_key TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS model_resource_waiting ON model_resource_waiters(resource_key,expires_at);
'''
GRACE_SECONDS = 30


class ModelBusy(ValueError):
    pass


def resource_key(base_url):
    # Credentials and model names are not resource identities. Models on the
    # same configured endpoint share capacity; never persist endpoint secrets.
    url=urlsplit(base_url)
    host=(url.hostname or '').lower()
    port=url.port
    if port and (url.scheme.lower(),port) not in {('http',80),('https',443)}:host+=':'+str(port)
    endpoint=urlunsplit((url.scheme.lower(),host,url.path.rstrip('/'),'',''))
    return hashlib.sha256(endpoint.encode()).hexdigest()


def _available(db, key, kind, now):
    if kind!='chat' and db.execute('SELECT 1 FROM model_resource_waiters WHERE resource_key=? AND expires_at>? LIMIT 1',(key,now)).fetchone():
        return False
    old=db.execute('SELECT lease_until FROM model_resource_leases WHERE resource_key=?',(key,)).fetchone()
    return not old or old[0] <= now


def acquire(store,key,token,kind,lease_until,*,now=None):
    if not _available(store._db(), key, kind, time.time() if now is None else now):
        return False
    with store.worker_transaction() as db:
        if not _available(db, key, kind, time.time() if now is None else now):
            return False
        db.execute('INSERT INTO model_resource_leases VALUES(?,?,?,?) ON CONFLICT(resource_key) DO UPDATE SET token=excluded.token,kind=excluded.kind,lease_until=excluded.lease_until',
                   (key,token,kind,lease_until))
    return True


def release(store,key,token):
    with store.worker_transaction() as db:
        db.execute('DELETE FROM model_resource_leases WHERE resource_key=? AND token=?',(key,token))
        db.execute('DELETE FROM model_resource_waiters WHERE token=?',(token,))


def _register_waiter(store, key, token, expiry):
    with store.worker_transaction() as db:
        db.execute('DELETE FROM model_resource_waiters WHERE expires_at<=?',(time.time(),))
        db.execute('INSERT INTO model_resource_waiters VALUES(?,?,?)',(token,key,expiry))


def _with_admission_budget(store, deadline, operation, *args):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceeded('model admission deadline reached')
    try:
        db = store._db(opening_timeout=min(remaining, store.SQLITE_BUSY_TIMEOUT_SEC))
        previous = db.execute('PRAGMA busy_timeout').fetchone()[0]
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise DeadlineExceeded('model admission deadline reached')
        db.execute(f'PRAGMA busy_timeout={min(remaining_ms, previous)}')
        try:
            return operation(store, *args)
        finally:
            db.execute(f'PRAGMA busy_timeout={previous}')
    except sqlite3.OperationalError as exc:
        if (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise DeadlineExceeded('model admission waited for SQLite') from exc
        raise


@asynccontextmanager
async def model_slot(store,base_url,*,kind='chat',deadline,wait=True,on_wait=None):
    """Hold until the actual HTTP context closes, including cancellation.

    The resource expiry exceeds the caller's absolute request deadline by a
    cleanup margin. A waiting chat is visible across instances before polling.
    A crashed owner/waiter therefore expires without extending an HTTP budget.
    """
    key=resource_key(base_url);token=uuid.uuid4().hex
    remaining=deadline-time.monotonic()
    if remaining<=0:raise DeadlineExceeded('model admission deadline reached')
    expiry=time.time()+remaining+GRACE_SECONDS
    cleanup = False

    def register():
        nonlocal cleanup
        _with_admission_budget(store, deadline, _register_waiter, key, token, expiry)
        cleanup = True

    def try_acquire():
        nonlocal cleanup
        acquired = _with_admission_budget(store, deadline, acquire, key, token, kind, expiry)
        cleanup = cleanup or acquired
        return acquired

    try:
        if kind=='chat':
            await run_sync(register)
        while True:
            if time.monotonic()>=deadline:raise DeadlineExceeded('model admission deadline reached')
            if await run_sync(try_acquire):
                break
            if not wait:raise ModelBusy('waiting_model_idle')
            if on_wait is not None:
                on_wait()
                on_wait = None
            await asyncio.sleep(min(.05,max(0,deadline-time.monotonic())))
        if time.monotonic() >= deadline:
            raise DeadlineExceeded('model admission deadline reached')
        yield
    finally:
        if cleanup:
            await run_sync(release, store, key, token)
