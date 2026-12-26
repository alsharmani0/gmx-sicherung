"""Fenster zur GMX-Sicherung: einmal einrichten, danach zeigt es den Stand.

Gesichert wird nie hier, sondern immer in der Windows-Aufgabe „GMX-Sicherung“. Das
Fenster startet sie nur und liest in zustand.json mit. Deshalb kann es jederzeit zu.
"""

import contextlib
import ctypes
import datetime as dt
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, ttk

import gmx_sicherung as g

TITEL = "GMX-Sicherung"
ORDNER = "GMX-Mails"
BLAU, GRUEN, ROT, GRAU, WEISS = "#1c449b", "#1a7f37", "#b3261e", "#5f6368", "#ffffff"
SCHRIFT = "Segoe UI" if g.WINDOWS else "Helvetica"
TAKT = 500               # Millisekunden, nach denen das Fenster nachsieht, was es Neues gibt
SUCHE = 3                # Sekunden zwischen zwei Suchen nach Laufwerken
START_FRIST = 90         # Sekunden, bis die Windows-Aufgabe sich melden muss
STILL_NACH = 30          # Sekunden ohne Lebenszeichen: Die Sicherung ist abgebrochen


def zahl(wert):
    return f"{wert:,}".replace(",", ".")


def zeitpunkt(sekunden):
    zeit = dt.datetime.fromtimestamp(sekunden)
    tage = (dt.date.today() - zeit.date()).days
    tag = {0: "heute", 1: "gestern"}.get(tage, f"am {zeit:%d.%m.%Y}")
    return f"{tag} um {zeit:%H:%M} Uhr"


def lage(stand, einstellungen, erfolg=None):
    """Was das Fenster zeigt: (Farbe, Überschrift, Text, Anteil von 0 bis 1 oder None, läuft)."""
    jetzt = time.time()
    zuletzt = f"\n\nZuletzt vollständig gesichert: {zeitpunkt(erfolg)}." if erfolg else ""
    if not stand or stand.get("kennung") != einstellungen["kennung"]:      # oder noch vom vorigen Laufwerk
        return GRAU, "Noch nichts gesichert", "Mit „Jetzt sichern“ geht es los.", None, False
    if stand.get("laeuft"):
        if jetzt - stand.get("zeit", 0) > STILL_NACH:
            return (ROT, "Sicherung unterbrochen",
                    "War der PC aus? Mit „Jetzt sichern“ geht es dort weiter, wo sie aufgehört hat." + zuletzt, None, False)
        text, von = stand.get("schritt", ""), stand.get("von", 0)
        if von:
            text += (f"\n{zahl(stand['nr'])} von {zahl(von)} neuen Mails\n\n"
                     "Beim ersten Mal kann das Stunden dauern. Dieses Fenster kann zu, der PC muss an bleiben.")
        return BLAU, "Sicherung läuft", text, stand["nr"] / von if von else None, True
    wann = zeitpunkt(stand.get("zeit", 0))
    verlust = (f"\n\nAußerdem sind {zahl(stand['verloren'])} früher gesicherte Mails auf dem Laufwerk nicht mehr da oder "
               "beschädigt.") if stand.get("verloren") else ""
    if stand.get("fehler"):
        return (ROT, "Sicherung hat nicht geklappt", f"{stand['fehler']}{verlust}\n\nLetzter Versuch {wann}.{zuletzt}",
                None, False)
    mails = f"{zahl(stand.get('gesamt', 0))} Mails liegen auf dem Laufwerk"
    if stand.get("probleme"):
        bericht = " Einzelheiten stehen in Letzter-Lauf.txt." if stand.get("bericht", True) else ""
        return (ROT, "Nicht alles gesichert",
                f"{mails}, aber {zahl(stand['probleme'])}-mal gab es ein Problem. Der nächste Lauf versucht es wieder."
                f"{bericht}{verlust}\n\nLetzter Versuch {wann}.{zuletzt}", None, False)
    text = f"{mails}, {zahl(stand.get('neu', 0))} davon neu.\nZuletzt geprüft {wann}."
    if not stand.get("bericht", True):
        text += "\nLetzter-Lauf.txt ist nicht auf dem neuesten Stand. Ist die Datei gerade offen?"
    if jetzt - stand.get("zeit", 0) > g.WARNUNG_NACH_TAGEN * 86400:
        return (ROT, "Schon länger nicht gesichert", f"{text}\n\nDie Sicherung läuft jeden Tag um "
                f"{einstellungen['uhrzeit']} Uhr, wenn der PC an ist. Jetzt bitte einmal von Hand starten.", None, False)
    if stand.get("verloren"):
        return (ROT, "Dateien fehlen", f"{zahl(stand['verloren'])} früher gesicherte Mails sind auf dem Laufwerk nicht mehr "
                f"da oder beschädigt, und bei GMX gibt es sie nicht mehr.\n\n{text}", None, False)
    return GRUEN, "Alles gesichert", f"{text}\n\nDie nächste Sicherung läuft von selbst, jeden Tag um {einstellungen['uhrzeit']} Uhr.", None, False


