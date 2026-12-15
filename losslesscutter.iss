; LosslessCutter installer (Inno Setup 6)
; Wraps the portable build in dist\LosslessCutter (see build_portable.py).

#define MyAppName "LosslessCutter"
; make_release.ps1 passes /DMyAppVersion=<version from __init__.py>;
; this fallback only applies when compiling the script by hand.
#ifndef MyAppVersion
#define MyAppVersion "1.4.3"
#endif
#define MyAppPublisher "dieroboter"
#define MyAppURL "https://github.com/dieroboter/losslesscutter"
#define MyAppExeName "LosslessCutter.exe"

[Setup]
AppId={{20822C5C-2C76-4291-AB02-30B3E9DB4DC9}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=.
OutputBaseFilename=LosslessCutter-{#MyAppVersion}-setup
SetupIconFile=src\losslesscutter\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked

[Files]
Source: "dist\LosslessCutter\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
