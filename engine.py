import asyncio
import json
import re
import time
from collections import deque
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from weakref import WeakValueDictionary

from telethon import TelegramClient, errors, events, types
from telethon.sessions import StringSession

from catalog import Catalog
from core import VERSION
from core.diagnostics import export_diagnostic, export_index, setup
from core.downloader import CHUNK as CHUNK
from core.downloader import available_disk, download, existing_location, hash_file, partial_path
from core.errors import DownloadError, MESSAGES, error_code
from core.paths import FOLDERS, file_path, legacy_path, validate_template, windows_path
from core.scheduler import Bandwidth, round_robin
from core.secrets import Vault, restore_updates, snapshot_updates
from core.sync import document_info, reconcile, scan


def describe(exc):
    messages = {'ApiIdInvalidError': 'Confira o API ID e o API Hash.',
                'PhoneNumberInvalidError': 'Confira o telefone com código do país e DDD.',
                'PhoneCodeInvalidError': 'O código informado é inválido.',
                'PhoneCodeExpiredError': 'O código expirou. Clique em Reenviar código.',
                'PasswordHashInvalidError': 'A senha da verificação em duas etapas é inválida.'}
    if isinstance(exc, errors.FloodWaitError):
        return f'O Telegram pediu uma pausa de {exc.seconds} s.'
    return messages.get(type(exc).__name__) or MESSAGES.get(error_code(exc)) or (
        str(exc) if isinstance(exc, (ValueError, OSError, RuntimeError)) else type(exc).__name__)


