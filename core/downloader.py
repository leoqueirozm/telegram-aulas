import asyncio
import hashlib
import os
import shutil
import time
from pathlib import Path

from core.errors import DownloadError, MESSAGES, error_code, retry_delay
from core.paths import legacy_path, windows_path


CHUNK = 512 * 1024


def hash_file(path: Path) -> str:
    with path.open('rb') as handle:
        digest = hashlib.sha256()
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
        return digest.hexdigest()


def available_disk(path: Path) -> int:
    while not path.exists() and path.parent != path:
        path = path.parent
    return shutil.disk_usage(path).free


def partial_path(target: Path) -> Path:
    return windows_path(target.with_name(target.name + '.part'))


def next_target(target: Path) -> Path:
    index = 1
    while (candidate := target.with_name(f'{target.stem}_{index}{target.suffix}')).exists() or partial_path(candidate).exists():
        index += 1
    return windows_path(candidate)


def existing_location(engine, item):
    if item['local_path']:
        return windows_path(Path(item['local_path']))
    old = legacy_path(engine.download_dir, item)
    if not old.exists() and item['kind'] in {'archive', 'audio', 'image'}:
        old = legacy_path(engine.download_dir, dict(item, kind='file'))
    return old if old.exists() else engine.destination(item)


async def matches(path, size, digest):
    try:
        return path.is_file() and path.stat().st_size == size and await asyncio.to_thread(hash_file, path) == digest
    except OSError:
        return False


async def duplicate(engine, item, digest=None):
    if engine.duplicates == 'keep':
        return None
    for record in engine.catalog.duplicate(item, digest):
        path = windows_path(Path(record['local_path']))
        if (digest is None or digest == record['sha256']) and await matches(path, item['size'], record['sha256']):
            return path, record['sha256']
    return None


async def source(engine, item, peer):
    await engine.wait_for_telegram()
    if engine.catalog.chat(item['chat_id'])['noforwards']:
        raise DownloadError('PROTECTED', 'Grupo protegido pelo Telegram.')
    message = await asyncio.wait_for(engine.client.get_messages(peer, ids=item['message_id']), engine.stall_timeout)
    if not message:
        engine.mark_deleted(item['chat_id'], [item['message_id']])
        raise DownloadError('SOURCE_DELETED', 'Mensagem não retornada pelo Telegram.')
    if getattr(message, 'noforwards', False) or getattr(getattr(message, 'chat', None), 'noforwards', False):
        engine.ingest_message(item['chat_id'], message)
        raise DownloadError('PROTECTED', 'Mensagem ou grupo protegido pelo Telegram.')
    if not engine.permitted_user(message):
        raise DownloadError('NO_PERMISSION', 'Remetente fora da lista autorizada.')
    document = getattr(message, 'document', None)
    if not document:
        engine.mark_deleted(item['chat_id'], [item['message_id']], tombstone=False)
        raise DownloadError('SOURCE_DELETED', 'A mensagem não contém mais um documento.')
    if document.id != item['document_id'] or document.size != item['size']:
        engine.ingest_message(item['chat_id'], message)
        raise DownloadError('SOURCE_CHANGED', 'Documento substituído. O novo item entrou na fila.')
    return document


async def transfer(engine, item, document, partial, tracker):
    size = item['size']
    current = partial.stat().st_size if partial.exists() else 0
    count = current if current == size else min(current, size) // CHUNK * CHUNK
    if current > size:
        raise DownloadError('SIZE_MISMATCH', 'O arquivo temporário ultrapassa o tamanho esperado.')
    engine.reserve_space(item, partial.parent, size - count)
    tracker[0] = count
    digest = hashlib.sha256()
    last_tick, last_count = time.monotonic(), count
    with partial.open('r+b' if partial.exists() else 'w+b') as handle:
        handle.truncate(count)
        remaining = count
        while remaining:
            chunk = handle.read(min(CHUNK, remaining))
            if not chunk:
                raise DownloadError('SIZE_MISMATCH', 'O prefixo incompleto mudou durante a retomada.')
            digest.update(chunk)
            remaining -= len(chunk)
            if remaining % (8 * 1024 * 1024) < CHUNK:
                await asyncio.sleep(0)
        if count < size:
            stream = engine.client.iter_download(document, offset=count, request_size=CHUNK, file_size=size)
            try:
                while count < size:
                    await engine.limiter.acquire(min(CHUNK, size - count), lambda: engine.bandwidth)
                    await engine.wait_for_telegram()
                    try:
                        chunk = await asyncio.wait_for(anext(stream, None), engine.stall_timeout)
                    except TimeoutError as exc:
                        raise DownloadError('STALL', 'Watchdog: nenhum bloco recebido.') from exc
                    if not chunk or len(chunk) > size - count:
                        raise DownloadError('SIZE_MISMATCH', 'O Telegram enviou um bloco com tamanho inesperado.')
                    handle.write(chunk)
                    digest.update(chunk)
                    count += len(chunk)
                    tracker[0] = count
                    engine.record_bytes(item, len(chunk))
                    now = time.monotonic()
                    if now - last_tick >= 2 or count - last_count >= 8 * 1024 * 1024:
                        handle.flush()
                        engine.catalog.update(item, 'active', count, item['attempts'], active_only=True)
                        last_tick, last_count = now, count
            finally:
                await stream.close()
        handle.flush()
        os.fsync(handle.fileno())
    if partial.stat().st_size != size:
        raise DownloadError('SIZE_MISMATCH', 'A conferência do arquivo temporário falhou.')
    return digest.hexdigest()


