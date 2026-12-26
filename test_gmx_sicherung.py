"""Tests gegen einen nachgebauten IMAP-Server mit Verschlüsselung. Start: python3 -m unittest -v

Der Server kennt nur lesende Befehle. Jeder andere Befehl lässt den Test scheitern.
"""

import base64
import csv
import io
import json
import os
import re
import shutil
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import gmx_sicherung as g

ADRESSE, KENNWORT = "test@gmx.example", 'geheim"\\1'


def mail(betreff="Hallo", von="Erika Muster <erika@example.org>", datum="Tue, 03 Mar 2026 10:15:00 +0100", text="Text\r\n"):
    return (f"From: {von}\r\nTo: {ADRESSE}\r\nSubject: {betreff}\r\nDate: {datum}\r\n\r\n{text}").encode("utf-8")


MIT_ANHANG = (b"From: =?utf-8?q?J=C3=BCrgen_M=C3=BCller?= <j@example.org>\r\nTo: x@example.org\r\n"
              b"Subject: =?utf-8?b?" + base64.b64encode("Rechnung Nr. 5/2026: Tür".encode()) + b"?=\r\n"
              b"Date: Mon, 02 Mar 2026 08:00:00 +0100\r\nMIME-Version: 1.0\r\n"
              b"Content-Type: multipart/mixed; boundary=G\r\n\r\n--G\r\nContent-Type: text/plain\r\n\r\nAnbei\r\n"
              b"--G\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=\"Rechnung.pdf\"\r\n"
              b"Content-Transfer-Encoding: base64\r\n\r\n" + base64.b64encode(bytes(range(256))) + b"\r\n--G--\r\n")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, kontext, port=0):
        self.kontext = kontext
        self.ordner = {}            # Name -> {"gueltig": int, "mails": {uid: bytes}}
        self.nicht_waehlbar = {"Archiv"}
        self.kennwort = KENNWORT
        self.befehle = []
        self.abriss_bei = {}        # UID -> wie oft die Verbindung mitten in der Mail abreißt
        self.verweigert = set()     # UIDs, die der Server mit NO beantwortet
        self.verschwunden = set()   # UIDs, die zwischen Liste und Abruf gelöscht wurden
        self.nach_abriss = lambda: None
        self.gekuerzt = {}          # UID -> so viele Bytes liefert der Server nur, ohne es zu sagen
        super().__init__(("127.0.0.1", port), Sitzung)
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()

    def handle_error(self, *_):
        pass


