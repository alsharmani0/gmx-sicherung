"""Vierte Probe, Windows 11: von Version 1.0 auf diese Fassung, danach Smart App Control einschalten."""

import os
import subprocess
import time
import urllib.request
from pathlib import Path

import probe as p
from probe import HIER, PROGRAMM, bild, fenster, g, los, mail, pruefe, user32, warte, zustand
from probe_sperre import bildschirm_frei, gesperrt, lauf, schalter

ALT = "https://github.com/alsharmani0/gmx-sicherung/releases/download/v1.0/GMX-Sicherung-Setup.exe"
SETUP = HIER / "ausgabe" / "GMX-Sicherung-Setup.exe"


def zu():
    user32.PostMessageW(fenster(), 0x10, 0, 0)
    warte(lambda: not fenster(), "Fenster schließt")


def main():
    assert os.environ.get("GITHUB_ACTIONS"), "nur in GitHub Actions"
    os.environ.pop("PSModulePath", None)
    os.environ["PATH"] += r";C:\Program Files\Git\usr\bin"
    server = p.nachgebautes_gmx()
    p.laufwerk("ntfs.vhdx", "S", "ntfs", "Sicherung")
    bildschirm_frei()
    urllib.request.urlretrieve(ALT, HIER / "alt.exe")
    los(HIER / "alt.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES")
    pruefe((PROGRAMM / "python" / "python314.dll").exists(), "Version 1.0 ist installiert")
    los(PROGRAMM / "python" / "python.exe", "-c", f"import sys; sys.path.insert(0, r'{PROGRAMM}'); import gmx_sicherung as g; "
        f"g.einrichten('test@gmx.de', r'S:\\GMX-Mails', '{p.KENNWORT}')")
    lauf("Erste Sicherung mit 1.0")
    pruefe(p.alles_da(server), "Erste Sicherung mit 1.0 ist vollständig")
    einstellungen = (PROGRAMM / "einstellungen.json").read_bytes()

    with g.sperre("laeuft.lock", ""):                # so sieht es aus, während gesichert wird
        ende = subprocess.run([str(SETUP), "/VERYSILENT", "/SUPPRESSMSGBOXES"], timeout=60).returncode
    pruefe(ende != 0 and (PROGRAMM / "python" / "python314.dll").exists(), f"Setup wartet eine laufende Sicherung ab ({ende})")
    subprocess.Popen([str(SETUP)])
    warte(lambda: fenster() and (PROGRAMM / "python" / "python313.dll").exists(), "Neue Setup-Datei darüber öffnet das Fenster", 60)
    time.sleep(3)
    bild("w1-nach-update")
    pruefe(not (PROGRAMM / "python" / "python314.dll").exists(), "Altes Python ist weg")
    pruefe((PROGRAMM / "einstellungen.json").read_bytes() == einstellungen, "Einstellungen sind unverändert")
    zu()

    schalter(True)
    server.ordner["INBOX"]["mails"][9999] = mail("Neu nach dem Update")
    lauf("Täglicher Lauf mit Sperre startet")
    pruefe(p.alles_da(server) and zustand()["neu"] == 1, "Mit Sperre: neue Mail gesichert, nichts doppelt")
    os.startfile(Path(os.environ["USERPROFILE"]) / "Desktop" / "GMX-Sicherung.lnk")
    warte(fenster, "Mit Sperre: Symbol auf dem Desktop öffnet das Fenster")
    time.sleep(3)
    bild("w2-mit-sperre")
    zu()
    server.kennwort = "geaendert"
    os.utime(PROGRAMM / "letzter_erfolg", (time.time() - 5 * 86400,) * 2)
    lauf("Lauf mit falschem Passwort startet")
    warte(fenster, "Mit Sperre: Warnfenster kommt von selbst")
    zu()
    dateien = [d for d in gesperrt() if "GMX-Sicherung" in d]
    pruefe(not dateien, f"Vom Programm hat Windows nichts gesperrt: {dateien}")
    schalter(False)
    los(PROGRAMM / "unins000.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES")
    warte(lambda: not PROGRAMM.exists(), "Ohne Sperre lässt es sich deinstallieren")
    pruefe(p.alles_da(server), "Die gesicherten Mails sind noch da")


if __name__ == "__main__":
    main()
