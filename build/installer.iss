; 小爱语音输入 —— 安装包脚本（Inno Setup 6）
; 用法：ISCC.exe /DMyAppVersion=0.6.11 build\installer.iss

#ifndef MyAppVersion
  #define MyAppVersion "0.6.11"
#endif

#define MyAppName "小爱语音输入"
#define MyAppPublisher "muxin-liu"
#define MyAppURL "https://github.com/muxin-liu/xiaoai-voice-input"
#define MyAppExeName "小爱语音输入.exe"

[Setup]
AppId={{8F3A6C1E-5C42-4E8B-9E52-2E1B7A6C0D31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=xiaoai-voice-input-setup-{#MyAppVersion}
SetupIconFile=..\tools\assets\brand\app.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "chinesesimplified"; MessagesFile: "lang\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务:"; Flags: unchecked

[Files]
Source: "..\dist\{#MyAppName}-v{#MyAppVersion}-win64\{#MyAppName}\*"; DestDir: "{app}"; Excludes: "app.log,config.json,gesture_calib.json,*.pyc"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM ""{#MyAppExeName}"""; Flags: runhidden; RunOnceId: "StopApp"

[UninstallDelete]
Type: files; Name: "{app}\app.log"
Type: files; Name: "{app}\config.json"
Type: files; Name: "{app}\gesture_calib.json"