def promote(engine, item, partial, target, digest, attempt):
    current = engine.catalog.item(item['chat_id'], item['message_id'])
    if current['status'] != 'active' or current['document_id'] != item['document_id']:
        with engine.catalog.db:
            engine.catalog.end_attempt(attempt, 0, 'INTERRUPTED')
        return
    if target.exists():
        target = next_target(target)
        # Keep the staging path predictable after an abrupt shutdown.
        new_partial = partial_path(target)
        partial.replace(new_partial)
        partial = new_partial
        engine.catalog.transfer_path(item, target)
    engine.catalog.stage_digest(item, digest)
    partial.replace(target)
    engine.catalog.complete(item, target, digest, attempt)


async def copy_duplicate(engine, item, match, target, partial, attempt):
    original, digest = match
    if engine.duplicates == 'skip' or original == target:
        engine.catalog.complete(item, original, digest, attempt)
        return
    partial.unlink(missing_ok=True)
    if engine.duplicates == 'hardlink':
        try:
            os.link(original, partial)
        except OSError:
            await copy_file(engine, item, original, partial)
    else:
        await copy_file(engine, item, original, partial)
    promote(engine, item, partial, target, digest, attempt)


async def copy_file(engine, item, origin, partial):
    engine.reserve_space(item, partial.parent, item['size'])
    with origin.open('rb') as reader, partial.open('xb') as writer:
        remaining = item['size']
        while chunk := reader.read(CHUNK):
            writer.write(chunk)
            remaining -= len(chunk)
            if remaining % (8 * 1024 * 1024) < CHUNK:
                await asyncio.sleep(0)
        writer.flush()
        os.fsync(writer.fileno())
    if remaining:
        partial.unlink(missing_ok=True)
        raise DownloadError('SIZE_MISMATCH', 'A cópia local mudou durante a duplicação.')


async def download(engine, item, peer):
    attempt = engine.catalog.start_attempt(item)
    tracker = [item['bytes']]
    try:
        target = engine.destination(item)
        partial = partial_path(target)
        async with engine.document_lock(item['document_id']):
            await engine.refresh_chat(item['chat_id'], peer)
            document = await source(engine, item, peer)
            target.parent.mkdir(parents=True, exist_ok=True)
            engine.catalog.transfer_path(item, target)
            if item['sha256'] and await matches(target, item['size'], item['sha256']):
                engine.catalog.complete(item, target, item['sha256'], attempt)
                return
            dedup = await duplicate(engine, item)
            if dedup:
                await copy_duplicate(engine, item, dedup, target, partial, attempt)
                return
            renewed = reconnected = False
            while True:
                try:
                    digest = await transfer(engine, item, document, partial, tracker)
                    break
                except Exception as exc:
                    code = error_code(exc)
                    if code == 'FILE_REF' and not renewed:
                        renewed = True
                        engine.log(item, 'FILE_REF', 'Renovando referência do documento.')
                    elif code in {'TRANSIENT_NET', 'STALL'} and not reconnected and await engine.reconnect_short():
                        reconnected = True
                        engine.log(item, 'RECONNECTED', 'Conexão recuperada durante a tentativa.')
                    else:
                        raise
                    document = await source(engine, item, peer)
            dedup = await duplicate(engine, item, digest)
            if dedup:
                partial.unlink(missing_ok=True)
                await copy_duplicate(engine, item, dedup, target, partial, attempt)
            else:
                promote(engine, item, partial, target, digest, attempt)
            engine.log(item, 'DONE', f'SHA-256 {digest}')
    except asyncio.CancelledError:
        engine.catalog.update(item, 'queued', tracker[0], item['attempts'], active_only=True)
        with engine.catalog.db:
            engine.catalog.end_attempt(attempt, tracker[0], 'INTERRUPTED')
        raise
    except Exception as exc:
        code = error_code(exc)
        detail = engine.redact(str(exc) or type(exc).__name__)[:600]
        status, next_time, count = 'failed', 0, item['attempts']
        if code == 'FLOOD_WAIT':
            engine.flood_wait(exc)
            status, next_time = 'queued', engine.cooldown
        elif code in {'PROTECTED', 'NO_PERMISSION'}:
            status = 'blocked'
            if code == 'NO_PERMISSION':
                engine.source_error(exc, item['chat_id'])
        elif code in {'DISK_FULL', 'SESSION_INVALID'}:
            status = 'queued'
            engine.source_error(exc, item['chat_id'])
        elif code in {'TRANSIENT_NET', 'STALL', 'FS_ERROR', 'SIZE_MISMATCH', 'FILE_REF'}:
            count += 1
            limit = 3 if code == 'FS_ERROR' else 2 if code == 'SIZE_MISMATCH' else 6
            if code == 'SIZE_MISMATCH':
                partial.unlink(missing_ok=True)
                tracker[0] = 0
            if count < limit:
                status, next_time = 'retry_wait', time.time() + retry_delay(count, code)
        message = MESSAGES.get(code, f'O Telegram pediu uma pausa de {exc.seconds} s.' if code == 'FLOOD_WAIT' else detail)
        engine.catalog.update(item, status, tracker[0], count, next_time, message, code, detail, active_only=True)
        with engine.catalog.db:
            engine.catalog.end_attempt(attempt, tracker[0], code, detail)
        engine.log(item, code, detail)
    finally:
        engine.release_space(item)
