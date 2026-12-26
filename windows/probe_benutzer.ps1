# Probe mit einem Windows-Konto ohne Administratorrechte. Nur fuer GitHub Actions.
$ErrorActionPreference = 'Stop'
$kennwort = 'Pr0be-' + [guid]::NewGuid()
$geheim = ConvertTo-SecureString $kennwort -AsPlainText -Force
New-LocalUser probe -Password $geheim | Out-Null
Add-LocalGroupMember -SID S-1-5-32-545 -Member probe
$konto = New-Object pscredential("$env:COMPUTERNAME\probe", $geheim)
New-Item C:\probe -ItemType Directory | Out-Null
Copy-Item ausgabe\GMX-Sicherung-Setup.exe C:\probe
Set-Content C:\probe\pruefen.py -Encoding utf8 -Value @'
import ctypes, sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / "GMX-Sicherung"))
import gmx_sicherung as g
try:
    assert not ctypes.windll.shell32.IsUserAnAdmin()
    g.kennwort_speichern("Pröbe-1")
    assert g.kennwort_laden() == "Pröbe-1"
    g.aufgabe_anlegen("12:00")
    echt = g.powershell
    g.powershell("if (-not (Get-ScheduledTask -TaskName $env:N)) { throw 'fehlt' }", N=g.AUFGABE)
    g.aufgabe_entfernen()
    ergebnis = "gut"
    # Eingeschraenkte PowerShell, wie sie Smart App Control oder Firmenrichtlinien setzen
    try:
        g.powershell = lambda b, **w: echt("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; " + b, **w)
        g.aufgabe_anlegen("12:00"); g.aufgabe_entfernen()
        ergebnis += ", auch eingeschraenkt"
    except Exception as f:
        ergebnis += f", eingeschraenkt nicht: {f}"
except BaseException as f:
    ergebnis = f"FEHLER {f!r}"
Path("C:/probe/aus/ergebnis.txt").write_text(ergebnis, "utf-8")
'@
New-Item C:\probe\aus -ItemType Directory | Out-Null
icacls C:\probe\aus /grant "probe:(OI)(CI)M" | Out-Null
function Als-Benutzer($datei, $argumente) {
  $p = Start-Process $datei $argumente -Credential $konto -LoadUserProfile -UseNewEnvironment -WorkingDirectory C:\probe -PassThru
  if (-not $p.WaitForExit(180000)) { throw "$datei haengt" }
}
Als-Benutzer 'C:\probe\GMX-Sicherung-Setup.exe' '/VERYSILENT /SUPPRESSMSGBOXES'
$ordner = 'C:\Users\probe\GMX-Sicherung'
if (-not (Test-Path "$ordner\python\python.exe")) { throw 'Setup hat ohne Administratorrechte nichts installiert' }
Als-Benutzer "$ordner\python\python.exe" 'C:\probe\pruefen.py'
$ergebnis = Get-Content C:\probe\aus\ergebnis.txt -Encoding utf8
"Ohne Administratorrechte: $ergebnis"
if ($ergebnis -notlike 'gut*') { exit 1 }
