import asyncio
import datetime as dt
import os
import queue
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from telethon.errors import FloodWaitError

from catalog import DATA_DIR, DOWNLOAD_DIR, file_path
from core.instance import RunningInstance, single_instance
from core.paths import validate_template
from core.search import search_key
from engine import Engine, describe


BG = '#F1F5FB'
PANEL = '#FFFFFF'
FIELD = '#F6F8FC'
LINE = '#D9E3F0'
INK = '#142641'
MUTED = '#516580'
ACCENT = '#2459CB'
BLUE_TINT = '#E8F0FF'
GREEN = '#13704A'
AMBER = '#8D4A0A'
RED = '#A03341'
DOWNLOADABLE = {'new', 'failed', 'skipped'}
KINDS = {'Todos os tipos': '', 'Vídeos': 'video', 'PDFs': 'pdf', 'Áudios': 'audio', 'Imagens': 'image',
         'Compactados': 'archive', 'Outros arquivos': 'file'}
KIND_LABELS = {'video': 'Vídeo', 'pdf': 'PDF', 'file': 'Arquivo', 'audio': 'Áudio', 'image': 'Imagem', 'archive': 'Compactado'}
STATUSES = {'Todos os estados': '', 'Fila de downloads': 'working', 'Disponíveis': 'new', 'Na fila': 'queued', 'Baixando': 'active',
            'Concluídos': 'done', 'Falhas e bloqueios': 'attention', 'Ausentes': 'missing', 'Ignorados': 'skipped'}
LABELS = {'new': 'Disponível', 'queued': 'Na fila', 'active': 'Baixando', 'done': 'Concluído', 'failed': 'Falhou',
          'retry_wait': 'Nova tentativa', 'blocked': 'Bloqueado', 'missing': 'Ausente', 'skipped': 'Ignorado'}
PAGE_SIZE = 150


def size_label(value):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if value < 1024 or unit == 'TB':
            number = f'{value:.0f}' if unit == 'B' else f'{value:.1f}'.replace('.', ',')
            return f'{number} {unit}'
        value /= 1024


def eta_label(left, speed):
    if not speed or not left:
        return '—'
    minutes, seconds = divmod(round(left / speed), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours} h {minutes:02d} min'
    return f'{minutes} min {seconds:02d} s' if minutes else f'{seconds} s'


