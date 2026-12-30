; Inno Setup 6 installation script for TDrive (PyInstaller Onedir + Optional Verified Vendor Runtimes)

#ifndef MyAppVersion
  #define VerFile FileOpen(AddBackslash(SourcePath) + "..\VERSION")
  #if VerFile == 0
    #error "Failed to open root VERSION file at ..\VERSION"
  #endif
  #define MyAppVersion Trim(StringChange(FileRead(VerFile), "v", ""))
  #expr FileClose(VerFile)
  #undef VerFile
#endif

#define MyAppName "TDrive"
#define MyAppPublisher "TDrive"
#define MyAppURL "https://github.com/Cyw-twntpc/TDrive"
#define MyAppExeName "TDrive.exe"
#define MyAppId "{{8F6E4A2B-9C1D-4E7A-B3F5-2D8C1E9A4B60}}"

#ifndef VlcUrl
  #define VlcUrl "https://github.com/Cyw-twntpc/TDrive/releases/download/runtime-assets/vlc.zip"
#endif
#ifndef VlcSha256
  #define VlcSha256 "8cd6d4818fa2a50cffe1dfacaaac2463c415ca9f94a8f03ebfa722b8c769df92"
#endif
#ifndef FfmpegUrl
  #define FfmpegUrl "https://github.com/Cyw-twntpc/TDrive/releases/download/runtime-assets/ffmpeg.zip"
#endif
#ifndef FfmpegSha256
  #define FfmpegSha256 "6d0a9d6c1bcd236d40959d52b1d07a1e452e27b681dde452b8eec0bca06fc671"
#endif
#ifndef LibreOfficeUrl
  #define LibreOfficeUrl "https://github.com/Cyw-twntpc/TDrive/releases/download/runtime-assets/LibreOffice.zip"
#endif
#ifndef LibreOfficeSha256
  #define LibreOfficeSha256 "8a1e991f37e28847ac2b80cb022256a531b99fba08be1da9ed2caac74e929817"
