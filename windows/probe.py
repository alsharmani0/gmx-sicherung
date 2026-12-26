"""Probe der fertigen Setup-Datei auf echtem Windows, mit Maus und Tastatur.

Läuft nur in GitHub Actions, denn sie biegt imap.gmx.net auf einen nachgebauten Server
um und trägt dafür ein eigenes Zertifikat ein. Das Programm selbst bleibt unverändert.
"""

import ctypes
import hashlib
import json
import os
import ssl
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pyautogui
from PIL import ImageGrab

HIER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HIER))
import gmx_sicherung as g                                   # noqa: E402
from test_gmx_sicherung import MIT_ANHANG, Server, mail     # noqa: E402
import test_gmx_sicherung as t                              # noqa: E402

PROGRAMM = Path.home() / "GMX-Sicherung"
PYTHON = PROGRAMM / "python" / "pythonw.exe"
BILDER = HIER / "ausgabe" / "bilder"
KENNWORT = "Test-Kennwort-42"
ZIEL = Path("S:/GMX-Mails")
TITEL = "GMX-Sicherung"
user32 = ctypes.windll.user32


def los(*befehl, **mehr):
    lauf = subprocess.run([str(b) for b in befehl], capture_output=True, text=True, errors="replace", **mehr)
    if lauf.returncode:
        raise SystemExit(f"{befehl[0]} endete mit {lauf.returncode}\n{lauf.stdout}\n{lauf.stderr}")
    return lauf.stdout


