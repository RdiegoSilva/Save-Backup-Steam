<p align="center">
  <img src="assets/icon.png" width="128" alt="Steam Save Backup">
</p>

<h1 align="center">Steam Save Backup</h1>

<p align="center">
  Faça backup, restaure e organize os saves dos seus jogos da Steam, inclusive os que a Steam Cloud não cobre.
</p>

<!-- Coloque aqui uma captura de tela: -->
<!-- ![Tela principal](docs/screenshot.png) -->

---

## O que é

Um programa com interface gráfica que encontra onde cada jogo guarda os saves no seu PC, copia tudo para um `.zip` e devolve cada save ao lugar certo quando você precisar, inclusive num PC novo, com outra conta da Steam ou outra biblioteca.

Ele reconhece milhares de jogos pela base da comunidade [Ludusavi](https://github.com/mtkennerly/ludusavi-manifest) e acha saves em `AppData`, `Documentos`, `Saved Games`, na pasta do próprio jogo, em prefixos do Proton (Linux) e na pasta do Ubisoft Connect.

## Recursos

**Backup**
- Backup completo, só de um jogo ou só do que mudou (botão **🔄 Backup só do que mudou**).
- Conferência automática do `.zip` ao terminar (`testzip()` + contagem de arquivos). Um backup com erro é renomeado para `.zip.corrompido` e nunca apaga os antigos.
- Rotação: mantém só os N backups completos mais recentes.
- Pastas extras: adicione qualquer pasta de save que a base não conheça.

**Status em cada jogo**
- 🟢 backup em dia · 🟡 jogou depois do último backup · 🔴 nunca fez backup.
- Os botões da legenda filtram a lista por status.

**Restaurar e organizar**
- **Carregar save na pasta original**: adapta o caminho do backup à conta da Steam, à biblioteca e ao usuário deste PC.
- **Substituir save**, **Restaurar backup** e **Salvar em qualquer pasta** (em `.zip` ou em arquivos soltos).
- **Perfis de save**: vários saves separados por jogo (história, 100%, com mods...) e troca com um clique.
- **Excluir save** com cópia de segurança antes.
- Antes de qualquer operação que sobrescreve ou apaga, o save atual vai para a pasta `seguranca`.

**Jogos da Ubisoft**
- Mostra `Ubisoft • sua conta • última vez jogado: hoje` em vez da pasta com número e código de conta.
- Avisa para desligar a sincronização de nuvem do Ubisoft Connect antes de excluir, carregar ou trocar de perfil, porque ela pode trazer o save antigo de volta.

**Interface**
- Modo **Biblioteca** (capas) ou **Lista**, lembrado entre uma abertura e outra.
- Busca sem diferenciar acentos e ordem por nome (A→Z / Z→A), jogados há pouco ou maior tamanho.

## Instalação

### Opção 1: `SteamSaveBackup.exe` (não precisa de Python)

1. Baixe o `SteamSaveBackup.exe` em [Releases](../../releases).
2. Dê dois cliques. Pode guardá-lo em qualquer pasta; o `cache` e as preferências ficam ao lado dele.

> O Windows pode mostrar o aviso do SmartScreen, porque o arquivo não tem assinatura digital. Clique em **Mais informações → Executar assim mesmo**.

### Opção 2: instalador (instala tudo sozinho)

1. Baixe o repositório e deixe os arquivos na mesma pasta.
2. Dê dois cliques em `Instalar_Steam_Save_Backup.bat`.

Ele instala o Python (se faltar), o PyYAML e o Pillow, copia o programa para `%LOCALAPPDATA%\SteamSaveBackup`, baixa a base de jogos e cria os atalhos na Área de Trabalho e no Menu Iniciar. Para remover, use o atalho **Desinstalar Steam Save Backup** do Menu Iniciar (seus backups não são apagados).

### Opção 3: rodar pelo Python

Requisitos: Python 3.8+ com Tkinter.

```bash
pip install pyyaml pillow
python steam_save_backup_gui.py
```

- **PyYAML**: necessário para montar a base de jogos.
- **Pillow**: opcional, só para as capas dos jogos.

No Windows, o `Iniciar_Steam_Save_Backup.bat` faz isso por você se o Python já estiver instalado.

## Como usar

1. Abra o programa. Ele procura a Steam, as bibliotecas e os saves sozinho.
2. Marque os jogos (ou clique em **Selecionar todos**) e clique em **💾 Fazer backup**.
3. Os backups vão para `~/SteamSaveBackups` (pasta configurável na tela).
4. Para voltar um save, use **📂 Carregar save na pasta original** ou **🔁 Substituir save** e escolha o `.zip`. O botão direito em um jogo mostra todas as ações.

### Linha de comando

O módulo principal também funciona sem interface:

```bash
python steam_save_backup.py backup  [--dest PASTA] [--keep N] [--extra CAMINHO ...]
python steam_save_backup.py list    [--dest PASTA]
python steam_save_backup.py restore ARQUIVO.zip [--yes]
```

## Onde ficam os arquivos

| O quê | Onde |
|---|---|
| Backups | `~/SteamSaveBackups/steam_saves_completo_*.zip` e `steam_saves_parcial_*.zip` |
| Cópias de segurança | `~/SteamSaveBackups/seguranca/` |
| Perfis de save | `~/SteamSaveBackups/perfis/<appid>/` |
| Base de jogos, capas, preferências | `cache/` ao lado do programa (ou do `.exe`) |
| Pastas extras | `extra_paths.txt` ao lado do programa |

## Gerar o `.exe`

Num Windows com Python, coloque os arquivos na mesma pasta e rode `Gerar_EXE.bat`. Ele usa o PyInstaller e deixa o `SteamSaveBackup.exe` na própria pasta, com o ícone `steam_save_backup.ico`.

## Estrutura do projeto

```
steam_save_backup_gui.py    interface gráfica
steam_save_backup.py        núcleo: localiza a Steam, junta os saves, backup e restauração (também é a linha de comando)
game_recognition.py         reconhecimento de jogos (base Ludusavi) e resolução dos caminhos de save
app_icon.py                 ícone embutido da janela
steam_save_backup.ico       ícone do .exe e dos atalhos
make_icon.py                gera o ícone
Gerar_EXE.bat               gera o SteamSaveBackup.exe
Instalar_Steam_Save_Backup.bat / Desinstalar_Steam_Save_Backup.bat
Iniciar_Steam_Save_Backup.bat
```

## Limitações

- Pensado principalmente para **Windows**. O código também trata Linux (inclusive prefixos Proton), mas esse uso é menos testado.
- Jogos que a base Ludusavi não conhece só entram se estiverem na Steam Cloud (`userdata`) ou se você adicionar a pasta como **extra**.
- "Última vez jogado" e o status 🟡 usam a data de modificação dos arquivos de save, não o horário em que o jogo foi aberto.
- Saves de `userdata` (Steam Cloud) podem aparecer como 🟡 mesmo sem você jogar, porque a Steam mexe nesses arquivos sozinha.
- Backups feitos em "Salvar em qualquer pasta" não entram no status 🟢/🟡/🔴, só os da pasta de backups configurada.
- Feche o jogo e a Steam antes de carregar, substituir ou excluir saves.

## Créditos

- Base de jogos e caminhos de save: [ludusavi-manifest](https://github.com/mtkennerly/ludusavi-manifest), de mtkennerly e colaboradores.
- Capas: imagens públicas da Steam, baixadas só para exibição no programa.

Este projeto não é afiliado à Valve nem à Ubisoft. Steam e Ubisoft Connect são marcas de seus respectivos donos.

## Licença

Defina a licença do projeto (por exemplo, MIT) e adicione o arquivo `LICENSE` ao repositório.
