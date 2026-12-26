"""Zweite Probe: ZIP-Fassung, echte Uhrzeit, Wechsel zur Setup-Datei, Aktualisieren und Entfernen bei offenem Fenster."""

import datetime as dt
import os
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import probe as p
from probe import HIER, PROGRAMM, PYTHON, aufgabe, bild, fenster, g, los, mail, ps, pruefe, ruhe, warte, zustand

ZIP = Path.home() / "Desktop" / "Für Büro (GMX)"
AUTOSTART = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/GMX-Sicherung.lnk"


def prozesse():
    return ps("Get-CimInstance Win32_Process | Where-Object Name -eq 'pythonw.exe' | ForEach-Object CommandLine")


def main():
    assert os.environ.get("GITHUB_ACTIONS"), "nur in GitHub Actions"
    os.environ.pop("PSModulePath", None)
    server = p.nachgebautes_gmx()
    p.laufwerk("ntfs.vhdx", "S", "ntfs", "Sicherung")

    zipfile.ZipFile(HIER / "ausgabe" / "GMX-Sicherung.zip").extractall(ZIP)
    schlecht = ps(f"Get-ChildItem -Recurse -File -LiteralPath '{ZIP}' | Where-Object Extension -in '.exe', '.dll', '.pyd' | "
                  "Where-Object { (Get-AuthenticodeSignature -LiteralPath $_.FullName).Status -ne 'Valid' } | ForEach-Object Name")
    pruefe(all(n.startswith(("tcl", "libtommath", "zlib")) for n in schlecht.split()),
           f"Python ist signiert, ohne Signatur sind nur die Dateien von Tcl/Tk: {' '.join(schlecht.split())}")

    zeit = dt.datetime.now() + dt.timedelta(seconds=80)
    los(ZIP / "python" / "python.exe", "-c", f"import sys; sys.path.insert(0, r'{ZIP}'); import gmx_sicherung as g; "
        f"g.PROGRAMM.mkdir(exist_ok=True); g.einrichten('test@gmx.de', r'S:\\GMX-Mails', '{p.KENNWORT}', '{zeit:%H:%M}')")
    warte(lambda: zustand().get("laeuft"), f"Windows startet die Aufgabe um {zeit:%H:%M} von selbst", 130)
    ruhe()
    pruefe(p.alles_da(server), "Sicherung aus der ZIP-Fassung ist vollständig")

    setup = HIER / "ausgabe" / "GMX-Sicherung-Setup.exe"
    subprocess.Popen([str(setup)])
    warte(fenster, "Setup-Datei nach der ZIP-Fassung öffnet das Fenster", 40)
    warte(lambda: aufgabe("Actions[0].Execute").lower() == str(PYTHON).lower(), "Aufgabe zeigt von selbst auf das neue Programm")
    los(ZIP / "python" / "python.exe", ZIP / "gmx_sicherung.py", "entfernen")
    pruefe((PROGRAMM / "einstellungen.json").exists() and bool(fenster()), "Altes Entfernen lässt die neue Fassung in Ruhe")
    shutil.rmtree(ZIP)
    ps(f"$a = Get-ScheduledTask -TaskName '{g.AUFGABE}'; $a.Triggers[0].Enabled = $false; $a | Set-ScheduledTask | Out-Null")
    los(PROGRAMM / "python" / "python.exe", "-c", f"import sys; sys.path.insert(0, r'{PROGRAMM}'); import gmx_sicherung as g; "
        "g.aufgabe_pflegen(g.einstellungen_laden()['uhrzeit'])")
    pruefe(aufgabe("Triggers[0].Enabled") == "True", "Abgeschalteter Auslöser wird repariert")
    server.ordner["INBOX"]["mails"][9999] = mail("Nach dem Wechsel")
    vorher = zustand()["beginn"]
    ps(f"Start-ScheduledTask -TaskName '{g.AUFGABE}'")
    warte(lambda: zustand().get("beginn", 0) > vorher, "Lauf nach dem Wechsel startet")
    ruhe()
    pruefe(p.alles_da(server), "Sicherung geht ohne die ZIP-Fassung weiter")
    time.sleep(1.5)
    bild("9-nach-wechsel")

    os.startfile(AUTOSTART)
    warte(lambda: "nachsehen" in prozesse(), "Autostart läuft im Hintergrund")
    altes = fenster()
    subprocess.Popen([str(setup)])
    warte(lambda: fenster() and fenster() != altes, "Aktualisieren bei offenem Fenster öffnet das neue", 60)
    pruefe((PROGRAMM / "einstellungen.json").exists(), "Einstellungen sind noch da")

    os.startfile(AUTOSTART)
    warte(lambda: "nachsehen" in prozesse(), "Autostart läuft wieder")
    subprocess.Popen([str(PROGRAMM / "unins000.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES"])
    warte(lambda: not PROGRAMM.exists(), "Entfernen bei offenem Fenster lässt nichts zurück")
    pruefe(not fenster() and str(PROGRAMM).lower() not in prozesse().lower(), "Fenster und Autostart sind beendet")
    pruefe(not AUTOSTART.exists(), "Autostart-Eintrag ist weg")
    pruefe(ps(f"@(Get-ScheduledTask | Where-Object TaskName -eq '{g.AUFGABE}').Count") == "0", "Aufgabe ist weg")
    pruefe(p.alles_da(server), "Die gesicherten Mails sind noch da")


if __name__ == "__main__":
    main()
