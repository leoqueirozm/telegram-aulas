import asyncio
import datetime as dt
import msvcrt
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from telethon.errors import FloodWaitError

from catalog import DATA_DIR, DOWNLOAD_DIR, file_path
from engine import Engine, describe


BG = '#101722'
PANEL = '#192435'
FIELD = '#202e42'
LINE = '#34465e'
INK = '#eef4fc'
MUTED = '#a6b8cf'
ACCENT = '#6edcc6'
KINDS = {'Todos os tipos': '', 'Vídeos': 'video', 'PDFs': 'pdf', 'Outros arquivos': 'file'}
KIND_LABELS = {'video': 'Vídeo', 'pdf': 'PDF', 'file': 'Arquivo'}
STATUSES = {'Todos os estados': '', 'Disponíveis': 'new', 'Na fila': 'queued', 'Baixando': 'active',
            'Concluídos': 'done', 'Com falha': 'failed'}
LABELS = {'new': 'Disponível', 'queued': 'Na fila', 'active': 'Baixando', 'done': 'Concluído', 'failed': 'Falhou'}
PAGE_SIZE = 150


def size_label(value):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if value < 1024 or unit == 'TB':
            number = f'{value:.0f}' if unit == 'B' else f'{value:.1f}'.replace('.', ',')
            return f'{number} {unit}'
        value /= 1024


class Backend:
    def __init__(self, events):
        self.events = events
        self.loop = asyncio.new_event_loop()
        self.stop = None
        self.calls = set()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.main())
        except Exception as exc:
            self.events.put(('fatal', describe(exc)))
        finally:
            self.loop.close()
            self.events.put(('closed', None))

    async def main(self):
        self.stop = asyncio.Event()
        self.engine = Engine(DATA_DIR, DOWNLOAD_DIR, lambda name, value: self.events.put((name, value)))
        self.events.put(('ready', None))
        self.schedule('restore')
        try:
            await self.stop.wait()
        finally:
            pending = list(self.calls)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await self.engine.close()

    async def dispatch(self, method, *args):
        try:
            result = getattr(self.engine, method)(*args)
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:
            if method in {'restore', 'load_chats', 'send_code', 'verify'}:
                if isinstance(exc, FloodWaitError):
                    self.engine.flood_wait(exc)
                self.events.put(('auth_error', describe(exc)))
            else:
                self.events.put(('error', describe(exc)))
        finally:
            if method in {'restore', 'load_chats', 'send_code', 'verify'}:
                self.events.put(('idle', None))

    def call(self, method, *args):
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.schedule, method, *args)

    def schedule(self, method, *args):
        if not self.stop.is_set():
            task = asyncio.create_task(self.dispatch(method, *args))
            self.calls.add(task)
            task.add_done_callback(self.calls.discard)

    def close(self):
        if self.stop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.stop.set)


