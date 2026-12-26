"""Tests für das Fenster. Es wird wirklich geöffnet, aber nur kurz und unsichtbar."""

import json
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

import gmx_fenster as f
import gmx_sicherung as g
from test_gmx_sicherung import ADRESSE, KENNWORT, Sicherung as Grundlage

GB = 10**9


class Lage(unittest.TestCase):
    def test_alle_zustaende(self):
        jetzt, hier = time.time(), {"kennung": "k", "uhrzeit": "12:00"}
        fertig = {"kennung": "k", "laeuft": False, "zeit": jetzt, "gesamt": 12345, "neu": 7, "probleme": 0, "verloren": 0}
        laeuft = {"kennung": "k", "laeuft": True, "zeit": jetzt, "schritt": "Verbindung zu GMX"}
        for stand, farbe, kopf, stichwort in (
                (None, f.GRAU, "Noch nichts gesichert", "Jetzt sichern"),
                ({}, f.GRAU, "Noch nichts gesichert", ""),
                ({**fertig, "kennung": "altes Laufwerk"}, f.GRAU, "Noch nichts gesichert", ""),
                (laeuft, f.BLAU, "Sicherung läuft", "Verbindung"),
                ({**laeuft, "zeit": jetzt - 99}, f.ROT, "Sicherung unterbrochen", "PC aus"),
                (fertig, f.GRUEN, "Alles gesichert", "12.345 Mails liegen auf dem Laufwerk, 7 davon neu"),
                ({**fertig, "bericht": False}, f.GRUEN, "Alles gesichert", "Letzter-Lauf.txt ist nicht auf dem neuesten"),
                ({**fertig, "zeit": jetzt - 4 * 86400}, f.ROT, "Schon länger nicht gesichert", "von Hand"),
                ({**fertig, "fehler": "Das Laufwerk ist voll."}, f.ROT, "Sicherung hat nicht geklappt", "voll"),
                ({**fertig, "probleme": 2}, f.ROT, "Nicht alles gesichert", "2-mal"),
                ({**fertig, "verloren": 3}, f.ROT, "Dateien fehlen", "3 früher gesicherte"),
                ({**fertig, "fehler": "Kein Netz.", "verloren": 3}, f.ROT, "Sicherung hat nicht geklappt", "3 früher gesicherte"),
                ({**fertig, "probleme": 1, "verloren": 3}, f.ROT, "Nicht alles gesichert", "3 früher gesicherte")):
            with self.subTest(kopf):
                bild = f.lage(stand, hier, jetzt - 86400)
                self.assertEqual(bild[:2], (farbe, kopf))
                self.assertIn(stichwort, bild[2])
        bild = f.lage({**laeuft, "schritt": "Ordner 1 von 4: Gesendet", "nr": 50, "von": 200}, hier)
        self.assertEqual(bild[3:], (0.25, True))
        self.assertIn("50 von 200 neuen Mails", bild[2])


