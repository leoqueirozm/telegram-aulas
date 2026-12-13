import asyncio
import datetime as dt
import time
from pathlib import Path

from telethon import types

from core.errors import MESSAGES, error_code


VIDEO_SUFFIXES = {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v', '.wmv', '.mpeg', '.mpg', '.3gp', '.ts', '.flv'}
ARCHIVE_SUFFIXES = {'.zip', '.7z', '.rar', '.tar', '.gz', '.bz2', '.xz'}


def document_info(chat_id, message, forum=False):
    document = getattr(message, 'document', None)
    if not isinstance(document, types.Document) or document.size is None:
        return None
    file = message.file
    original = file.name or ''
    mime = (document.mime_type or '').lower().split(';')[0].strip()
    suffix = Path(original).suffix.lower()
    attributes = document.attributes
    video = next((attr for attr in attributes if isinstance(attr, types.DocumentAttributeVideo)), None)
    audio = next((attr for attr in attributes if isinstance(attr, types.DocumentAttributeAudio)), None)
    if any(isinstance(attr, types.DocumentAttributeAnimated) for attr in attributes):
        kind, extension = 'file', '.mp4'
    elif mime == 'application/pdf' or suffix == '.pdf':
        kind, extension = 'pdf', '.pdf'
    elif mime.startswith('video/') or video or suffix in VIDEO_SUFFIXES:
        kind, extension = 'video', '.mp4'
    elif mime.startswith('audio/') or audio:
        kind, extension = 'audio', '.ogg' if audio and audio.voice else '.mp3'
    elif mime.startswith('image/'):
        kind, extension = 'image', '.img'
    elif suffix in ARCHIVE_SUFFIXES or mime in {'application/zip', 'application/x-7z-compressed', 'application/vnd.rar'}:
        kind, extension = 'archive', '.bin'
    else:
        kind, extension = 'file', '.bin'
    reply = getattr(message, 'reply_to', None)
    action = getattr(message, 'action', None)
    topic = getattr(reply, 'reply_to_top_id', None) or getattr(reply, 'reply_to_msg_id', None) if getattr(reply, 'forum_topic', False) else None
    if forum and topic is None:
        topic = 1
    sent = message.date.isoformat()
    name = original or f'{message.date:%Y%m%dT%H%M%S}_{chat_id}_{message.id}{file.ext or extension}'
    edited = getattr(message, 'edit_date', None)
    return dict(chat_id=chat_id, message_id=message.id, document_id=document.id, name=name, orig_name=original or None,
                kind=kind, size=document.size, sent=sent, ext=Path(name).suffix, mime=mime,
                topic_id=topic, topic_title=getattr(action, 'title', None) or ('Geral' if topic == 1 else None),
                grouped_id=getattr(message, 'grouped_id', None), edit_date=edited.isoformat() if edited else None,
                caption=getattr(message, 'message', '') or '', protected=bool(getattr(message, 'noforwards', False)),
                duration=getattr(video or audio, 'duration', None), width=getattr(video, 'w', None),
                height=getattr(video, 'h', None), audio_kind=('voz' if audio.voice else 'música') if audio else None)


async def scan(engine, chat_id, peer):
    engine.scan_status[chat_id] = 'Sincronizando histórico…'
    cursor = engine.catalog.chat(chat_id)['cursor']
    documents, count = [], 0
    try:
        await engine.refresh_chat(chat_id, peer)
        stream = engine.client.iter_messages(peer, min_id=cursor, reverse=True, wait_time=1)
        while True:
            await engine.wait_for_telegram()
            message = await anext(stream, None)
            if message is None:
                break
            engine.capture_topic(chat_id, message)
            item = document_info(chat_id, message, engine.catalog.chat(chat_id)['is_forum'])
            if item and engine.permitted_user(message):
                documents.append(item)
            cursor = message.id
            count += 1
            if count == 50:
                engine.ingest(chat_id, cursor, documents)
                documents, count = [], 0
        engine.ingest(chat_id, cursor, documents, complete=True)
        documents, count = [], 0
        engine.scan_status[chat_id] = 'Sincronizado às ' + time.strftime('%H:%M:%S')
        if time.time() - engine.catalog.chat(chat_id)['last_reconcile'] >= engine.reconcile_interval:
            await reconcile(engine, chat_id, peer)
    except asyncio.CancelledError:
        if documents or count:
            engine.ingest(chat_id, cursor, documents)
        raise
    except Exception as exc:
        engine.ingest(chat_id, cursor, documents)
        code = error_code(exc)
        engine.source_error(exc, chat_id)
        engine.next_scan[chat_id] = engine.cooldown if code == 'FLOOD_WAIT' else time.time() + 30
        engine.scan_status[chat_id] = MESSAGES.get(code, 'Sincronização interrompida. Nova tentativa agendada.')


async def reconcile(engine, chat_id, peer, verify=False, ids=None):
    if hasattr(engine.client, 'get_entity'):
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
        seen, documents, floor = set(), [], None
        count = 0
        # Bound by at least 500 recent messages, extending until the 30-day cutoff.
        stream = engine.client.iter_messages(peer, wait_time=1)
        while True:
            await engine.wait_for_telegram()
            message = await anext(stream, None)
            if message is None:
                floor = 0
                break
            if count >= 500 and message.date < cutoff:
                break
            floor = message.id
            count += 1
            seen.add(message.id)
            engine.capture_topic(chat_id, message)
            item = document_info(chat_id, message, engine.catalog.chat(chat_id)['is_forum'])
            if item and engine.permitted_user(message):
                documents.append(item)
            elif engine.catalog.item(chat_id, message.id):
                engine.mark_deleted(chat_id, [message.id], tombstone=False)
            if len(documents) >= 50:
                engine.ingest(chat_id, None, documents)
                documents = []
        engine.ingest(chat_id, None, documents)
        cursor = engine.catalog.chat(chat_id)['cursor']
        candidates = engine.catalog.db.execute('''SELECT message_id FROM media WHERE chat_id=? AND message_id>=?
            AND message_id<=? AND source_deleted=0''', (chat_id, floor, cursor)).fetchall()
        missing = [row[0] for row in candidates if row[0] not in seen]
        for index in range(0, len(missing), 100):
            await engine.wait_for_telegram()
            batch = missing[index:index + 100]
            response = await engine.client.get_messages(peer, ids=batch)
            engine.mark_deleted(chat_id, [mid for mid, message in zip(batch, response) if not message])
    await engine.verify_local(chat_id, verify=verify, ids=ids)
    engine.catalog.set_chat(chat_id, last_reconcile=time.time())