#endif

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL=https://www.tdriveapp.workers.dev
AppSupportURL={#MyAppURL}/releases
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableWelcomePage=no
DisableProgramGroupPage=yes
CloseApplications=force
RestartApplications=no
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupIconFile=..\web\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
OutputDir=..\dist\installer
OutputBaseFilename=TDrive-Setup-{#MyAppVersion}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
#if FileExists(CompilerPath + "Languages\ChineseTraditional.isl")
Name: "chinesetraditional"; MessagesFile: "compiler:Languages\ChineseTraditional.isl"
#endif

[CustomMessages]
english.LaunchAtStartup=Start TDrive automatically when Windows starts
english.FastUpdateCheckBox=Fast update mode
english.FastUpdateDesc=Keep existing settings and installed engines, and start updating immediately.
english.TypeFull=Full installation (Recommended - includes media, FFmpeg, and Office engines)
english.TypeCompact=Core application only (Download extra engines on demand later)
english.TypeCustom=Custom installation
english.CompCore=TDrive Core Application
english.CompVlc=VLC Media Engine (~51 MB - Video and audio streaming)
english.CompFfmpeg=FFmpeg Media Engine (~69 MB - Video thumbnails, muxing, and web media ingest)
english.CompLibreOffice=LibreOffice Document Engine (~178 MB - Word/Excel/PPT preview)
#if FileExists(CompilerPath + "Languages\ChineseTraditional.isl")
chinesetraditional.LaunchAtStartup=開機時自動啟動 TDrive
chinesetraditional.FastUpdateCheckBox=快速更新模式
chinesetraditional.FastUpdateDesc=保留既有設定與已安裝的擴充元件，直接開始安裝更新。
chinesetraditional.TypeFull=完整安裝（建議選項 - 包含媒體、FFmpeg 與 Office 引擎）
chinesetraditional.TypeCompact=僅安裝核心程式（日後需要時再自動下載額外元件）
chinesetraditional.TypeCustom=自訂安裝
chinesetraditional.CompCore=TDrive 核心應用程式
chinesetraditional.CompVlc=VLC 媒體引擎（約 51 MB - 影片與音訊串流播放）
chinesetraditional.CompFfmpeg=FFmpeg 媒體引擎（約 69 MB - 影片縮圖、轉檔封裝與網頁影音擷取）
chinesetraditional.CompLibreOffice=LibreOffice 文件引擎（約 178 MB - Word/Excel/PPT 預覽）
#endif

[Types]
Name: "full"; Description: "{cm:TypeFull}"
Name: "compact"; Description: "{cm:TypeCompact}"
Name: "custom"; Description: "{cm:TypeCustom}"; Flags: iscustom

[Components]
Name: "core"; Description: "{cm:CompCore}"; Types: full compact custom; Flags: fixed
Name: "vlc"; Description: "{cm:CompVlc}"; Types: full; ExtraDiskSpaceRequired: 140000000
Name: "ffmpeg"; Description: "{cm:CompFfmpeg}"; Types: full; ExtraDiskSpaceRequired: 170000000
Name: "libreoffice"; Description: "{cm:CompLibreOffice}"; Types: full; ExtraDiskSpaceRequired: 550000000

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "{cm:LaunchAtStartup}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Clear stale PyInstaller runtime artifacts (e.g. obsolete .pyd extensions from previous releases) before copying new _internal files.
; User data, databases, sessions, and vendor engines live in %LOCALAPPDATA%\TDrive\ and are untouched.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\TDrive\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Components: core

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Register tdrive:// share link protocol for the installing user
Root: HKCU; Subkey: "Software\Classes\tdrive"; ValueType: string; ValueName: ""; ValueData: "URL:TDrive Protocol"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\tdrive"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\tdrive\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"",0"
Root: HKCU; Subkey: "Software\Classes\tdrive\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""
; Register optional Windows auto-start entry (checked by default)
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#MyAppName}"; ValueData: """{app}\{#MyAppExeName}"" --autostart"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent runasoriginaluser
Filename: "{app}\{#MyAppExeName}"; Flags: nowait postinstall runasoriginaluser; Check: ShouldRelaunchAfterSilentUpdate

[Code]
const
  BM_CLICK = $00F5;

var
  DownloadPage: TDownloadWizardPage;
  VlcArchiveDownloaded: Boolean;
  FfmpegArchiveDownloaded: Boolean;
  LibreOfficeArchiveDownloaded: Boolean;
  ExistingInstallDetected: Boolean;
  FastUpdateAutoStarted: Boolean;
  FastUpdateCheckBox: TNewCheckBox;
  FastUpdateDescLabel: TNewStaticText;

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

function IsExistingInstallation: Boolean;
var
  AppIdPrimary: String;
  AppIdLegacy: String;
  PrimarySubkey: String;
  LegacySubkey: String;
begin
  // Inno Setup unescapes '{{' to '{' while keeping '}}' literal in the Uninstall key name.
  AppIdPrimary := '{#MyAppId}';
  StringChange(AppIdPrimary, '{{', '{');
  PrimarySubkey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' + AppIdPrimary + '_is1';

  // Also check single-brace form in case a future release normalizes the trailing '}}'.
  AppIdLegacy := AppIdPrimary;
  StringChange(AppIdLegacy, '}}', '}');
  LegacySubkey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' + AppIdLegacy + '_is1';

  Result := RegKeyExists(HKEY_LOCAL_MACHINE, PrimarySubkey) or
            RegKeyExists(HKEY_CURRENT_USER, PrimarySubkey) or
            RegKeyExists(HKEY_LOCAL_MACHINE, LegacySubkey) or
            RegKeyExists(HKEY_CURRENT_USER, LegacySubkey);
end;

function IsFastUpdateMode: Boolean;
begin
  Result := HasCommandLineSwitch('/FASTUPDATE') or
            (Assigned(FastUpdateCheckBox) and FastUpdateCheckBox.Visible and FastUpdateCheckBox.Checked);
end;

procedure UpdateWelcomeNextButtonCaption;
begin
  if IsFastUpdateMode then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall)
  else
    WizardForm.NextButton.Caption := SetupMessage(msgButtonNext);
end;

procedure FastUpdateCheckBoxClick(Sender: TObject);
begin
  UpdateWelcomeNextButtonCaption;
end;

function ShouldRelaunchAfterSilentUpdate: Boolean;
begin
  Result := WizardSilent and HasCommandLineSwitch('/LAUNCHAFTER');
end;

function GetVendorBaseDir: String;
begin
  Result := ExpandConstant('{localappdata}\TDrive\vendor');
end;

function IsVlcInstalled: Boolean;
var
  BaseDir: String;
begin
  BaseDir := GetVendorBaseDir + '\vlc';
  Result := FileExists(BaseDir + '\libvlc.dll') and FileExists(BaseDir + '\libvlccore.dll');
end;

function IsFfmpegInstalled: Boolean;
var
  BaseDir: String;
begin
  BaseDir := GetVendorBaseDir + '\ffmpeg';
  Result := FileExists(BaseDir + '\ffmpeg.exe') and FileExists(BaseDir + '\ffprobe.exe');
end;

function IsLibreOfficeInstalled: Boolean;
var
  BaseDir: String;
begin
  BaseDir := GetVendorBaseDir + '\LibreOffice';
  Result := FileExists(BaseDir + '\App\libreoffice\program\soffice.exe');
end;

function OnDownloadProgress(const Url, FileName: String; const Progress, ProgressMax: Int64): Boolean;
begin
  if ProgressMax > 0 then
    Log(Format('Downloading %s: %d of %d bytes', [FileName, Progress, ProgressMax]))
  else
    Log(Format('Downloading %s: %d bytes', [FileName, Progress]));
  Result := True;
end;

procedure InitializeWizard;
begin
  VlcArchiveDownloaded := False;
  FfmpegArchiveDownloaded := False;
  LibreOfficeArchiveDownloaded := False;
  ExistingInstallDetected := IsExistingInstallation;
  FastUpdateAutoStarted := False;

  // Shrink WelcomeLabel2 to its content height so controls placed below stay visible.
  WizardForm.WelcomeLabel2.AutoSize := True;

  FastUpdateCheckBox := TNewCheckBox.Create(WizardForm);
  FastUpdateCheckBox.Parent := WizardForm.WelcomePage;
  FastUpdateCheckBox.Font.Assign(WizardForm.WelcomeLabel2.Font);
  FastUpdateCheckBox.Left := WizardForm.WelcomeLabel2.Left;
  FastUpdateCheckBox.Top := WizardForm.WelcomeLabel2.Top + WizardForm.WelcomeLabel2.Height + ScaleY(16);
  FastUpdateCheckBox.Width := WizardForm.WelcomeLabel2.Width;
  FastUpdateCheckBox.Height := ScaleY(22);
  FastUpdateCheckBox.Caption := ExpandConstant('{cm:FastUpdateCheckBox}');
  FastUpdateCheckBox.Visible := ExistingInstallDetected;
  FastUpdateCheckBox.Checked := ExistingInstallDetected or HasCommandLineSwitch('/FASTUPDATE');
  FastUpdateCheckBox.OnClick := @FastUpdateCheckBoxClick;

  FastUpdateDescLabel := TNewStaticText.Create(WizardForm);
  FastUpdateDescLabel.Parent := WizardForm.WelcomePage;
  FastUpdateDescLabel.Font.Assign(WizardForm.WelcomeLabel2.Font);
  FastUpdateDescLabel.Left := FastUpdateCheckBox.Left + ScaleX(20);
  FastUpdateDescLabel.Top := FastUpdateCheckBox.Top + FastUpdateCheckBox.Height + ScaleY(2);
  FastUpdateDescLabel.Width := WizardForm.WelcomeLabel2.Width - ScaleX(20);
  FastUpdateDescLabel.WordWrap := True;
  FastUpdateDescLabel.AutoSize := True;
  FastUpdateDescLabel.Caption := ExpandConstant('{cm:FastUpdateDesc}');
  FastUpdateDescLabel.Visible := ExistingInstallDetected;

  DownloadPage := CreateDownloadPage(
    SetupMessage(msgWizardPreparing),
    SetupMessage(msgPreparingDesc),
    @OnDownloadProgress
  );
  DownloadPage.ShowBaseNameInsteadOfUrl := True;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if IsFastUpdateMode then
  begin
    if (PageID = wpSelectDir) or
       (PageID = wpSelectComponents) or
       (PageID = wpSelectProgramGroup) or
       (PageID = wpSelectTasks) then
      Result := True;
  end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpWelcome then
  begin
    FastUpdateAutoStarted := False;
    UpdateWelcomeNextButtonCaption;
  end
  else if (CurPageID = wpReady) and IsFastUpdateMode and (not WizardSilent) and (not FastUpdateAutoStarted) then
  begin
    // Inno Setup ignores ShouldSkipPage(wpReady); trigger Install button directly to enter wpInstalling.
    FastUpdateAutoStarted := True;
    PostMessage(WizardForm.NextButton.Handle, BM_CLICK, 0, 0);
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  NeedVlc: Boolean;
  NeedFfmpeg: Boolean;
  NeedLibre: Boolean;
  ErrMsg: String;
begin
  Result := True;
  if CurPageID <> wpReady then
    Exit;

  VlcArchiveDownloaded := False;
  FfmpegArchiveDownloaded := False;
  LibreOfficeArchiveDownloaded := False;

  if IsFastUpdateMode then
  begin
    Log('Skipping vendor component download due to fast update mode.');
    Exit;
  end;

  if HasCommandLineSwitch('/SKIPVENDORDOWNLOAD') then
  begin
    Log('Skipping vendor component download due to /SKIPVENDORDOWNLOAD switch.');
    Exit;
  end;

  NeedVlc := WizardIsComponentSelected('vlc') and (not IsVlcInstalled);
  NeedFfmpeg := WizardIsComponentSelected('ffmpeg') and (not IsFfmpegInstalled);
  NeedLibre := WizardIsComponentSelected('libreoffice') and (not IsLibreOfficeInstalled);

  if (not NeedVlc) and (not NeedFfmpeg) and (not NeedLibre) then
    Exit;

  DownloadPage.Clear;
  if NeedVlc then
    DownloadPage.Add('{#VlcUrl}', 'vlc.zip', '{#VlcSha256}');
  if NeedFfmpeg then
    DownloadPage.Add('{#FfmpegUrl}', 'ffmpeg.zip', '{#FfmpegSha256}');
  if NeedLibre then
    DownloadPage.Add('{#LibreOfficeUrl}', 'LibreOffice.zip', '{#LibreOfficeSha256}');

  DownloadPage.Show;
  try
    try
      DownloadPage.Download;
      if NeedVlc then
        VlcArchiveDownloaded := FileExists(ExpandConstant('{tmp}\vlc.zip'));
      if NeedFfmpeg then
        FfmpegArchiveDownloaded := FileExists(ExpandConstant('{tmp}\ffmpeg.zip'));
      if NeedLibre then
        LibreOfficeArchiveDownloaded := FileExists(ExpandConstant('{tmp}\LibreOffice.zip'));
    except
      if DownloadPage.AbortedByUser then
      begin
        Log('Optional component download aborted by user.');
        Result := False;
      end
      else
      begin
        ErrMsg := GetExceptionMessage;
        Log('Optional component download/SHA-256 verification failed: ' + ErrMsg);
        if WizardSilent then
        begin
          Result := True;
        end
        else if SuppressibleMsgBox(
          'Failed to download or verify optional components (' + ErrMsg + ').' + #13#10 +
          'TDrive can automatically resume downloading them later when needed.' + #13#10#13#10 +
          'Continue installing TDrive without optional components?',
          mbConfirmation, MB_YESNO, IDYES
        ) = IDYES then
        begin
          VlcArchiveDownloaded := False;
          FfmpegArchiveDownloaded := False;
          LibreOfficeArchiveDownloaded := False;
          Result := True;
        end
        else
        begin
          Result := False;
        end;
      end;
    end;
  finally
    DownloadPage.Hide;
  end;
end;

function ExtractArchiveToVendor(const ArchiveName, TargetSubdir, MarkerRelPath: String): Boolean;
var
  ZipPath: String;
  VendorRoot: String;
  TargetDir: String;
  StageDir: String;
  BackupDir: String;
  ResultCode: Integer;
  PsCmd: String;
  QuotedZipPath: String;
  QuotedStageDir: String;
begin
  Result := False;
  ZipPath := ExpandConstant('{tmp}\' + ArchiveName);
  if not FileExists(ZipPath) then
    Exit;

  VendorRoot := GetVendorBaseDir;
  TargetDir := VendorRoot + '\' + TargetSubdir;
  StageDir := VendorRoot + '\.' + TargetSubdir + '_stage';
  BackupDir := VendorRoot + '\.' + TargetSubdir + '_bak';

  ForceDirectories(VendorRoot);
  if DirExists(StageDir) then
    DelTree(StageDir, True, True, True);
  if DirExists(BackupDir) then
    DelTree(BackupDir, True, True, True);
  ForceDirectories(StageDir);

  { Prefer built-in Windows 10/11 tar.exe for fast zip extraction }
  if not Exec(
    ExpandConstant('{sys}\tar.exe'),
    '-xf "' + ZipPath + '" -C "' + StageDir + '"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode
  ) or (ResultCode <> 0) or (not FileExists(StageDir + '\' + MarkerRelPath)) then
  begin
    { Fallback to PowerShell Expand-Archive with single-quote escaping }
    if DirExists(StageDir) then
      DelTree(StageDir, True, True, True);
    ForceDirectories(StageDir);
    QuotedZipPath := ZipPath;
    StringChange(QuotedZipPath, '''', '''''');
    QuotedStageDir := StageDir;
    StringChange(QuotedStageDir, '''', '''''');
    PsCmd := '-NoLogo -NoProfile -NonInteractive -Command "Expand-Archive -LiteralPath ''' +
             QuotedZipPath + ''' -DestinationPath ''' + QuotedStageDir + ''' -Force"';
    Exec(
      ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      PsCmd, '', SW_HIDE, ewWaitUntilTerminated, ResultCode
    );
  end;

  if FileExists(StageDir + '\' + MarkerRelPath) then
  begin
    if DirExists(TargetDir) then
      RenameFile(TargetDir, BackupDir);
    if RenameFile(StageDir, TargetDir) then
    begin
      if DirExists(BackupDir) then
        DelTree(BackupDir, True, True, True);
      Result := True;
    end
    else
    begin
      if (not DirExists(TargetDir)) and DirExists(BackupDir) then
        RenameFile(BackupDir, TargetDir);
    end;
  end
  else
  begin
    Log('Extraction verification failed for ' + ArchiveName + ': missing ' + MarkerRelPath);
    DelTree(StageDir, True, True, True);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep <> ssPostInstall then
    Exit;

  if VlcArchiveDownloaded then
  begin
    WizardForm.StatusLabel.Caption := 'Extracting VLC Media Engine...';
    ExtractArchiveToVendor('vlc.zip', 'vlc', 'libvlc.dll');
  end;

  if FfmpegArchiveDownloaded then
  begin
    WizardForm.StatusLabel.Caption := 'Extracting FFmpeg Media Engine...';
    ExtractArchiveToVendor('ffmpeg.zip', 'ffmpeg', 'ffmpeg.exe');
  end;

  if LibreOfficeArchiveDownloaded then
  begin
    WizardForm.StatusLabel.Caption := 'Extracting LibreOffice Document Engine...';
    ExtractArchiveToVendor('LibreOffice.zip', 'LibreOffice', 'App\libreoffice\program\soffice.exe');
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#MyAppName}');
  end;
end;