def ps(befehl):
    return los("powershell.exe", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; " + befehl).strip()


def pruefe(gut, text):
    print(("ok      " if gut else "FEHLER  ") + text, flush=True)
    if not gut:
        bild("fehler")
        for name in ("protokoll.log", "fenster.log", "zustand.json"):
            if (PROGRAMM / name).exists():
                print(f"--- {name}\n{(PROGRAMM / name).read_text('utf-8')[-3000:]}")
        raise SystemExit(1)


def warte(bis, text, sekunden=60):
    ende = time.time() + sekunden
    while not bis():
        if time.time() > ende:
            pruefe(False, text)
        time.sleep(0.2)
    pruefe(True, text)


def fenster():
    return user32.FindWindowW("TkTopLevel", TITEL)


def bild(name):
    BILDER.mkdir(parents=True, exist_ok=True)
    ganz = ImageGrab.grab()
    ganz.save(BILDER / f"{name}-ganz.png")
    if fenster():
        r = wintypes.RECT()
        ctypes.windll.dwmapi.DwmGetWindowAttribute(fenster(), 9, ctypes.byref(r), ctypes.sizeof(r))
        ganz.crop((r.left, r.top, r.right, r.bottom)).save(BILDER / f"{name}.png")


def zustand():
    try:
        return json.loads((PROGRAMM / "zustand.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def aufgabe(feld="State"):
    return ps(f"(Get-ScheduledTask -TaskName '{g.AUFGABE}').{feld}")


def ruhe():
    warte(lambda: zustand().get("laeuft") is False and aufgabe() == "Ready", "Aufgabe ist fertig", 120)


def laufwerk(datei, buchstabe, dateisystem, name):
    skript = Path(os.environ["RUNNER_TEMP"]) / "diskpart.txt"
    skript.write_text(f'create vdisk file="{Path(os.environ["RUNNER_TEMP"]) / datei}" maximum=2000 type=expandable\n'
                      f'attach vdisk\ncreate partition primary\nformat fs={dateisystem} label="{name}" quick\n'
                      f"assign letter={buchstabe}\n")
    los("diskpart", "/s", skript)


def nachgebautes_gmx():
    ordner = Path(os.environ["RUNNER_TEMP"])
    los("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=imap.gmx.net", "-addext",
        "subjectAltName=DNS:imap.gmx.net", "-addext", "keyUsage=critical,digitalSignature,keyCertSign",
        "-keyout", ordner / "k.pem", "-out", ordner / "z.pem")
    los("certutil", "-f", "-addstore", "Root", ordner / "z.pem")
    with open(r"C:\Windows\System32\drivers\etc\hosts", "a") as hosts:
        hosts.write("\n127.0.0.1 imap.gmx.net\n")
    kontext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    kontext.load_cert_chain(ordner / "z.pem", ordner / "k.pem")
    t.ADRESSE = "test@gmx.de"
    server = Server(kontext, 993)
    server.kennwort = KENNWORT
    server.ordner = {
        "INBOX": {"gueltig": 7, "mails": {1: mail(), 2: MIT_ANHANG, **{n: mail(f"Rechnung {n}") for n in range(10, 1500)}}},
        "Entw&APw-rfe": {"gueltig": 8, "mails": {1: mail("Entwurf")}},
        "Kunden/M&APw-ller &- Co": {"gueltig": 10, "mails": {3: mail("Angebot: Tür & Tor / 50 %")}},
    }
    return server


def alles_da(server):
    soll = sorted(hashlib.sha256(m).hexdigest() for o in server.ordner.values() for m in o["mails"].values())
    ist = sorted(hashlib.sha256(p.read_bytes()).hexdigest() for p in ZIEL.rglob("*.eml"))
    return soll == ist


def main():
    global ZIEL
    assert os.environ.get("GITHUB_ACTIONS"), "nur in GitHub Actions"
    os.environ.pop("PSModulePath", None)        # kommt von der PowerShell 7 des Ablaufs, auf einem normalen PC fehlt es
    server = nachgebautes_gmx()
    laufwerk("ntfs.vhdx", "S", "ntfs", "Sicherung")
    laufwerk("fat.vhdx", "T", "fat32", "Stick")

    # 1. Setup-Datei doppelklicken: Es darf keine Frage kommen, danach steht das Fenster da
    subprocess.Popen([str(HIER / "ausgabe" / "GMX-Sicherung-Setup.exe")])
    for n in range(3):
        time.sleep(1)
        bild(f"1-setup-{n}")
    warte(fenster, "Setup läuft ohne Rückfrage durch und öffnet das Fenster", 40)
    time.sleep(3)
    bild("2-formular")
    for ort in (Path(os.environ["USERPROFILE"]) / "Desktop", Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs"):
        pruefe((ort / "GMX-Sicherung.lnk").exists(), f"Verknüpfung in {ort}")
    pruefe("Python Software Foundation" in ps(f"(Get-AuthenticodeSignature '{PYTHON}').SignerCertificate.Subject"),
           "Python ist von der Python Software Foundation signiert")

    # 2. Mit der Tastatur ausfüllen, erst mit falschem Passwort
    pruefe(user32.GetForegroundWindow() == fenster(), "Das Fenster liegt vorn")     # und der Cursor steht im ersten Feld
    pyautogui.write("test@gmx.de", 0.02)
    pyautogui.press("tab")
    pyautogui.write("falsch", 0.02)
    pyautogui.press("tab", 2, 0.1)
    platten = sorted((l for l in map(g.laufwerk_ansehen, g.laufwerksbuchstaben()) if l.frei is not None), key=lambda l: l.system)
    wurzeln = [l.wurzel for l in platten]
    pruefe([l.wurzel for l in platten if l.fat] == ["T:\\"], f"FAT32-Stick erkannt unter {wurzeln}")
    pyautogui.press("down")
    time.sleep(0.7)
    bild("3-laufwerke")
    pyautogui.press("home")
    pyautogui.press("down", wurzeln.index("S:\\"), 0.1)
    pyautogui.press("enter")
    time.sleep(0.5)
    bild("3-ausgefuellt")
    pyautogui.press("enter")
    time.sleep(5)
    bild("4-falsches-passwort")
    pruefe(not (PROGRAMM / "einstellungen.json").exists() and not ZIEL.exists(), "Falsches Passwort hinterlässt nichts")
    pyautogui.hotkey("shift", "tab", interval=0.1)
    pyautogui.hotkey("shift", "tab", interval=0.1)
    pyautogui.hotkey("ctrl", "a", interval=0.1)
    pyautogui.press("delete")
    pyautogui.write(KENNWORT, 0.02)
    bild("5-ausgefuellt")
    pyautogui.press("enter")
    warte(lambda: zustand().get("von"), "Windows-Aufgabe läuft und holt Mails", 45)
    time.sleep(1)
    bild("6-laeuft")
    ruhe()
    time.sleep(1.5)
    bild("7-fertig")
    pruefe(alles_da(server), f"Alle {len(list(ZIEL.rglob('*.eml')))} Mails bytegenau auf dem Laufwerk")
    pruefe("Ergebnis: vollständig" in (ZIEL / "Letzter-Lauf.txt").read_text("utf-8-sig"), "Bericht sagt vollständig")
    pruefe(aufgabe("Principal.RunLevel") == "Limited", "Aufgabe läuft ohne Administratorrechte")
    pruefe(aufgabe("Triggers[0].StartBoundary").endswith("T12:00:00") and aufgabe("Triggers[0].DaysInterval") == "1",
           "Aufgabe startet täglich um 12:00 Ortszeit")
    pruefe(ps(f"(Get-ScheduledTaskInfo -TaskName '{g.AUFGABE}').LastTaskResult") == "0", "Aufgabe meldet Erfolg")
    pruefe(all(KENNWORT.encode() not in p.read_bytes() for p in PROGRAMM.glob("*")
               if p.is_file() and p.suffix != ".lock"), "Passwort steht nirgends im Klartext")

    # 3. Zweites Fenster holt nur das erste nach vorn, Schließen beendet es
    user32.ShowWindow(fenster(), 6)                          # auf die Taskleiste
    subprocess.Popen([str(PYTHON), str(PROGRAMM / "gmx_fenster.py")]).wait(20)
    pruefe(user32.GetForegroundWindow() == fenster() and not user32.IsIconic(fenster()), "Zweiter Start holt das offene Fenster nach vorn")
    user32.PostMessageW(fenster(), 0x10, 0, 0)
    warte(lambda: not fenster(), "Fenster schließt")

    # 4. Täglicher Lauf im Stillen, dann mit Problem
    server.ordner["INBOX"]["mails"][9999] = mail("Neu seit gestern")
    vorher = zustand()["beginn"]
    ps(f"Start-ScheduledTask -TaskName '{g.AUFGABE}'")
    warte(lambda: zustand().get("beginn", 0) > vorher, "Täglicher Lauf startet")
    ruhe()
    pruefe(alles_da(server) and zustand()["neu"] == 1 and not fenster(), "Täglicher Lauf holt still die eine neue Mail")
    skript = Path(os.environ["RUNNER_TEMP"]) / "diskpart.txt"
    skript.write_text("select volume S\nassign letter=U\n")
    los("diskpart", "/s", skript)
    ZIEL = Path("U:/GMX-Mails")
    server.ordner["INBOX"]["mails"][10000] = mail("Neu auf U:")
    vorher = zustand()["beginn"]
    ps(f"Start-ScheduledTask -TaskName '{g.AUFGABE}'")
    warte(lambda: zustand().get("beginn", 0) > vorher, "Täglicher Lauf startet")
    ruhe()
    pruefe(alles_da(server) and zustand()["neu"] == 1, "Laufwerk wird auch unter einem anderen Buchstaben gefunden")
    server.kennwort = "geaendert"
    os.utime(PROGRAMM / "letzter_erfolg", (time.time() - 5 * 86400,) * 2)
    ps(f"Start-ScheduledTask -TaskName '{g.AUFGABE}'")
    warte(fenster, "Nach mehreren Tagen ohne Erfolg öffnet sich das Fenster von selbst")
    ruhe()
    time.sleep(5)
    pruefe(bool(fenster()), "Das Fenster bleibt stehen, auch wenn die Aufgabe zu Ende ist")
    bild("8-problem")
    user32.PostMessageW(fenster(), 0x10, 0, 0)
    warte(lambda: not fenster(), "Fenster schließt")

    # 5. Deinstallieren wie über „Apps“
    los(PROGRAMM / "unins000.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES")
    warte(lambda: not PROGRAMM.exists(), "Programmordner ist weg")
    pruefe(ps(f"@(Get-ScheduledTask | Where-Object TaskName -eq '{g.AUFGABE}').Count") == "0", "Aufgabe ist weg")
    pruefe(alles_da(server), "Die gesicherten Mails sind noch da")


if __name__ == "__main__":
    main()