class Sitzung(socketserver.StreamRequestHandler):
    def setup(self):
        self.request = self.server.kontext.wrap_socket(self.request, server_side=True)
        super().setup()

    def sende(self, *zeilen):
        for z in zeilen:
            self.wfile.write((z if isinstance(z, bytes) else z.encode()) + b"\r\n")

    def handle(self):
        s, gewaehlt, angemeldet = self.server, None, False
        self.sende("* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] bereit")
        while zeile := self.rfile.readline().decode().rstrip("\r\n"):
            marke, _, rest = zeile.partition(" ")
            befehl = rest.split(" ")[0].upper()
            s.befehle.append("LOGIN" if befehl == "LOGIN" else rest)
            if befehl == "CAPABILITY":
                self.sende("* CAPABILITY IMAP4rev1 AUTH=PLAIN", f"{marke} OK fertig")
            elif befehl == "LOGIN":
                geschuetzt = s.kennwort.replace("\\", "\\\\").replace('"', '\\"')
                angemeldet = rest in (f'LOGIN {ADRESSE} "{geschuetzt}"', f'LOGIN "{ADRESSE}" "{geschuetzt}"')
                self.sende(f"{marke} OK fertig" if angemeldet else f"{marke} NO [AUTHENTICATIONFAILED] authentication failed")
            elif befehl == "LOGOUT":
                self.sende("* BYE", f"{marke} OK fertig")
                return
            elif not angemeldet:
                self.sende(f"{marke} BAD nicht angemeldet")
            elif befehl == "LIST":
                for name in (*s.nicht_waehlbar, *s.ordner):
                    merkmal = "\\Noselect \\HasChildren" if name in s.nicht_waehlbar else "\\HasNoChildren"
                    if name.startswith("Lit"):      # manche Server schicken den Namen als Literal
                        self.sende(f'* LIST ({merkmal}) "/" {{{len(name)}}}', name)
                    else:
                        self.sende(f'* LIST ({merkmal}) "/" "{name}"')
                self.sende(f"{marke} OK fertig")
            elif befehl == "EXAMINE":
                gewaehlt = s.ordner.get(rest[len("EXAMINE "):].strip('"'))
                if gewaehlt is None:
                    self.sende(f"{marke} NO gibt es nicht")
                else:
                    self.sende(f"* {len(gewaehlt['mails'])} EXISTS", "* 0 RECENT",
                               f"* OK [UIDVALIDITY {gewaehlt['gueltig']}] ok", f"{marke} OK [READ-ONLY] fertig")
            elif rest == "UID FETCH 1:* (UID RFC822.SIZE)":
                for nr, (uid, inhalt) in enumerate(gewaehlt["mails"].items(), 1):
                    self.sende(f"* {nr} FETCH (UID {uid} RFC822.SIZE {len(inhalt)})")
                self.sende(f"{marke} OK fertig")
            elif treffer := re.fullmatch(r"UID FETCH (\d+) \(UID INTERNALDATE BODY\.PEEK\[\]\)", rest):
                uid = int(treffer.group(1))
                inhalt = gewaehlt["mails"].get(uid)
                if uid in s.verweigert:
                    self.sende(f"{marke} NO geht nicht")
                    continue
                if inhalt is None or uid in s.verschwunden:
                    gewaehlt["mails"].pop(uid, None)
                    self.sende(f"{marke} OK fertig")
                    continue
                inhalt = inhalt[:s.gekuerzt.get(uid)]
                kopf = f"* 1 FETCH (UID {uid} INTERNALDATE \"05-Jan-2024 09:30:00 +0100\" BODY[] {{{len(inhalt)}}}"
                hinten = ")"
                if uid % 2:                         # Reihenfolge der Angaben ist dem Server freigestellt
                    kopf = f"* 1 FETCH (BODY[] {{{len(inhalt)}}}"
                    hinten = f" UID {uid} INTERNALDATE \"05-Jan-2024 09:30:00 +0100\" FLAGS ())"
                if s.abriss_bei.get(uid, 0) > 0:
                    s.abriss_bei[uid] -= 1
                    self.wfile.write(kopf.encode() + b"\r\n" + inhalt[:len(inhalt) // 2])
                    s.nach_abriss()
                    return
                self.sende("* 7 FETCH (UID 999999 FLAGS (\\Seen))", kopf)      # ungefragte Meldung davor
                self.wfile.write(inhalt)
                self.sende(hinten, f"{marke} OK fertig")
            elif treffer := re.fullmatch(r"UID SEARCH UID (\d+)", rest):
                uid = int(treffer.group(1))
                da = uid in gewaehlt["mails"]
                self.sende(f"* SEARCH{f' {uid}' if da else ''}", f"{marke} OK fertig")
            else:
                self.sende(f"{marke} BAD unbekannt")


class Sicherung(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.zert = Path(tempfile.mkdtemp())
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "keyUsage=critical,digitalSignature,keyCertSign",
                        "-keyout", cls.zert / "k.pem", "-out", cls.zert / "z.pem"], check=True, capture_output=True)
        cls.addClassCleanup(shutil.rmtree, cls.zert)

    def setUp(self):
        ordner = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, ordner)
        self.ziel, self.programm = ordner / "Laufwerk" / "GMX-Mails", ordner / "Programm"
        self.programm.mkdir()
        kontext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        kontext.load_cert_chain(self.zert / "z.pem", self.zert / "k.pem")
        self.server = Server(kontext)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.server.ordner = {
            "INBOX": {"gueltig": 7, "mails": {1: mail(), 2: MIT_ANHANG, 5: mail("Dritte")}},
            "Entw&APw-rfe": {"gueltig": 8, "mails": {1: mail("Entwurf")}},
            "Leer": {"gueltig": 9, "mails": {}},
            "Kunden/M&APw-ller &- Co": {"gueltig": 10, "mails": {3: mail("Angebot")}},
        }
        for name, wert in {"SERVER": "127.0.0.1", "PORT": self.server.server_address[1], "PROGRAMM": self.programm,
                           "WARTEZEITEN": (0, 0), "RESERVE": 0,
                           "tls_kontext": lambda: ssl.create_default_context(cafile=self.zert / "z.pem")}.items():
            p = mock.patch.object(g, name, wert)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.protokoll_schliessen)
        self.protokoll_schliessen()
        g.log.propagate = False
        self.einstellungen = {"adresse": ADRESSE, "ziel": str(self.ziel), "kennung": g.ziel_anlegen(self.ziel, ADRESSE)}

    @staticmethod
    def protokoll_schliessen():
        while g.log.handlers:                # offene Dateien lassen sich unter Windows nicht löschen
            g.log.handlers[0].close()
            g.log.removeHandler(g.log.handlers[0])

    def tearDown(self):
        for befehl in self.server.befehle:
            self.assertRegex(befehl, r"^(CAPABILITY|LOGIN|LOGOUT|LIST|EXAMINE|UID FETCH .*(SIZE\)|PEEK\[\]\))|UID SEARCH)")

    def lauf(self):
        return g.sichern(self.einstellungen, KENNWORT)

    def mails(self):
        return sorted(p.relative_to(self.ziel).as_posix() for p in self.ziel.rglob("*.eml"))

    def abrufe(self):
        return sum("BODY.PEEK" in b for b in self.server.befehle)

    def bericht(self):
        return (self.ziel / "Letzter-Lauf.txt").read_text("utf-8-sig")

    def test_alles_bytegenau_und_beim_zweiten_mal_nichts(self):
        self.assertTrue(self.lauf())
        self.assertEqual(self.mails(), [
            "Mails/Entwürfe/2026/2026-03-03_1015_Erika Muster_Entwurf_1.eml",
            "Mails/Kunden/Müller & Co/2026/2026-03-03_1015_Erika Muster_Angebot_3.eml",
            "Mails/Posteingang/2026/2026-03-02_0800_Jürgen Müller_Rechnung Nr. 5 2026 Tür_2.eml",
            "Mails/Posteingang/2026/2026-03-03_1015_Erika Muster_Dritte_5.eml",
            "Mails/Posteingang/2026/2026-03-03_1015_Erika Muster_Hallo_1.eml"])
        self.assertEqual((self.ziel / self.mails()[2]).read_bytes(), MIT_ANHANG)
        self.assertIn("Ergebnis: vollständig", self.bericht())
        self.assertIn("Posteingang: 3 bei GMX, 3 gesichert", self.bericht())
        with open(self.ziel / "Uebersicht.csv", encoding="utf-8-sig", newline="") as datei:
            zeilen = list(csv.reader(datei, delimiter=";"))
        self.assertEqual(len(zeilen), 6)
        self.assertEqual(zeilen[-1][3:5], ["Rechnung Nr. 5/2026: Tür", "Rechnung.pdf"])
        vorher = self.abrufe()
        self.assertTrue(self.lauf())
        self.assertEqual(self.abrufe(), vorher)

    def test_neue_kommen_dazu_geloeschte_bleiben(self):
        self.lauf()
        self.server.ordner["INBOX"]["mails"] = {9: mail("Neu")}
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 6)

    def test_abriss_mitten_in_der_mail(self):
        self.server.abriss_bei = {2: 2}
        self.assertTrue(self.lauf())
        self.assertEqual((self.ziel / self.mails()[2]).read_bytes(), MIT_ANHANG)

    def test_eine_mail_reisst_immer_ab_der_rest_kommt(self):
        self.server.abriss_bei = {2: 99}
        self.assertFalse(self.lauf())
        self.assertEqual(len(self.mails()), 4)
        self.assertIn("UNVOLLSTÄNDIG", self.bericht())
        self.server.abriss_bei = {}
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 5)

    def test_dauernde_abrisse_brechen_ab(self):
        self.server.ordner["INBOX"]["mails"] = {n: mail(str(n)) for n in range(1, 21)}
        self.server.abriss_bei = dict.fromkeys(range(1, 21), 99)
        with self.assertRaises(g.Abbruch):
            self.lauf()
        self.assertLessEqual(self.server.befehle.count("LOGIN"), 10)
        self.assertIn("ABGEBROCHEN", self.bericht())

    def test_verweigerte_und_verschwundene_mail(self):
        self.server.verweigert, self.server.verschwunden = {2}, {5}
        self.assertFalse(self.lauf())
        self.assertIn("Posteingang, Mail Nr. 2: GMX liefert die Mail nicht", self.bericht())
        self.assertIn("Posteingang: 2 bei GMX, 1 gesichert", self.bericht())

    def test_falsches_kennwort_nur_ein_versuch(self):
        self.server.kennwort = "anders"
        with self.assertRaises(g.AnmeldeFehler):
            self.lauf()
        self.assertEqual(self.server.befehle.count("LOGIN"), 1)

    def test_falsches_zertifikat(self):
        with mock.patch.object(g, "tls_kontext", ssl.create_default_context), self.assertRaisesRegex(g.Abbruch, "Verschlüsselung"):
            self.lauf()
        self.assertNotIn("LOGIN", self.server.befehle)

    def test_neu_nummerierter_ordner_gibt_keine_doppelten(self):
        self.lauf()
        alt = self.server.ordner["INBOX"]
        self.server.ordner["INBOX"] = {"gueltig": 70, "mails": {u + 100: m for u, m in alt["mails"].items()}}
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 5)

    def test_fehlende_und_beschaedigte_datei_wird_ersetzt(self):
        self.lauf()
        pfade = [self.ziel / p for p in self.mails()]
        pfade[2].unlink()
        pfade[3].write_bytes(b"")
        self.assertTrue(self.lauf())
        self.assertEqual(pfade[2].read_bytes(), MIT_ANHANG)
        self.assertIn(mail("Dritte"), [p.read_bytes() for p in self.ziel.rglob("*.eml")])

    def test_stand_nach_stromausfall(self):
        self.lauf()
        stand = self.ziel / "_verwaltung" / "stand.jsonl"
        stand.write_bytes(stand.read_bytes()[:-40])
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 5)
        vorher = self.abrufe()
        self.assertTrue(self.lauf())
        self.assertEqual(self.abrufe(), vorher)

    def test_laufwerk_fehlt_oder_ist_ein_anderes(self):
        self.ziel.rename(self.ziel.with_name("weg"))
        with self.assertRaises(g.ZielFehler):
            self.lauf()
        self.assertFalse(self.ziel.exists())
        g.ziel_anlegen(self.ziel, "andere@gmx.example")
        with self.assertRaises(g.ZielFehler):
            self.lauf()
        self.assertEqual(self.server.befehle, [])

    def test_laufwerk_verschwindet_waehrend_des_laufs(self):
        echt = os.replace

        def weg(von, nach):
            self.ziel.rename(self.ziel.with_name("weg"))
            echt(von, nach)
        with mock.patch.object(os, "replace", weg), self.assertRaises(g.ZielFehler):
            self.lauf()
        self.assertFalse(self.ziel.exists())

    def test_zu_wenig_platz(self):
        with mock.patch.object(g, "RESERVE", 10**18), self.assertRaisesRegex(g.ZielFehler, "Laufwerk ist voll"):
            self.lauf()
        self.assertEqual(self.mails(), [])
        self.assertIn("ABGEBROCHEN", self.bericht())

    def test_boesartige_und_kaputte_mails(self):
        boese = {
            2: mail("../../../../Windows/System32/x"), 4: mail("=HYPERLINK(\"http://x\")", von="=1+1"),
            6: mail("CON", von="NUL <a@b>"), 8: mail("a" * 500 + "." * 50), 10: mail("😀" * 200, von="😀" * 100),
            12: mail("Datum", datum="Fri, 99 Foo 2099 99:99:99"), 14: mail("Zukunft", datum="Fri, 01 Jan 2060 00:00:00 +0000"),
            16: b"", 18: b"\xff\xfe\x00\x01" * 50, 20: b"Subject: =?utf-8?b?w4?=\r\nFrom: \"\r\nDate: \r\n\r\n",
            22: b"Content-Type: multipart/mixed; boundary=\r\nSubject: \xfc\xe4\r\n\r\n--", 24: mail("\u202egpj.exe\u200b"),
            28: b"Subject: Grenze\r\nContent-Type: multipart/mixed; boundary*=idna'en'xyz\r\n\r\nx",
            30: b"Content-Type: message/rfc822\r\n\r\n" * 1500,
            26: b"From: a@b\r\nContent-Type: ;;;=\r\nContent-Disposition: attachment; filename*=x''%ff\r\nTo: <<>>,;:@\r\n\r\nx",
        }
        self.server.ordner = {"INBOX": {"gueltig": 1, "mails": boese}, "../..": {"gueltig": 2, "mails": {2: mail()}},
                              "CON": {"gueltig": 3, "mails": {2: mail()}}, "Literal &AOQ-": {"gueltig": 4, "mails": {2: mail()}}}
        self.assertTrue(self.lauf(), self.bericht())
        dateien = self.mails()
        self.assertEqual(len(dateien), len(boese) + 3)
        for d in dateien:
            for teil in d.split("/"):
                self.assertLessEqual(len(teil.encode()), 143, teil)      # Grenze verschlüsselter Synology-Ordner
                self.assertNotRegex(teil, r'[<>:"\\|?*\x00-\x1f\u200b\u202e]|[ .]$|^(CON|NUL)(\.|$)')
        self.assertEqual({(self.ziel / d).read_bytes() for d in dateien}, {*boese.values(), mail()})
        self.assertIn("Mails/Literal ä/2026/2026-03-03_1015_Erika Muster_Hallo_2.eml", dateien)
        self.assertEqual(sum("/2024/2024-01-05_0930" in d for d in dateien), 9)    # Eingangsdatum statt Unsinn
        with open(self.ziel / "Uebersicht.csv", encoding="utf-8-sig", newline="") as datei:
            for zeile in csv.reader(datei, delimiter=";"):
                for zelle in zeile[1:5]:
                    self.assertNotRegex(zelle, r"^\s*[=+@-]")

    def test_ordner_nach_abriss_neu_nummeriert(self):
        self.server.abriss_bei = {2: 1}

        def neu_nummerieren():
            self.server.ordner["INBOX"] = {"gueltig": 70, "mails": {n: mail(f"Neu {n}") for n in range(1, 7)}}
        self.server.nach_abriss = neu_nummerieren
        self.assertTrue(self.lauf())        # der zweite Durchgang holt die neuen Nummern
        self.assertEqual(len(self.mails()), 1 + 6 + 2)
        stand = [json.loads(z) for z in (self.ziel / "_verwaltung" / "stand.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual([(e["gueltig"], e["uid"]) for e in stand if e["ordner"] == "INBOX"], [(7, 1)] + [(70, n) for n in range(1, 7)])

    def test_ordner_geht_nach_abriss_nicht_auf(self):
        self.server.abriss_bei = {1: 1}
        self.server.nach_abriss = lambda: self.server.ordner.update(INBOX=None)
        self.assertFalse(self.lauf())
        self.assertIn("Posteingang: NICHT GESICHERT", self.bericht())
        self.assertEqual(len(self.mails()), 2)

    def test_unmoegliches_eingangsdatum(self):
        with mock.patch.object(g.imaplib, "Internaldate2tuple", side_effect=OSError(22, "Invalid argument")):
            self.assertTrue(self.lauf())
        self.assertEqual(self.server.befehle.count("LOGIN"), 1)

    def test_neu_nummeriert_braucht_keinen_platz(self):
        self.lauf()
        self.server.ordner["INBOX"]["gueltig"] = 70
        with mock.patch.object(g, "RESERVE", 10**18):
            self.assertTrue(self.lauf())

    def test_schreibschutz_laedt_nichts_herunter(self):
        verwaltung = self.ziel / "_verwaltung"
        if g.WINDOWS:
            subprocess.run(["icacls", verwaltung, "/deny", "*S-1-1-0:(W)"], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["icacls", verwaltung, "/remove:d", "*S-1-1-0"], capture_output=True)
        else:
            verwaltung.chmod(0o555)
            self.addCleanup(verwaltung.chmod, 0o755)
        with self.assertRaisesRegex(g.ZielFehler, "nicht geschrieben"):
            self.lauf()
        self.assertEqual(self.server.befehle, [])

    def test_virenscanner_loescht_datei(self):
        echt = os.replace

        def loeschen(von, nach):
            echt(von, nach)
            if "Hallo" in str(nach):
                os.unlink(nach)
        with mock.patch.object(os, "replace", loeschen):
            self.assertFalse(self.lauf())
        self.assertIn("Posteingang: 3 bei GMX, 2 gesichert", self.bericht())
        self.assertIn("1 Mails fehlen auf dem Laufwerk", self.bericht())

    def test_bei_gmx_und_auf_dem_laufwerk_geloescht(self):
        self.lauf()
        (self.ziel / self.mails()[0]).unlink()
        self.server.ordner["Entw&APw-rfe"]["mails"].clear()
        self.assertTrue(self.lauf())
        self.assertIn("vollständig, ABER 1 früher gesicherte Mails fehlen", self.bericht())
        self.assertIn("Insgesamt auf dem Laufwerk: 4\n", self.bericht())

    def test_fehlendes_wurzelzertifikat_wird_einmal_nachgeladen(self):
        richtig, kontexte = g.tls_kontext, [ssl.create_default_context]
        with mock.patch.object(g, "WINDOWS", True), \
                mock.patch.object(g, "tls_kontext", lambda: (kontexte.pop() if kontexte else richtig)()), \
                mock.patch.object(g, "wurzelzertifikat_holen") as holen:
            postfach = g.Postfach(ADRESSE, KENNWORT)
            postfach.verbinden()
            postfach.trennen()
        holen.assert_called_once()

    def test_mail_wird_waehrend_des_laufs_verschoben(self):
        for wann in ("ordner_oeffnen", "mail_holen"):
            with self.subTest(wann):
                eingang, alt = {}, {1: mail(wann)}
                self.server.ordner = {"INBOX": {"gueltig": 20, "mails": eingang}, wann: {"gueltig": 21, "mails": alt}}
                echt = getattr(g.Postfach, wann)

                def verschieben(postfach, was):
                    if was in (wann, 1) and alt:
                        eingang[len(self.mails()) + 50] = alt.pop(1)
                    return echt(postfach, was)
                with mock.patch.object(g.Postfach, wann, verschieben):
                    self.assertTrue(self.lauf(), self.bericht())
                self.assertIn(mail(wann), [p.read_bytes() for p in self.ziel.rglob("*.eml")])

    def test_postfach_kommt_nicht_zur_ruhe(self):
        echt, zaehler = g.Postfach.ordnerliste, iter(range(100, 200))

        def neue_mail(postfach):
            self.server.ordner["INBOX"]["mails"][next(zaehler)] = mail("Neu")
            return echt(postfach)
        with mock.patch.object(g.Postfach, "ordnerliste", neue_mail):
            self.assertFalse(self.lauf())
        self.assertIn("die ganze Zeit etwas geändert", self.bericht())

    def test_beschaedigte_datei_gleicher_groesse(self):
        self.lauf()
        pfad = self.ziel / self.mails()[2]
        pfad.write_bytes(MIT_ANHANG.replace(b"AAECAwQF", b"BAECAwQF"))
        (self.ziel / "_verwaltung" / "geprueft").unlink()
        with mock.patch.object(g, "PRUEFTAGE", 1):
            self.assertTrue(self.lauf())
        self.assertEqual(pfad.read_bytes(), MIT_ANHANG)
        self.assertTrue(pfad.with_suffix(".defekt").exists())

    def test_beschaedigte_datei_ist_gesperrt(self):
        self.lauf()
        pfad = self.ziel / self.mails()[2]
        pfad.write_bytes(MIT_ANHANG.replace(b"AAECAwQF", b"BAECAwQF"))
        echt = os.replace

        def gesperrt(von, nach):
            if str(nach).endswith(".defekt"):
                raise PermissionError(13, "belegt")
            echt(von, nach)
        (self.ziel / "_verwaltung" / "geprueft").unlink()
        with mock.patch.object(g, "PRUEFTAGE", 1), mock.patch.object(g.os, "replace", gesperrt):
            self.assertTrue(self.lauf())
        self.assertEqual([p.read_bytes() for p in self.ziel.rglob("*Tür*")].count(MIT_ANHANG), 1)

    def test_beschaedigt_gesperrt_und_bei_gmx_geloescht(self):
        """Der Schaden darf beim nächsten Lauf nicht vergessen sein."""
        self.lauf()
        pfad = self.ziel / self.mails()[2]
        pfad.write_bytes(bytes(len(MIT_ANHANG)))
        del self.server.ordner["INBOX"]["mails"][2]
        echt = os.replace

        def gesperrt(von, nach):
            if str(nach).endswith(".defekt"):
                raise PermissionError(13, "belegt")
            echt(von, nach)
        (self.ziel / "_verwaltung" / "geprueft").unlink()
        with mock.patch.object(g, "PRUEFTAGE", 1), mock.patch.object(g.os, "replace", gesperrt):
            for _ in range(2):
                self.lauf()
                self.assertEqual(g.zustand["verloren"], 1)
        with mock.patch.object(g, "PRUEFTAGE", 1):
            self.lauf()
        self.assertEqual(g.zustand["verloren"], 1)
        self.assertFalse(pfad.exists())

    def test_versaeumte_prueftage_werden_nachgeholt(self):
        self.lauf()
        (self.ziel / "_verwaltung" / "geprueft").write_text(str(g.dt.date.today().toordinal() - 40))
        gelesen = []
        echt = g.Ablage._heil
        with mock.patch.object(g.Ablage, "_heil", lambda a, e: gelesen.append(e["datei"]) or echt(a, e)):
            self.assertTrue(self.lauf())
            self.assertEqual(len(gelesen), 5)
            self.assertTrue(self.lauf())          # am selben Tag nicht noch einmal
        self.assertEqual(len(gelesen), 5)

    def test_nicht_lesbare_datei_ist_ein_fehler(self):
        self.lauf()
        (self.ziel / "_verwaltung" / "geprueft").unlink()
        with mock.patch.object(g, "PRUEFTAGE", 1), mock.patch.object(g.Ablage, "_heil", side_effect=OSError(5, "E/A-Fehler")):
            self.assertFalse(self.lauf())
        self.assertIn("5 gesicherte Dateien ließen sich nicht nachlesen", self.bericht())

    def test_mailordner_heisst_wie_eine_restdatei(self):
        self.server.ordner["Kunde.eml.teil"] = self.server.ordner["Archiv.eml"] = {"gueltig": 5, "mails": {1: mail("Teil")}}
        self.assertTrue(self.lauf())
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 5 + 2 + 1)      # der Ordner Archiv.eml zählt in mails() mit

    def test_neu_nummeriert_mit_beschaedigter_datei(self):
        self.lauf()
        pfad = self.ziel / self.mails()[2]
        pfad.write_bytes(MIT_ANHANG.replace(b"AAECAwQF", b"BAECAwQF"))
        self.server.ordner["INBOX"]["gueltig"] = 70
        self.assertTrue(self.lauf())
        self.assertIn(MIT_ANHANG, [p.read_bytes() for p in self.ziel.rglob("*Tür*.eml")])

    def test_beschaedigter_stand_wird_uebergangen(self):
        self.lauf()
        stand = self.ziel / "_verwaltung" / "stand.jsonl"
        stand.write_text(stand.read_text("utf-8").replace('"sha256": "', '"sha256": "zz'), "utf-8")
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 5)

    def test_beschaedigter_stand_und_bei_gmx_geloescht(self):
        """Mails, die im Stand fehlen, werden vom Laufwerk nachgetragen und weiter überwacht."""
        self.lauf()
        stand = self.ziel / "_verwaltung" / "stand.jsonl"
        stand.write_bytes(stand.read_bytes()[:-40])                  # die letzte Zeile gehört zu „Angebot“
        self.server.ordner["Kunden/M&APw-ller &- Co"]["mails"].clear()
        for _ in range(2):
            self.assertTrue(self.lauf())
            self.assertEqual((g.zustand["gesamt"], g.zustand["verloren"], len(self.mails())), (5, 0, 5))
        self.assertIn("Angebot", (self.ziel / "Uebersicht.csv").read_text("utf-8-sig"))
        next(self.ziel.rglob("*Angebot*.eml")).unlink()
        self.lauf()
        self.assertEqual(g.zustand["verloren"], 1)
        stand.unlink()                                                 # der ganze Stand ist weg
        self.assertTrue(self.lauf())
        self.assertEqual((g.zustand["gesamt"], len(self.mails())), (4, 4))

    def test_verschobene_mail_ist_nicht_verloren(self):
        self.lauf()
        self.server.ordner["Leer"]["mails"][1] = self.server.ordner["INBOX"]["mails"].pop(5)
        self.lauf()
        next((self.ziel / "Mails" / "Posteingang").rglob("*Dritte*.eml")).unlink()
        self.assertTrue(self.lauf())
        self.assertEqual(g.zustand["verloren"], 0)
        self.server.ordner["Leer"]["mails"].clear()
        rest = next((self.ziel / "Mails" / "Leer").rglob("*.eml"))
        rest.write_bytes(bytes(rest.stat().st_size))                   # auch die zweite Kopie taugt nichts
        self.lauf()
        self.assertEqual(g.zustand["verloren"], 1)

    def test_nach_version_1_0_wird_einmal_alles_nachgelesen(self):
        self.lauf()
        (self.ziel / "_verwaltung" / "geprueft").rename(self.ziel / "_verwaltung" / "nachgelesen")
        pfad = self.ziel / self.mails()[2]
        pfad.write_bytes(bytes(len(MIT_ANHANG)))
        self.assertTrue(self.lauf())
        self.assertEqual(pfad.read_bytes(), MIT_ANHANG)

    def test_abgeschnittene_mail(self):
        self.server.gekuerzt = {2: len(MIT_ANHANG) // 2}
        for erwartet in (False, False, True):         # kommt sie dreimal gleich an, gibt es sie wohl nur so
            vorher = len(self.mails()), self.abrufe()
            self.assertEqual(self.lauf(), erwartet, self.bericht())
            self.assertEqual("Ihr fehlt das Ende" in self.bericht(), not erwartet)
        self.assertEqual(vorher[0], 5)
        self.assertEqual(self.abrufe(), vorher[1] + 2)
        self.lauf()
        self.assertEqual(self.abrufe(), vorher[1] + 2)

    def test_abgeschnittene_mail_kommt_spaeter_ganz(self):
        self.server.gekuerzt = {2: len(MIT_ANHANG) // 2}
        self.assertFalse(self.lauf())
        self.server.gekuerzt = {}
        self.assertTrue(self.lauf(), self.bericht())
        self.assertIn(MIT_ANHANG, [p.read_bytes() for p in self.ziel.rglob("*.eml")])
        self.assertEqual((len(self.mails()), g.zustand["verloren"]), (5, 0))

    def test_nicht_geholt_und_dann_geloescht(self):
        self.server.verweigert = {5}
        echt = g.Postfach.ordnerliste

        def liste(postfach):
            if self.abrufe():
                self.server.ordner["INBOX"]["mails"].pop(5, None)
                self.server.ordner["INBOX"]["mails"][9] = mail("Neu")
            return echt(postfach)
        self.server.verschwunden = {2}                                   # sorgt für einen zweiten Durchgang
        with mock.patch.object(g.Postfach, "ordnerliste", liste):
            self.assertFalse(self.lauf())
        self.assertIn("Mail Nr. 5: GMX liefert die Mail nicht (geht nicht). Jetzt ist sie bei GMX nicht mehr", self.bericht())
        self.assertIn("1-mal war eine Mail schon gelöscht oder verschoben", self.bericht())

    def test_neu_nummeriert_mit_zwei_gleichen_mails(self):
        self.server.ordner["INBOX"]["mails"][6] = mail()
        self.lauf()
        alt = self.server.ordner["INBOX"]["mails"]
        self.server.ordner["INBOX"] = {"gueltig": 70, "mails": {u + 100: m for u, m in alt.items()}}
        self.assertTrue(self.lauf())
        self.assertEqual((len(self.mails()), g.zustand["gesamt"], g.zustand["neu"]), (6, 6, 0))
        stand = [json.loads(z) for z in (self.ziel / "_verwaltung" / "stand.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual(len({e["datei"] for e in stand if e["gueltig"] == 70}), 4)

    def test_zwei_gleiche_mails_und_eine_hat_ihre_alte_nummer(self):
        self.server.ordner["INBOX"] = {"gueltig": 7, "mails": {2: mail()}}
        self.lauf()
        self.server.ordner["INBOX"] = {"gueltig": 70, "mails": {1: mail(), 2: mail()}}
        self.assertTrue(self.lauf())
        self.assertEqual(sum(p.read_bytes() == mail() for p in self.ziel.rglob("*.eml")), 2)

    def test_kurze_mail_war_doch_vollstaendig(self):
        kurz = MIT_ANHANG[:len(MIT_ANHANG) // 2]
        self.server.gekuerzt = {2: len(kurz)}
        self.assertFalse(self.lauf())
        self.server.gekuerzt = {}
        self.server.ordner["INBOX"] = {"gueltig": 70, "mails": {2: kurz}}
        self.assertTrue(self.lauf(), self.bericht())

    def test_ordnerliste_reisst_ab(self):
        self.lauf()
        with mock.patch.object(g.imaplib.IMAP4_SSL, "list", side_effect=OSError("weg")), \
                self.assertRaisesRegex(g.Abbruch, "Liste der Ordner"):
            self.lauf()
        self.assertIn("ABGEBROCHEN", self.bericht())

    def test_gmx_nimmt_gerade_keine_anmeldung_an(self):
        echt = Sitzung.sende
        with mock.patch.object(Sitzung, "sende", lambda sitzung, *z: echt(sitzung, *(
                re.sub(" OK fertig", " NO [UNAVAILABLE] Try again later", x) if sitzung.server.befehle[-1:] == ["LOGIN"] else x
                for x in z))), self.assertRaisesRegex(g.Abbruch, "später noch einmal") as fehler:
            self.lauf()
        self.assertNotIsInstance(fehler.exception, g.AnmeldeFehler)

    def test_laufwerk_beim_bericht_abgezogen(self):
        echt = g.Ablage.uebersicht

        def abziehen(ablage):
            self.ziel.rename(self.ziel.with_name("abgezogen"))
            return echt(ablage)
        with mock.patch.object(g.Ablage, "uebersicht", abziehen), self.assertRaisesRegex(g.ZielFehler, "nicht da"):
            self.lauf()

    def test_anhang_mit_kennung(self):
        nachricht = g.mail_lesen(b"Content-Type: image/png; name=a.png\r\nContent-ID: <1>\r\n"
                                 b"Content-Disposition: attachment; filename=Schaden.png\r\n\r\nx")
        self.assertEqual(g.anhaenge(nachricht), ["Schaden.png"])
        nachricht.replace_header("Content-Disposition", "inline; filename=Logo.png")
        self.assertEqual(g.anhaenge(nachricht), [])

    def test_scheiternde_mail_nur_einmal_je_lauf(self):
        self.server.verweigert = {2}
        self.assertFalse(self.lauf())
        self.assertEqual(sum(b.startswith("UID FETCH 2 (") for b in self.server.befehle), 1)

    def test_datei_verschwindet_nach_dem_letzten_abruf(self):
        self.lauf()
        echt = g.Postfach.trennen

        def loeschen(postfach):
            echt(postfach)
            for p in self.ziel.rglob("*Hallo*.eml"):
                p.unlink()
        with mock.patch.object(g.Postfach, "trennen", loeschen):
            self.lauf()
            self.assertIn("Posteingang: 3 bei GMX, 2 gesichert", self.bericht())
            self.assertIn("UNVOLLSTÄNDIG", self.bericht())

    def test_zwei_gleiche_mails_sind_zwei_dateien(self):
        self.server.ordner["INBOX"]["mails"][6] = mail()
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 6)

    def test_laufwerk_wird_waehrend_des_laufs_getauscht(self):
        echt = g.Ablage.laden

        def tauschen(ablage):
            echt(ablage)
            self.ziel.rename(self.ziel.with_name("Original"))
            g.ziel_anlegen(self.ziel, "andere@gmx.example")
        with mock.patch.object(g.Ablage, "laden", tauschen), self.assertRaises(g.ZielFehler):
            self.lauf()
        self.assertEqual([p.name for p in self.ziel.rglob("*") if p.is_file()], ["sicherung.json"])

    def test_groesse_passt_nicht(self):
        echt = Sitzung.sende

        def luegen(sitzung, *zeilen):
            echt(sitzung, *(re.sub(r"(RFC822\.SIZE )(\d+)", r"\g<1>9\2", z) if isinstance(z, str) else z for z in zeilen))
        with mock.patch.object(Sitzung, "sende", luegen):
            self.assertTrue(self.lauf())
        self.assertIn("Bei 5 neuen Mails nennt GMX eine andere Größe", self.bericht())

    def test_pflichtangaben_fehlen(self):
        echt = Sitzung.sende
        for angabe in ("UIDVALIDITY", " EXISTS"):
            with self.subTest(angabe), mock.patch.object(
                    Sitzung, "sende", lambda sitzung, *z: echt(sitzung, *(x for x in z if angabe not in str(x)))):
                self.assertFalse(self.lauf())
        self.assertEqual(self.mails(), [])

    def test_kopfzeile_mit_tausend_klammern(self):
        self.server.ordner["INBOX"]["mails"][1] = mail(von="(" * 600 + "\r\n x" + ")" * 600 + " <a@b>")
        self.assertTrue(self.lauf())
        self.assertEqual(len(self.mails()), 5)

    def test_kennwort_nie_im_protokoll(self):
        self.server.kennwort = "anders"
        echt = Sitzung.sende
        with mock.patch.object(Sitzung, "sende", lambda sitzung, *z: echt(
                sitzung, *(x + f" {KENNWORT}" if "AUTHENTICATIONFAILED" in str(x) else x for x in z))):
            with self.assertRaisesRegex(g.AnmeldeFehler, r"\[AUTHENTICATIONFAILED\]\)"):
                self.lauf()
        self.assertNotIn(KENNWORT, self.bericht())

    def test_abgebrochene_reste_stoeren_nicht(self):
        with mock.patch.object(g.Ablage, "_anhaengen", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.lauf()
        rest = self.ziel / "Mails" / "Posteingang" / "2026" / "x.eml.teil"
        rest.write_bytes(b"halb")
        self.assertTrue(self.lauf())
        self.assertFalse(rest.exists())
        self.assertEqual(len(self.mails()), 5)

    def test_tippfehler_in_der_adresse_sperrt_den_ordner_nicht(self):
        neu = self.ziel.with_name("Neu")
        with self.assertRaises(g.AnmeldeFehler):
            self.einrichten("tippfehler@gmx.example", neu)
        self.assertFalse(neu.exists())
        (neu / "_verwaltung").mkdir(parents=True)            # Abbruch mitten im Anlegen
        self.assertTrue(g.ziel_anlegen(neu, ADRESSE))
        fremd = self.ziel.with_name("Fremd") / "_verwaltung"
        fremd.mkdir(parents=True)
        (fremd / "wichtig.txt").touch()
        with self.assertRaisesRegex(g.ZielFehler, "nicht leer"):
            g.ziel_anlegen(fremd.parent, ADRESSE)

    def test_kaputte_einstellungen_warnen(self):
        (self.programm / "einstellungen.json").write_text('{"adresse":', "utf-8")
        with mock.patch.object(g, "fenster_zeigen") as fenster, self.assertRaises(g.Abbruch):
            g.befehl_sichern(True)
        fenster.assert_called_once()

    def test_bericht_oder_uebersicht_gesperrt(self):
        echt = g.os.replace
        for gesperrt in ("Uebersicht.csv", "Letzter-Lauf.txt"):
            def ersetzen(von, nach):
                if Path(nach).name == gesperrt:
                    raise PermissionError(13, "belegt")
                echt(von, nach)
            with self.subTest(gesperrt), mock.patch.object(g.os, "replace", ersetzen):
                self.assertTrue(self.lauf())
            self.assertEqual(g.zustand["bericht"], gesperrt != "Letzter-Lauf.txt")
        self.assertIn("Uebersicht.csv ist nicht auf dem neuesten Stand", self.bericht())

    def test_gesperrter_ordner_haelt_den_rest_nicht_auf(self):
        with mock.patch.dict(self.server.ordner, {"Zu": None}):
            self.assertFalse(self.lauf())
        self.assertEqual(len(self.mails()), 5)
        self.assertIn("Zu: NICHT GESICHERT", self.bericht())

    def test_lange_pfade_unter_windows(self):
        ablage = g.Ablage("C:/" + "x" * 90, "")
        with mock.patch.object(g, "WINDOWS", True):
            self.assertIn("_COM¹", str(ablage._pfad("COM&ALk-", "/", 1, g.dt.datetime(2026, 1, 2), "V", "B")))
            for ordner in ("INBOX", "A" * 50 + "/" + "B" * 30, "/".join(z * 50 for z in "ABCDEF")):
                pfad = ablage._pfad(ordner, "/", 123456, g.dt.datetime(2026, 1, 2), "V" * 99, "B" * 200)
                self.assertLessEqual(len(str(pfad)) + len("_2.teil") - len(".eml"), 259)

    def einrichten(self, adresse, ziel, kennwort=KENNWORT, **mehr):
        """Wie im Fenster, nur ohne die Windows-Aufgabe."""
        with mock.patch.object(g, "aufgabe_anlegen") as aufgabe:
            g.einrichten(adresse, ziel, kennwort, **mehr)
        return aufgabe

    def test_einrichten_sichern_entfernen(self):
        neu = self.ziel.with_name("Zweiter Ordner")
        for angaben in (("quatsch", neu), (ADRESSE, "relativ"), (ADRESSE, neu.parent), (ADRESSE, self.programm / "Mails"),
                        (ADRESSE, neu.parent / ("x" * 100)), (ADRESSE, neu, "falsch")):
            with self.subTest(angaben), self.assertRaises(g.Abbruch):
                self.einrichten(*angaben)
        self.assertFalse(neu.exists())
        self.assertFalse((self.programm / "einstellungen.json").exists())
        self.einrichten(f" {ADRESSE.upper()} ", neu, uhrzeit="18:00").assert_called_once_with("18:00")
        with mock.patch.object(g, "kennwort_laden", lambda: KENNWORT), redirect_stdout(io.StringIO()):
            self.assertEqual(g.main(["sichern"]), 0)
            self.einrichten(ADRESSE, neu, "", bisher=g.einstellungen_laden()["kennung"])     # leeres Kennwort: das alte bleibt
        self.assertEqual(len(list(neu.rglob("*.eml"))), 5)
        self.assertEqual(g.einstellungen_laden()["uhrzeit"], "12:00")
        kennung = g.einstellungen_laden()["kennung"]
        self.assertTrue(g.letzter_erfolg(kennung))
        self.assertIsNone(g.letzter_erfolg("anderes Laufwerk"))
        for datei in (*self.programm.iterdir(), *neu.rglob("*")):
            if datei.is_file():
                self.assertNotIn(KENNWORT.encode(), datei.read_bytes(), datei)
        with redirect_stdout(io.StringIO()), mock.patch.object(g, "aufgabe_entfernen"), \
                mock.patch.object(g, "powershell"), mock.patch.object(g, "aufgabe_gehoert_anderen", lambda: False):
            with redirect_stdout(io.StringIO()) as ausgabe:
                self.assertEqual(g.main(["entfernen"]), 0)
            self.assertIn("keine Mails darin liegen", ausgabe.getvalue())
            self.assertEqual(g.main(["sichern"]), 2)
        self.assertEqual(len(list(neu.rglob("*.eml"))), 5)

    def test_laufwerk_hat_einen_anderen_buchstaben(self):
        self.assertEqual(g.ziel_finden(self.einstellungen), str(self.ziel))
        e, f = (self.ziel.parent.with_name(b) for b in "EF")
        neu, fremd = (w.joinpath(*self.ziel.parts[1:]) for w in (e, f))
        neu.parent.mkdir(parents=True)
        self.ziel.rename(neu)
        (fremd / "_verwaltung").mkdir(parents=True)     # gleicher Pfad, aber eine andere Sicherung
        (fremd / "_verwaltung" / "sicherung.json").write_text('{"kennung": "fremd"}', "utf-8")
        with mock.patch.object(g, "laufwerksbuchstaben", lambda: [str(f), str(e)]):
            self.assertEqual(g.ziel_finden(self.einstellungen), str(neu))
        self.assertIsNone(g.ziel_finden(self.einstellungen))

    def test_verlust_meldet_sich_einmal(self):
        self.einrichten(ADRESSE, self.ziel)
        with mock.patch.object(g, "fenster_zeigen") as fenster, mock.patch.object(g, "kennwort_laden", lambda: KENNWORT):
            g.befehl_sichern(True)
            fenster.assert_not_called()
            next(self.ziel.rglob("*Dritte*.eml")).unlink()
            del self.server.ordner["INBOX"]["mails"][5]
            self.assertEqual(g.befehl_sichern(True), 0)
            fenster.assert_called_once()
            g.befehl_sichern(True)
            fenster.assert_called_once()
            self.assertEqual(self.zustand()["verloren"], 1)
            next(self.ziel.rglob("*Entwurf*.eml")).unlink()            # fällt auf, während GMX nicht erreichbar ist
            del self.server.ordner["Entw&APw-rfe"]["mails"][1]
            with mock.patch.object(g.Postfach, "verbinden", side_effect=g.Abbruch("GMX ist nicht erreichbar.")), \
                    self.assertRaises(g.Abbruch):
                g.befehl_sichern(True)
            self.assertEqual(fenster.call_count, 2)
            g.befehl_sichern(True)
            self.assertEqual(fenster.call_count, 2)

    def test_einrichten_scheitert_ohne_spuren(self):
        self.einrichten(ADRESSE, self.ziel)
        vorher = (self.programm / "einstellungen.json").read_bytes()
        neu = self.ziel.with_name("Neu")
        with mock.patch.object(g, "aufgabe_anlegen", side_effect=g.Abbruch("abgelehnt")), self.assertRaises(g.Abbruch):
            g.einrichten(ADRESSE, neu, KENNWORT)
        with g.sperre("laeuft.lock", ""), self.assertRaises(g.LaeuftSchon):
            self.einrichten(ADRESSE, neu)
        with self.assertRaisesRegex(g.ZielFehler, "gewechselt"):          # im letzten Moment ein fremder Stick
            self.einrichten(ADRESSE, neu.with_name("Stick"), bisher=self.einstellungen["kennung"])
        self.assertEqual((self.programm / "einstellungen.json").read_bytes(), vorher)
        self.einrichten(ADRESSE, self.ziel, bisher=g.einstellungen_laden()["kennung"])

    def test_stick_wird_waehrend_der_anmeldung_gewechselt(self):
        neu = self.ziel.with_name("Leer")
        echt = g.Postfach.ordnerliste

        def wechseln(postfach):
            g.ziel_anlegen(ziel, ADRESSE)
            return echt(postfach)
        for ziel, bisher in ((neu, None), (self.ziel, self.einstellungen["kennung"])):
            with self.subTest(bisher), mock.patch.object(g.Postfach, "ordnerliste", wechseln), \
                    self.assertRaisesRegex(g.ZielFehler, "gewechselt"):
                self.einrichten(ADRESSE, ziel, bisher=bisher)
        self.assertFalse((self.programm / "einstellungen.json").exists())

    def test_von_hand_kopierte_sicherung(self):
        """Nach dem Wechsel auf die Kopie darf der alte Stick nicht mehr als dieselbe Sicherung gelten."""
        self.lauf()
        platte = self.ziel.with_name("Platte")
        shutil.copytree(self.ziel, platte)
        kopie = platte / self.mails()[2]
        kopie.write_bytes(bytes(len(MIT_ANHANG)))                   # beim Kopieren beschädigt
        self.einrichten(ADRESSE, platte)
        neu = g.einstellungen_laden()
        self.assertNotEqual(neu["kennung"], self.einstellungen["kennung"])
        self.assertIsNone(g.ziel_finden({**neu, "ziel": str(self.ziel)}))
        self.assertTrue(g.sichern(neu, KENNWORT))
        self.assertEqual(kopie.read_bytes(), MIT_ANHANG)
        self.assertEqual(self.abrufe(), 6)                             # nur die beschädigte noch einmal

    def test_nachsehen(self):
        with mock.patch.object(g, "fenster_zeigen") as fenster, mock.patch.object(g.time, "sleep"), \
                mock.patch.object(g, "aufgabe_pflegen") as pflegen, mock.patch.object(g, "kennwort_laden", lambda: KENNWORT):
            self.assertEqual(g.main(["nachsehen"]), 0)              # noch nicht eingerichtet
            self.einrichten(ADRESSE, self.ziel)
            g.befehl_sichern(True)
            g.main(["nachsehen"])
            fenster.assert_not_called()
            os.utime(self.programm / "letzter_erfolg", (0, 0))
            g.main(["nachsehen"])
            fenster.assert_called_once()
            self.assertEqual(pflegen.call_count, 2)

    def test_protokoll_gesperrt_sichert_trotzdem(self):
        self.einrichten(ADRESSE, self.ziel)
        (self.programm / "protokoll.log").mkdir()
        with mock.patch.object(g, "kennwort_laden", lambda: KENNWORT), redirect_stdout(io.StringIO()), \
                mock.patch.object(g.logging, "raiseExceptions", False):
            self.assertEqual(g.main(["sichern"]), 0)
        self.assertEqual(len(self.mails()), 5)

    @unittest.skipUnless(g.WINDOWS, "nur unter Windows")
    def test_haengende_powershell(self):
        echt = subprocess.run
        with mock.patch.object(g.subprocess, "run", lambda *a, **k: echt(*a, **{**k, "timeout": 2})), \
                self.assertRaisesRegex(g.Abbruch, "antwortet nicht"):
            g.powershell("Start-Sleep 60")

    def test_fat32_wird_abgelehnt(self):
        with mock.patch.object(g, "laufwerk_ansehen", lambda w: g._Laufwerk(w, "Stick", "FAT32", 10**10)), \
                self.assertRaisesRegex(g.ZielFehler, "FAT32"):
            self.einrichten(ADRESSE, self.ziel.with_name("Stick"))

    def zustand(self):
        return json.loads((self.programm / "zustand.json").read_text("utf-8"))

    def test_zustand_fuer_das_fenster(self):
        self.einrichten(ADRESSE, self.ziel)
        gesehen = []
        echt = g.Postfach.mail_holen

        def holen(postfach, uid):
            g._zustand_schreiben()
            gesehen.append(self.zustand())
            return echt(postfach, uid)
        with mock.patch.object(g, "kennwort_laden", lambda: KENNWORT), mock.patch.object(g.Postfach, "mail_holen", holen):
            g.befehl_sichern(True)
        self.assertTrue(all(z["laeuft"] for z in gesehen))
        self.assertEqual([(z["nr"], z["von"]) for z in gesehen[:3]], [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(gesehen[0]["schritt"], "Ordner 1 von 4: Posteingang")
        ende = self.zustand()
        self.assertEqual((ende["laeuft"], ende["neu"], ende["gesamt"], ende["probleme"], ende["verloren"]), (False, 5, 5, 0, 0))
        self.server.kennwort = "anders"
        with mock.patch.object(g, "kennwort_laden", lambda: KENNWORT), self.assertRaises(g.AnmeldeFehler):
            g.befehl_sichern(True)
        self.assertIn("GMX hat die Anmeldung abgelehnt", self.zustand()["fehler"])
        self.assertFalse(self.zustand()["laeuft"])

    def test_warnung_nur_wenn_es_laenger_nicht_klappt(self):
        self.einrichten(ADRESSE, self.ziel)
        self.server.kennwort = "anders"
        erfolg = self.programm / "letzter_erfolg"
        with mock.patch.object(g, "fenster_zeigen") as fenster, mock.patch.object(g, "kennwort_laden", lambda: KENNWORT):
            erfolg.write_text(g.einstellungen_laden()["kennung"], "ascii")
            with self.assertRaises(g.AnmeldeFehler):
                g.befehl_sichern(True)
            fenster.assert_not_called()
            os.utime(erfolg, (0, 0))
            with self.assertRaises(g.AnmeldeFehler):
                g.befehl_sichern(True)
            fenster.assert_called_once()
            vorher = self.zustand()
            with g.sperre("laeuft.lock", ""), self.assertRaises(g.LaeuftSchon):
                g.befehl_sichern(True)
            fenster.assert_called_once()
            self.assertEqual(self.zustand(), vorher)


if __name__ == "__main__":
    unittest.main()