class Fenster(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(TITEL)
        self.configure(bg=WEISS)
        self.resizable(False, False)
        with contextlib.suppress(tk.TclError):
            self.iconbitmap(Path(__file__).with_name("symbol.ico"))
        # Pixel je Punkt. Auf kleinen Bildschirmen mit großer Schrift muss trotzdem alles hineinpassen.
        self.em = min(self.winfo_fpixels("1p"), (self.winfo_screenheight() - 100) / 440)
        self.tk.call("tk", "scaling", self.em)
        stil = ttk.Style(self)
        stil.configure("TCombobox", padding=self.p(3))
        stil.configure("TEntry", padding=self.p(3))
        self.option_add("*TCombobox*Listbox.font", (SCHRIFT, 10))
        self.post = queue.Queue()       # Aufträge aus anderen Fäden an das Fenster
        self.seite, self.zuerst = None, self
        self.stand, self.gestartet = None, 0
        self.beschaeftigt = False       # wird gerade eingerichtet oder gestartet
        self.protocol("WM_DELETE_WINDOW", self.schliessen)
        try:
            self.einstellungen = g.einstellungen_laden()
        except g.Abbruch:
            self.einstellungen = None
        if self.einstellungen:
            self.uebersicht()
            self.im_hintergrund(lambda: g.aufgabe_pflegen(self.einstellungen["uhrzeit"]), lambda *_: None)
        else:
            self.formular()
        self.after(100, self.nach_vorn)       # erst, wenn es zu sehen ist; vorher bekommt kein Feld den Cursor
        self.after(100, self.takt)

    def nach_vorn(self):
        """Das Setup und die Windows-Aufgabe öffnen Fenster sonst manchmal hinter den anderen."""
        self.attributes("-topmost", True)
        self.after(500, lambda: self.attributes("-topmost", False))
        self.zuerst.focus_force()

    def schliessen(self):
        if not self.beschaeftigt:             # sonst bliebe die Einrichtung halb fertig, ohne dass es jemand merkt
            self.destroy()

    # ------------------------------------------------------------ Bausteine

    def p(self, punkte):
        return round(punkte * self.em)

    def neue_seite(self):
        if self.seite:
            self.seite.destroy()
        self.seite = tk.Frame(self, bg=WEISS, padx=self.p(24), pady=self.p(18))
        self.seite.pack(fill="both", expand=True)
        self.seite.columnconfigure(1, weight=1)
        tk.Frame(self.seite, bg=WEISS, width=self.p(400)).grid(columnspan=3)      # hält alle Seiten gleich breit

    def text(self, eltern, inhalt, groesse=10, farbe="#202124", fett=False, breite=390):
        return tk.Label(eltern, text=inhalt, bg=WEISS, fg=farbe, justify="left", anchor="w", wraplength=self.p(breite),
                        font=(SCHRIFT, groesse, "bold" if fett else "normal"))

    def knopf(self, eltern, inhalt, befehl, gross=False):
        if not gross:
            return ttk.Button(eltern, text=inhalt, command=befehl)
        return tk.Button(eltern, text=inhalt, command=befehl, bg=BLAU, fg=WEISS, activebackground="#16377d",
                         activeforeground=WEISS, disabledforeground="#c9d3ea", relief="flat", bd=0, cursor="hand2",
                         font=(SCHRIFT, 12, "bold"), padx=self.p(16), pady=self.p(7))

    def im_hintergrund(self, arbeit, danach):
        """Führt `arbeit` neben dem Fenster aus. `danach` bekommt (Ergebnis, Fehler)."""
        def faden():
            try:
                ergebnis, fehler = arbeit(), None
            except g.Abbruch as f:
                ergebnis, fehler = None, str(f)
            except Exception as f:
                g.log.exception("Unerwarteter Fehler im Fenster")
                ergebnis, fehler = None, f"Unerwarteter Fehler: {f}"
            self.post.put(lambda: danach(ergebnis, fehler))
        threading.Thread(target=faden, daemon=True).start()

    def takt(self):
        self.after(TAKT, self.takt)            # zuerst, damit kein Fehler die Anzeige einfriert
        with contextlib.suppress(queue.Empty):
            while True:
                self.post.get_nowait()()
        if self.seite_name == "formular":
            self.laufwerke_suchen()
        else:
            self.stand_zeigen()

    # ------------------------------------------------------------ Einrichten

    def formular(self):
        self.neue_seite()
        self.seite_name = "formular"
        s, alt = self.seite, self.einstellungen or {}
        self.auswahl, self.eigener, self.bisher, self.gesucht = {}, None, None, 0

        self.text(s, "GMX-Mails sichern", 18, fett=True).grid(columnspan=3, sticky="w")
        self.text(s, "Speichert alle Mails auf dem Laufwerk. Bei GMX wird nichts gelöscht.", farbe=GRAU).grid(
            columnspan=3, sticky="w", pady=(0, self.p(14)))

        zeile = tk.Frame(s, bg=WEISS)
        zeile.grid(columnspan=3, sticky="ew")
        self.text(zeile, "1  Bei GMX anmelden", 11, BLAU, True).pack(side="left")
        self.knopf(zeile, "GMX öffnen", lambda: webbrowser.open("https://www.gmx.net/")).pack(side="right")
        self.text(s, "Oben auf die Initialen klicken, dann:\n"
                     "•  E-Mail-Einstellungen > E-Mail empfangen > POP3/IMAP > einschalten\n"
                     "•  Account verwalten > Login & Sicherheit > App-Passwörter > anlegen und kopieren").grid(
            columnspan=3, sticky="w", pady=(self.p(4), self.p(14)))

        self.text(s, "2  Hier eintragen", 11, BLAU, True).grid(columnspan=3, sticky="w", pady=(0, self.p(4)))
        self.adresse, self.kennwort = tk.StringVar(value=alt.get("adresse", "")), tk.StringVar()
        self.uhrzeit = tk.StringVar(value=alt.get("uhrzeit", "12:00"))
        self.feld("GMX-Adresse", adresse := ttk.Entry(s, textvariable=self.adresse, font=(SCHRIFT, 10)))
        self.feld("App-Passwort", kennwort := ttk.Entry(s, textvariable=self.kennwort, show="•", font=(SCHRIFT, 10)),
                  self.knopf(s, "Einfügen", self.einfuegen))
        self.laufwerk = ttk.Combobox(s, state="readonly", font=(SCHRIFT, 10), width=38)
        self.laufwerk.set("Laufwerke werden gesucht …")
        self.laufwerk.bind("<<ComboboxSelected>>", lambda _: self.laufwerk.selection_clear())
        self.feld("Laufwerk", self.laufwerk, self.knopf(s, "Anderer Ordner …", self.ordner_waehlen))
        if alt:
            self.feld("Täglich um", ttk.Combobox(s, textvariable=self.uhrzeit, state="readonly", font=(SCHRIFT, 10),
                                                 values=sorted({f"{h:02d}:00" for h in range(24)} | {self.uhrzeit.get()})))
            self.text(s, "App-Passwort leer lassen, wenn es gleich bleibt.", 9, GRAU).grid(column=1, columnspan=2, sticky="w")

        self.meldung = self.text(s, "", farbe=ROT)
        self.meldung.grid(columnspan=3, sticky="w", pady=(self.p(8), self.p(4)))
        unten = tk.Frame(s, bg=WEISS)
        unten.grid(columnspan=3, sticky="ew")
        self.los = self.knopf(unten, "Einrichten und sichern", self.einrichten, gross=True)
        self.los.pack(side="left", fill="x", expand=True)
        self.zurueck = self.knopf(unten, "Zurück", self.uebersicht)
        if alt:
            self.zurueck.pack(side="right", padx=(self.p(10), 0))
        self.bind("<Return>", lambda _: self.los.invoke())
        self.zuerst = kennwort if alt else adresse
        self.zuerst.focus_set()

    def feld(self, name, eingabe, knopf=None):
        zeile = self.seite.grid_size()[1]
        self.text(self.seite, name).grid(row=zeile, column=0, sticky="w", padx=(0, self.p(10)), pady=self.p(3))
        eingabe.grid(row=zeile, column=1, sticky="ew", columnspan=1 if knopf else 2, pady=self.p(3))
        if knopf:
            knopf.grid(row=zeile, column=2, sticky="ew", padx=(self.p(6), 0))

    def einfuegen(self):
        with contextlib.suppress(tk.TclError):         # nichts oder ein Bild in der Zwischenablage
            self.kennwort.set(self.clipboard_get().strip())

    def laufwerke_suchen(self):
        """Alle paar Sekunden: Ein angestecktes Laufwerk erscheint von selbst in der Liste."""
        if time.time() < self.gesucht:
            return
        self.gesucht = float("inf")           # die nächste Suche beginnt erst, wenn diese fertig ist

        def suchen():
            liste = [g.laufwerk_ansehen(w) for w in g.laufwerksbuchstaben()]
            return liste, g.ziel_finden(self.einstellungen) if self.einstellungen else None

        def danach(ergebnis, _):
            self.gesucht = time.time() + SUCHE
            if ergebnis and self.seite_name == "formular":
                self.laufwerke_zeigen(*ergebnis)
        self.im_hintergrund(suchen, danach)

    def laufwerke_zeigen(self, liste, bisher):
        gewaehlt = self.auswahl.get(self.laufwerk.get())
        if gewaehlt == self.bisher:           # nicht selbst ausgewählt, folgt also dem Laufwerk
            gewaehlt = None
        self.bisher = bisher
        self.auswahl = {pfad: pfad for pfad in (bisher, self.eigener) if pfad}
        for l in sorted((l for l in liste if l.frei is not None), key=lambda l: l.system):
            ziel = str(Path(l.wurzel) / ORDNER)
            hinweis = "geht nicht, ist mit FAT32 formatiert" if l.fat else f"{l.frei / 1e9:.0f} GB frei"
            hinweis += ", Netzlaufwerk" if l.netz else ", nur auf diesem PC" if l.system else ""
            if ziel not in self.auswahl:
                self.auswahl[f"{l.wurzel[:2]} {l.name} ({hinweis})"] = ziel
        namen = list(self.auswahl)
        if list(self.laufwerk["values"]) != namen:
            self.laufwerk["values"] = namen
        # Vorausgewählt wird nur, wo die Sicherung nachweislich schon liegt. Sonst landen die Mails auf einem fremden Stick.
        ziele, wahl = list(self.auswahl.values()), gewaehlt or self.eigener or bisher
        self.laufwerk.set(namen[ziele.index(wahl)] if wahl in ziele else "Bitte auswählen")
        fehlt = f"Das Laufwerk mit {self.einstellungen['ziel']} ist nicht angeschlossen." if self.einstellungen else ""
        if self.meldung["text"] in ("", fehlt):
            self.melden("" if bisher else fehlt, GRAU)

    def ordner_waehlen(self):
        if self.beschaeftigt:
            return
        gewaehlt = filedialog.askdirectory(parent=self, title="Wohin sollen die Mails?", mustexist=True)
        if not gewaehlt:
            return

        self.los.configure(state="disabled")

        def pruefen():
            ziel = Path(gewaehlt)
            with contextlib.suppress(OSError):
                if any(ziel.iterdir()) and not g.Ablage(ziel, "").marke.exists():
                    ziel /= ORDNER
            return str(ziel)

        def danach(ziel, _):
            if self.seite_name == "formular":
                self.los.configure(state="normal")
                self.eigener = ziel
                self.auswahl[ziel] = ziel
                self.laufwerk["values"] = list(self.auswahl)
                self.laufwerk.set(ziel)
        self.im_hintergrund(pruefen, danach)

    def melden(self, text, farbe=ROT):
        self.meldung.configure(text=text, fg=farbe)

    def einrichten(self):
        if self.beschaeftigt:
            return
        ziel = self.auswahl.get(self.laufwerk.get())
        kennwort = self.kennwort.get()
        if not self.adresse.get().strip():
            return self.melden("Bitte die GMX-Adresse eintragen.")
        if not kennwort.strip() and not self.einstellungen:
            return self.melden("Bitte das App-Passwort von GMX eintragen.")
        if not ziel:
            return self.melden("Bitte ein Laufwerk auswählen.")
        for knopf in (self.los, self.zurueck):
            knopf.configure(state="disabled")
        self.melden("Einen Moment …", GRAU)
        self.beschaeftigt = True
        angaben = (self.adresse.get(), ziel, kennwort, self.uhrzeit.get(),
                   self.einstellungen["kennung"] if ziel == self.bisher else None)

        def arbeit():
            g.einrichten(*angaben, melden=lambda text: self.post.put(lambda: self.melden(f"{text} …", GRAU)))
            return g.einstellungen_laden()

        def danach(einstellungen, fehler):
            self.beschaeftigt = False
            if fehler:
                for knopf in (self.los, self.zurueck):
                    knopf.configure(state="normal")
                return self.melden(fehler)
            with contextlib.suppress(tk.TclError):       # das App-Passwort nicht in der Zwischenablage lassen
                if kennwort.strip() and self.clipboard_get().strip() == kennwort.strip():
                    self.clipboard_clear()
            self.einstellungen = einstellungen
            self.uebersicht()
            self.sichern()
        self.im_hintergrund(arbeit, danach)

    # ------------------------------------------------------------ Übersicht

    def uebersicht(self):
        self.neue_seite()
        self.seite_name = "uebersicht"
        self.unbind("<Return>")
        s = self.seite
        self.kopf = self.text(s, "", 18, fett=True)
        self.kopf.grid(columnspan=3, sticky="w")
        self.einzelheiten = self.text(s, "")
        self.einzelheiten.grid(columnspan=3, sticky="w", pady=(self.p(4), self.p(10)))
        self.balken = ttk.Progressbar(s, length=self.p(390), maximum=100)
        self.balken.grid(columnspan=3, sticky="ew", pady=(0, self.p(12)))
        unten = tk.Frame(s, bg=WEISS)
        unten.grid(columnspan=3, sticky="ew")
        self.los = self.knopf(unten, "Jetzt sichern", self.sichern, gross=True)
        self.aendern = self.knopf(unten, "Einstellungen", self.formular)
        self.ansehen = self.knopf(unten, "Ordner öffnen", self.ordner_oeffnen)
        self.ansehen.pack(side="right")
        self.gezeigt = None
        self.stand_zeigen()

    def stand_zeigen(self):
        stand = g.zustand_lesen()
        if stand is not None:
            self.stand = stand
        if self.gestartet:
            if self.stand and self.stand.get("beginn", 0) >= self.gestartet:
                self.gestartet = 0
            elif self.stand and self.stand.get("laeuft") and time.time() - self.stand.get("zeit", 0) < STILL_NACH:
                self.gestartet = 0                # es lief schon eine
            elif time.time() - self.gestartet > START_FRIST:
                self.startfehler("Windows hat die Sicherung nicht gestartet. Bitte den PC neu starten und es noch einmal "
                                 "versuchen.")
        if self.gestartet:
            bild = BLAU, "Sicherung startet", "Einen Moment …", None, True
        else:
            bild = lage(self.stand, self.einstellungen, g.letzter_erfolg(self.einstellungen["kennung"]))
        if bild == self.gezeigt:
            return
        vorher, self.gezeigt = self.gezeigt, bild
        farbe, kopf, text, anteil, laeuft = bild
        self.kopf.configure(text=kopf, fg=farbe)
        self.einzelheiten.configure(text=text)
        if laeuft:
            self.balken.grid()
        else:
            self.balken.grid_remove()
        self.balken.stop()
        if laeuft and anteil is None:
            self.balken.configure(mode="indeterminate")
            self.balken.start(20)
        else:
            self.balken.configure(mode="determinate", value=100 * (anteil or 0))
        if vorher is None or vorher[4] != laeuft:
            if laeuft:                      # dann gibt es nichts zu klicken
                self.los.pack_forget()
                self.aendern.pack_forget()
            else:
                self.los.pack(side="left")
                self.aendern.pack(side="right", padx=(self.p(6), 0), before=self.ansehen)

    def startfehler(self, text):
        self.gestartet = 0
        self.stand = {"kennung": self.einstellungen["kennung"], "fehler": text, "zeit": time.time()}
        with contextlib.suppress(OSError):
            (g.PROGRAMM / "zustand.json").unlink()        # sonst stünde gleich wieder der alte Stand da

    def sichern(self):
        self.gestartet = time.time()
        self.beschaeftigt = True
        self.stand_zeigen()

        def starten():
            g.aufgabe_pflegen(self.einstellungen["uhrzeit"])
            g.aufgabe_starten()

        def danach(_, fehler):
            self.beschaeftigt = False
            if fehler:
                self.startfehler(fehler)
        self.im_hintergrund(starten, danach)

    def ordner_oeffnen(self):
        def oeffnen():
            ziel = g.ziel_finden(self.einstellungen)
            if not ziel:
                raise g.ZielFehler(f"{self.einstellungen['ziel']} ist nicht da. Ist das Laufwerk angeschlossen?")
            os.startfile(ziel)

        def danach(_, fehler):
            if self.seite_name == "uebersicht":
                self.gezeigt = None                # den Text von vorher wieder zeigen
                self.stand_zeigen()
                if fehler:
                    self.einzelheiten.configure(text=fehler)
        self.im_hintergrund(oeffnen, danach)


def main():
    g.protokoll_oeffnen("fenster.log")
    if g.WINDOWS:
        with contextlib.suppress(AttributeError, OSError):
            ctypes.windll.shcore.SetProcessDpiAwareness(1)      # sonst ist die Schrift auf manchen Bildschirmen unscharf
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(TITEL)
    try:
        with g.sperre("fenster.lock", "Das Fenster ist schon offen."):
            Fenster().mainloop()
    except g.LaeuftSchon:
        fenster = ctypes.windll.user32.FindWindowW("TkTopLevel", TITEL)
        ctypes.windll.user32.ShowWindow(fenster, 9)             # 9 = wiederherstellen
        ctypes.windll.user32.SetForegroundWindow(fenster)
        if Path(__file__).resolve().parent == g.PROGRAMM.resolve():       # Setup-Fassung, das offene Fenster kann von der ZIP sein
            with contextlib.suppress(g.Abbruch):
                g.aufgabe_pflegen(g.einstellungen_laden()["uhrzeit"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
