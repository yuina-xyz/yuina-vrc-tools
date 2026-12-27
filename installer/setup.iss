; インストーラー(doc_v2/build/01_packaging.md §7)。build.py から /DAppVersion /DStage /DOutDir を渡して作る
;   /DDev     開発用のアプリとして作る(doc_v2/build/05_distribution.md §3.1)。名前・場所・目印が違う
;   /DFast   圧縮を弱くする   /DTrial   別のアプリとして作る(自動テスト用。本物のインストールに触れない)
; AppId は公開後に変えない(二重に入るため)
#define Id "9DD5E56E-AABC-4245-877E-1C114B873C6F"
#define Name "Yuina VRC tools"
#define Folder "YuinaVrcTools"
#define UserModelId "yuina.YuinaVrcTools"
#define Icon "icon.ico"
#ifdef Dev
  #define Id "F16D414D-3955-4009-88F3-A423C76900F4"
  #define Name "Yuina VRC tools (Dev)"
  #define Folder "YuinaVrcTools-Dev"
  #define UserModelId "yuina.YuinaVrcTools.Dev"
  #define Icon "icon-dev.ico"
#endif
#ifdef Trial
  #define Id Folder + "-Trial"
  #define Name Name + " (trial)"
#endif
#define Exe "YuinaVrcTools.exe"

