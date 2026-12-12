import asyncio
import os
import time
from pathlib import Path

from telethon import TelegramClient, errors, types

from catalog import Catalog, file_path


CHUNK = 512 * 1024
SCAN_INTERVAL = 120
MAX_ATTEMPTS = 6
PARALLEL_DOWNLOADS = 2


class SourceUnavailable(Exception):
    pass


def describe(exc):
    messages = {
        'ApiIdInvalidError': 'Confira o API ID e o API Hash.',
        'PhoneNumberInvalidError': 'Confira o telefone com código do país e DDD.',
        'PhoneCodeInvalidError': 'O código informado é inválido.',
        'PhoneCodeExpiredError': 'O código expirou. Clique em Reenviar código.',
        'PasswordHashInvalidError': 'A senha da verificação em duas etapas é inválida.',
        'AuthKeyUnregisteredError': 'A sessão perdeu o acesso. Reinicie o aplicativo e entre novamente.',
        'ChannelPrivateError': 'A conta perdeu o acesso a este grupo.',
        'FileReferenceExpiredError': 'O Telegram expirou a referência do arquivo.',
    }
    if isinstance(exc, errors.FloodWaitError):
        return f'O Telegram pediu uma pausa de {exc.seconds} s.'
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return 'A conexão com o Telegram foi interrompida.'
    return messages.get(type(exc).__name__, str(exc) or type(exc).__name__)


