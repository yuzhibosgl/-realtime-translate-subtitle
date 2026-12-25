; Inno Setup 安装包脚本
; 编译：ISCC.exe build\installer.iss
; 产物：dist_installer\实时翻译字幕_安装包_<版本>.exe
;
; 中文界面说明：Inno 官方安装包不带简体中文语言文件，
; 需要把 ChineseSimplified.isl 放到本目录并取消下面 MessagesFile 的注释。

#define MyAppName "实时翻译字幕"
#define MyAppNameCn "实时翻译API版"
#define MyAppVersion "3.0.0"
#define MyAppPublisher "yuzhibosgl"
#define MyAppExeName "实时翻译API版.exe"
#define BuildRoot AddBackslash(SourcePath) + "..\dist\实时翻译API版"

[Setup]
AppId={{4E7A1C93-26B4-4F0D-9C51-8F3D2A6B7E10}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppNameCn}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
OutputDir={#SourcePath}\..\dist_installer
OutputBaseFilename=实时翻译字幕_安装包_v{#MyAppVersion}
SetupIconFile={#SourcePath}\..\app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
AllowNoIcons=yes
ShowLanguageDialog=no

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
; Name: "cn"; MessagesFile: "compiler:Default.isl,ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#BuildRoot}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#SourcePath}\..\docs\使用说明.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即运行 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: files; Name: "{app}\live_translate_api.log"
