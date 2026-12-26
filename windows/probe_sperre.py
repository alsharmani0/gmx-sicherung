"""Dritte Probe: ZIP-Fassung unter Windows 11 mit eingeschaltetem Smart App Control, von Einrichten bis Entfernen."""

import os
import subprocess
import time
import zipfile
from pathlib import Path

import pyautogui

import probe as p
from probe import HIER, PROGRAMM, aufgabe, bild, fenster, g, los, mail, ps, pruefe, ruhe, user32, warte, zustand

ZIP = Path.home() / "Desktop" / "GMX-Sicherung"


def gesperrt():
    return ps("Get-WinEvent -FilterHashtable @{LogName='Microsoft-Windows-CodeIntegrity/Operational'; Id=3077} "
              "-ErrorAction SilentlyContinue | ForEach-Object Message")


def bildschirm_frei():
    """Der Testrechner zeigt bildschirmfüllend die Ersteinrichtung von Windows. Sie muss weg, sonst tippt die Probe dort hinein."""
    ps("Get-Process WWAHost, UserOOBEBroker, CloudExperienceHost* -ErrorAction SilentlyContinue | Stop-Process -Force")
    time.sleep(2)


def lauf(text):
    vorher = zustand().get("beginn", 0)
    ps(f"Start-ScheduledTask -TaskName '{g.AUFGABE}'")
    warte(lambda: zustand().get("beginn", 0) > vorher, text)
    ruhe()


def main():
    assert os.environ.get("GITHUB_ACTIONS"), "nur in GitHub Actions"
    os.environ.pop("PSModulePath", None)
    os.environ["PATH"] += r";C:\Program Files\Git\usr\bin"          # openssl
    server = p.nachgebautes_gmx()
    p.laufwerk("ntfs.vhdx", "S", "ntfs", "Sicherung")
    zipfile.ZipFile(HIER / "ausgabe" / "GMX-Sicherung.zip").extractall(ZIP)

    ps(r"Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy VerifiedAndReputablePolicyState 1 -Type DWord")
    subprocess.run(["CiTool.exe", "-r"], input="\n", text=True, capture_output=True)
    warte(lambda: ps("(Get-MpComputerStatus).SmartAppControlState") == "On", "Smart App Control ist an")
    time.sleep(5)
    try:
        subprocess.Popen([str(HIER / "ausgabe" / "GMX-Sicherung-Setup.exe")])
        pruefe(False, "Gegenprobe: Die Sperre greift bei der Setup-Datei")
    except OSError as fehler:
        pruefe(fehler.winerror == 4551, f"Gegenprobe: Die Sperre greift bei der Setup-Datei ({fehler.winerror})")

    bildschirm_frei()
    os.startfile(ZIP / "Starten.cmd")
    warte(fenster, "Starten.cmd öffnet das Fenster")
    time.sleep(3)
    if user32.GetForegroundWindow() != fenster():       # Ohne vorherigen Klick lässt Windows das Fenster manchmal hinten
        pyautogui.press("alt")
        user32.SetForegroundWindow(fenster())
        time.sleep(0.5)
    bild("s0-formular")
    pruefe(user32.GetForegroundWindow() == fenster(), "Das Fenster liegt vorn")
    pyautogui.write("test@gmx.de", 0.02)
    pyautogui.press("tab")
    pyautogui.write(p.KENNWORT, 0.02)
    pyautogui.press("tab", 2, 0.1)
    platten = sorted((l for l in map(g.laufwerk_ansehen, g.laufwerksbuchstaben()) if l.frei is not None), key=lambda l: l.system)
    pyautogui.press("down")
    time.sleep(0.7)
    pyautogui.press("home")
    pyautogui.press("down", [l.wurzel for l in platten].index("S:\\"), 0.1)
    pyautogui.press("enter")
    time.sleep(0.5)
    bild("s1-ausgefuellt")
    pyautogui.press("enter")
    warte(lambda: zustand().get("von"), "Windows-Aufgabe läuft und holt Mails", 90)
    ruhe()
    time.sleep(1.5)
    bild("s2-fertig")
    pruefe(p.alles_da(server), "Erste Sicherung ist vollständig")
    user32.PostMessageW(fenster(), 0x10, 0, 0)
    warte(lambda: not fenster(), "Fenster schließt")

    server.ordner["INBOX"]["mails"][9999] = mail("Neu seit gestern")
    lauf("Täglicher Lauf startet")
    pruefe(p.alles_da(server) and zustand()["neu"] == 1, "Täglicher Lauf holt die eine neue Mail")
    server.kennwort = "geaendert"
    os.utime(PROGRAMM / "letzter_erfolg", (time.time() - 5 * 86400,) * 2)
    lauf("Lauf mit falschem Passwort startet")
    warte(fenster, "Nach mehreren Tagen ohne Erfolg öffnet sich das Fenster von selbst")
    time.sleep(3)
    bild("s3-problem")
    user32.PostMessageW(fenster(), 0x10, 0, 0)
    warte(lambda: not fenster(), "Fenster schließt")

    los("cmd", "/c", ZIP / "Entfernen.cmd", stdin=subprocess.DEVNULL)
    pruefe(ps(f"@(Get-ScheduledTask | Where-Object TaskName -eq '{g.AUFGABE}').Count") == "0", "Aufgabe ist weg")
    pruefe(p.alles_da(server), "Die gesicherten Mails sind noch da")
    pruefe("python" not in gesperrt().lower(), "Windows hat vom Programm nichts gesperrt")


if __name__ == "__main__":
    main()