def group_count(count):
    return f'{count:,}'.replace(',', '.')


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
            if method in {'restore', 'load_chats', 'send_code', 'verify', 'logout'}:
                if isinstance(exc, FloodWaitError):
                    self.engine.flood_wait(exc)
                self.events.put(('auth_error', describe(exc)))
            else:
                self.events.put(('error', describe(exc)))
        finally:
            if method in {'restore', 'load_chats', 'send_code', 'verify', 'logout'}:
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
        self.marked = {}
        self.queue_baseline = None
        self.transfer_rows = ()
        self.page = 0
        self.count = 0
        self.paused = False
        self.global_paused = False
        self.chat_options = {}
        self.notice = ''
        self.notice_until = 0
        self.tray_icon = None
        self.tray_available = False
        self.tray_notice = None
        self.pending_count = 0
        self.closing = False
        self.ready = False
        self.busy = True
        self.authed = False
        self.stage = 'credentials'
        self.response = False
        self.revision = 0
        self.next_view = 0
        root.title('Telegram Aulas 2')
        width = min(1320, max(900, root.winfo_screenwidth() - 90))
        height = min(820, max(640, root.winfo_screenheight() - 110))
        root.geometry(f'{width}x{height}+{max(0, (root.winfo_screenwidth() - width) // 2)}+{max(0, (root.winfo_screenheight() - height) // 2 - 18)}')
        root.minsize(900, 640)
        root.configure(bg=BG)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.configure_styles()

        outer = ttk.Frame(root)
        outer.pack(fill='both', expand=True)
        self.login_panel = ttk.Frame(outer)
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
        style.configure('Title.TLabel', font=('Segoe UI', 23, 'bold'))
        style.configure('Muted.TLabel', foreground=MUTED)
        style.configure('Panel.TFrame', background=PANEL)
        style.configure('Side.TFrame', background=FIELD)
        style.configure('Side.TLabel', background=FIELD, foreground=MUTED, font=('Segoe UI', 9, 'bold'))
        style.configure('Panel.TLabel', background=PANEL)
        style.configure('FieldLabel.TLabel', background=PANEL, font=('Segoe UI', 10, 'bold'))
        style.configure('Heading.TLabel', background=PANEL, font=('Segoe UI', 22, 'bold'))
        style.configure('Metric.TLabel', background=PANEL, foreground=INK, font=('Segoe UI', 15, 'bold'))
        style.configure('MetricGood.TLabel', background=PANEL, foreground=GREEN, font=('Segoe UI', 15, 'bold'))
        style.configure('MetricWarn.TLabel', background=PANEL, foreground=RED, font=('Segoe UI', 15, 'bold'))
        style.configure('Hint.TLabel', background=PANEL, foreground=MUTED)
        style.configure('Error.TLabel', background=PANEL, foreground=RED)
        style.configure('Empty.TLabel', background=PANEL, font=('Segoe UI', 16, 'bold'))
        style.configure('Brand.TLabel', background=PANEL, foreground=INK, font=('Segoe UI', 13, 'bold'))
        style.configure('Nav.TButton', background=BG, foreground=MUTED, bordercolor=BG, lightcolor=BG, darkcolor=BG, padding=(11, 6))
        style.configure('NavSelected.TButton', background=BLUE_TINT, foreground=ACCENT, bordercolor=BLUE_TINT,
                        lightcolor=BLUE_TINT, darkcolor=BLUE_TINT, padding=(11, 6), font=('Segoe UI', 10, 'bold'))
        style.configure('TButton', background=PANEL, bordercolor=LINE, padding=(10, 6))
        style.configure('Accent.TButton', background=ACCENT, foreground=PANEL, bordercolor=ACCENT, font=('Segoe UI', 10, 'bold'))
        style.configure('TMenubutton', background=PANEL, bordercolor=LINE, padding=(10, 6))
        style.map('TButton', background=[('disabled', FIELD), ('active', BLUE_TINT)], foreground=[('disabled', '#73839B')], bordercolor=[('focus', ACCENT)])
        style.map('Accent.TButton', background=[('disabled', '#D8E4FC'), ('active', '#1948B0')], foreground=[('disabled', '#5D7190'), ('active', PANEL)])
        for name in ('Nav.TButton', 'NavSelected.TButton'):
            style.map(name, background=[('active', BLUE_TINT)], foreground=[('active', ACCENT)], bordercolor=[('focus', ACCENT)])
        style.configure('TEntry', fieldbackground=FIELD, bordercolor=LINE, insertcolor=INK, padding=6)
        style.map('TEntry', bordercolor=[('focus', ACCENT), ('invalid', RED)])
        style.configure('TCombobox', fieldbackground=FIELD, background=FIELD, bordercolor=LINE, arrowcolor=INK, padding=5)
        style.map('TCombobox', fieldbackground=[('readonly', FIELD)], foreground=[('readonly', INK)], selectforeground=[('readonly', INK)], selectbackground=[('readonly', FIELD)])
        style.configure('TCheckbutton', indicatorbackground=FIELD, indicatorforeground=ACCENT)
        style.configure('Panel.TCheckbutton', background=PANEL)
        style.map('TCheckbutton', indicatorbackground=[('selected', FIELD)], background=[('active', BG)])
        style.configure('Treeview', fieldbackground=PANEL, background=PANEL, foreground=INK, bordercolor=LINE, rowheight=32)
        style.configure('Treeview.Heading', background='#ECF2FA', bordercolor=LINE, padding=(7, 7), font=('Segoe UI', 9, 'bold'))
        style.map('Treeview', background=[('selected', '#DDEAFF')], foreground=[('selected', INK)])
        style.configure('Groups.Treeview', background=FIELD, fieldbackground=FIELD, borderwidth=0, rowheight=34)
        style.configure('Queue.Horizontal.TProgressbar', background=ACCENT, troughcolor=BLUE_TINT, bordercolor=BLUE_TINT,
                        lightcolor=ACCENT, darkcolor=ACCENT, thickness=7)
        self.root.option_add('*TCombobox*Listbox.background', FIELD)
        self.root.option_add('*TCombobox*Listbox.foreground', INK)
        self.root.option_add('*TCombobox*Listbox.selectBackground', '#DDEAFF')
        self.root.option_add('*TCombobox*Listbox.selectForeground', INK)

    @staticmethod
    def draw_mark(parent, background):
        mark = tk.Canvas(parent, width=30, height=30, bg=background, highlightthickness=0, borderwidth=0)
        mark.create_oval(1, 1, 29, 29, fill=ACCENT, outline='')
        mark.create_line(15, 6, 15, 17, fill='white', width=2, capstyle='round')
        mark.create_line(11, 13, 15, 17, 19, 13, fill='white', width=2, capstyle='round', joinstyle='round')
        mark.create_line(9, 21, 9, 23, 21, 23, 21, 21, fill='white', width=2, capstyle='round', joinstyle='round')
        return mark

    def build_login(self):
        for axis in (self.login_panel.columnconfigure, self.login_panel.rowconfigure):
            axis(0, weight=1)
        card = tk.Frame(self.login_panel, bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        card.grid(row=0, column=0, padx=22, pady=18)
        form = ttk.Frame(card, style='Panel.TFrame', padding=(29, 26))
        form.pack(fill='both', expand=True)
        brand = ttk.Frame(form, style='Panel.TFrame')
        brand.pack(anchor='w', pady=(0, 14))
        self.draw_mark(brand, PANEL).pack(side='left', padx=(0, 8))
        ttk.Label(brand, text='Telegram Aulas', style='Brand.TLabel').pack(side='left')
        self.login_heading = ttk.Label(form, style='Heading.TLabel')
        self.login_heading.pack(anchor='w')
        self.login_hint = ttk.Label(form, style='Hint.TLabel', wraplength=445, justify='left')
        self.login_hint.pack(anchor='w', pady=(8, 15))
        self.login_form = ttk.Frame(form, style='Panel.TFrame')
        self.login_form.pack(fill='x')
        self.login_form.columnconfigure(0, weight=1, minsize=124)
        self.login_form.columnconfigure(1, weight=2, minsize=250)
        self.login_inputs = {key: tk.StringVar() for key in ('api_id', 'api_hash', 'phone', 'code', 'password')}
        self.login_entries = {}
        self.login_button = ttk.Button(form, style='Accent.TButton', command=self.submit_login, state='disabled')
        self.login_button.pack(fill='x', pady=(17, 0), ipady=3)
        self.login_actions = ttk.Frame(form, style='Panel.TFrame')
        self.login_actions.pack(anchor='w', pady=(9, 0))
        self.resend_button = ttk.Button(self.login_actions, text='Reenviar código', command=lambda: self.submit_login(resend=True))
        self.login_status = ttk.Label(form, text='Verificando sessão local…', style='Hint.TLabel', wraplength=445, justify='left')
        self.login_status.pack(anchor='w', pady=(4, 0))
        self.login_help = ttk.Frame(form, style='Panel.TFrame')
        ttk.Separator(self.login_help).pack(fill='x', pady=(2, 10))
        ttk.Label(self.login_help, text='Crie suas credenciais em API development tools.', style='Hint.TLabel').pack(anchor='w')
        ttk.Button(self.login_help, text='Abrir portal do Telegram', command=lambda: webbrowser.open('https://my.telegram.org')).pack(anchor='w', pady=(7, 0))
        self.render_login(('credentials',))

    def render_login(self, state):
        self.stage = state[0]
        if self.stage == 'authorized':
            if not self.authed:
                self.authed = True
                self.login_panel.pack_forget()
                self.dashboard.pack(fill='both', expand=True)
                self.sync_text.set('Buscando grupos e canais…')
            for variable in self.login_inputs.values():
                variable.set('')
            return
        if self.authed:
            self.authed = False
            self.chat_id = None
            self.dashboard.pack_forget()
            self.login_panel.pack(fill='both', expand=True)
        if len(state) == 3:
            for field, value in zip(('api_id', 'api_hash'), state[1:]):
                self.login_inputs[field].set(value)
        for child in self.login_form.winfo_children():
            child.destroy()
        self.login_entries.clear()
        self.login_help.pack_forget()
        self.resend_button.pack_forget()
        if self.stage == 'credentials':
            entries = [('api_id', 'API ID', 0, 0, 1), ('api_hash', 'API Hash', 0, 1, 1),
                       ('phone', 'Telefone com código do país e DDD', 2, 0, 2)]
            heading = 'Conectar ao Telegram'
            hint = 'Use o mesmo número da sua conta no Telegram Desktop.'
            action = 'Enviar código'
            self.login_help.pack(fill='x', pady=(8, 0))
        elif self.stage == 'code':
            entries = [('code', 'Código de acesso', 0, 0, 2)]
            heading = 'Confirme o código'
            hint = 'Procure a conversa oficial Telegram no Desktop ou no celular e informe o código recebido.'
            action = 'Confirmar código'
            self.resend_button.pack(side='left')
        else:
            entries = [('password', 'Senha da verificação em duas etapas', 0, 0, 2)]
            heading = 'Verificação em duas etapas'
            hint = 'Use a senha de verificação em duas etapas que você definiu no Telegram.'
            action = 'Entrar'
        self.login_heading.configure(text=heading)
        self.login_hint.configure(text=hint)
        self.login_button.configure(text=action)
        for key, label, row, column, span in entries:
            padding = (0, 9) if key == 'api_id' else (0, 0)
            ttk.Label(self.login_form, text=label, style='FieldLabel.TLabel').grid(row=row, column=column, columnspan=span, sticky='w', padx=padding, pady=(9, 4))
            entry = ttk.Entry(self.login_form, textvariable=self.login_inputs[key], width=12, show='•' if key in {'password', 'api_hash'} else '')
            self.login_entries[key] = entry
            entry.grid(row=row + 1, column=column, columnspan=span, sticky='ew', padx=padding, ipady=3)
            entry.bind('<Return>', lambda _: self.submit_login())
            entry.bind('<KeyRelease>', lambda _, field=entry: field.state(['!invalid']), add='+')
            if self.stage != 'credentials':
                entry.after_idle(entry.focus_set)

    def build_dashboard(self):
        header = ttk.Frame(self.dashboard, style='Panel.TFrame', padding=(19, 9))
        header.pack(fill='x')
        self.draw_mark(header, PANEL).pack(side='left', padx=(0, 8))
        ttk.Label(header, text='Telegram Aulas', style='Brand.TLabel').pack(side='left')
        more = ttk.Menubutton(header, text='Opções')
        more.pack(side='right')
        ttk.Button(header, text='Pasta de downloads', command=self.open_folder).pack(side='right', padx=(0, 7))
        menu = self.options_menu = tk.Menu(more, tearoff=False)
        menu.add_command(label='Pausar fila global', command=lambda: self.queue_action('global_pause'))
        self.pause_menu_index = menu.index('end')
        menu.add_command(label='Mais colunas na tabela', command=self.toggle_columns)
        self.columns_menu_index = menu.index('end')
        menu.add_command(label='Configurações', command=self.open_settings)
        menu.add_separator()
        for label, handler in (('Exportar índice CSV/JSON', self.export_index), ('Exportar diagnóstico', lambda: self.export_index(True)),
                               ('Limpar temporários', self.clean_temporaries),
                               ('Verificar versão', lambda: self.backend.call('version_check')), ('Sair da conta', self.logout)):
            menu.add_command(label=label, command=handler)
        more.configure(menu=menu)
        ttk.Separator(self.dashboard).pack(fill='x')
        self.build_transfer_dock()

        body = ttk.Frame(self.dashboard)
        body.pack(fill='both', expand=True)
        self.build_group_sidebar(body)
        ttk.Separator(body, orient='vertical').pack(side='left', fill='y')
        workspace = ttk.Frame(body, padding=(15, 12))
        workspace.pack(fill='both', expand=True)
        heading = ttk.Frame(workspace)
        heading.pack(fill='x', pady=(0, 8))
        self.group_title = ttk.Label(heading, text='Biblioteca', style='Title.TLabel')
        self.group_title.pack(side='left', fill='x', expand=True)

        metrics = ttk.Frame(workspace, style='Panel.TFrame', padding=(9, 6))
        metrics.pack(fill='x', pady=(0, 8))
        self.metrics = []
        for column, (label, style) in enumerate((('No catálogo', 'Metric.TLabel'), ('Na fila', 'Metric.TLabel'),
                                                ('Concluídos', 'MetricGood.TLabel'), ('Com problemas', 'MetricWarn.TLabel'))):
            metrics.columnconfigure(column, weight=1, uniform='metric')
            count = ttk.Frame(metrics, style='Panel.TFrame', padding=(9, 0))
            count.grid(row=0, column=column, sticky='ew')
            value = ttk.Label(count, text='—', style=style)
            value.pack(side='left', padx=(0, 6))
            ttk.Label(count, text=label, style='Hint.TLabel').pack(side='left')
            self.metrics.append(value)

        library = ttk.Frame(workspace, style='Panel.TFrame', padding=(9, 8))
        library.pack(fill='both', expand=True)
        self.build_queue_controls(library)
        self.build_library_table(library)

    def build_group_sidebar(self, parent):
        sidebar = ttk.Frame(parent, style='Side.TFrame', padding=(10, 12))
        sidebar.pack(side='left', fill='y')
        ttk.Label(sidebar, text='Grupos e canais', style='Side.TLabel').pack(anchor='w', pady=(0, 7))
        self.group_search = tk.StringVar()
        ttk.Label(sidebar, text='Buscar grupo', style='Side.TLabel', font=('Segoe UI', 9)).pack(anchor='w')
        ttk.Entry(sidebar, textvariable=self.group_search, width=22).pack(fill='x', pady=(3, 7))
        group_box = ttk.Frame(sidebar, style='Side.TFrame')
        self.chat_list = ttk.Treeview(group_box, show='tree', selectmode='browse', style='Groups.Treeview', takefocus=True)
        self.chat_list.column('#0', width=186, minwidth=186, stretch=False)
        self.chat_list.pack(side='left', fill='both', expand=True)
        scrollbar = ttk.Scrollbar(group_box, command=self.chat_list.yview)
        scrollbar.pack(side='right', fill='y')
        self.chat_list.configure(yscrollcommand=scrollbar.set)
        group_box.pack(fill='both', expand=True)
        self.chat_list.bind('<<TreeviewSelect>>', self.choose_chat)
        self.group_search.trace_add('write', self.refresh_chat_list)
        self.refresh_button = ttk.Button(sidebar, text='Atualizar grupos', command=lambda: self.auth_call('load_chats'))
        self.refresh_button.pack(side='bottom', before=group_box, fill='x', pady=(8, 0))
        self.groups_label = ttk.Label(sidebar, style='Side.TLabel', font=('Segoe UI', 9))
        self.groups_label.pack(side='bottom', before=group_box, fill='x', pady=(5, 0))

    def build_transfer_dock(self):
        dock = ttk.Frame(self.dashboard, style='Panel.TFrame')
        dock.pack(side='bottom', fill='x')
        ttk.Separator(dock).pack(fill='x')
        self.transfer_detail = ttk.Frame(dock, style='Panel.TFrame', padding=(15, 5))
        toolbar = self.dock_toolbar = ttk.Frame(dock, style='Panel.TFrame', padding=(15, 8))
        toolbar.pack(fill='x')
        self.dock_label = ttk.Label(toolbar, text='Fila de downloads', style='FieldLabel.TLabel', width=21)
        self.dock_label.pack(side='left', padx=(0, 8))
        self.queue_progress = ttk.Progressbar(toolbar, maximum=100, style='Queue.Horizontal.TProgressbar', length=90)
        self.queue_progress.pack(side='left', fill='x', expand=True, padx=(0, 8))
        self.queue_percent = ttk.Label(toolbar, text='—', style='Hint.TLabel', width=5)
        self.queue_percent.pack(side='left')
        self.global_text = tk.StringVar(value='Nenhum download')
        ttk.Label(toolbar, textvariable=self.global_text, style='Hint.TLabel').pack(side='left', padx=(0, 9))
        self.workers_button = ttk.Button(toolbar, text='Transferências', command=self.toggle_transfer_detail)
        self.workers_button.pack(side='right', padx=(7, 0))
        self.queue_pause = ttk.Button(toolbar, text='Pausar fila', state='disabled', command=lambda: self.queue_action('global_pause'))
        self.queue_pause.pack(side='right')

    def build_queue_controls(self, parent):
        actions = ttk.Frame(parent, style='Panel.TFrame')
        actions.pack(fill='x', pady=(0, 7))
        self.action_buttons = {}
        for key, label, style in (('all', 'Baixar tudo', 'TButton'), ('pause', 'Pausar grupo', 'TButton')):
            button = self.action_buttons[key] = ttk.Button(actions, text=label, style=style,
                                                           command=lambda k=key: self.queue_action(k), state='disabled')
            button.pack(side='left', padx=(0, 6))
        self.action_menu_button = ttk.Menubutton(actions, text='Ações', state='disabled')
        self.action_menu_button.pack(side='left')
        self.action_menu = tk.Menu(self.action_menu_button, tearoff=False)
        self.queue_menu_items = {}
        for key, label in (('scan', 'Sincronizar agora'), ('retry', 'Repetir falhas'), ('mark_filtered', 'Marcar todos os resultados'),
                           ('integrity', 'Verificar integridade'),
                           ('priority', 'Subir ao topo'), ('redownload', 'Baixar de novo'), ('skip', 'Ignorar'), ('link', 'Copiar link')):
            self.action_menu.add_command(label=label, command=lambda k=key: self.queue_action(k))
            self.queue_menu_items[key] = self.action_menu.index('end')
        self.action_menu_button.configure(menu=self.action_menu)
        self.auto = tk.BooleanVar()
        self.automatic = ttk.Checkbutton(actions, text='Baixar novas postagens', style='Panel.TCheckbutton', variable=self.auto, state='disabled',
                                         command=lambda: self.backend.call('command', self.chat_id, 'automatic', self.auto.get()))
        self.automatic.pack(side='right')

        types = ttk.Frame(parent, style='Panel.TFrame')
        types.pack(fill='x', pady=(0, 7))
        self.kind = tk.StringVar(value=next(iter(KINDS)))
        self.status = tk.StringVar(value=next(iter(STATUSES)))
        ttk.Combobox(types, textvariable=self.status, values=list(STATUSES), state='readonly', width=17).pack(side='right')
        self.kind_buttons = {}
        for label in ('Todos os tipos', 'Vídeos', 'PDFs'):
            button = ttk.Button(types, text=label, style='NavSelected.TButton' if label == 'Todos os tipos' else 'TButton',
                                command=lambda target=label: self.kind.set(target))
            self.kind_buttons[label] = button
            button.pack(side='left', padx=(0, 5))

        filters = ttk.Frame(parent, style='Panel.TFrame')
        filters.pack(fill='x', pady=(0, 6))
        self.search = tk.StringVar()
        self.topic = tk.StringVar(value='Todos os tópicos')
        self.topic_values = {'Todos os tópicos': ''}
        self.date_from, self.date_to = tk.StringVar(), tk.StringVar()
        ttk.Label(filters, text='Buscar', style='Hint.TLabel').pack(side='left', padx=(0, 7))
        self.search_entry = ttk.Entry(filters, textvariable=self.search, width=12)
        self.search_entry.pack(side='left', fill='x', expand=True, padx=(0, 7))
        self.mark_page = ttk.Button(filters, text='Marcar página', command=self.toggle_visible_marks, state='disabled')
        self.mark_page.pack(side='left', padx=(0, 6))
        self.filters_button = ttk.Button(filters, text='Mais filtros', command=self.toggle_filters)
        self.filters_button.pack(side='left')
        self.advanced = ttk.Frame(parent, style='Panel.TFrame')
        ttk.Combobox(self.advanced, textvariable=self.kind, values=list(KINDS), state='readonly', width=11).pack(side='left', padx=(0, 6))
        self.topic_picker = ttk.Combobox(self.advanced, textvariable=self.topic, values=list(self.topic_values), state='readonly', width=11)
        self.topic_picker.pack(side='left', padx=(0, 10))
        self.date_entries = []
        for label, value in (('De', self.date_from), ('Até', self.date_to)):
            ttk.Label(self.advanced, text=label, style='Hint.TLabel').pack(side='left', padx=(0, 4))
            entry = ttk.Entry(self.advanced, textvariable=value, width=9)
            entry.pack(side='left', padx=(0, 7))
            self.date_entries.append(entry)
        ttk.Label(self.advanced, text='DD/MM/AAAA', style='Hint.TLabel').pack(side='left')
        ttk.Button(self.advanced, text='Limpar filtros', command=self.reset_filters).pack(side='right')
        for var in (self.search, self.kind, self.status, self.topic, self.date_from, self.date_to):
            var.trace_add('write', self.new_filter)
        self.root.bind('<Control-f>', self.focus_search)
        self.root.bind('<F5>', self.refresh_view)

    def build_library_table(self, parent):
        self.table = table = ttk.Frame(parent, style='Panel.TFrame')
        table.pack(fill='both', expand=True, pady=(2, 0))
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ('mark', 'name', 'chat', 'topic', 'kind', 'date', 'size', 'status', 'progress', 'speed', 'eta')
        self.compact_columns = ('mark', 'name', 'kind', 'size', 'status', 'progress')
        self.all_columns = columns
        self.detailed_columns = False
        self.tree = ttk.Treeview(table, columns=columns, displaycolumns=self.compact_columns, show='headings', selectmode='extended', height=8)
        for column, label, width in zip(columns, ('□', 'Arquivo', 'Grupo', 'Tópico', 'Tipo', 'Postagem', 'Tamanho', 'Estado', 'Progresso', 'Velocidade', 'Restante'), (35, 220, 150, 104, 88, 118, 77, 102, 78, 82, 82)):
            self.tree.heading(column, text=label, anchor='w')
            self.tree.column(column, width=width, minwidth=35 if column == 'mark' else 63 if column != 'name' else 130,
                             stretch=column == 'name', anchor='center' if column == 'mark' else 'w')
        self.tree.heading('mark', command=self.toggle_visible_marks)
        scrollbar = ttk.Scrollbar(table, command=self.tree.yview)
        horizontal = ttk.Scrollbar(table, orient='horizontal', command=self.tree.xview)

        def horizontal_position(first, last):
            horizontal.set(first, last)
            if float(first) == 0 and float(last) == 1:
                horizontal.grid_remove()
            else:
                horizontal.grid()

        self.tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal_position)
        self.tree.grid(row=0, column=0, sticky='nsew')
        scrollbar.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        self.tree.tag_configure('alternate', background='#F3F7FD')
        self.tree.tag_configure('active', foreground=ACCENT)
        self.tree.tag_configure('done', foreground=GREEN)
        self.tree.tag_configure('blocked', foreground=AMBER)
        self.tree.tag_configure('missing', foreground=AMBER)
        self.tree.bind('<<TreeviewSelect>>', self.selection_changed)
        self.tree.bind('<Button-1>', self.mark_click)
        self.tree.bind('<space>', self.mark_focused)
        self.tree.bind('<Double-Button-1>', self.open_item)
        self.tree.bind('<Button-3>', self.show_row_menu)
        self.empty = ttk.Frame(table, style='Panel.TFrame', padding=(12, 9))
        self.empty_heading = ttk.Label(self.empty, style='Empty.TLabel')
        self.empty_heading.pack(pady=(0, 5))
        self.empty_hint = ttk.Label(self.empty, style='Hint.TLabel', wraplength=365, justify='center')
        self.empty_hint.pack()
        self.empty_button = ttk.Button(self.empty)
        self.show_empty_state('Escolha um grupo ou canal', '')

        bottom = ttk.Frame(parent, style='Panel.TFrame')
        bottom.pack(side='bottom', fill='x', before=table)
        footer = ttk.Frame(bottom, style='Panel.TFrame')
        footer.pack(fill='x', pady=(6, 0))
        self.sync_text = tk.StringVar(value='Selecione uma origem')
        self.next_button = ttk.Button(footer, text='Próxima', command=lambda: self.change_page(1), state='disabled')
        self.next_button.pack(side='right')
        self.page_label = ttk.Label(footer, text='0 arquivos', style='Hint.TLabel')
        self.page_label.pack(side='right', padx=8)
        self.previous_button = ttk.Button(footer, text='Anterior', command=lambda: self.change_page(-1), state='disabled')
        self.previous_button.pack(side='right')
        ttk.Label(footer, textvariable=self.sync_text, style='Hint.TLabel', wraplength=415).pack(side='left', fill='x', expand=True)
        self.details = ttk.Label(bottom, text='', style='Hint.TLabel', wraplength=730)
        self.details.pack(anchor='w', fill='x', pady=(4, 0))
        selection = ttk.Frame(bottom, style='Panel.TFrame', padding=(0, 6))
        selection.pack(fill='x')
        self.selection_text = tk.StringVar(value='Nenhum arquivo marcado')
        ttk.Label(selection, textvariable=self.selection_text, style='FieldLabel.TLabel').pack(side='left', padx=(0, 10))
        self.clear_button = ttk.Button(selection, text='Limpar', command=self.clear_marks, state='disabled')
        self.clear_button.pack(side='left', padx=(0, 10))
        ttk.Label(selection, text='Pasta base', style='Hint.TLabel').pack(side='left', padx=(0, 5))
        self.destination_text = tk.StringVar(value=str(DOWNLOAD_DIR))
        ttk.Entry(selection, textvariable=self.destination_text, width=12, state='readonly').pack(side='left', fill='x', expand=True)
        self.folder_button = ttk.Button(selection, text='Alterar…', state='disabled', command=self.change_destination)
        self.folder_button.pack(side='left', padx=5)
        selected = self.action_buttons['selected'] = ttk.Button(selection, text='Baixar seleção', style='Accent.TButton', state='disabled',
                                                                command=lambda: self.queue_action('selected'))
        selected.pack(side='right')

    def auth_call(self, method, *args):
        if self.busy or not self.ready:
            return
        self.busy = True
        self.login_button.state(['disabled'])
        self.resend_button.state(['disabled'])
        self.refresh_button.state(['disabled'])
        self.login_status.configure(text='Aguardando o Telegram…', style='Hint.TLabel')
        self.backend.call(method, *args)

    def submit_login(self, resend=False):
        if self.stage == 'credentials' or resend:
            api_id, api_hash, phone = [self.login_inputs[key].get().strip() for key in ('api_id', 'api_hash', 'phone')]
            checks = (('api_id', api_id.isascii() and api_id.isdecimal(), 'Informe o API ID numérico do portal.'),
                      ('api_hash', len(api_hash) == 32 and all(c in '0123456789abcdefABCDEF' for c in api_hash),
                       'Informe o API Hash de 32 caracteres do portal.'),
                      ('phone', bool(phone), 'Informe o telefone usado no Telegram.'))
            for key, valid, reason in checks:
                if not valid:
                    self.login_error(key, reason)
                    return
            self.auth_call('send_code', api_id, api_hash, phone)
        elif self.stage == 'code':
            code = self.login_inputs['code'].get().replace(' ', '').strip()
            if code:
                self.auth_call('verify', code)
            else:
                self.login_error('code', 'Digite o código recebido do Telegram.')
        elif self.login_inputs['password'].get():
            self.auth_call('verify', None, self.login_inputs['password'].get())
            self.login_inputs['password'].set('')
        else:
            self.login_error('password', 'Informe a senha da verificação em duas etapas.')

    def login_error(self, key, reason):
        self.login_status.configure(text=reason, style='Error.TLabel')
        if entry := self.login_entries.get(key):
            entry.state(['invalid'])
            entry.focus_set()

    def refresh_chat_list(self, *_):
        query = search_key(self.group_search.get().strip())
        rows = [(cid, title) for cid, title in self.chats.items() if cid == 0 or query in search_key(f'{title} {cid}')]
        children = self.chat_list.get_children()
        if children:
            self.chat_list.delete(*children)
        for cid, title in rows:
            self.chat_list.insert('', 'end', iid=str(cid), text=title)
        matching = sum(cid != 0 for cid, _ in rows)
        self.groups_label.configure(text=f'{group_count(matching)} origens' if matching else 'Nenhum grupo encontrado' if query else '')
        self.highlight_chat()

    def highlight_chat(self):
        key = str(self.chat_id)
        if self.chat_list.exists(key) and self.chat_list.selection() != (key,):
            self.chat_list.selection_set(key)
            self.chat_list.focus(key)
            self.chat_list.see(key)

    def choose_chat(self, _):
        selected = self.chat_list.selection()
        if selected and int(selected[0]) != self.chat_id:
            self.backend.call('select', int(selected[0]))

    @staticmethod
    def can_mark(row):
        return (row['status'] in DOWNLOADABLE and not row.get('source_deleted') and row.get('source_status') != 'protected'
                and not row.get('protected_chat'))

    def toggle_mark(self, key):
        row = self.rows.get(key)
        if row and self.can_mark(row):
            if key in self.marked:
                self.marked.pop(key)
            else:
                self.marked[key] = row['chat_id'], row['message_id'], row['size']
            self.selection_changed()

    def mark_click(self, event):
        if self.tree.identify_region(event.x, event.y) == 'cell' and self.tree.identify_column(event.x) == '#1':
            self.tree.focus_set()
            self.tree.focus(self.tree.identify_row(event.y))
            self.toggle_mark(self.tree.focus())
            return 'break'

    def mark_focused(self, _):
        self.toggle_mark(self.tree.focus())
        return 'break'

    def toggle_visible_marks(self):
        eligible = {key: (row['chat_id'], row['message_id'], row['size']) for key, row in self.rows.items() if self.can_mark(row)}
        if eligible.keys() <= self.marked.keys():
            for key in eligible:
                self.marked.pop(key)
        else:
            self.marked.update(eligible)
        self.selection_changed()

    def clear_marks(self):
        self.marked.clear()
        self.tree.selection_remove(*self.tree.selection())
        self.selection_changed()

    def change_destination(self):
        if self.chat_id is None:
            return
        folder = filedialog.askdirectory(parent=self.root, initialdir=self.destination_text.get())
        if folder:
            if self.chat_id:
                self.backend.call('configure_group', self.chat_id, folder, self.chat_options.get('priority', 0))
            else:
                self.backend.call('configure', {'destination': folder})
            self.next_view = 0

    def queue_action(self, action):
        if action == 'pause' and self.chat_id == 0:
            action = 'global_pause'
        if action == 'mark_filtered':
            if self.chat_id is not None:
                date_from, date_to = self.dates_for_filter()
                self.backend.call('mark_matching', self.revision, self.chat_id, KINDS[self.kind.get()], STATUSES[self.status.get()],
                                  self.search.get().strip(), self.topic_values.get(self.topic.get(), ''), date_from, date_to)
            return
        rows = [self.rows[iid] for iid in self.tree.selection() if iid in self.rows]
        groups = {}
        targets = ((row['chat_id'], row['message_id'], row['size']) for row in rows if action != 'selected' or self.can_mark(row))
        for cid, mid, _ in self.marked.values() if action == 'selected' and self.marked else targets:
            groups.setdefault(cid, []).append(mid)
        if action in {'selected', 'priority', 'redownload', 'skip', 'link'} and not groups:
            self.show_notice('Selecione pelo menos um arquivo.')
            return
        if action == 'link':
            self.copy_link(rows[0])
            return
        if action == 'integrity':
            for cid, ids in groups.items() if groups else [(self.chat_id, None)]:
                self.backend.call('integrity', cid, ids)
            self.show_notice('Solicitada a verificação do catálogo e dos arquivos.')
            return
        if action in {'selected', 'priority', 'redownload', 'skip'}:
            for cid, ids in groups.items():
                self.backend.call('command', cid, action, ids)
            if action == 'selected':
                self.clear_marks()
                count = sum(map(len, groups.values()))
                self.show_notice(f'{group_count(count)} arquivo(s) enviado(s) para a fila.')
        else:
            value = not self.paused if action == 'pause' else not self.global_paused if action == 'global_pause' else None
            self.backend.call('command', self.chat_id, action, value)
        self.next_view = 0

    def copy_link(self, item):
        cid = str(item['chat_id'])
        if not cid.startswith('-100') or item.get('protected_chat'):
            self.show_notice('O link da origem está indisponível para este grupo.')
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(f"https://t.me/c/{cid[4:]}/{item['message_id']}")
        self.show_notice('Link copiado. O acesso depende da permissão no Telegram.')

    def show_notice(self, text):
        self.notice, self.notice_until = text, time.monotonic() + 10
        self.details.configure(text=text)

    def open_settings(self):
        self.backend.call('configure', {})

    def settings_dialog(self, settings):
        window = tk.Toplevel(self.root)
        window.title('Configurações · Telegram Aulas')
        window.transient(self.root)
        window.configure(bg=BG)
        window.resizable(False, False)
        body = ttk.Frame(window, padding=19)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='Configurações', style='Title.TLabel').pack(anchor='w', pady=(0, 10))
        tabs = ttk.Notebook(body)
        tabs.pack(fill='both', expand=True)
        transfers = ttk.Frame(tabs, style='Panel.TFrame', padding=15)
        folders = ttk.Frame(tabs, style='Panel.TFrame', padding=15)
        tabs.add(transfers, text='Transferências')
        tabs.add(folders, text='Pastas e nomes')
        settings = dict(settings, group_destination=self.chat_options.get('destination', ''),
                        group_priority=self.chat_options.get('priority', 0))
        limits = {'concurrency': (1, 4), 'bandwidth': (0, 2**40), 'disk_margin': (0, 2**50),
                  'scan_interval': (5, 86400), 'reconcile_interval': (60, 604800)}
        transfer_fields = [('concurrency', 'Downloads simultâneos'),
                           ('bandwidth', 'Limite de banda (B/s)'), ('disk_margin', 'Margem de espaço livre (bytes)'),
                           ('scan_interval', 'Sincronização (segundos)'), ('reconcile_interval', 'Reconciliação (segundos)')]
        folder_fields = [('destination', 'Pasta global'), ('template', 'Modelo de nome'), ('duplicates', 'Arquivos duplicados')]
        if self.chat_id:
            folder_fields += [('group_destination', 'Pasta do grupo'), ('group_priority', 'Prioridade do grupo')]
        duplicate_policies = {'Manter downloads independentes': 'keep', 'Criar vínculo no disco': 'hardlink',
                              'Criar uma cópia independente': 'copy', 'Usar a cópia existente': 'skip'}
        inputs = {}

        def pick_folder(value):
            path = filedialog.askdirectory(parent=window, initialdir=value.get() or str(DOWNLOAD_DIR.parent))
            if path:
                value.set(path)

        for panel, fields in ((transfers, transfer_fields), (folders, folder_fields)):
            panel.columnconfigure(1, weight=1)
            for index, (key, label) in enumerate(fields):
                ttk.Label(panel, text=label, style='FieldLabel.TLabel').grid(row=index, column=0, sticky='w', padx=(0, 10), pady=4)
                value = inputs[key] = tk.StringVar(value=settings[key])
                if key == 'duplicates':
                    value.set(next(label for label, code in duplicate_policies.items() if code == settings[key]))
                    entry = ttk.Combobox(panel, textvariable=value, values=list(duplicate_policies), state='readonly', width=27)
                else:
                    entry = ttk.Entry(panel, textvariable=value, width=29)
                entry.grid(row=index, column=1, sticky='ew', pady=4)
                if key.endswith('destination'):
                    ttk.Button(panel, text='Escolher…', command=lambda v=value: pick_folder(v)).grid(row=index, column=2, padx=(7, 0))

        tray = tk.BooleanVar(value=settings['tray'])
        ttk.Checkbutton(transfers, text='Usar bandeja e notificações do Windows', style='Panel.TCheckbutton', variable=tray).grid(
            row=len(transfer_fields), column=0, columnspan=3, sticky='w', pady=(8, 0))
        ttk.Label(transfers, text='Use 0 no limite de banda para desativá-lo.', style='Hint.TLabel').grid(
            row=len(transfer_fields) + 1, column=0, columnspan=3, sticky='w', pady=(5, 0))
        ttk.Label(folders, text='Exemplo de modelo: {topico}/{data}_{nome}', style='Hint.TLabel').grid(
            row=len(folder_fields), column=0, columnspan=3, sticky='w', pady=(8, 0))
        error = ttk.Label(body, style='Muted.TLabel', wraplength=425)
        error.pack(fill='x', pady=(8, 0))

        def save():
            values = {key: var.get().strip() for key, var in inputs.items()}
            group_path = values.pop('group_destination', '')
            group_priority = values.pop('group_priority', '0')
            values['duplicates'] = duplicate_policies[values['duplicates']]
            try:
                invalid = next((label for key, label in transfer_fields if not limits[key][0] <= int(values[key]) <= limits[key][1]), '')
                if invalid:
                    error.configure(text=f'Confira o intervalo permitido em {invalid.lower()}.', foreground=RED)
                    return
                int(group_priority)
                if values['template']:
                    validate_template(values['template'])
            except ValueError as exc:
                text = str(exc) if 'Modelo' in str(exc) else 'Informe números inteiros nos campos numéricos.'
                error.configure(text=text, foreground=RED)
                return
            self.backend.call('configure', dict(values, tray=tray.get()), self.chat_id or None, group_path, group_priority)
            window.destroy()

        actions = ttk.Frame(body)
        actions.pack(fill='x', pady=(7, 0))
        ttk.Button(actions, text='Salvar alterações', style='Accent.TButton', command=save).pack(side='right')
        ttk.Button(actions, text='Cancelar', command=window.destroy).pack(side='right', padx=(0, 7))
        window.bind('<Escape>', lambda _: window.destroy())
        window.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - window.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - window.winfo_reqheight()) // 3
        window.geometry(f'+{max(0, x)}+{max(0, y)}')

    def export_index(self, diagnostic=False):
        types = [('Diagnóstico ZIP', '*.zip')] if diagnostic else [('Planilha CSV', '*.csv'), ('JSON', '*.json')]
        destination = filedialog.asksaveasfilename(parent=self.root, defaultextension='.zip' if diagnostic else '.csv', filetypes=types)
        if destination:
            self.backend.call('export', destination, self.chat_id, diagnostic)

    def clean_temporaries(self):
        if messagebox.askyesno('Limpar temporários', 'Remover temporários de itens ignorados e arquivos .part órfãos?', parent=self.root):
            self.backend.call('cleanup_partials')

    def logout(self):
        if messagebox.askyesno('Sair da conta', 'Encerrar a sessão do Telegram Aulas e apagar suas credenciais locais?', parent=self.root):
            self.auth_call('logout')

    def new_filter(self, *_):
        self.page, self.next_view = 0, 0
        self.revision += 1
        for key, button in self.kind_buttons.items():
            button.configure(style='NavSelected.TButton' if key == self.kind.get() else 'TButton')

    def toggle_columns(self):
        self.detailed_columns = not self.detailed_columns
        self.configure_columns()
        self.options_menu.entryconfigure(self.columns_menu_index, label='Menos colunas na tabela' if self.detailed_columns else 'Mais colunas na tabela')

    def configure_columns(self):
        columns = self.all_columns if self.detailed_columns else self.compact_columns
        if not self.detailed_columns and self.chat_id == 0:
            columns = (*columns[:2], 'chat', *columns[2:])
        self.tree.configure(displaycolumns=columns)

    def focus_search(self, _):
        if self.authed:
            self.search_entry.focus_set()
            self.search_entry.selection_range(0, 'end')
            return 'break'

    def refresh_view(self, _):
        if self.authed:
            if self.chat_id is None:
                self.auth_call('load_chats')
            else:
                self.queue_action('scan')
            return 'break'

    def toggle_filters(self):
        if self.advanced.winfo_manager():
            self.advanced.pack_forget()
            self.filters_button.configure(text='Mais filtros')
        else:
            self.advanced.pack(fill='x', before=self.table, pady=(0, 4))
            self.filters_button.configure(text='Menos filtros')

    def reset_filters(self):
        for field, default in ((self.search, ''), (self.kind, next(iter(KINDS))), (self.status, next(iter(STATUSES))),
                               (self.topic, 'Todos os tópicos'), (self.date_from, ''), (self.date_to, '')):
            field.set(default)

    def dates_for_filter(self):
        dates = []
        for value, entry in zip((self.date_from.get(), self.date_to.get()), self.date_entries):
            value = value.strip()
            result = ''
            if value:
                for format_string in ('%d/%m/%Y', '%Y-%m-%d'):
                    try:
                        result = dt.datetime.strptime(value, format_string).date().isoformat()
                        break
                    except ValueError:
                        continue
            entry.state(['invalid' if value and not result else '!invalid'])
            dates.append(result)
        if all(dates) and dates[0] > dates[1]:
            self.date_entries[1].state(['invalid'])
            return '', ''
        return dates

    def selection_changed(self, _=None):
        selection = [self.rows[key] for key in self.tree.selection() if key in self.rows]
        statuses = {row['status'] for row in selection}
        selected_sizes = [row['size'] for row in selection if self.can_mark(row)]
        sizes = [size for _, _, size in self.marked.values()] if self.marked else selected_sizes
        self.action_buttons['selected'].state(['!disabled' if sizes else 'disabled'])
        self.clear_button.state(['!disabled' if self.marked or selection else 'disabled'])
        self.selection_text.set(f'{group_count(len(sizes))} marcados · {size_label(sum(sizes))}' if sizes else 'Nenhum arquivo marcado')
        eligible = {key for key, row in self.rows.items() if self.can_mark(row)}
        all_marked = bool(eligible) and eligible <= self.marked.keys()
        self.mark_page.state(['!disabled' if eligible else 'disabled'])
        self.mark_page.configure(text='Desmarcar página' if all_marked else 'Marcar página')
        self.tree.heading('mark', text='☑' if all_marked else '□')
        for key in self.rows:
            mark = self.mark_symbol(key, eligible)
            if self.tree.exists(key) and self.tree.set(key, 'mark') != mark:
                self.tree.set(key, 'mark', mark)
        for action, enabled in (('priority', bool(statuses & {'new', 'queued', 'retry_wait'})), ('redownload', 'missing' in statuses),
                                ('skip', bool(statuses - {'done', 'blocked', 'skipped'})),
                                ('link', len(selection) == 1 and str(selection[0]['chat_id']).startswith('-100') and not selection[0].get('protected_chat'))):
            self.action_menu.entryconfigure(self.queue_menu_items[action], state='normal' if enabled else 'disabled')
        self.show_details()

    def mark_symbol(self, key, eligible):
        return '☑' if key in self.marked else '□' if key in eligible else ''

    def toggle_transfer_detail(self):
        if self.transfer_detail.winfo_manager():
            self.transfer_detail.pack_forget()
            self.workers_button.configure(text='Transferências')
        else:
            self.transfer_detail.pack(fill='x', before=self.dock_toolbar)
            self.workers_button.configure(text='Ocultar detalhes')
            self.render_transfers()

    def render_transfers(self):
        for child in self.transfer_detail.winfo_children():
            child.destroy()
        if not self.transfer_rows:
            ttk.Label(self.transfer_detail, text='Nenhum arquivo em transferência.', style='Hint.TLabel').pack(anchor='w')
            return
        for item in self.transfer_rows:
            row = ttk.Frame(self.transfer_detail, style='Panel.TFrame')
            row.pack(fill='x', pady=2)
            name = item['name']
            if len(name) > 49:
                name = f'{name[:46]}…'
            ttk.Label(row, text=name, style='Panel.TLabel', width=49).pack(side='left', padx=(0, 9))
            percent = min(100, round(item['bytes'] * 100 / max(item['size'], 1)))
            ttk.Progressbar(row, value=percent, length=75, style='Queue.Horizontal.TProgressbar').pack(side='left', fill='x', expand=True)
            speed = f" · {size_label(item['speed'])}/s" if item['speed'] else ''
            ttk.Label(row, text=f"{size_label(item['bytes'])} de {size_label(item['size'])}{speed}", style='Hint.TLabel', width=28).pack(side='left', padx=(9, 0))

    def update_dock(self, chat, cooldown):
        pending, speed, remaining = (chat.get(key, 0) for key in ('global_count', 'global_speed', 'remaining'))
        done = chat.get('global_done_bytes', 0)
        if pending:
            if self.queue_baseline is None or done < self.queue_baseline:
                self.queue_baseline = done
            total = chat.get('global_pending_bytes', remaining) + done - self.queue_baseline
            percent = min(100, max(0, round(100 * (total - remaining) / max(total, 1))))
        else:
            self.queue_baseline, percent = None, 0
        labels = {'DISK_FULL': 'Espaço insuficiente', 'SESSION_INVALID': 'Sessão expirada', 'USER': 'Fila pausada'}
        reason = chat.get('global_pause')
        title = labels.get(reason, 'Em transferência' if speed else 'Fila de downloads')
        if cooldown:
            title = 'Aguardando Telegram'
        self.dock_label.configure(text=title)
        self.queue_progress.configure(value=percent)
        self.queue_percent.configure(text=f'{percent}%' if pending else '—')
        detail = f'{group_count(pending)} na fila' if pending else 'Nenhum download'
        if cooldown:
            detail += f' · {cooldown} s'
        elif speed:
            detail += f' · {size_label(speed)}/s · {eta_label(remaining, speed)}'
        self.global_text.set(detail)
        self.queue_pause.configure(text='Retomar fila' if reason else 'Pausar fila')
        self.queue_pause.state(['!disabled' if pending or reason else 'disabled'])
        transfers = tuple(chat.get('transfers', ()))
        if transfers != self.transfer_rows:
            self.transfer_rows = transfers
            if self.transfer_detail.winfo_manager():
                self.render_transfers()

    def show_row_menu(self, event):
        row = self.tree.identify_row(event.y)
        if row:
            self.tree.focus(row)
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            self.selection_changed()
            try:
                self.action_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.action_menu.grab_release()

    def show_empty_state(self, title, detail, button='', action=None):
        self.empty_heading.configure(text=title)
        self.empty_hint.configure(text=detail)
        if detail and not self.empty_hint.winfo_manager():
            self.empty_hint.pack(after=self.empty_heading)
        elif not detail:
            self.empty_hint.pack_forget()
        if button:
            self.empty_button.configure(text=button, command=action)
            if not self.empty_button.winfo_manager():
                self.empty_button.pack(pady=(10, 0))
        else:
            self.empty_button.pack_forget()
        self.empty.place(relx=.5, rely=.5, anchor='center')

    def change_page(self, step):
        self.page = max(0, self.page + step)
        self.next_view = 0
        self.revision += 1

    def open_folder(self):
        root = Path(self.chat_options.get('destination') or self.chat_options.get('global_destination') or DOWNLOAD_DIR)
        group = root / str(self.chat_id)
        folder = group if self.chat_id is not None and group.is_dir() else root
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except OSError as exc:
            messagebox.showerror('Pasta de downloads', describe(exc), parent=self.root)

    def open_item(self, event):
        item = self.rows.get(self.tree.identify_row(event.y))
        if item and item['status'] == 'done':
            try:
                path = Path(item['local_path']) if item.get('local_path') else file_path(DOWNLOAD_DIR, item)
                blocked = {'.exe', '.bat', '.cmd', '.msi', '.com', '.scr', '.vbs', '.js', '.jse', '.wsf', '.lnk', '.ps1', '.url', '.hta', '.reg', '.cpl'}
                if path.suffix.casefold() in blocked:
                    os.startfile(path.parent)
                    self.show_notice('A pasta foi aberta. Este tipo de arquivo pode executar código.')
                else:
                    os.startfile(path)
            except OSError as exc:
                self.details.configure(text=describe(exc))

    def show_details(self):
        if time.monotonic() < self.notice_until:
            return
        selection = self.tree.selection()
        row = self.rows.get(selection[0]) if len(selection) == 1 else None
        if row:
            details = [row['name'], row['error'], row.get('error_detail'), row.get('caption'), f"{size_label(row['bytes'])} de {size_label(row['size'])}"]
            self.details.configure(text=' · '.join(dict.fromkeys(part[:190] for part in details if part)))
        elif len(selection) > 1:
            self.details.configure(text=f'{len(selection)} arquivos selecionados')
        else:
            self.details.configure(text='')

    def update_view(self, payload):
        chat_id, summary, count, page, rows, chat, sync, cooldown = payload
        if chat_id != self.chat_id:
            return
        self.count, self.page = count, page
        numbers = (sum(summary.values()), sum(summary.get(key, 0) for key in ('queued','active','retry_wait')),
                   summary.get('done', 0), sum(summary.get(key, 0) for key in ('failed', 'blocked', 'retry_wait')))
        for label, number in zip(self.metrics, numbers):
            label.configure(text=group_count(number))
        kinds = chat.get('kinds', {})
        for label, button in self.kind_buttons.items():
            kind = KINDS[label]
            if kind:
                items, size = kinds.get(kind, (0, 0))
                title = f'{label} · {group_count(items)}' + (f' · {size_label(size)}' if items else '')
            else:
                title = label
            button.configure(text=title)
        self.auto.set(bool(chat.get('automatic')))
        self.paused = bool(chat.get('paused'))
        prior_pause, prior_pending = self.chat_options.get('global_pause'), self.pending_count
        self.chat_options = chat
        reason = chat.get('global_pause', '')
        self.pending_count = chat.get('global_count', 0)
        if chat.get('tray') and prior_pause != reason and reason == 'DISK_FULL':
            self.notify_windows('Espaço insuficiente. Libere espaço e retome a fila.')
        elif chat.get('tray') and prior_pending and not self.pending_count and not reason:
            self.notify_windows('A fila de downloads está vazia.')
        self.global_paused = bool(reason)
        self.options_menu.entryconfigure(self.pause_menu_index, label='Retomar fila global' if reason else 'Pausar fila global')
        self.destination_text.set(chat.get('destination') or chat.get('global_destination') or str(DOWNLOAD_DIR))
        self.folder_button.state(['!disabled'])
        topics = {'Todos os tópicos': ''} | {f"{entry['title']} [{entry['topic_id']}]": entry['topic_id'] for entry in chat.get('topics', [])}
        if topics != self.topic_values:
            self.topic_values = topics
            self.topic_picker.configure(values=list(topics))
        pause_label = ('Retomar fila global' if reason else 'Pausar fila global') if chat_id == 0 else ('Retomar grupo' if self.paused else 'Pausar grupo')
        self.action_buttons['pause'].configure(text=pause_label)
        self.action_menu.entryconfigure(self.queue_menu_items['retry'], state='normal' if summary.get('failed') else 'disabled')
        context = f'O Telegram pediu uma pausa. Retomada em {cooldown} s.' if cooldown else sync
        if self.paused:
            context += ' · Fila pausada'
        if chat.get('noforwards'):
            context += ' · Conteúdo protegido'
        if reason:
            context += ' · ' + {'USER': 'Fila global pausada', 'DISK_FULL': 'Libere espaço e retome a fila'}.get(reason, reason)
        self.sync_text.set(context)
        self.update_dock(chat, cooldown)
        self.previous_button.state(['!disabled' if page else 'disabled'])
        has_next = (page + 1) * PAGE_SIZE < count
        self.next_button.state(['!disabled' if has_next else 'disabled'])
        self.page_label.configure(text=f'{group_count(page * PAGE_SIZE + 1)}–{group_count(min((page + 1) * PAGE_SIZE, count))} de {group_count(count)}' if count else '0 arquivos')
        self.rows = {f"{row['chat_id']}/{row['message_id']}": row for row in rows}
        eligible = {key for key, row in self.rows.items() if self.can_mark(row)}
        for key in self.rows.keys() - eligible:
            self.marked.pop(key, None)
        removed = set(self.tree.get_children()) - self.rows.keys()
        if removed:
            self.tree.delete(*removed)
        for pos, (key, row) in enumerate(self.rows.items()):
            status = row['status']
            label = 'Nova tentativa' if status == 'queued' and row['retry_at'] > time.time() else LABELS[status]
            date = dt.datetime.fromisoformat(row['sent']).astimezone().strftime('%d/%m/%Y %H:%M')
            percent = 100 if status == 'done' else min(99, int(row['bytes'] * 100 / max(row['size'], 1)))
            speed = row.get('speed', 0)
            values = (self.mark_symbol(key, eligible), row['name'], row.get('chat_title', ''), row.get('topic_title') or str(row.get('topic_id') or '—'), KIND_LABELS.get(row['kind'], 'Arquivo'),
                      date, size_label(row['size']), label, f'{percent}%', size_label(speed) + '/s' if speed else '—',
                      eta_label(row['size'] - row['bytes'], speed))
            tags = (status, 'alternate' if pos % 2 else '')
            if self.tree.exists(key):
                if tuple(self.tree.item(key, 'values')) != values:
                    self.tree.item(key, values=values, tags=tags)
                if self.tree.index(key) != pos:
                    self.tree.move(key, '', pos)
                    self.tree.item(key, tags=tags)
            else:
                self.tree.insert('', pos, iid=key, values=values, tags=tags)
        if rows:
            self.empty.place_forget()
        elif any((self.search.get(), KINDS[self.kind.get()], STATUSES[self.status.get()], self.topic_values.get(self.topic.get()), self.date_from.get(), self.date_to.get())):
            self.show_empty_state('Nenhum arquivo encontrado', 'Altere a busca ou os filtros para ver mais resultados.', 'Limpar filtros', self.reset_filters)
        elif sync.startswith(('Sincronizando', 'Aguardando')):
            self.show_empty_state('Buscando arquivos', 'A lista aparece à medida que o histórico é processado.')
        elif chat_id == 0 and not summary:
            self.show_empty_state('Nenhum arquivo nos grupos monitorados', 'Selecione um grupo ou canal para iniciar o monitoramento.')
        else:
            self.show_empty_state('Nenhum arquivo no catálogo', 'Atualize a origem para procurar novas postagens.', 'Sincronizar agora', lambda: self.queue_action('scan'))
        self.selection_changed()

    def event(self, name, value):
        if name == 'ready':
            self.ready = True
            if self.closing:
                self.backend.close()
        elif name == 'login':
            self.login_status.configure(text='Verificando sessão local…' if value[0] == 'credentials' else '', style='Hint.TLabel')
            self.render_login(value)
        elif name == 'idle':
            self.busy = False
            if self.login_status.cget('text') in {'Verificando sessão local…', 'Aguardando o Telegram…'}:
                self.login_status.configure(text='')
            for button in (self.login_button, self.resend_button, self.refresh_button):
                button.state(['!disabled'])
        elif name == 'chats':
            self.chats = {0: 'Grupos monitorados'} | dict(sorted(value, key=lambda entry: search_key(entry[1])))
            self.refresh_chat_list()
            if self.chat_id is None:
                self.sync_text.set('Escolha um grupo para listar os arquivos.' if value else 'A conta não tem grupos ou canais disponíveis.')
            else:
                self.group_title.configure(text=self.chats.get(self.chat_id, 'Grupo indisponível'))
        elif name == 'selected':
            if self.chat_id != value:
                self.marked.clear()
            self.chat_id = value
            self.highlight_chat()
            self.configure_columns()
            self.group_title.configure(text=self.chats.get(value, 'Biblioteca'))
            children = self.tree.get_children()
            if children:
                self.tree.delete(*children)
            self.rows.clear()
            for label in self.metrics:
                label.configure(text='0')
            self.page, self.next_view = 0, 0
            self.revision += 1
            self.auto.set(False)
            self.topic.set('Todos os tópicos')
            self.paused = False
            self.action_buttons['pause'].configure(text='Pausar fila global' if value == 0 else 'Pausar grupo')
            self.action_buttons['all'].state(['!disabled' if value is not None else 'disabled'])
            self.action_menu_button.state(['!disabled' if value is not None else 'disabled'])
            self.action_buttons['pause'].state(['!disabled' if value is not None else 'disabled'])
            self.automatic.state(['!disabled' if value else 'disabled'])
            self.folder_button.state(['disabled'])
            self.selection_changed()
            if value is not None:
                self.show_empty_state('Carregando arquivos', 'A lista será atualizada automaticamente.')
        elif name == 'snapshot':
            self.response = False
            revision, payload = value
            if revision == self.revision and payload is not None:
                self.update_view(payload)
        elif name == 'marked':
            revision, rows = value
            if revision == self.revision:
                self.marked.update({f'{cid}/{mid}': (cid, mid, size) for cid, mid, size in rows})
                self.selection_changed()
                if not rows:
                    self.show_notice('Nenhum resultado pode ser incluído na fila.')
        elif name == 'auth_error':
            if self.authed:
                messagebox.showerror('Conexão com o Telegram', value, parent=self.root)
            else:
                self.login_status.configure(text=value, style='Error.TLabel')
        elif name == 'error':
            self.response = False
            self.show_notice(value)
        elif name == 'notice':
            self.show_notice(value)
        elif name == 'configured':
            self.settings_dialog(value)
        elif name == 'tray_ready':
            self.tray_available = True
            if self.tray_notice:
                self.notify_windows(self.tray_notice)
        elif name == 'tray_show':
            self.root.deiconify()
            self.root.lift()
        elif name == 'tray_close':
            if not self.pending_count or messagebox.askyesno('Encerrar Telegram Aulas', 'A fila será preservada para a próxima execução. Encerrar agora?', parent=self.root):
                self.finish_close()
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
            self.next_view = now + 0.5
            date_from, date_to = self.dates_for_filter()
            self.backend.call('snapshot', self.revision, self.chat_id, KINDS[self.kind.get()], STATUSES[self.status.get()],
                              self.search.get().strip(), self.page, PAGE_SIZE, self.topic_values.get(self.topic.get(), ''),
                              date_from, date_to)
        self.root.after(500, self.tick)

    def close(self):
        if self.pending_count and self.chat_options.get('tray'):
            answer = messagebox.askyesnocancel('Downloads pendentes', 'Minimizar para a bandeja e continuar baixando?\nEscolha Não para encerrar e preservar a fila.', parent=self.root)
            if answer is None:
                return
            if answer and self.start_tray():
                self.root.withdraw()
                return
        self.finish_close()

    def start_tray(self):
        if self.tray_icon:
            return True
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            return False
        image = Image.new('RGBA', (64, 64), '#192435')
        draw = ImageDraw.Draw(image)
        draw.line([(32, 12), (32, 39)], fill=ACCENT, width=6)
        draw.line([(19, 28), (32, 41), (45, 28)], fill=ACCENT, width=6)
        draw.line([(14, 49), (50, 49)], fill=ACCENT, width=5)
        icon = self.tray_icon = pystray.Icon('Telegram Aulas', image, 'Telegram Aulas', menu=pystray.Menu(
            pystray.MenuItem('Abrir', lambda: self.events.put(('tray_show', None)), default=True),
            pystray.MenuItem('Encerrar', lambda: self.events.put(('tray_close', None)))))

        def setup(current):
            current.visible = True
            self.events.put(('tray_ready', None))

        threading.Thread(target=icon.run, args=(setup,), daemon=True).start()
        return True

    def notify_windows(self, message):
        self.tray_notice = message
        if self.start_tray() and self.tray_available:
            self.tray_icon.notify(message, 'Telegram Aulas')
            self.tray_notice = None

    def finish_close(self):
        if self.tray_icon:
            self.tray_icon.stop()
        self.closing = True
        self.root.title('Telegram Aulas · Salvando a fila…')
        self.backend.close()


def main():
    root = tk.Tk()
    root.withdraw()
    try:
        with single_instance(DATA_DIR):
            Application(root)
            root.deiconify()
            root.mainloop()
    except RunningInstance as exc:
        messagebox.showinfo('Telegram Aulas', str(exc), parent=root)
        root.destroy()


if __name__ == '__main__':
    main()
