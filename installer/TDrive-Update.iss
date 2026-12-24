; Inno Setup 6 adjacent-version delta update script for TDrive
; Required preprocessor defines passed by scripts/build_installer.py:
;   MyAppVersion, PrevAppVersion, DeltaStageDir, DeltaDeleteListFile

#ifndef MyAppVersion
  #error "MyAppVersion define is required."
#endif
#ifndef PrevAppVersion
  #error "PrevAppVersion define is required."
#endif
#ifndef DeltaStageDir
  #error "DeltaStageDir define is required."
#endif
#ifndef DeltaDeleteListFile
  #error "DeltaDeleteListFile define is required."
#endif

#define MyAppName "TDrive"
#define MyAppPublisher "TDrive"
#define MyAppURL "https://github.com/Cyw-twntpc/TDrive"
#define MyAppExeName "TDrive.exe"
#define MyAppId "{{8F6E4A2B-9C1D-4E7A-B3F5-2D8C1E9A4B60}}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/releases
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
UsePreviousAppDir=yes
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
RestartApplications=no
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupIconFile=..\web\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
OutputDir=..\dist\installer
OutputBaseFilename=TDrive-Update-{#PrevAppVersion}-to-{#MyAppVersion}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
#if FileExists(CompilerPath + "Languages\ChineseTraditional.isl")
Name: "chinesetraditional"; MessagesFile: "compiler:Languages\ChineseTraditional.isl"
#endif

[InstallDelete]
; Only files explicitly removed between PrevAppVersion and MyAppVersion are deleted here.
#include DeltaDeleteListFile

[Files]
Source: "{#DeltaStageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent runasoriginaluser
Filename: "{app}\{#MyAppExeName}"; Flags: nowait postinstall runasoriginaluser; Check: ShouldRelaunchAfterSilentUpdate

[Code]
function HasCommandLineSwitch(const SwitchName: String): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
  begin
    if CompareText(ParamStr(I), SwitchName) = 0 then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

function ShouldRelaunchAfterSilentUpdate: Boolean;
begin
  Result := WizardSilent and HasCommandLineSwitch('/LAUNCHAFTER');
end;

function QueryUninstallString(const ValueName: String; var OutVal: String): Boolean;
var
  AppIdPrimary: String;
  AppIdLegacy: String;
  PrimarySubkey: String;
  LegacySubkey: String;
begin
  AppIdPrimary := '{#MyAppId}';
  StringChange(AppIdPrimary, '{{', '{');
  PrimarySubkey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' + AppIdPrimary + '_is1';

  AppIdLegacy := AppIdPrimary;
  StringChange(AppIdLegacy, '}}', '}');
  LegacySubkey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' + AppIdLegacy + '_is1';

  Result :=
    RegQueryStringValue(HKEY_LOCAL_MACHINE, PrimarySubkey, ValueName, OutVal) or
    RegQueryStringValue(HKEY_CURRENT_USER, PrimarySubkey, ValueName, OutVal) or
    RegQueryStringValue(HKEY_LOCAL_MACHINE, LegacySubkey, ValueName, OutVal) or
    RegQueryStringValue(HKEY_CURRENT_USER, LegacySubkey, ValueName, OutVal);
end;

function ReadInstalledVersion: String;
var
  InstallDir: String;
  VerFilePath: String;
  VerAnsi: AnsiString;
  DisplayVer: String;
begin
  Result := '';
  if QueryUninstallString('InstallLocation', InstallDir) then
  begin
    VerFilePath := AddBackslash(InstallDir) + '_internal\VERSION';
    if FileExists(VerFilePath) and LoadStringFromFile(VerFilePath, VerAnsi) then
    begin
      Result := Trim(String(VerAnsi));
      Exit;
    end;
  end;
  if QueryUninstallString('DisplayVersion', DisplayVer) then
    Result := Trim(DisplayVer);
end;

function InitializeSetup: Boolean;
var
  InstalledVer: String;
  ErrMsg: String;
begin
  InstalledVer := ReadInstalledVersion;
  if (InstalledVer = '') or (CompareText(InstalledVer, '{#PrevAppVersion}') <> 0) then
  begin
    ErrMsg := Format(
      'This incremental update requires TDrive v%s, but found "%s". Please download the full installer (TDrive-Setup-%s.exe).',
      ['{#PrevAppVersion}', InstalledVer, '{#MyAppVersion}']
    );
    Log('ERROR: ' + ErrMsg);
    if not WizardSilent then
      MsgBox(ErrMsg, mbCriticalError, MB_OK);
    Result := False;
    Exit;
  end;
  Result := True;
end;
