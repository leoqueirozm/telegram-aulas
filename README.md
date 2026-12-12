# Telegram Aulas

Aplicativo para Windows que cataloga e baixa vídeos, PDFs e outros documentos enviados a grupos e canais do Telegram. O aplicativo usa sua conta para ler o histórico disponível, inclusive em grupos privados dos quais ela participa.

## Primeiro acesso

1. Abra `Abrir Telegram Aulas.cmd`. Na máquina onde o aplicativo foi criado, as dependências já estão instaladas. Em outro computador, o inicializador precisa de Python 3.11 ou superior, com Tkinter e pip.
2. Entre no [portal do Telegram](https://my.telegram.org), abra **API development tools** e crie uma aplicação para obter o API ID e o API Hash. A [documentação de autenticação](https://docs.telethon.dev/en/stable/basic/signing-in.html) descreve essa etapa.
3. Informe as credenciais e seu número com código do país e DDD. Confirme o código enviado pelo Telegram e informe a senha da verificação em duas etapas, caso seja solicitada.
4. Selecione o grupo ou canal. Os arquivos aparecem à medida que o histórico é percorrido. Use **Baixar tudo** para incluir todos os arquivos do histórico na fila, mesmo durante a primeira sincronização. Também é possível buscar pelo nome, filtrar por tipo ou estado e baixar apenas as linhas selecionadas.

## Downloads automáticos

Marque **Baixar novas postagens** para adicionar os arquivos pendentes e futuras postagens à fila do grupo. O aplicativo verifica novas mensagens a cada dois minutos enquanto estiver aberto. Ao reabrir, ele carrega o último grupo selecionado e verifica as postagens feitas desde a última sincronização.

A fila baixa até dois arquivos por vez. Ela preserva o andamento ao pausar, trocar de grupo ou fechar o aplicativo. Erros temporários de conexão geram novas tentativas com intervalos crescentes. Quando o Telegram informa um tempo de espera, a fila respeita esse prazo. Use **Repetir falhas** depois de resolver um erro que precise de atenção, como falta de espaço.

Clique em **Abrir pasta** para acessar `Downloads\Telegram Aulas`. Cada grupo tem uma pasta identificada pelo seu ID, com subpastas para vídeos, PDFs e outros arquivos. Um duplo clique em um item concluído abre o arquivo. Arquivos `.part` são downloads em andamento usados para retomar transferências.

A sessão, as credenciais e o banco local ficam em `%LOCALAPPDATA%\Telegram Aulas`. Mantenha o API Hash e o arquivo de sessão em sigilo.
