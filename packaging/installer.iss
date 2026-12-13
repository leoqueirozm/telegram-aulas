#ifndef AppVersion
#define AppVersion "2.0.0"
#endif

[Setup]
AppId={{0D201E89-B603-459C-8E6C-53ED931476D0}
AppName=Telegram Aulas
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Telegram Aulas
DefaultGroupName=Telegram Aulas
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=TelegramAulas-{#AppVersion}-setup
Compression=lzma2
WizardStyle=modern

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Files]
Source: "..\dist\TelegramAulas\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\dist\TelegramAulasCLI\*"; DestDir: "{app}\cli"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Telegram Aulas"; Filename: "{app}\TelegramAulas.exe"

[Run]
Filename: "{app}\TelegramAulas.exe"; Description: "Abrir Telegram Aulas"; Flags: nowait postinstall skipifsilent
