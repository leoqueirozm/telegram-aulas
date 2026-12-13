# Telegram Aulas 2

Gerenciador de downloads para Windows com fila persistente em vários grupos e canais do Telegram. A interface Tkinter e a CLI usam o mesmo motor assíncrono MTProto. O catálogo guarda vídeos, PDFs, áudios, imagens enviadas como documento, arquivos compactados e outros documentos.

## Abrir no Windows

- **Executável portátil**. Extraia `dist/TelegramAulas-2.0.0-windows-x64.zip` e abra `TelegramAulas/TelegramAulas.exe`. A pasta `_internal` acompanha o executável. O pacote também inclui `TelegramAulasCLI/TelegramAulasCLI.exe`.
- **Código-fonte**. Abra `Abrir Telegram Aulas.cmd`. Em outra máquina, use Python 3.11 ou superior, Tkinter e pip. O inicializador cria o ambiente virtual e instala as dependências fixadas por SHA-256.

Entre em [my.telegram.org](https://my.telegram.org), abra **API development tools** e informe ao aplicativo o API ID, o API Hash e o telefone. Confirme no aplicativo o código do Telegram e a senha de duas etapas, quando solicitada. Use a conta que tem acesso aos grupos. A sessão e o API Hash são cifrados com [DPAPI do Windows](https://learn.microsoft.com/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata).

Use a busca lateral para encontrar um grupo ou canal. Abra **Vídeos** ou **PDFs** para filtrar por tipo e marque os arquivos na tabela. **Marcar página** atua na página exibida. Em **Ações → Marcar todos os resultados**, as marcações abrangem todas as páginas do filtro atual. O rodapé da biblioteca mostra o total selecionado, o tamanho e a pasta base antes de enfileirar.

Use **Baixar seleção** ou **Baixar tudo**. A opção **Baixar novas postagens** inclui os itens pendentes e as próximas mensagens. Selecione outros grupos para adicioná-los ao monitoramento. A visão **Grupos monitorados** reúne os itens. A barra inferior mostra o progresso global e permite abrir o detalhe das transferências, com o tamanho e a velocidade por arquivo. Grupos e mensagens com proteção de salvamento ficam bloqueados.

## Fila, verificação e arquivos

- Ajuste de um a quatro downloads simultâneos, limite global em bytes por segundo e prioridade por grupo e item. **Pausar fila** afeta o grupo selecionado. **Pausar todas** afeta a fila inteira.
- O monitoramento combina eventos do Telethon, varredura incremental e reconciliação periódica. Edições de mídia geram novos downloads, preservando o arquivo antigo. A exclusão da mensagem preserva arquivos já concluídos.
- Use **Verificar integridade** para conferir o SHA-256 dos arquivos selecionados. Arquivos removidos ou alterados passam ao estado **Ausente**. Use **Baixar de novo** para solicitar outra cópia, quando a origem estiver disponível.
- O destino padrão é `Downloads\Telegram Aulas`, com subpastas por ID do grupo e tipo. Em **Opções → Configurações**, configure pastas globais ou por grupo e o modelo do nome. Um exemplo é `{topico}/{data}_{nome}`. O prefixo com o ID da mensagem e do documento continua presente.
- A política padrão tenta criar um hardlink para documentos duplicados e recorre à cópia se o volume não aceitar hardlinks. A opção `copy` cria arquivos independentes. A opção `skip` aponta para a cópia já existente. A opção `keep` preserva transferências independentes.
- **Exportar índice** gera JSON UTF-8 ou CSV UTF-8 com BOM, separado por ponto e vírgula para Excel. O exportador escapa valores que poderiam ser interpretados como fórmulas em células. **Exportar diagnóstico** gera um ZIP com estatísticas, versões e o log rotativo.
- Com a bandeja habilitada, fechar a janela durante downloads oferece a opção de mantê-los em execução. Use o menu da bandeja para reabrir ou encerrar.

## CLI

Feche a interface antes de usar a CLI com o mesmo catálogo. A CLI exige um ou mais IDs de chat para baixar. Também aceita `ALLOWED_CHAT_IDS` no ambiente, separados por vírgula.

```powershell
.\.venv\Scripts\python.exe cli.py --list-chats
.\.venv\Scripts\python.exe cli.py --chat=-1001234567890 --once
.\.venv\Scripts\python.exe cli.py --chat=-1001234567890 --chat=-1009876543210 --workers 3 --bandwidth 2097152
.\.venv\Scripts\python.exe cli.py --export indice.csv
.\.venv\Scripts\python.exe cli.py --diagnostic diagnostico.zip
```

Sem `--once`, o processo monitora novas mensagens até ser encerrado. Use `--resume` para liberar pausas persistentes. `--verify` verifica arquivos concluídos. Para um catálogo independente, informe `--data-dir` e `--downloads`.

No Windows, a CLI pode reutilizar o cofre do aplicativo ou fazer o primeiro login no terminal interativo. Para um serviço em Linux, use um diretório de dados independente e forneça `API_ID`, `API_HASH` e `TELEGRAM_SESSION` pelo gerenciador de segredos do serviço. `TELEGRAM_SESSION` é uma StringSession Telethon já autorizada. A CLI não grava esse valor no Linux.

## Dados e migração

No Windows, `%LOCALAPPDATA%\Telegram Aulas` armazena `catalogo.sqlite3`, `credenciais.dpapi` e `logs\downloader.log`. O primeiro uso da v2 migra a fila antiga e cria um backup SQLite com as credenciais removidas. Depois de conferir o cofre criptografado, o aplicativo remove a sessão antiga e limpa o campo legado do banco. Limpezas em arquivos ativos não revogam cópias ou backups feitos anteriormente por outros programas. **Sair da conta** solicita a revogação da sessão ao Telegram e limpa o cofre local.

O motor lê o histórico em lotes de até 50 mensagens e guarda o cursor na mesma transação. As transferências usam `.part` e blocos de 512 KiB. A promoção final usa `Path.replace()`. O SHA-256 é calculado localmente e permite detectar alterações posteriores. `FloodWait`, falta de espaço, sessão expirada e falhas transitórias têm ações distintas e histórico por tentativa. [Eventos do Telethon](https://docs.telethon.dev/en/stable/modules/events.html)

## Testes e compilação

```powershell
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\python.exe test_crash.py --runs 100
python -m pip --python .\.venv\Scripts\python.exe install pyinstaller==6.19.0
.\packaging\build.ps1
```

O pacote portátil e `SHA256SUMS.txt` são gravados em `dist`. Para compilar um instalador a partir do projeto Inno Setup, acrescente `-Iscc 'C:\caminho\ISCC.exe'`. Para assinar os binários, forneça `-SigningCertificate` com o identificador de um certificado de assinatura de código disponível para `signtool.exe`. [PyInstaller](https://pyinstaller.org/en/v6.18.0/usage.html), [compilador do Inno Setup](https://jrsoftware.org/inno-setup/documentation/topic_compilercmdline.htm)

O teste de integração fica desabilitado por padrão. Para habilitá-lo, defina `TELEGRAM_INTEGRATION=1`, `TELEGRAM_TEST_CHAT_ID`, `TELEGRAM_TEST_PDF_ID` e `TELEGRAM_TEST_VIDEO_ID` para duas mensagens de teste que já existam no chat, além de `API_ID`, `API_HASH` e `TELEGRAM_SESSION` no ambiente do teste. Execute `python -m unittest -v test_integration`. O teste usa um catálogo temporário e baixa somente as duas mensagens indicadas.

O modo Bot API é uma extensão opcional da especificação. Esta versão usa MTProto tanto na interface quanto na CLI.
