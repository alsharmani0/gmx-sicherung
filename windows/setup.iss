; Baut GMX-Sicherung-Setup.exe. Aufruf im Projektordner: iscc /DVersion=1.0 windows\setup.iss
; Der Ordner paket muss vorher gefuellt sein, siehe .github/workflows/windows.yml

[Setup]
AppId={{6B0C2A52-3E0F-4C1B-9D55-0B7C5B1E7A41}
AppName=GMX-Sicherung
AppVersion={#Version}
AppPublisher=GMX-Sicherung
SourceDir=..
OutputDir=ausgabe
OutputBaseFilename=GMX-Sicherung-Setup
SetupIconFile=symbol.ico
UninstallDisplayIcon={app}\symbol.ico
; Alles liegt im Benutzerordner. So braucht niemand Administratorrechte.
PrivilegesRequired=lowest
DefaultDirName={%USERPROFILE}\GMX-Sicherung
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableFinishedPage=yes
CloseApplications=force
RestartApplications=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes

[Languages]
Name: "de"; MessagesFile: "compiler:Languages\German.isl"

[InstallDelete]
Type: filesandordirs; Name: "{app}\python"

[Files]
Source: "paket\*"; DestDir: "{app}"; Excludes: "Starten.cmd,Entfernen.cmd"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autodesktop}\GMX-Sicherung"; Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\gmx_fenster.py"""; WorkingDir: "{app}"; IconFilename: "{app}\symbol.ico"; AppUserModelID: "GMX-Sicherung"
Name: "{autoprograms}\GMX-Sicherung"; Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\gmx_fenster.py"""; WorkingDir: "{app}"; IconFilename: "{app}\symbol.ico"; AppUserModelID: "GMX-Sicherung"
; Bemerkt nach jeder Anmeldung, wenn die taegliche Sicherung ausbleibt.
Name: "{userstartup}\GMX-Sicherung"; Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\gmx_sicherung.py"" nachsehen"; WorkingDir: "{app}"; IconFilename: "{app}\symbol.ico"

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\gmx_fenster.py"""; WorkingDir: "{app}"; Flags: nowait skipifsilent

[UninstallRun]
Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\gmx_sicherung.py"" entfernen"; WorkingDir: "{app}"; Flags: waituntilterminated; RunOnceId: "entfernen"

; Nur eigene Dateien, einzeln genannt. Nie den ganzen Ordner: Es koennte ja jemand etwas hineingelegt haben.
[UninstallDelete]
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: files; Name: "{app}\protokoll.log*"
Type: files; Name: "{app}\fenster.log*"
Type: files; Name: "{app}\zustand.*"
Type: files; Name: "{app}\letzter_erfolg"
Type: files; Name: "{app}\*.lock"
Type: dirifempty; Name: "{app}"

; Es gibt nichts auszuwaehlen, also klickt das Setup selbst auf "Installieren". Beim Aktualisieren klickt es
; auch auf "Weiter", wo es das offene Fenster schliessen will.
[Code]
{ Solange gesichert wird, haelt das Programm laeuft.lock offen. Dann laesst sich die Datei nicht loeschen. }
function InitializeSetup: Boolean;
var
  Sperre: String;
begin
  Sperre := GetEnv('USERPROFILE') + '\GMX-Sicherung\laeuft.lock';
  Result := not FileExists(Sperre) or DeleteFile(Sperre);
  if not Result then
    SuppressibleMsgBox('Gerade l'#228'uft eine Sicherung. Bitte warten, bis sie fertig ist, und diese Datei dann noch einmal '
      + 'starten.', mbInformation, MB_OK, IDOK);
end;

procedure CurPageChanged(Seite: Integer);
begin
  if ((Seite = wpReady) or (Seite = wpPreparing)) and not WizardSilent then
    PostMessage(WizardForm.NextButton.Handle, $F5, 0, 0);
end;