class Application:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.chat_id = None
        self.chats = {}
        self.rows = {}
        self.page = 0
        self.count = 0
        self.paused = False
        self.closing = False
        self.ready = False
        self.busy = True
        self.authed = False
        self.stage = 'credentials'
        self.response = False
        self.revision = 0
        self.next_view = 0
        root.title('Telegram Aulas')
        root.geometry('1170x760')
        root.minsize(900, 640)
        root.configure(bg=BG)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.configure_styles()

        outer = ttk.Frame(root, padding=(28, 22))
        outer.pack(fill='both', expand=True)
        header = ttk.Frame(outer)
        header.pack(fill='x', pady=(0, 20))
        ttk.Label(header, text='Telegram Aulas', style='Title.TLabel').pack(anchor='w')
        ttk.Label(header, text='Biblioteca de aulas e fila de downloads', style='Muted.TLabel').pack(anchor='w', pady=(4, 0))
        self.login_panel = ttk.Frame(outer, style='Panel.TFrame', padding=28)
        self.login_panel.pack(fill='both', expand=True)
        self.dashboard = ttk.Frame(outer)
        self.build_login()
        self.build_dashboard()
        self.backend = Backend(self.events)
        root.after(100, self.tick)

    def configure_styles(self):
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('.', background=BG, foreground=INK, font=('Segoe UI', 10))
        style.configure('Title.TLabel', font=('Segoe UI', 25, 'bold'))
        style.configure('Muted.TLabel', foreground=MUTED)
        style.configure('Panel.TFrame', background=PANEL)
        style.configure('Panel.TLabel', background=PANEL)
        style.configure('Heading.TLabel', background=PANEL, font=('Segoe UI', 16, 'bold'))
        style.configure('Metric.TLabel', background=PANEL, foreground=ACCENT, font=('Segoe UI', 22, 'bold'))
        style.configure('Hint.TLabel', background=PANEL, foreground=MUTED)
        style.configure('TButton', background=FIELD, bordercolor=LINE, padding=(10, 6))
        style.configure('Accent.TButton', background=ACCENT, foreground='#102922')
        style.map('TButton', background=[('disabled', PANEL), ('active', LINE)], foreground=[('disabled', '#8395ab')])
        style.map('Accent.TButton', background=[('disabled', PANEL), ('active', '#9becdc')])
        style.configure('TEntry', fieldbackground=FIELD, bordercolor=LINE, insertcolor=INK, padding=6)
        style.configure('TCombobox', fieldbackground=FIELD, background=FIELD, bordercolor=LINE, arrowcolor=INK, padding=5)
        style.map('TCombobox', fieldbackground=[('readonly', FIELD)], foreground=[('readonly', INK)], selectforeground=[('readonly', INK)], selectbackground=[('readonly', FIELD)])
        style.configure('TCheckbutton', indicatorbackground=FIELD, indicatorforeground=ACCENT)
        style.map('TCheckbutton', indicatorbackground=[('selected', FIELD)], background=[('active', BG)])
        style.configure('Treeview', fieldbackground=PANEL, background=PANEL, foreground=INK, bordercolor=LINE, rowheight=30)
        style.configure('Treeview.Heading', background=FIELD, bordercolor=LINE, padding=5)
        style.map('Treeview', background=[('selected', '#29566a')], foreground=[('selected', INK)])
        self.root.option_add('*TCombobox*Listbox.background', FIELD)
        self.root.option_add('*TCombobox*Listbox.foreground', INK)
        self.root.option_add('*TCombobox*Listbox.selectBackground', '#29566a')

    def build_login(self):
        self.login_heading = ttk.Label(self.login_panel, text='Conectar ao Telegram', style='Heading.TLabel')
        self.login_heading.pack(anchor='w')
        self.login_hint = ttk.Label(self.login_panel, style='Hint.TLabel', wraplength=720)
        self.login_hint.pack(anchor='w', pady=(8, 16))
        self.login_form = ttk.Frame(self.login_panel, style='Panel.TFrame')
        self.login_form.pack(anchor='nw', fill='x')
        self.login_inputs = {key: tk.StringVar() for key in ('api_id', 'api_hash', 'phone', 'code', 'password')}
        self.login_actions = ttk.Frame(self.login_panel, style='Panel.TFrame')
        self.login_actions.pack(anchor='w', pady=(14, 4))
        self.login_button = ttk.Button(self.login_actions, style='Accent.TButton', command=self.submit_login)
        self.login_button.pack(side='left')
        self.help_button = ttk.Button(self.login_actions, text='Abrir my.telegram.org', command=lambda: webbrowser.open('https://my.telegram.org'))
        self.resend_button = ttk.Button(self.login_actions, text='Reenviar código', command=lambda: self.submit_login(resend=True))
        self.login_status = ttk.Label(self.login_panel, text='Verificando sessão local…', style='Hint.TLabel', wraplength=730)
        self.login_status.pack(anchor='w', pady=12)
        self.render_login(('credentials',))

    def render_login(self, state):
        self.stage = state[0]
        if self.stage == 'authorized':
            if not self.authed:
                self.authed = True
                self.login_panel.pack_forget()
                self.dashboard.pack(fill='both', expand=True)
                self.sync_text.set('Buscando grupos e canais…')
            return
        if len(state) == 3:
            for field, value in zip(('api_id', 'api_hash'), state[1:]):
                self.login_inputs[field].set(value)
        for child in self.login_form.winfo_children():
            child.destroy()
        self.help_button.pack_forget()
        self.resend_button.pack_forget()
        if self.stage == 'credentials':
            entries = [('api_id', 'API ID'), ('api_hash', 'API Hash'), ('phone', 'Telefone com DDI e DDD')]
            hint = 'Crie as credenciais em API development tools no portal do Telegram. Use a conta que tem acesso ao grupo.'
            action = 'Enviar código'
            self.help_button.pack(side='left', padx=10)
        elif self.stage == 'code':
            entries = [('code', 'Código de acesso')]
            hint = 'Confira a mensagem do Telegram em um dispositivo conectado e digite o código recebido.'
            action = 'Confirmar código'
            self.resend_button.pack(side='left', padx=10)
        else:
            entries = [('password', 'Senha da verificação em duas etapas')]
            hint = 'Sua conta usa verificação em duas etapas. Digite a senha configurada no Telegram.'
            action = 'Entrar'
        self.login_hint.configure(text=hint)
        self.login_button.configure(text=action)
        for key, label in entries:
            ttk.Label(self.login_form, text=label, style='Panel.TLabel').pack(anchor='w', pady=(8, 3))
            entry = ttk.Entry(self.login_form, textvariable=self.login_inputs[key], width=46, show='•' if key in {'password', 'api_hash'} else '')
            entry.pack(anchor='w')
            entry.bind('<Return>', lambda _: self.submit_login())
            if self.stage != 'credentials':
                entry.focus_set()

    def build_dashboard(self):
        toolbar = ttk.Frame(self.dashboard)
        toolbar.pack(fill='x', pady=(0, 13))
        ttk.Label(toolbar, text='Grupo ou canal').pack(side='left', padx=(0, 10))
        self.chat_picker = ttk.Combobox(toolbar, state='readonly', width=42)
        self.chat_picker.pack(side='left', fill='x', expand=True)
        self.chat_picker.bind('<<ComboboxSelected>>', self.choose_chat)
        self.refresh_button = ttk.Button(toolbar, text='Atualizar grupos', command=lambda: self.auth_call('load_chats'))
        self.refresh_button.pack(side='left', padx=(8, 0))
        ttk.Button(toolbar, text='Abrir pasta', command=self.open_folder).pack(side='left', padx=(8, 0))

        metrics = ttk.Frame(self.dashboard)
        metrics.pack(fill='x', pady=(0, 13))
        self.metrics = []
        for col, label in enumerate(('Arquivos no catálogo', 'Na fila e em andamento', 'Concluídos', 'Falhas')):
            metrics.columnconfigure(col, weight=1, uniform='metric')
            card = ttk.Frame(metrics, style='Panel.TFrame', padding=(13, 7))
            card.grid(row=0, column=col, sticky='ew', padx=(0, 8 if col < 3 else 0))
            value = ttk.Label(card, text='0', style='Metric.TLabel')
            value.pack(anchor='w')
            self.metrics.append(value)
            ttk.Label(card, text=label, style='Hint.TLabel').pack(anchor='w')

        actions = ttk.Frame(self.dashboard)
        actions.pack(fill='x', pady=(0, 10))
        self.action_buttons = []
        for key, label, style in (('all', 'Baixar tudo', 'Accent.TButton'), ('selected', 'Baixar selecionados', 'TButton'),
                                  ('pause', 'Pausar fila', 'TButton'), ('retry', 'Repetir falhas', 'TButton'), ('scan', 'Sincronizar agora', 'TButton')):
            button = ttk.Button(actions, text=label, style=style, command=lambda k=key: self.queue_action(k), state='disabled')
            button.pack(side='left', padx=(0, 6))
            self.action_buttons.append(button)
        self.auto = tk.BooleanVar()
        self.automatic = ttk.Checkbutton(actions, text='Baixar novas postagens', variable=self.auto, state='disabled',
                                         command=lambda: self.backend.call('command', self.chat_id, 'automatic', self.auto.get()))
        self.automatic.pack(side='right')

        filters = ttk.Frame(self.dashboard)
        filters.pack(fill='x', pady=(0, 8))
        self.search = tk.StringVar()
        self.kind = tk.StringVar(value=next(iter(KINDS)))
        self.status = tk.StringVar(value=next(iter(STATUSES)))
        ttk.Label(filters, text='Buscar').pack(side='left', padx=(0, 8))
        ttk.Entry(filters, textvariable=self.search).pack(side='left', fill='x', expand=True, padx=(0, 8))
        ttk.Combobox(filters, textvariable=self.kind, values=list(KINDS), state='readonly', width=18).pack(side='left', padx=(0, 8))
        ttk.Combobox(filters, textvariable=self.status, values=list(STATUSES), state='readonly', width=18).pack(side='left')
        for var in (self.search, self.kind, self.status):
            var.trace_add('write', self.new_filter)

        table = ttk.Frame(self.dashboard)
        table.pack(fill='both', expand=True)
        columns = ('name', 'kind', 'date', 'size', 'status', 'progress')
        self.tree = ttk.Treeview(table, columns=columns, show='headings', selectmode='extended', height=8)
        for column, label, width in zip(columns, ('Arquivo', 'Tipo', 'Data da postagem', 'Tamanho', 'Estado', 'Progresso'), (370, 75, 125, 85, 130, 85)):
            self.tree.heading(column, text=label, anchor='w')
            self.tree.column(column, width=width, minwidth=width if column != 'name' else 120, stretch=column == 'name')
        scrollbar = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')
        self.tree.tag_configure('alternate', background='#1d2a3d')
        self.tree.tag_configure('done', foreground=ACCENT)
        self.tree.tag_configure('failed', foreground='#ffbbaa')
        self.tree.bind('<<TreeviewSelect>>', lambda _: self.show_details())
        self.tree.bind('<Double-Button-1>', self.open_item)

        footer = ttk.Frame(self.dashboard)
        footer.pack(fill='x', pady=(8, 0))
        self.sync_text = tk.StringVar(value='Escolha um grupo para listar os arquivos.')
        ttk.Label(footer, textvariable=self.sync_text, style='Muted.TLabel', wraplength=680).pack(side='left')
        self.next_button = ttk.Button(footer, text='Próxima', command=lambda: self.change_page(1), state='disabled')
        self.next_button.pack(side='right')
        self.page_label = ttk.Label(footer, text='0 arquivos', style='Muted.TLabel')
        self.page_label.pack(side='right', padx=8)
        self.previous_button = ttk.Button(footer, text='Anterior', command=lambda: self.change_page(-1), state='disabled')
        self.previous_button.pack(side='right')
        self.details = ttk.Label(self.dashboard, text='', style='Muted.TLabel', wraplength=820)
        self.details.pack(anchor='w', fill='x', pady=(5, 0))

    def auth_call(self, method, *args):
        if self.busy or not self.ready:
            return
        self.busy = True
        self.login_button.state(['disabled'])
        self.resend_button.state(['disabled'])
        self.refresh_button.state(['disabled'])
        self.login_status.configure(text='Aguardando o Telegram…')
        self.backend.call(method, *args)

    def submit_login(self, resend=False):
        if self.stage == 'credentials' or resend:
            api_id, api_hash, phone = [self.login_inputs[key].get().strip() for key in ('api_id', 'api_hash', 'phone')]
            if not api_id.isascii() or not api_id.isdecimal() or not api_hash or not phone:
                self.login_status.configure(text='Preencha o API ID, o API Hash e o telefone.')
                return
            self.auth_call('send_code', api_id, api_hash, phone)
        elif self.stage == 'code':
            code = self.login_inputs['code'].get().replace(' ', '').strip()
            if code:
                self.auth_call('verify', code)
        elif self.login_inputs['password'].get():
            self.auth_call('verify', None, self.login_inputs['password'].get())
            self.login_inputs['password'].set('')

    def choose_chat(self, _):
        chat_id = self.chats.get(self.chat_picker.get())
        if chat_id is not None:
            self.backend.call('select', chat_id)

    def queue_action(self, action):
        ids = [int(iid) for iid in self.tree.selection()]
        if action == 'selected' and not ids:
            self.details.configure(text='Selecione pelo menos um arquivo disponível ou com falha.')
            return
        value = not self.paused if action == 'pause' else ids
        self.backend.call('command', self.chat_id, action, value)
        self.next_view = 0

    def new_filter(self, *_):
        self.page, self.next_view = 0, 0
        self.revision += 1

    def change_page(self, step):
        self.page = max(0, self.page + step)
        self.next_view = 0
        self.revision += 1

    def open_folder(self):
        group = DOWNLOAD_DIR / str(self.chat_id)
        folder = group if self.chat_id is not None and group.is_dir() else DOWNLOAD_DIR
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except OSError as exc:
            messagebox.showerror('Pasta de downloads', describe(exc), parent=self.root)

    def open_item(self, event):
        item = self.rows.get(self.tree.identify_row(event.y))
        if item and item['status'] == 'done':
            try:
                os.startfile(file_path(DOWNLOAD_DIR, item))
            except OSError as exc:
                self.details.configure(text=describe(exc))

    def show_details(self):
        selection = self.tree.selection()
        row = self.rows.get(selection[0]) if len(selection) == 1 else None
        if row:
            self.details.configure(text=row['error'] or f"{row['name']} · {size_label(row['bytes'])} de {size_label(row['size'])}")
        elif len(selection) > 1:
            self.details.configure(text=f'{len(selection)} arquivos selecionados')
        else:
            self.details.configure(text='')

    def update_view(self, payload):
        chat_id, summary, count, page, rows, chat, sync, cooldown = payload
        if chat_id != self.chat_id:
            return
        self.count, self.page = count, page
        numbers = (sum(summary.values()), summary.get('queued', 0) + summary.get('active', 0), summary.get('done', 0), summary.get('failed', 0))
        for label, number in zip(self.metrics, numbers):
            label.configure(text=f'{number:,}'.replace(',', '.'))
        self.auto.set(bool(chat['automatic']))
        self.paused = bool(chat['paused'])
        self.action_buttons[2].configure(text='Retomar fila' if self.paused else 'Pausar fila')
        self.action_buttons[3].state(['!disabled' if numbers[3] else 'disabled'])
        context = f'O Telegram pediu uma pausa. Retomada em {cooldown} s.' if cooldown else sync
        if self.paused:
            context += ' · Fila pausada'
        self.sync_text.set(context)
        self.previous_button.state(['!disabled' if page else 'disabled'])
        has_next = (page + 1) * PAGE_SIZE < count
        self.next_button.state(['!disabled' if has_next else 'disabled'])
        self.page_label.configure(text=f'{page * PAGE_SIZE + 1}–{min((page + 1) * PAGE_SIZE, count)} de {count}' if count else '0 arquivos')
        self.rows = {str(row['message_id']): row for row in rows}
        removed = set(self.tree.get_children()) - self.rows.keys()
        if removed:
            self.tree.delete(*removed)
        for pos, (key, row) in enumerate(self.rows.items()):
            status = row['status']
            label = 'Nova tentativa' if status == 'queued' and row['retry_at'] > time.time() else LABELS[status]
            date = dt.datetime.fromisoformat(row['sent']).astimezone().strftime('%d/%m/%Y %H:%M')
            percent = 100 if status == 'done' else min(99, int(row['bytes'] * 100 / max(row['size'], 1)))
            values = (row['name'], KIND_LABELS[row['kind']], date, size_label(row['size']), label, f'{percent}%')
            tags = (status, 'alternate' if pos % 2 else '')
            if self.tree.exists(key):
                if tuple(self.tree.item(key, 'values')) != values:
                    self.tree.item(key, values=values, tags=tags)
                if self.tree.index(key) != pos:
                    self.tree.move(key, '', pos)
                    self.tree.item(key, tags=tags)
            else:
                self.tree.insert('', pos, iid=key, values=values, tags=tags)
        self.show_details()

    def event(self, name, value):
        if name == 'ready':
            self.ready = True
            if self.closing:
                self.backend.close()
        elif name == 'login':
            self.login_status.configure(text='Verificando sessão local…' if value[0] == 'credentials' else '')
            self.render_login(value)
        elif name == 'idle':
            self.busy = False
            if self.login_status.cget('text') in {'Verificando sessão local…', 'Aguardando o Telegram…'}:
                self.login_status.configure(text='')
            for button in (self.login_button, self.resend_button, self.refresh_button):
                button.state(['!disabled'])
        elif name == 'chats':
            self.chats = {f'{title}  [{cid}]': cid for cid, title in sorted(value, key=lambda entry: entry[1].casefold())}
            self.chat_picker.configure(values=list(self.chats))
            if self.chat_id is None:
                self.sync_text.set('Escolha um grupo para listar os arquivos.' if value else 'A conta não tem grupos ou canais disponíveis.')
            else:
                self.chat_picker.set(next((label for label, cid in self.chats.items() if cid == self.chat_id), 'Grupo indisponível'))
        elif name == 'selected':
            self.chat_id = value
            self.chat_picker.set(next((label for label, cid in self.chats.items() if cid == value), ''))
            children = self.tree.get_children()
            if children:
                self.tree.delete(*children)
            self.rows.clear()
            for label in self.metrics:
                label.configure(text='0')
            self.page, self.next_view = 0, 0
            self.revision += 1
            self.auto.set(False)
            self.paused = False
            self.action_buttons[2].configure(text='Pausar fila')
            for button in (*self.action_buttons, self.automatic):
                button.state(['!disabled'])
        elif name == 'snapshot':
            self.response = False
            revision, payload = value
            if revision == self.revision and payload is not None:
                self.update_view(payload)
        elif name == 'auth_error':
            if self.authed:
                messagebox.showerror('Conexão com o Telegram', value, parent=self.root)
            else:
                self.login_status.configure(text=value)
        elif name == 'error':
            self.response = False
            self.details.configure(text=value)
        elif name == 'fatal':
            messagebox.showerror('Telegram Aulas', value, parent=self.root)
            self.root.destroy()
        elif name == 'closed':
            self.root.destroy()

    def tick(self):
        while not self.events.empty():
            name, value = self.events.get_nowait()
            self.event(name, value)
            if name in {'closed', 'fatal'}:
                return
        now = time.monotonic()
        if self.chat_id is not None and not self.closing and not self.response and now >= self.next_view:
            self.response = True
            self.next_view = now + 0.85
            self.backend.call('snapshot', self.revision, self.chat_id, KINDS[self.kind.get()], STATUSES[self.status.get()],
                              self.search.get().strip(), self.page, PAGE_SIZE)
        self.root.after(100, self.tick)

    def close(self):
        self.closing = True
        self.root.title('Telegram Aulas · Salvando a fila…')
        self.backend.close()


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    root.withdraw()
    with (DATA_DIR / 'app.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            messagebox.showinfo('Telegram Aulas', 'O aplicativo já está aberto.', parent=root)
            root.destroy()
            return
        Application(root)
        root.deiconify()
        root.mainloop()


if __name__ == '__main__':
    main()
