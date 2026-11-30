; Instalador do GTA Clipper (Inno Setup 6). Gerado pelo GitHub Actions.
#define AppVer GetEnv("APP_VERSION")

[Setup]
AppId={{6F1E2B7A-3C4D-4E5F-9A8B-1C2D3E4F5A6B}
AppName=GTA Clipper
AppVersion={#AppVer}
AppPublisher=GTA Clipper
DefaultDirName={localappdata}\Programs\GTAClipper
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=installer_out
OutputBaseFilename=GTAClipper-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
UninstallDisplayIcon={app}\GTAClipper.exe

[Languages]
Name: "pt"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "autostart"; Description: "Iniciar junto com o Windows (trabalha em segundo plano)"
Name: "desktopicon"; Description: "Criar atalho na área de trabalho"

[Files]
Source: "dist\GTAClipper\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{userprograms}\GTA Clipper"; Filename: "{app}\GTAClipper.exe"
Name: "{userdesktop}\GTA Clipper"; Filename: "{app}\GTAClipper.exe"; Tasks: desktopicon
Name: "{userstartup}\GTA Clipper"; Filename: "{app}\GTAClipper.exe"; Parameters: "--background"; Tasks: autostart

[Run]
Filename: "{app}\GTAClipper.exe"; Description: "Abrir o GTA Clipper agora"; Flags: nowait postinstall