class Bedienung(Grundlage):
    """Klickt sich gegen den nachgebauten Server durch. Statt der Windows-Aufgabe läuft die Sicherung direkt."""

    def setUp(self):
        super().setUp()
        self.ziel.joinpath("_verwaltung", "sicherung.json").unlink()      # hier richtet das Fenster ein
        self.platten = {"E:\\": g._Laufwerk(str(self.ziel.parent), "Elements", "NTFS", 900 * GB)}
        self.platten["E:\\"].system = False
        for modul, name, wert in ((f, "TAKT", 20), (f, "SUCHE", 0.1), (g, "LAUFWERK_SUCHEN", 0)):
            p = mock.patch.object(modul, name, wert)
            p.start()
            self.addCleanup(p.stop)
        for name, wert in {"laufwerksbuchstaben": lambda: list(self.platten), "laufwerk_ansehen": lambda w: self.platten.get(w)
                           or g._Laufwerk(w, "", "NTFS", GB), "aufgabe_anlegen": lambda uhrzeit: None, "aufgabe_pflegen": lambda uhrzeit: None,
                           "aufgabe_starten": lambda: g.befehl_sichern(True), "kennwort_laden": lambda: KENNWORT}.items():
            p = mock.patch.object(g, name, wert)
            p.start()
            self.addCleanup(p.stop)

    def oeffnen(self):
        try:
            fenster = f.Fenster()
        except tk.TclError as fehler:
            self.skipTest(f"kein Bildschirm: {fehler}")
        fenster.withdraw()
        self.ablage = None                     # die echte Zwischenablage bleibt in Ruhe
        fenster.clipboard_get = self.einfuegen
        fenster.clipboard_clear = lambda: setattr(self, "ablage", None)
        self.addCleanup(fenster.destroy)
        return fenster

    def einfuegen(self):
        if self.ablage is None:
            raise tk.TclError("leer")
        return self.ablage

    def warten(self, fenster, bis, sekunden=20):
        ende = time.time() + sekunden
        while not bis():
            self.assertLess(time.time(), ende, "Fenster hängt")
            fenster.update()
            time.sleep(0.01)

    def test_einrichten_und_sichern(self):
        w = self.oeffnen()
        self.warten(w, lambda: w.laufwerk["values"])
        w.los.invoke()
        self.assertIn("GMX-Adresse", w.meldung["text"])
        w.adresse.set(ADRESSE)
        w.los.invoke()
        self.assertIn("App-Passwort", w.meldung["text"])
        w.kennwort.set("falsch")
        w.los.invoke()
        self.assertIn("Laufwerk auswählen", w.meldung["text"])         # nichts ist vorausgewählt
        w.laufwerk.current(0)
        w.los.invoke()
        self.assertEqual([str(k["state"]) for k in (w.los, w.zurueck)], ["disabled"] * 2)
        w.schliessen()
        self.assertTrue(w.winfo_exists())               # mitten im Einrichten geht das Fenster nicht zu
        self.warten(w, lambda: "abgelehnt" in w.meldung["text"])
        self.assertEqual(str(w.los["state"]), "normal")
        w.einfuegen()
        self.assertEqual(w.kennwort.get(), "falsch")
        self.ablage = KENNWORT + "\n"
        w.einfuegen()
        self.assertEqual(w.kennwort.get(), KENNWORT)
        w.los.invoke()
        self.warten(w, lambda: w.seite_name == "uebersicht" and w.kopf["text"] == "Alles gesichert")
        self.assertIn("5 Mails liegen auf dem Laufwerk, 5 davon neu", w.einzelheiten["text"])
        self.assertEqual(len(self.mails()), 5)
        self.assertIsNone(self.ablage)

        for datei in self.programm.iterdir():        # auch nicht im Protokoll des Fensters
            self.assertNotIn(KENNWORT.encode(), datei.read_bytes(), datei)

        w.aendern.invoke()                    # Einstellungen öffnen, nichts ändern, Passwort leer
        self.warten(w, lambda: w.laufwerk.get() == str(self.ziel))
        self.assertEqual((w.adresse.get(), w.kennwort.get()), (ADRESSE, ""))
        w.los.invoke()
        self.warten(w, lambda: w.seite_name == "uebersicht" and "0 davon neu" in w.einzelheiten["text"])
        self.warten(w, lambda: not w.beschaeftigt)

    def test_laufwerk_auswaehlen(self):
        self.platten.clear()
        w = self.oeffnen()
        self.warten(w, lambda: w.laufwerk.get() == "Bitte auswählen")
        for wurzel, name, system, frei, netz in (("F:\\", "Stick", "FAT32", 8, False), ("E:\\", "Elements", "exFAT", 900, False),
                                                 ("C:\\", "Windows", "NTFS", 100, False), ("Z:\\", "Firma", "NTFS", 80, True)):
            self.platten[wurzel] = g._Laufwerk(wurzel, name, system, frei * GB, netz)
        self.warten(w, lambda: len(w.laufwerk["values"]) == 4)
        self.assertEqual(sorted(w.laufwerk["values"]), [
            "C: Windows (100 GB frei, nur auf diesem PC)", "E: Elements (900 GB frei)",
            "F: Stick (geht nicht, ist mit FAT32 formatiert)", "Z: Firma (80 GB frei, Netzlaufwerk)"])
        self.assertEqual(w.laufwerk.get(), "Bitte auswählen")
        w.laufwerk.set("E: Elements (900 GB frei)")
        self.platten["G:\\"] = g._Laufwerk("G:\\", "Zweite", "NTFS", 500 * GB)
        self.warten(w, lambda: len(w.laufwerk["values"]) == 5)
        self.assertEqual(w.laufwerk.get(), "E: Elements (900 GB frei)")       # die Wahl bleibt
        voll = self.ziel.with_name("Voll")
        voll.mkdir()
        (voll / "x.txt").touch()
        with mock.patch.object(f.filedialog, "askdirectory", return_value=str(voll)):
            w.ordner_waehlen()
        self.warten(w, lambda: w.laufwerk.get() == str(voll / "GMX-Mails"))

    def eingerichtet(self):
        self.ziel.joinpath("_verwaltung", "sicherung.json").write_text(json.dumps(
            {"adresse": ADRESSE, "kennung": self.einstellungen["kennung"]}), "utf-8")
        (self.programm / "einstellungen.json").write_text(json.dumps({**self.einstellungen, "uhrzeit": "12:00"}), "utf-8")
        return self.oeffnen()

    def test_fremder_stick_unter_dem_alten_buchstaben(self):
        w = self.eingerichtet()
        self.ziel.rename(self.ziel.with_name("abgezogen"))
        w.aendern.invoke()
        self.warten(w, lambda: "nicht angeschlossen" in w.meldung["text"])
        self.assertEqual(w.laufwerk.get(), "Bitte auswählen")
        w.los.invoke()
        self.assertIn("Laufwerk auswählen", w.meldung["text"])
        self.assertFalse(self.ziel.exists())
        self.ziel.with_name("abgezogen").rename(self.ziel)            # richtiges Laufwerk wieder da: von selbst gewählt
        self.warten(w, lambda: w.laufwerk.get() == str(self.ziel))
        with mock.patch.object(g, "ziel_finden", lambda _: str(self.ziel.with_name("F"))):      # jetzt anderer Buchstabe
            self.warten(w, lambda: w.laufwerk.get() == str(self.ziel.with_name("F")))
        self.ziel.rename(self.ziel.with_name("abgezogen"))
        w.zurueck.invoke()
        w.los.invoke()
        self.warten(w, lambda: w.kopf["text"] == "Sicherung hat nicht geklappt")
        self.assertIn("nicht da", w.einzelheiten["text"])

    def test_aufgabe_startet_nicht(self):
        w = self.eingerichtet()
        self.assertEqual(w.kopf["text"], "Noch nichts gesichert")
        with mock.patch.object(g, "aufgabe_starten"), mock.patch.object(f, "START_FRIST", 0.1):
            w.los.invoke()
            self.assertEqual((w.kopf["text"], w.los.winfo_manager()), ("Sicherung startet", ""))
            self.warten(w, lambda: w.kopf["text"] == "Sicherung hat nicht geklappt")
        self.assertIn("nicht gestartet", w.einzelheiten["text"])
        with mock.patch.object(g, "aufgabe_starten", side_effect=g.Abbruch("Windows hat einen Schritt abgelehnt")):
            w.los.invoke()
            self.warten(w, lambda: "abgelehnt" in w.einzelheiten["text"])
        w.los.invoke()
        self.warten(w, lambda: w.kopf["text"] == "Alles gesichert")


# Die geerbten Tests laufen schon in test_gmx_sicherung.
for name in [n for n in dir(Grundlage) if n.startswith("test_")]:
    setattr(Bedienung, name, None)
del Grundlage

if __name__ == "__main__":
    unittest.main()