class Engine:
    def __init__(self, data_dir, download_dir, emit, user_ids=None, chat_ids=None, run_downloads=True):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.download_dir = download_dir
        self.emit = emit
        self.catalog = Catalog(data_dir / 'catalogo.sqlite3')
        self.log_dir = data_dir / 'logs'
        self.logger = setup(self.log_dir)
        self.vault = Vault(data_dir)
        self.credentials = self.vault.migrate(self.catalog, data_dir / 'telegram.session')
        self.client = None
        self.authorized = False
        self.phone = ''
        self.code_hash = None
        self.user_ids, self.chat_ids = user_ids, chat_ids
        self.run_downloads = run_downloads
        self.chats = {}
        self.updates_ready = False
        self.pending_updates = deque(maxlen=5000)
        self.chat_id = None
        self.jobs = {}
        self.scans = {}
        self.next_scan = {}
        self.scan_status = {}
        self.previous_chat = None
        self.cooldown = float(self.catalog.setting('cooldown', '0'))
        self.global_pause = self.catalog.setting('global_pause', '')
        self.concurrency = int(self.catalog.setting('concurrency', '2'))
        self.bandwidth = int(self.catalog.setting('bandwidth', '0'))
        self.margin = int(self.catalog.setting('disk_margin', str(1024**3)))
        self.scan_interval = int(self.catalog.setting('scan_interval', '120'))
        self.reconcile_interval = int(self.catalog.setting('reconcile_interval', '21600'))
        self.stall_timeout = 60
        self.duplicates = self.catalog.setting('duplicates', 'hardlink')
        self.template = self.catalog.setting('template', '')
        self.limiter = Bandwidth(CHUNK)
        self.reconnect_lock = asyncio.Lock()
        self.reservations = {}
        self.locks = WeakValueDictionary()
        self.transfers = deque()
        self.scheduler = asyncio.create_task(self.run_queue())
        self.audit = asyncio.create_task(self.check_catalog())

    async def check_catalog(self):
        ids = self.catalog.db.execute("SELECT DISTINCT chat_id FROM media WHERE status='done'").fetchall()
        for (chat_id,) in ids:
            try:
                await self.verify_local(chat_id)
            except OSError as exc:
                self.log({'chat_id': chat_id, 'message_id': '-'}, 'FS_ERROR', type(exc).__name__)

    async def restore(self):
        api_id, api_hash = self.credentials.get('api_id'), self.credentials.get('api_hash')
        if api_id and api_hash and self.credentials.get('session'):
            await self.connect(int(api_id), api_hash)
            if self.authorized:
                await self.load_chats()
                return
        self.emit('login', ('credentials', api_id or '', api_hash or ''))

    async def connect(self, api_id, api_hash, session=None):
        if self.client:
            await self.client.disconnect()
        session = self.credentials.get('session', '') if session is None else session
        self.updates_ready = False
        self.pending_updates.clear()
        memory_session = StringSession(session)
        if session and session == self.credentials.get('session'):
            restore_updates(memory_session, self.credentials)
        self.client = TelegramClient(memory_session, api_id, api_hash, receive_updates=True, catch_up=True,
                                     sequential_updates=True, flood_sleep_threshold=0, raise_last_call_error=True)
        self.client.add_event_handler(self.telegram_message, events.NewMessage())
        self.client.add_event_handler(self.telegram_message, events.MessageEdited())
        self.client.add_event_handler(self.telegram_deleted, events.MessageDeleted())
        await self.wait_for_telegram()
        await self.client.connect()
        self.authorized = await self.client.is_user_authorized()

    async def send_code(self, api_id, api_hash, phone):
        api_id = int(api_id)
        if not 0 < api_id < 2**31 or len(api_hash) != 32 or any(c not in '0123456789abcdefABCDEF' for c in api_hash):
            raise ValueError('Informe um API ID válido e um API Hash de 32 caracteres.')
        if not self.client or self.phone != phone or self.credentials.get('api_id') != api_id or self.credentials.get('api_hash') != api_hash:
            await self.connect(api_id, api_hash, session='')
        if not self.authorized:
            await self.wait_for_telegram()
            sent = await self.client.send_code_request(phone)
            self.phone, self.code_hash = phone, sent.phone_code_hash
        self.credentials = {'api_id': api_id, 'api_hash': api_hash, 'session': ''}
        self.vault.save(self.credentials)
        if self.authorized:
            await self.finish_login()
        else:
            self.emit('login', ('code',))

    async def verify(self, code=None, password=None):
        try:
            await self.wait_for_telegram()
            if password is None:
                await self.client.sign_in(phone=self.phone, code=code, phone_code_hash=self.code_hash)
            else:
                await self.client.sign_in(password=password)
        except errors.SessionPasswordNeededError:
            self.emit('login', ('password',))
            return
        self.authorized = True
        await self.finish_login()

    async def bind_account(self):
        user = await self.client.get_me()
        if not user:
            raise DownloadError('SESSION_INVALID', 'Sessão não autorizada.')
        previous = self.catalog.setting('account_id')
        if previous and previous != str(user.id):
            self.authorized = False
            await self.client.disconnect()
            raise ValueError('Este catálogo pertence a outra conta. Use um diretório de dados separado na CLI.')
        self.catalog.save_setting('account_id', user.id)

    async def finish_login(self):
        await self.bind_account()
        self.phone, self.code_hash = '', None
        self.credentials['session'] = self.client.session.save()
        self.vault.save(self.credentials)
        if self.global_pause == 'SESSION_INVALID':
            self.set_pause('')
        await self.load_chats()

    async def logout(self):
        tasks = [*self.jobs.values(), *self.scans.values()]
        self.authorized = False
        self.cancel()
        for task in self.scans.values():
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if self.client:
                await self.wait_for_telegram()
                if not await self.client.log_out():
                    raise ValueError('O Telegram não confirmou a revogação da sessão.')
        finally:
            if self.client:
                await self.client.disconnect()
            self.client = None
            self.phone, self.code_hash = '', None
            self.credentials.clear()
            self.vault.clear()
            self.chats.clear()
            self.chat_id = None
            self.emit('login', ('credentials', '', ''))

    def permitted_user(self, message):
        return self.user_ids is None or not self.user_ids or getattr(message, 'sender_id', None) in self.user_ids

    async def load_chats(self):
        if not self.authorized:
            return
        await self.wait_for_telegram()
        await self.bind_account()
        self.emit('login', ('authorized',))
        available = {}
        async for dialog in self.client.iter_dialogs():
            await self.wait_for_telegram()
            if self.chat_ids is not None and dialog.id not in self.chat_ids:
                continue
            if dialog.is_group or dialog.is_channel or (self.chat_ids is not None and dialog.is_user):
                entity = dialog.entity
                title = dialog.name or str(dialog.id)
                available[dialog.id] = (title, dialog.input_entity)
                self.catalog.remember_chat(dialog.id, title, 'group' if dialog.is_group else 'channel' if dialog.is_channel else 'user',
                                           bool(getattr(entity, 'forum', False)), bool(getattr(entity, 'noforwards', False)))
        self.chats = available
        self.updates_ready = True
        while self.pending_updates:
            handler, event = self.pending_updates.popleft()
            await handler(event)
        self.emit('chats', [(cid, name) for cid, (name, _) in available.items()])
        last = int(self.catalog.setting('active_chat', '0'))
        if self.chat_id is None and (last in available or (last == 0 and self.catalog.monitored())):
            self.select(last)
        if hasattr(self.client, 'catch_up'):
            await self.client.catch_up()

    async def refresh_chat(self, chat_id, peer):
        if hasattr(self.client, 'get_entity'):
            await self.wait_for_telegram()
            entity = await asyncio.wait_for(self.client.get_entity(peer), self.stall_timeout)
            if isinstance(entity, (types.ChatForbidden, types.ChannelForbidden)):
                raise DownloadError('NO_PERMISSION', 'O Telegram retornou um grupo inacessível.')
            chat = self.catalog.chat(chat_id)
            self.catalog.remember_chat(chat_id, chat['title'], chat['kind'], bool(getattr(entity, 'forum', False)),
                                       bool(getattr(entity, 'noforwards', False)))
            if getattr(entity, 'noforwards', False):
                self.cancel(chat_id)

    def select(self, chat_id):
        if chat_id is None:
            self.chat_id = None
            self.emit('selected', None)
            return
        if chat_id == 0:
            self.chat_id = 0
            self.catalog.save_setting('active_chat', 0)
            self.emit('selected', 0)
            return
        if chat_id not in self.chats:
            raise ValueError('Atualize a lista de grupos e escolha um grupo disponível.')
        self.chat_id = chat_id
        self.catalog.watch(chat_id)
        self.catalog.save_setting('active_chat', chat_id)
        self.next_scan.setdefault(chat_id, 0)
        self.scan_status.setdefault(chat_id, 'Aguardando sincronização')
        self.emit('selected', chat_id)

    def cancel(self, chat_id=None, ids=None):
        current = asyncio.current_task()
        for (cid, mid), task in self.jobs.items():
            if task is not current and (chat_id is None or cid == chat_id) and (ids is None or mid in ids):
                task.cancel()

    def set_pause(self, reason):
        self.global_pause = reason
        self.catalog.save_setting('global_pause', reason)
        if reason:
            self.cancel()

    def command(self, chat_id, action, value=None):
        if action == 'global_pause':
            if not value and self.global_pause == 'SESSION_INVALID' and not self.authorized:
                raise ValueError('Autorize sua conta para retomar a fila.')
            self.set_pause('USER' if value else '')
            return
        if chat_id == 0:
            if action in {'all', 'scan', 'retry'}:
                for chat in self.catalog.monitored():
                    self.command(chat['id'], action, value)
            return
        if chat_id is None or chat_id not in self.chats:
            return
        self.catalog.watch(chat_id)
        if action == 'scan':
            self.next_scan[chat_id] = 0
        elif action == 'automatic':
            self.catalog.automatic(chat_id, bool(value))
        elif action == 'pause':
            self.catalog.pause(chat_id, bool(value))
            if value:
                self.cancel(chat_id)
            else:
                self.catalog.enqueue(chat_id, 'blocked')
                self.next_scan[chat_id] = 0
        elif action == 'all':
            self.catalog.enqueue_all(chat_id)
            if chat_id not in self.scans:
                self.next_scan[chat_id] = 0
        elif action in {'selected', 'retry', 'redownload'}:
            for state in {'selected': ('new', 'failed', 'skipped'), 'retry': ('failed',), 'redownload': ('missing',)}[action]:
                self.catalog.enqueue(chat_id, state, value)
        elif action == 'priority':
            self.catalog.prioritize(chat_id, value)
            self.catalog.enqueue(chat_id, 'new', value)
        elif action == 'skip':
            self.catalog.skip(chat_id, value)
            self.cancel(chat_id, value)

    def configure(self, values, chat_id=None, group_path='', group_priority=0):
        if not values:
            self.emit('configured', self.settings())
            return
        numbers = {'concurrency': (1, 4), 'bandwidth': (0, 2**40), 'disk_margin': (0, 2**50),
                   'scan_interval': (5, 86400), 'reconcile_interval': (60, 604800)}
        validated = {}
        for key, value in values.items():
            if key in numbers:
                low, high = numbers[key]
                value = int(value)
                if not low <= value <= high:
                    raise ValueError(f'{key} deve ficar entre {low} e {high}.')
            elif key == 'duplicates' and value not in {'keep', 'hardlink', 'copy', 'skip'}:
                raise ValueError('Política de duplicação inválida.')
            elif key == 'template' and value:
                validate_template(value)
            elif key == 'destination' and value:
                value = str(Path(value).expanduser().absolute())
            elif key == 'tray':
                value = int(bool(value))
            if key in numbers or key in {'duplicates', 'template', 'destination', 'tray'}:
                validated[key] = value
        if validated:
            with self.catalog.db:
                self.catalog.db.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)', ((key, str(value)) for key, value in validated.items()))
        for key, value in validated.items():
            if key not in {'destination', 'tray'}:
                setattr(self, 'margin' if key == 'disk_margin' else key, value)
        if chat_id is not None:
            self.configure_group(chat_id, group_path, group_priority)
        self.emit('notice', 'Configurações salvas.')

    def settings(self):
        return dict(concurrency=self.concurrency, bandwidth=self.bandwidth, disk_margin=self.margin,
                    scan_interval=self.scan_interval, reconcile_interval=self.reconcile_interval, duplicates=self.duplicates,
                    template=self.template, destination=self.catalog.setting('destination'), tray=self.catalog.setting('tray', '1') == '1')

    def configure_group(self, chat_id, destination, priority):
        self.catalog.set_chat(chat_id, destination=str(Path(destination).expanduser().absolute()) if destination else '', priority=int(priority))

    def destination(self, item):
        if item['transfer_path']:
            return windows_path(Path(item['transfer_path']))
        old = legacy_path(self.download_dir, item)
        if not partial_path(old).exists() and item['kind'] in {'archive', 'audio', 'image'}:
            old = legacy_path(self.download_dir, dict(item, kind='file'))
        if partial_path(old).exists():
            return old
        destination = self.catalog.chat(item['chat_id'])['destination'] or self.catalog.setting('destination')
        return file_path(Path(destination) if destination else self.download_dir, item, self.template)

    def document_lock(self, document_id):
        return self.locks.setdefault(document_id, asyncio.Lock())

    def reserve_space(self, item, path, remaining):
        if not remaining:
            return
        volume = path.anchor.casefold()
        key = self.catalog.identity(item)
        reserved = sum(amount for other, (drive, amount) in self.reservations.items() if drive == volume and other != key)
        if available_disk(path) < remaining + reserved + self.margin:
            raise DownloadError('DISK_FULL', 'Espaço livre abaixo da margem configurada.')
        self.reservations[key] = (volume, remaining)

    def release_space(self, item):
        self.reservations.pop(self.catalog.identity(item), None)

    def record_bytes(self, item, amount):
        key = self.catalog.identity(item)
        if key in self.reservations:
            volume, remaining = self.reservations[key]
            self.reservations[key] = (volume, max(0, remaining - amount))
        self.transfers.append((time.monotonic(), key, amount))
        self.prune_samples()

    def prune_samples(self):
        while self.transfers and time.monotonic() - self.transfers[0][0] > 10:
            self.transfers.popleft()

    def snapshot(self, revision, chat_id, kind, status, search, page, size, topic='', date_from='', date_to=''):
        current = dict(self.catalog.chat(chat_id) or {})
        if chat_id != self.chat_id or (chat_id != 0 and not current):
            self.emit('snapshot', (revision, None))
            return
        if chat_id is None:
            self.emit('snapshot', (revision, None))
            return
        summary, count, page, rows = self.catalog.view(chat_id, kind, status, search, page, size, topic, date_from, date_to)
        self.prune_samples()
        samples = {}
        for _, key, amount in self.transfers:
            samples[key] = samples.get(key, 0) + amount / 10
        for row in rows:
            row['speed'] = samples.get(self.catalog.identity(row), 0) if row['status'] == 'active' else 0
        counts, remaining, pending_bytes, done_bytes = self.catalog.reader.execute('''SELECT
            sum(status IN ('queued','retry_wait','active')),
            coalesce(sum(CASE WHEN status IN ('queued','retry_wait','active') THEN max(size-bytes,0) END),0),
            coalesce(sum(CASE WHEN status IN ('queued','retry_wait','active') THEN size END),0),
            coalesce(sum(CASE WHEN status='done' THEN size END),0)
            FROM media WHERE status IN ('queued','retry_wait','active','done')
            AND chat_id IN (SELECT id FROM chats WHERE monitored=1)''').fetchone()
        transfers = []
        for row in self.catalog.reader.execute('''SELECT chat_id,message_id,document_id,name,size,bytes FROM media WHERE status='active' ORDER BY chat_id,message_id'''):
            transfers.append(dict(row, speed=samples.get(self.catalog.identity(row), 0)))
        chat = dict(current, global_pause=self.global_pause, concurrency=self.concurrency,
                    tray=self.catalog.setting('tray', '1') == '1',
                    global_destination=self.catalog.setting('destination'),
                    global_speed=sum(item['speed'] for item in transfers), global_count=counts or 0, remaining=remaining,
                    global_pending_bytes=pending_bytes, global_done_bytes=done_bytes, transfers=transfers,
                    kinds=self.catalog.kinds(chat_id),
                    free_disk=available_disk(Path(current.get('destination') or self.catalog.setting('destination') or self.download_dir)),
                    topics=[dict(row) for row in self.catalog.db.execute('SELECT topic_id,title FROM topics WHERE chat_id=? ORDER BY title', (chat_id,))])
        cooldown = max(0, int(self.cooldown - time.time() + 0.99))
        status_text = 'Grupos monitorados' if chat_id == 0 else self.scan_status.get(chat_id, '')
        self.emit('snapshot', (revision, (chat_id, summary, count, page, rows, chat, status_text, cooldown)))

    def mark_matching(self, revision, chat_id, kind, status, search, topic='', date_from='', date_to=''):
        if chat_id == self.chat_id and chat_id is not None:
            self.emit('marked', (revision, self.catalog.matching_downloads(chat_id, kind, status, search, topic, date_from, date_to)))

    def log(self, item, code, detail):
        safe = self.redact(detail).replace('\r', ' ').replace('\n', ' ')[:600]
        self.logger.info('chat_id=%s message_id=%s code=%s %s', item['chat_id'], item['message_id'], code, safe)

    def redact(self, detail):
        text = str(detail)
        for secret in (self.phone, self.code_hash, self.credentials.get('api_hash'), self.credentials.get('session')):
            if secret:
                text = text.replace(secret, '[oculto]')
        return re.sub(r'\+\d[\d ()-]{7,}\d', '[telefone oculto]', text)

    async def reconnect_short(self):
        if not hasattr(self.client, 'is_connected') or self.client.is_connected():
            return False
        async with self.reconnect_lock:
            if self.client.is_connected():
                return True
            deadline = time.monotonic() + 30
            for delay in (1, 2, 4, 8, 15):
                await self.wait_for_telegram()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(self.client.connect(), min(5, remaining))
                    return self.client.is_connected()
                except (ConnectionError, TimeoutError, OSError):
                    await asyncio.sleep(min(delay, max(0, deadline - time.monotonic())))
        return False

    def flood_wait(self, exc):
        self.cooldown = max(self.cooldown, time.time() + exc.seconds + 1)
        self.catalog.save_setting('cooldown', self.cooldown)

    def source_error(self, exc, chat_id):
        code = error_code(exc)
        self.log({'chat_id': chat_id, 'message_id': '-'}, code, type(exc).__name__)
        if code == 'FLOOD_WAIT':
            self.flood_wait(exc)
        elif code == 'NO_PERMISSION':
            self.catalog.pause(chat_id, True)
            self.cancel(chat_id)
        elif code in {'DISK_FULL', 'SESSION_INVALID'}:
            self.set_pause(code)
            if code == 'SESSION_INVALID':
                self.authorized = False
                self.emit('login', ('credentials', self.credentials.get('api_id', ''), self.credentials.get('api_hash', '')))
                self.emit('auth_error', MESSAGES[code])

    async def wait_for_telegram(self):
        while self.cooldown > time.time():
            await asyncio.sleep(self.cooldown - time.time())

    def capture_topic(self, chat_id, message):
        action = getattr(message, 'action', None)
        chat = self.catalog.chat(chat_id)
        if not chat['is_forum'] or not getattr(action, 'title', None):
            return
        kind = type(action).__name__
        if kind not in {'MessageActionTopicCreate', 'MessageActionTopicEdit'}:
            return
        reply = getattr(message, 'reply_to', None)
        topic = (getattr(reply, 'reply_to_top_id', None) or getattr(reply, 'reply_to_msg_id', None)) if kind.endswith('Edit') else message.id
        if topic:
            with self.catalog.db:
                self.catalog.db.execute('''INSERT INTO topics VALUES(?,?,?) ON CONFLICT(chat_id,topic_id)
                    DO UPDATE SET title=excluded.title''', (chat_id, topic, action.title))

    def ingest(self, chat_id, cursor, documents, complete=False):
        self.catalog.ingest(chat_id, cursor, documents, complete)
        for item in documents:
            key = (chat_id, item['message_id'])
            if key in self.jobs and self.catalog.item(*key)['status'] != 'active':
                self.cancel(chat_id, {key[1]})

    def ingest_message(self, chat_id, message):
        self.capture_topic(chat_id, message)
        if not self.permitted_user(message):
            return
        item = document_info(chat_id, message, self.catalog.chat(chat_id)['is_forum'])
        if item:
            before = self.catalog.item(chat_id, message.id)
            self.ingest(chat_id, None, [item])
            if before and before['document_id'] != item['document_id']:
                self.log(item, 'SOURCE_CHANGED', 'Documento atualizado no catálogo.')
        elif self.catalog.item(chat_id, message.id):
            self.mark_deleted(chat_id, [message.id], tombstone=False)

    def mark_deleted(self, chat_id, ids, tombstone=True):
        self.catalog.deleted(chat_id, ids, tombstone)
        self.cancel(chat_id, set(ids))

    async def telegram_message(self, event):
        if self.client and not self.updates_ready and hasattr(self.client, 'add_event_handler'):
            self.pending_updates.append((self.telegram_message, event))
            return
        chat = self.catalog.chat(event.chat_id) if event.chat_id in self.chats else None
        if chat and chat['monitored']:
            self.ingest_message(event.chat_id, event.message)

    async def telegram_deleted(self, event):
        if self.client and not self.updates_ready and hasattr(self.client, 'add_event_handler'):
            self.pending_updates.append((self.telegram_deleted, event))
            return
        if event.chat_id in self.chats and self.catalog.chat(event.chat_id)['monitored']:
            self.mark_deleted(event.chat_id, event.deleted_ids)

    async def run_queue(self):
        while True:
            await asyncio.sleep(0.25)
            if not self.run_downloads or time.time() < self.cooldown or not self.client or self.global_pause == 'SESSION_INVALID':
                continue
            chats = [chat for chat in self.catalog.monitored() if chat['id'] in self.chats]
            for chat in chats:
                cid = chat['id']
                if len(self.scans) < 2 and cid not in self.scans and time.time() >= self.next_scan.get(cid, 0):
                    self.next_scan[cid] = time.time() + self.scan_interval
                    task = self.scans[cid] = asyncio.create_task(scan(self, cid, self.chats[cid][1]))
                    task.add_done_callback(lambda task, cid=cid: self.finished_scan(cid, task))
            if self.global_pause or len(self.jobs) >= self.concurrency:
                continue
            eligible = [chat for chat in chats if not chat['paused'] and not chat['noforwards']]
            while len(self.jobs) < self.concurrency:
                scheduled = False
                for cid in round_robin(eligible, self.previous_chat):
                    items = self.catalog.ready(cid, self.concurrency + 1)
                    item = next((row for row in items if (cid, row['message_id']) not in self.jobs), None)
                    if item is not None:
                        self.schedule(cid, item)
                        scheduled = True
                        break
                if not scheduled:
                    break

    def finished_scan(self, cid, task):
        self.scans.pop(cid, None)
        if not task.cancelled() and task.exception():
            self.source_error(task.exception(), cid)

    def schedule(self, chat_id, item):
        self.previous_chat = chat_id
        key = (chat_id, item['message_id'])
        self.catalog.update(item, 'active', item['bytes'], item['attempts'])
        task = self.jobs[key] = asyncio.create_task(download(self, item, self.chats[chat_id][1]))
        task.add_done_callback(lambda task: self.job_finished(key, item, task))

    def job_finished(self, key, item, task):
        self.jobs.pop(key, None)
        if task.cancelled() or task.exception():
            if not task.cancelled():
                self.log(item, 'UNEXPECTED', type(task.exception()).__name__)
            current = self.catalog.item(*key)
            if current and current['document_id'] == item['document_id']:
                self.catalog.update(item, 'queued' if task.cancelled() else 'failed', current['bytes'], current['attempts'],
                                    error='' if task.cancelled() else 'Erro interno ao concluir a transferência.', active_only=True)

    async def verify_local(self, chat_id, verify=False, ids=None):
        for index, item in enumerate(self.catalog.completed(chat_id, ids)):
            if index % 100 == 0:
                await asyncio.sleep(0)
            path = existing_location(self, item)
            if not path.is_file() or path.stat().st_size != item['size']:
                self.catalog.missing(item, 'MISSING', 'Arquivo ausente ou com tamanho incorreto.')
                continue
            if verify or not item['sha256']:
                digest = await asyncio.to_thread(hash_file, path)
                if item['sha256'] and digest != item['sha256']:
                    self.catalog.missing(item, 'HASH_MISMATCH', MESSAGES['HASH_MISMATCH'])
                elif not item['sha256']:
                    self.catalog.complete(item, path, digest)

    async def integrity(self, chat_id, ids):
        if chat_id == 0:
            for chat in self.catalog.monitored():
                await self.integrity(chat['id'], None)
            return
        if chat_id is not None and chat_id in self.chats and chat_id not in self.scans:
            task = self.scans[chat_id] = asyncio.create_task(reconcile(self, chat_id, self.chats[chat_id][1], verify=True, ids=ids))
            task.add_done_callback(lambda task: self.finished_scan(chat_id, task))
            try:
                await task
            except Exception as exc:
                self.emit('error', describe(exc))
                return
            self.emit('notice', 'Reconciliação e verificação concluídas.')
        elif chat_id in self.scans:
            self.emit('notice', 'Já existe uma verificação ou sincronização em andamento neste grupo.')

    def cleanup_partials(self):
        roots = {self.download_dir, Path(self.catalog.setting('destination') or self.download_dir)}
        roots.update(Path(chat['destination']) for chat in self.catalog.monitored() if chat['destination'])
        live = set()
        for row in self.catalog.db.execute("SELECT * FROM media WHERE status NOT IN ('done','skipped')"):
            live.add(str(partial_path(self.destination(row))).casefold())
        removed = 0
        for root in roots:
            for path in root.glob('*/**/*.part'):
                parent = path.relative_to(root).parts
                if len(parent) < 3 or not parent[0].lstrip('-').isdigit() or parent[1] not in FOLDERS.values():
                    continue
                if not path.resolve().is_relative_to(root.resolve()):
                    continue
                parts = path.name.split('_', 2)
                if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and str(windows_path(path)).casefold() not in live:
                    path.unlink()
                    removed += 1
        self.emit('notice', f'{removed} arquivo(s) temporário(s) removido(s).')

    def export(self, destination, chat_id=None, diagnostic=False):
        path = Path(destination)
        if diagnostic:
            export_diagnostic(self.catalog, self.log_dir, path)
        else:
            export_index(self.catalog, path, chat_id if chat_id != 0 else None)
        self.emit('notice', f'Exportação concluída. {path.name}')

    async def version_check(self):
        def latest():
            endpoint = 'https://api.github.com/repos/leoqueirozm/telegram-aulas/releases/latest'
            try:
                with urlopen(Request(endpoint, headers={'User-Agent': f'Telegram-Aulas/{VERSION}'}), timeout=8) as response:
                    return json.load(response)['tag_name']
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                return ''

        tag = await asyncio.to_thread(latest)
        match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', tag)
        if match and tuple(map(int, match.groups())) > tuple(map(int, VERSION.split('.'))):
            self.emit('notice', f'Versão {tag} disponível na página de releases do GitHub.')
        else:
            self.emit('notice', f'Telegram Aulas {VERSION}. Nenhuma versão mais recente publicada.')

    async def close(self):
        tasks = [self.scheduler, self.audit, *self.jobs.values(), *self.scans.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            if self.client:
                await self.client.disconnect()
                if self.authorized and self.credentials:
                    self.credentials['session'] = self.client.session.save()
                    self.credentials.update(snapshot_updates(self.client.session, (peer for _, peer in self.chats.values())))
                    self.vault.save(self.credentials)
        finally:
            self.catalog.close()
            for handler in self.logger.handlers:
                handler.close()
