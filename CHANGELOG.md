# Histórico de versões

## 2.0.0

- Fila persistente para vários grupos, com rodízio, prioridade e limites de concorrência e banda.
- Verificação por SHA-256, deduplicação local, detecção de arquivos ausentes e reconciliação de mensagens editadas ou apagadas.
- Migração do catálogo com backup e proteção da sessão e do API Hash com DPAPI no Windows.
- Novos estados, histórico de tentativas, proteção de conteúdo, espaço em disco e log rotativo.
- Interface com busca lateral de grupos, seleção por página ou filtro, escolha da pasta de destino e barra global com detalhes por transferência.
- Ações de integridade e exportação CSV, JSON e ZIP.
- CLI MTProto para execução sem interface e empacotamento Windows com PyInstaller.