[Setup]
#ifdef Trial
AppId={#Id}
#else
AppId={{{#Id}}
#endif
AppName={#Name}
AppVersion={#AppVersion}
AppVerName={#Name} {#AppVersion}
AppPublisher=yuina
AppPublisherURL=https://yuina-xyz.github.io/yuina-vrc-tools/
VersionInfoVersion={#AppVersion}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0
DefaultDirName={userpf}\{#Folder}
DisableDirPage=yes
DirExistsWarning=no
DisableProgramGroupPage=yes
DisableReadyPage=yes
; 稼働中かどうかは [Code] で確かめる
CloseApplications=no
ShowLanguageDialog=no
SetupIconFile=..\app\core\data\{#Icon}
UninstallDisplayName={#Name}
#ifdef Dev
UninstallDisplayIcon={app}\app\core\data\{#Icon}
#else
UninstallDisplayIcon={app}\{#Exe}
#endif
WizardStyle=modern
OutputDir={#OutDir}
OutputBaseFilename={#Folder}-setup
SolidCompression=yes
LZMAUseSeparateProcess=yes
#ifdef Fast
Compression=lzma2/fast
LZMANumBlockThreads=4
#else
Compression=lzma2/ultra64
#endif

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "ja"; MessagesFile: "compiler:Languages\Japanese.isl"

[CustomMessages]
en.DesktopIcon=Create a desktop shortcut
ja.DesktopIcon=デスクトップにショートカットを作る
en.CloseApp={#Name} is running. Close it, then press OK.
ja.CloseApp={#Name} が起動しています。閉じてから OK を押してください。
en.StillRunning={#Name} is still running.
ja.StillRunning={#Name} が起動したままです。
en.SwapFailed=Some files are in use, so nothing was changed. Restart the PC and try again.
ja.SwapFailed=使用中のファイルがあるため、変更せずに中止しました。PC を再起動してから、もう一度お試しください。
en.UninstallIntro=Your settings and tools are kept, so you can pick up where you left off if you reinstall.
ja.UninstallIntro=設定とツールは残ります。入れ直すと、続きから使えます。
en.DeleteData=Also delete all settings and tools
ja.DeleteData=設定とツールもすべて削除する
en.UninstallNext=Continue
ja.UninstallNext=次へ

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"

[Files]
#ifdef Dev
; 入れ替えと起動より前に置く。app\ と base\ の外なので、小さい更新では消えない
Source: "dev-edition.txt"; DestDir: "{app}"; Flags: ignoreversion
#endif
; app\ と base\ は隣へすべて展開してから入れ替える(§7.3)。最後の exe を隣に置いた直後に SwapFolders が動く
Source: "{#Stage}\base\*"; DestDir: "{app}\base.new"; Flags: ignoreversion recursesubdirs createallsubdirs uninsneveruninstall
Source: "{#Stage}\app\*"; DestDir: "{app}\app.new"; Flags: ignoreversion recursesubdirs createallsubdirs uninsneveruninstall
Source: "{#Stage}\{#Exe}"; DestDir: "{app}"; DestName: "{#Exe}.new"; Flags: ignoreversion uninsneveruninstall; AfterInstall: SwapFolders

[Icons]
#ifdef Dev
  #define IconFile "{app}\app\core\data\" + Icon
#else
  #define IconFile "{app}\" + Exe
#endif
Name: "{userprograms}\{#Name}"; Filename: "{app}\{#Exe}"; WorkingDir: "{app}"; IconFilename: "{#IconFile}"; AppUserModelID: "{#UserModelId}"
; 更新では作らない(利用者が消したものを戻さないため)
Name: "{userdesktop}\{#Name}"; Filename: "{app}\{#Exe}"; WorkingDir: "{app}"; IconFilename: "{#IconFile}"; AppUserModelID: "{#UserModelId}"; Tasks: desktopicon; Check: not IsUpdate

[Run]
Filename: "{app}\{#Exe}"; Description: "{cm:LaunchProgram,{#Name}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 入れ替えたものは Inno Setup の記録に載らない
Type: files; Name: "{app}\{#Exe}"
Type: files; Name: "{app}\{#Exe}.new"
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\base"
Type: filesandordirs; Name: "{app}\app.new"
Type: filesandordirs; Name: "{app}\base.new"
Type: filesandordirs; Name: "{app}\app.old"
Type: filesandordirs; Name: "{app}\base.old"

[Code]
const
  CoreMutex = 'Global\YuinaVrcTools_SingleInstance';     { core\winproc.py の MUTEX_NAME }
  LauncherMutex = 'Global\YuinaVrcTools_Launcher';       { launcher\YuinaVrcTools.cs }
  SYNCHRONIZE = $00100000;

function OpenProcess(Access: DWORD; Inherit: BOOL; Pid: DWORD): THandle;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: THandle; Ms: DWORD): DWORD;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';
function CreateMutexW(Attributes: DWORD; Owner: BOOL; Name: String): THandle;
  external 'CreateMutexW@kernel32.dll stdcall';
function ReleaseMutex(Handle: THandle): BOOL;
  external 'ReleaseMutex@kernel32.dll stdcall';
function MoveFileExW(Source, Dest: String; Flags: DWORD): BOOL;
  external 'MoveFileExW@kernel32.dll stdcall';

var
  Lock: THandle;            { 起動用の exe に、入れ替えの途中で起動や片付けをさせないための鍵 }
  Staging: Boolean;         { .new へ展開を始めたが、まだ入れ替えていない }
  Failed: Boolean;          { 入れ替えられず、前の版へ戻した }
  DeleteData: Boolean;

function WaitPid: Integer;
begin
  Result := StrToIntDef(ExpandConstant('{param:WAITPID|0}'), 0);
end;

{ 本体が自分の更新として起動したか }
function IsUpdate: Boolean;
begin
  Result := WaitPid > 0;
end;

procedure TakeLock;
begin
  Lock := CreateMutexW(0, False, LauncherMutex);
  if Lock <> 0 then WaitForSingleObject(Lock, 60000);
end;

procedure DropLock;
begin
  if Lock <> 0 then begin
    ReleaseMutex(Lock);
    CloseHandle(Lock);
    Lock := 0;
  end;
end;

procedure WaitForCore;
var
  Process: THandle;
  I: Integer;
begin
  Process := OpenProcess(SYNCHRONIZE, False, WaitPid);
  if Process <> 0 then begin
    WaitForSingleObject(Process, 30000);
    CloseHandle(Process);
  end;
  for I := 1 to 20 do
    if CheckForMutexes(CoreMutex) then Sleep(100);
end;

{ 本体が閉じるまで尋ねる。やめたら False }
function AskToClose(Silent: Boolean): Boolean;
begin
  Result := True;
  while CheckForMutexes(CoreMutex) do
    if Silent or (MsgBox(CustomMessage('CloseApp'), mbInformation, MB_OKCANCEL) <> IDOK) then begin
      Result := False;
      Exit;
    end;
end;

function MoveFolder(Source, Dest: String): Boolean;
var
  I: Integer;
begin
  { ウイルス対策ソフトなどが一時的に掴んでいることがあるので、しばらく試し直す }
  for I := 1 to 40 do begin
    Result := RenameFile(ExpandConstant('{app}\') + Source, ExpandConstant('{app}\') + Dest);
    if Result then Exit;
    Sleep(250);
  end;
  Log('could not rename ' + Source + ' to ' + Dest);
end;

function HasFolder(Name: String): Boolean;
begin
  Result := DirExists(ExpandConstant('{app}\') + Name);
end;

procedure DeleteFolder(Name: String);
begin
  if HasFolder(Name) then DelTree(ExpandConstant('{app}\') + Name, True, True, True);
end;

{ 今のフォルダを .old へ、.new を元の名前へ。1つでも失敗したら元に戻す }
function TrySwap: Boolean;
var
  Names: array[0..1] of String;
  Saved, Placed: array[0..1] of Boolean;
  I: Integer;
begin
  Names[0] := 'base';
  Names[1] := 'app';
  Result := True;
  for I := 0 to 1 do begin
    if Result and HasFolder(Names[I]) then begin
      DeleteFolder(Names[I] + '.old');
      Saved[I] := MoveFolder(Names[I], Names[I] + '.old');
      Result := Saved[I];
    end;
  end;
  for I := 0 to 1 do
    if Result then begin
      Placed[I] := MoveFolder(Names[I] + '.new', Names[I]);
      Result := Placed[I];
    end;
  if Result then Exit;
  for I := 0 to 1 do begin
    if Placed[I] then MoveFolder(Names[I], Names[I] + '.new');
    if Saved[I] then MoveFolder(Names[I] + '.old', Names[I]);
  end;
end;

{ 展開中に掴まれて入れ替えられなかったとき、Inno Setup はここから中止できない(例外も Abort も無視して先へ進む)。
  何も換えずに最後まで進め、失敗の終了コードと文で知らせる。ふつうは PrepareToInstall の CanSwap で先に止まる }
procedure SwapFolders;
begin
#ifdef Trial
  Sleep(StrToIntDef(ExpandConstant('{param:TESTPAUSE|0}'), 0));
#endif
  Failed := not TrySwap;
  if Failed then begin
    SuppressibleMsgBox(CustomMessage('SwapFailed'), mbCriticalError, MB_OK, IDOK);
    Exit;
  end;
  Staging := False;
  { 換えられなくても、前の exe で新しい版を起動できる }
  if not MoveFileExW(ExpandConstant('{app}\{#Exe}.new'), ExpandConstant('{app}\{#Exe}'), 1) then
    Log('could not replace {#Exe}');
end;

{ 使用中のファイルが無いか。実際に名前を変えて戻してみる }
function CanSwap: Boolean;
var
  Names: array[0..1] of String;
  I: Integer;
begin
  Names[0] := 'base';
  Names[1] := 'app';
  Result := True;
  for I := 0 to 1 do
    if Result and HasFolder(Names[I]) then begin
      DeleteFolder(Names[I] + '.old');
      Result := MoveFolder(Names[I], Names[I] + '.old') and MoveFolder(Names[I] + '.old', Names[I]);
    end;
end;

function GetCustomSetupExitCode: Integer;
begin
  if Failed then Result := 1 else Result := 0;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and Failed then begin
    WizardForm.FinishedLabel.Caption := CustomMessage('SwapFailed');
    WizardForm.RunList.Visible := False;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if IsUpdate then WaitForCore;
  if not AskToClose(WizardSilent) then begin
    Result := CustomMessage('StillRunning');
    Exit;
  end;
  TakeLock;
  DeleteFolder('app.new');
  DeleteFolder('base.new');
  if not CanSwap then begin
    Result := CustomMessage('SwapFailed');
    Exit;
  end;
  Staging := True;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and not Failed then begin
    { 消せなければ、起動用の exe が次の起動で消す }
    DeleteFolder('app.old');
    DeleteFolder('base.old');
    DropLock;
  end;
end;

procedure DeinitializeSetup;
var
  Code: Integer;
begin
  if Staging then begin
    DeleteFolder('app.new');
    DeleteFolder('base.new');
    DeleteFile(ExpandConstant('{app}\{#Exe}.new'));
  end;
  DropLock;
  { 更新では、成功しても失敗しても本体を起動する(core/16_updater.md §4.1) }
  if IsUpdate then
    Exec(ExpandConstant('{param:DIR|{userpf}\{#Folder}}\{#Exe}'), '', '', SW_SHOWNORMAL, ewNoWait, Code);
end;

{ ---- アンインストール ---- }
function DataFolder(Roaming: Boolean): String;
var
  Home: String;
begin
  Home := GetEnv('YUINA_VRC_TOOLS_HOME');                { core\paths.py と同じ }
  if Home <> '' then begin
    if Roaming then Result := Home + '\roaming' else Result := Home + '\local';
  end else if Roaming then
    Result := ExpandConstant('{userappdata}\{#Folder}')
  else
    Result := ExpandConstant('{localappdata}\{#Folder}');
end;

function AskOptions: Boolean;
var
  Form: TSetupForm;
  Text: TNewStaticText;
  Box: TNewCheckBox;
  Next, Cancel: TNewButton;
begin
  Form := CreateCustomForm(ScaleX(420), ScaleY(140), True, True);
  try
    Form.Caption := '{#Name}';
    Text := TNewStaticText.Create(Form);
    Text.Parent := Form;
    Text.SetBounds(ScaleX(16), ScaleY(16), ScaleX(388), ScaleY(36));
    Text.AutoSize := False;
    Text.WordWrap := True;
    Text.Caption := CustomMessage('UninstallIntro');
    Box := TNewCheckBox.Create(Form);
    Box.Parent := Form;
    Box.SetBounds(ScaleX(16), ScaleY(60), ScaleX(388), ScaleY(20));
    Box.Caption := CustomMessage('DeleteData');
    Next := TNewButton.Create(Form);
    Next.Parent := Form;
    Next.SetBounds(ScaleX(228), ScaleY(100), ScaleX(84), ScaleY(26));
    Next.Caption := CustomMessage('UninstallNext');
    Next.ModalResult := mrOk;
    Next.Default := True;
    Cancel := TNewButton.Create(Form);
    Cancel.Parent := Form;
    Cancel.SetBounds(ScaleX(320), ScaleY(100), ScaleX(84), ScaleY(26));
    Cancel.Caption := SetupMessage(msgButtonCancel);
    Cancel.ModalResult := mrCancel;
    Cancel.Cancel := True;
    Result := Form.ShowModal = mrOk;
    DeleteData := Box.Checked;
  finally
    Form.Free;
  end;
end;

function InitializeUninstall: Boolean;
begin
  Result := AskToClose(UninstallSilent);
  if not Result then Exit;
  if UninstallSilent then
    DeleteData := ExpandConstant('{param:DELETEDATA|0}') = '1'
  else
    Result := AskOptions;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usPostUninstall) and DeleteData then begin
    DelTree(DataFolder(True), True, True, True);
    DelTree(DataFolder(False), True, True, True);
  end;
end;