def document_info(chat_id, message):
    document = getattr(message, 'document', None)
    if not isinstance(document, types.Document) or document.size is None:
        return None
    file = message.file
    name = file.name or ''
    mime = document.mime_type.lower()
    suffix = Path(name).suffix.lower()
    if mime.startswith('video/') or message.video or suffix in {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v', '.wmv', '.mpeg', '.mpg', '.3gp', '.ts', '.flv'}:
        kind = 'video'
        fallback = '.mp4'
    elif mime == 'application/pdf' or suffix == '.pdf':
        kind = 'pdf'
        fallback = '.pdf'
    else:
        kind = 'file'
        fallback = '.bin'
    name = name or f"{'Vídeo' if kind == 'video' else 'Arquivo'} {message.id}{file.ext or fallback}"
    return dict(chat_id=chat_id, message_id=message.id, document_id=document.id,
                name=name, kind=kind, size=document.size, sent=message.date.isoformat())


class Engine:
    def __init__(self, data_dir, download_dir, emit):
        self.catalog = Catalog(data_dir / 'catalogo.sqlite3')
        self.session_path = data_dir / 'telegram'
        self.download_dir = download_dir
        self.emit = emit
        self.client = None
        self.authorized = False
        self.phone = ''
        self.code_hash = None
        self.chats = {}
        self.chat_id = None
        self.jobs = {}
        self.scan_task = None
        self.next_scan = float('inf')
        self.scan_status = ''
        self.cooldown = float(self.catalog.setting('cooldown', '0'))
        self.scheduler = asyncio.create_task(self.run_queue())

    async def restore(self):
        api_id = self.catalog.setting('api_id')
        api_hash = self.catalog.setting('api_hash')
        self.emit('login', ('credentials', api_id, api_hash))
        if api_id and api_hash:
            await self.connect(int(api_id), api_hash)
            if self.authorized:
                await self.load_chats()

    async def connect(self, api_id, api_hash):
        if self.client:
            await self.client.disconnect()
        self.client = TelegramClient(str(self.session_path), api_id, api_hash, receive_updates=False,
                                     flood_sleep_threshold=0, raise_last_call_error=True)
        await self.client.connect()
        self.authorized = await self.client.is_user_authorized()

    async def send_code(self, api_id, api_hash, phone):
        api_id = int(api_id)
        if not 0 < api_id < 2**31 or len(api_hash) != 32 or any(c not in '0123456789abcdefABCDEF' for c in api_hash):
            raise ValueError('Informe um API ID válido e um API Hash de 32 caracteres.')
        await self.connect(api_id, api_hash)
        if not self.authorized:
            sent = await self.client.send_code_request(phone)
            self.phone, self.code_hash = phone, sent.phone_code_hash
        self.catalog.save_setting('api_id', api_id)
        self.catalog.save_setting('api_hash', api_hash)
        if self.authorized:
            await self.load_chats()
        else:
            self.emit('login', ('code',))

    async def verify(self, code=None, password=None):
        try:
            if password is None:
                await self.client.sign_in(phone=self.phone, code=code, phone_code_hash=self.code_hash)
            else:
                await self.client.sign_in(password=password)
        except errors.SessionPasswordNeededError:
            self.emit('login', ('password',))
            return
        self.authorized = True
        await self.load_chats()

    async def load_chats(self):
        if not self.authorized:
            return
        self.emit('login', ('authorized',))
        await self.wait_for_telegram()
        available = {}
        async for dialog in self.client.iter_dialogs():
            if dialog.is_group or dialog.is_channel:
                available[dialog.id] = (dialog.name or str(dialog.id), dialog.input_entity)
                self.catalog.remember_chat(dialog.id, available[dialog.id][0])
        self.chats = available
        self.emit('chats', [(cid, name) for cid, (name, _) in available.items()])
        last = int(self.catalog.setting('active_chat', '0'))
        if self.chat_id is None and last in available:
            self.select(last)

    def select(self, chat_id):
        if chat_id == self.chat_id:
            return
        if chat_id not in self.chats:
            raise ValueError('Atualize a lista de grupos e escolha um grupo disponível.')
        if self.scan_task and not self.scan_task.done():
            self.scan_task.cancel()
        for job in self.jobs.values():
            job.cancel()
        self.chat_id = chat_id
        self.catalog.save_setting('active_chat', chat_id)
        self.next_scan = 0
        self.scan_status = 'Aguardando sincronização'
        self.emit('selected', chat_id)

    def command(self, chat_id, action, value=None):
        if chat_id != self.chat_id or chat_id is None:
            return
        if action == 'scan':
            self.next_scan = 0
        elif action == 'automatic':
            self.catalog.automatic(chat_id, bool(value))
        elif action == 'pause':
            self.catalog.pause(chat_id, bool(value))
            if value:
                for job in self.jobs.values():
                    job.cancel()
        elif action == 'all':
            self.catalog.enqueue_all(chat_id)
            if self.scan_task is None or self.scan_task.done():
                self.next_scan = 0
        elif action == 'selected':
            self.catalog.enqueue(chat_id, 'new', value)
            self.catalog.enqueue(chat_id, 'failed', value)
        elif action == 'retry':
            self.catalog.enqueue(chat_id, 'failed')

    def snapshot(self, revision, chat_id, kind, status, search, page, size):
        if chat_id != self.chat_id or chat_id is None:
            self.emit('snapshot', (revision, None))
            return
        summary, count, page, rows = self.catalog.view(chat_id, kind, status, search, page, size)
        cooldown = max(0, int(self.cooldown - time.time() + 0.99))
        self.emit('snapshot', (revision, (chat_id, summary, count, page, rows, dict(self.catalog.chat(chat_id)), self.scan_status, cooldown)))

    def flood_wait(self, exc):
        self.cooldown = max(self.cooldown, time.time() + exc.seconds + 1)
        self.catalog.save_setting('cooldown', self.cooldown)

    async def wait_for_telegram(self):
        while self.cooldown > time.time():
            await asyncio.sleep(self.cooldown - time.time())

    async def scan(self, chat_id, peer):
        self.scan_status = 'Sincronizando histórico…'
        cursor = self.catalog.chat(chat_id)['cursor']
        documents, batch_count = [], 0
        try:
            stream = self.client.iter_messages(peer, min_id=cursor, reverse=True, wait_time=1)
            while True:
                await self.wait_for_telegram()
                message = await anext(stream, None)
                if message is None:
                    break
                item = document_info(chat_id, message)
                if item:
                    documents.append(item)
                cursor = message.id
                batch_count += 1
                if batch_count == 50:
                    self.catalog.ingest(chat_id, cursor, documents)
                    documents, batch_count = [], 0
            self.catalog.ingest(chat_id, cursor, documents, complete=True)
            self.scan_status = 'Sincronizado às ' + time.strftime('%H:%M:%S')
        except asyncio.CancelledError:
            self.catalog.ingest(chat_id, cursor, documents)
            raise
        except Exception as exc:
            self.catalog.ingest(chat_id, cursor, documents)
            if isinstance(exc, errors.FloodWaitError):
                self.flood_wait(exc)
                self.next_scan = self.cooldown
            else:
                self.next_scan = time.time() + 30
            self.scan_status = 'Sincronização interrompida. ' + describe(exc)

    async def run_queue(self):
        while True:
            await asyncio.sleep(0.35)
            if self.chat_id is None or time.time() < self.cooldown:
                continue
            if self.chat_id not in self.chats:
                continue
            if self.scan_task is None or self.scan_task.done():
                if time.time() >= self.next_scan:
                    self.next_scan = time.time() + SCAN_INTERVAL
                    self.scan_task = asyncio.create_task(self.scan(self.chat_id, self.chats[self.chat_id][1]))
            if self.catalog.chat(self.chat_id)['paused'] or len(self.jobs) >= PARALLEL_DOWNLOADS:
                continue
            for item in self.catalog.ready(self.chat_id, PARALLEL_DOWNLOADS - len(self.jobs)):
                key = (item['chat_id'], item['message_id'])
                if key in self.jobs:
                    continue
                self.catalog.update(item, 'active', item['bytes'], item['attempts'])
                self.jobs[key] = asyncio.create_task(self.download(item, self.chats[self.chat_id][1]))
                self.jobs[key].add_done_callback(lambda task, job_key=key: self.job_finished(job_key, task))

    def job_finished(self, key, task):
        self.jobs.pop(key, None)
        if task.cancelled():
            # Covers cancellation before the coroutine got its first turn.
            with self.catalog.db:
                self.catalog.db.execute("UPDATE media SET status = 'queued' WHERE chat_id = ? AND message_id = ? AND status = 'active'", key)
        elif task.exception():
            self.emit('error', describe(task.exception()))

    async def download(self, item, peer):
        count, attempts = item['bytes'], item['attempts']
        target = file_path(self.download_dir, item)
        partial = target.with_name(target.name + '.part')
        size = item['size']
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.stat().st_size == size:
                self.catalog.update(item, 'done', size)
                return
            count = partial.stat().st_size if partial.exists() else 0
            if count != size or not partial.exists():
                await self.wait_for_telegram()
                message = await self.client.get_messages(peer, ids=item['message_id'])
                document = getattr(message, 'document', None)
                if not document or document.id != item['document_id'] or document.size != size:
                    raise SourceUnavailable('O arquivo original foi removido, substituído ou ficou indisponível.')
                count = min(count, size) // CHUNK * CHUNK
                last_update = 0
                mode = 'r+b' if partial.exists() else 'wb'
                with partial.open(mode) as handle:
                    handle.truncate(count)
                    handle.seek(count)
                    stream = self.client.iter_download(document, offset=count, request_size=CHUNK, file_size=size)
                    try:
                        while count < size:
                            await self.wait_for_telegram()
                            chunk = await anext(stream, None)
                            if not chunk or len(chunk) > size - count:
                                raise ConnectionError('O Telegram devolveu um arquivo incompleto.')
                            handle.write(chunk)
                            count += len(chunk)
                            if time.monotonic() - last_update > 0.7:
                                handle.flush()
                                self.catalog.update(item, 'active', count, attempts)
                                last_update = time.monotonic()
                    finally:
                        await stream.close()
                    handle.flush()
                    os.fsync(handle.fileno())
            if partial.stat().st_size != size:
                raise ConnectionError('O tamanho recebido difere do catálogo.')
            partial.replace(target)
            self.catalog.update(item, 'done', size)
        except asyncio.CancelledError:
            self.catalog.update(item, 'queued', count, attempts)
            raise
        except errors.FloodWaitError as exc:
            self.flood_wait(exc)
            self.catalog.update(item, 'queued', count, attempts, self.cooldown, describe(exc))
        except Exception as exc:
            attempts += 1
            transient = isinstance(exc, (TimeoutError, ConnectionError, errors.FileReferenceExpiredError))
            transient = transient or (isinstance(exc, errors.RPCError) and (exc.code or 0) >= 500)
            if transient and attempts < MAX_ATTEMPTS:
                self.catalog.update(item, 'queued', count, attempts, time.time() + 2**attempts, describe(exc))
            else:
                self.catalog.update(item, 'failed', count, attempts, error=describe(exc))

    async def close(self):
        tasks = [self.scheduler, *self.jobs.values()]
        if self.scan_task is not None:
            tasks.append(self.scan_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.client:
            await self.client.disconnect()
        self.catalog.db.close()
