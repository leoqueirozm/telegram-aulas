import ctypes
import json
import os
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from telethon import types
from telethon.sessions import SQLiteSession, StringSession


class Blob(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('data', ctypes.c_void_p)]


def dpapi(data: bytes, encrypt: bool) -> bytes:
    if os.name != 'nt':
        raise OSError('O cofre DPAPI está disponível no Windows.')
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    target = Blob()
    function = ctypes.WinDLL('crypt32', use_last_error=True)
    transform = function.CryptProtectData if encrypt else function.CryptUnprotectData
    transform.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    transform.restype = wintypes.BOOL
    release = ctypes.WinDLL('kernel32', use_last_error=True).LocalFree
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_void_p
    try:
        if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(target.data, target.length)
    finally:
        ctypes.memset(source.data, 0, source.length)
        if target.data:
            ctypes.memset(target.data, 0, target.length)
            release(target.data)


class Vault:
    def __init__(self, root: Path):
        self.path = root / 'credenciais.dpapi'

    def load(self) -> dict:
        if not self.path.exists():
            return {}
        return json.loads(dpapi(self.path.read_bytes(), False))

    def save(self, values: dict) -> None:
        encrypted = dpapi(json.dumps(values).encode(), True)
        temporary = self.path.with_suffix('.dpapi.tmp')
        with temporary.open('wb') as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_suffix('.dpapi.tmp').unlink(missing_ok=True)

    def migrate(self, catalog, legacy: Path) -> dict:
        values = self.load()
        if not catalog.setting('api_hash') and not legacy.exists():
            return values
        if not values:
            values = {'api_id': catalog.setting('api_id'), 'api_hash': catalog.setting('api_hash'), 'session': ''}
            if legacy.exists():
                session = SQLiteSession(str(legacy))
                try:
                    values['session'] = StringSession.save(session)
                finally:
                    session.close()
            if values['api_hash'] or values['session']:
                self.save(values)
                self.load()
        catalog.scrub_legacy_secrets()
        for suffix in ('', '-wal', '-shm', '-journal'):
            legacy.with_name(legacy.name + suffix).unlink(missing_ok=True)
        return values


def restore_updates(session, saved):
    for entity, pts, qts, stamp, seq in saved.get('updates', []):
        session.set_update_state(entity, types.updates.State(pts, qts, datetime.fromisoformat(stamp), seq, 0))
    session.process_entities([types.InputPeerChannel(cid, access_hash) for cid, access_hash in saved.get('channels', [])])


def snapshot_updates(session, peers):
    updates = [(entity, state.pts, state.qts, state.date.isoformat(), state.seq)
               for entity, state in session.get_update_states()]
    channels = [(peer.channel_id, peer.access_hash) for peer in peers if isinstance(peer, types.InputPeerChannel)]
    return {'updates': updates, 'channels': channels}
