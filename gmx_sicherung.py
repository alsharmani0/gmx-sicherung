"""GMX-Sicherung: speichert alle E-Mails eines GMX-Postfachs als .eml-Dateien.

    gmx_sicherung.py sichern       sichert jetzt (nur, was noch fehlt)
    gmx_sicherung.py entfernen     löscht Aufgabe und Zugang, die Mails bleiben
    gmx_sicherung.py nachsehen     meldet sich, wenn die tägliche Sicherung ausbleibt (Autostart)

Eingerichtet und bedient wird es über das Fenster in gmx_fenster.py.

Bei GMX wird nur gelesen: Die Ordner werden mit EXAMINE (nur lesend) geöffnet und
die Mails mit BODY.PEEK geholt. Nichts wird gelöscht, verschoben oder als gelesen
markiert. Auch auf dem Laufwerk löscht das Programm nie eine Mail.

Braucht Python ab 3.9 und keine weiteren Pakete.
"""

import argparse
import base64
import contextlib
import csv
import ctypes
import datetime as dt
import email
import email.errors
import email.parser
import email.policy
import email.utils
import errno
import getpass
import hashlib
import imaplib
import json
import logging
import logging.handlers
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from ctypes import wintypes
from pathlib import Path

SERVER = "imap.gmx.net"
PORT = 993
WINDOWS = os.name == "nt"
AUFGABE = f"GMX-Sicherung {os.environ.get('USERNAME', '')}".strip()    # je Windows-Konto eine eigene

# Bewusst nicht %LOCALAPPDATA%: Python aus dem Microsoft Store leitet Schreibzugriffe dort um.
PROGRAMM = Path.home() / "GMX-Sicherung"

WARTEZEITEN = (5, 15, 60, 180)     # Sekunden vor dem nächsten Verbindungsversuch
VERSUCHE_JE_MAIL = 3
ABRISSE_BIS_ABBRUCH = 3            # so viele Mails hintereinander dürfen an Abrissen scheitern
RESERVE = 500 * 1024 * 1024        # so viel Platz bleibt auf dem Laufwerk frei
DURCHGAENGE = 4                    # so oft wird nachgesehen, bis sich im Postfach nichts mehr ändert
KURZ_OFT = 3                       # so oft muss eine abgeschnittene Mail gleich ankommen, bis sie als vollständig gilt
PRUEFTAGE = 30                     # in so vielen Tagen wird jede gesicherte Datei einmal nachgelesen
LAUFWERK_SUCHEN = 30               # so oft wird alle 10 Sekunden nach einem fehlenden Laufwerk gesehen
WARNUNG_NACH_TAGEN = 3             # so lange scheitert die tägliche Sicherung still

zustand = {}                       # was die Sicherung gerade tut, siehe herzschlag()

log = logging.getLogger("gmx")


class Abbruch(Exception):
    """Die Sicherung kann nicht weiterlaufen. Der Text ist für den Benutzer gedacht."""


class AnmeldeFehler(Abbruch):
    pass


class ZielFehler(Abbruch):
    pass


class LaeuftSchon(Abbruch):
    pass


class EinzelFehler(Exception):
    """Eine Mail oder ein Ordner ging nicht, der Rest läuft weiter."""


class OrdnerFehler(EinzelFehler):
    """Der offene Ordner ist nicht mehr benutzbar, weiter mit dem nächsten."""


def ersetzen(pfad, daten):
    """Schreibt eine Datei ganz oder gar nicht, auch wenn mittendrin der Strom ausfällt."""
    teil = pfad.with_name(pfad.name + ".teil")
    with open(teil, "wb") as datei:
        datei.write(daten)
        datei.flush()
        os.fsync(datei.fileno())
    os.replace(teil, pfad)


# ---------------------------------------------------------------- Namen und Texte

RESERVIERT = {"CON", "PRN", "AUX", "NUL"} | {f"{g}{n}" for g in ("COM", "LPT") for n in "123456789¹²³"}


def kuerzen(text, laenge):
    """Kürzt auf höchstens `laenge` Bytes in UTF-8, ohne ein Zeichen zu zerschneiden."""
    return text.encode("utf-8")[:laenge].decode("utf-8", "ignore")


def sauber(text, laenge, ersatz="ohne"):
    """Macht aus beliebigem Text einen Datei- oder Ordnernamen, den Windows annimmt."""
    text = unicodedata.normalize("NFC", text)
    text = "".join(" " if z in '<>:"/\\|?*\t\r\n' else z for z in text
                   if z in "\t\r\n" or unicodedata.category(z)[0] != "C")
    text = kuerzen(" ".join(text.split()), laenge).strip(" .")
    if text.split(".")[0].strip().upper() in RESERVIERT:
        text = "_" + text
    return text or ersatz


def ordner_lesbar(roh):
    """Übersetzt die IMAP-Schreibweise für Umlaute: Entw&APw-rfe wird Entwürfe."""
    def block(treffer):
        if not treffer.group(1):
            return "&"
        b = treffer.group(1).replace(",", "/")
        return base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-16-be")
    try:
        lesbar = re.sub(r"&([^-]*)-", block, roh)
    except ValueError:
        lesbar = roh
    return lesbar.encode("utf-8", "replace").decode("utf-8")


def kopfzeile(nachricht, name):
    """Liest eine Kopfzeile. Kaputte Kopfzeilen (Spam) dürfen die Sicherung nie aufhalten."""
    try:
        wert = str(nachricht[name] or "")
    except Exception:
        wert = next((str(w) for n, w in getattr(nachricht, "_headers", []) if n.lower() == name.lower()), "")
    wert = wert.encode("utf-8", "replace").decode("utf-8")
    return " ".join(wert.split())


def mail_lesen(inhalt):
    try:
        return email.message_from_bytes(inhalt, policy=email.policy.default)
    except Exception:       # stolpert über manche kaputte Mail; die Kopfzeilen allein gehen immer
        return email.parser.BytesHeaderParser().parsebytes(inhalt)


def anhaenge(nachricht):
    namen = []
    try:
        for teil in nachricht.walk():
            name = teil.get_filename()
            eingebettet = (teil.get_content_maintype() == "image" and teil.get("Content-ID")
                           and teil.get_content_disposition() != "attachment")
            if name and not eingebettet:
                namen.append(" ".join(str(name).encode("utf-8", "replace").decode("utf-8").split()))
    except Exception:
        namen.append("(nicht lesbar)")
    return namen


def abgeschnitten(inhalt):
    """Fehlt einer mehrteiligen Mail das Ende?"""
    try:
        return any(isinstance(fehler, (email.errors.CloseBoundaryNotFoundDefect, email.errors.StartBoundaryNotFoundDefect))
                   for teil in mail_lesen(inhalt).walk() for fehler in teil.defects)
    except Exception:
        return False


def mail_datum(nachricht, eingang):
    """Datum aus der Mail; ist es unbrauchbar, das Eingangsdatum bei GMX."""
    jetzt = dt.datetime.now().astimezone()
    try:
        datum = email.utils.parsedate_to_datetime(kopfzeile(nachricht, "Date")).astimezone()
        if dt.datetime(1990, 1, 2).astimezone() <= datum <= jetzt + dt.timedelta(days=2):
            return datum
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        pass
    if eingang:
        return dt.datetime.fromtimestamp(time.mktime(eingang)).astimezone()
    return jetzt


# ---------------------------------------------------------------- Postfach bei GMX

def tls_kontext():
    return ssl.create_default_context()    # prüft, dass wirklich GMX antwortet


def wurzelzertifikat_holen():
    """Windows lädt fehlende Wurzelzertifikate erst nach, wenn es selbst eine Verbindung prüft."""
    powershell("$c = New-Object Net.Sockets.TcpClient($env:GMX_SERVER, [int]$env:GMX_PORT); "
               "$s = New-Object Net.Security.SslStream($c.GetStream()); "
               "$s.AuthenticateAsClient($env:GMX_SERVER, $null, [Security.Authentication.SslProtocols]::Tls12, $false); "
               "$c.Close()", GMX_SERVER=SERVER, GMX_PORT=str(PORT))


def eingangsdatum(angaben):
    try:
        return imaplib.Internaldate2tuple(angaben)
    except Exception:      # Windows kennt keine Zeiten vor 1970, und kaputte Angaben gibt es auch
        return None


class Postfach:
    """IMAP-Verbindung, die nur liest und sich nach einem Abriss neu verbindet."""

    def __init__(self, adresse, kennwort, geduldig=True):
        self.adresse, self.kennwort = adresse, kennwort
        self.pausen, self.frist = (WARTEZEITEN, 120) if geduldig else ((), 20)
        self.imap = None
        self.ordner = None       # (Name in IMAP-Schreibweise, UIDVALIDITY)
        self.abrisse = 0         # gescheiterte Abrufe hintereinander
        self.nachgeladen = False

    def verbinden(self):
        self.trennen()
        for pause in (*self.pausen, None):
            try:
                self.imap = imaplib.IMAP4_SSL(SERVER, PORT, ssl_context=tls_kontext(), timeout=self.frist)
                break
            except ssl.SSLCertVerificationError as fehler:
                if WINDOWS and not self.nachgeladen:
                    self.nachgeladen = True
                    with contextlib.suppress(Abbruch):
                        wurzelzertifikat_holen()
                    return self.verbinden()
                raise Abbruch("Die Verschlüsselung zu GMX ließ sich nicht prüfen. Häufige Ursache ist ein "
                              f"Virenscanner, der E-Mails mitliest. ({fehler.verify_message})") from fehler
            except (OSError, imaplib.IMAP4.error) as fehler:
                if pause is None:
                    raise Abbruch(f"GMX ist nicht erreichbar. Ist der PC im Internet? ({fehler})") from fehler
                log.info("GMX antwortet nicht, neuer Versuch in %s Sekunden.", pause)
                time.sleep(pause)
        try:
            self.imap.login(self.adresse, self.kennwort)
        except UnicodeEncodeError as fehler:
            self.trennen()
            raise AnmeldeFehler("Adresse oder Passwort enthält Umlaute oder Sonderzeichen, die hier nicht gehen. "
                                "Bitte ein App-Passwort von GMX nehmen.") from fehler
        except (imaplib.IMAP4.abort, OSError) as fehler:
            self.trennen()
            raise Abbruch("GMX hat die Verbindung bei der Anmeldung beendet.") from fehler
        except imaplib.IMAP4.error as fehler:
            # Kein zweiter Versuch: Zu viele Fehlversuche könnten das Postfach sperren.
            self.trennen()
            if self._kennwort_frei(fehler) in ("[UNAVAILABLE]", "[INUSE]", "[LIMIT]"):
                raise Abbruch("GMX nimmt gerade keine Anmeldung an. Bitte später noch einmal versuchen.") from fehler
            raise AnmeldeFehler("GMX hat die Anmeldung abgelehnt. Bitte prüfen: Ist POP3/IMAP bei GMX "
                                "eingeschaltet? Stimmt das App-Passwort? "
                                f"(Antwort von GMX: {self._kennwort_frei(fehler)})") from fehler

    @staticmethod
    def _kennwort_frei(fehler):
        """Nur das Kürzel aus der Antwort, z. B. [AUTHENTICATIONFAILED]. Der freie Text könnte das Passwort enthalten."""
        kuerzel = re.search(r"\[[A-Z]+\]", antwort_text(fehler))
        return kuerzel.group() if kuerzel else "ohne Begründung"

    def trennen(self):
        if self.imap is not None:
            with contextlib.suppress(Exception):
                self.imap.logout()
        self.imap = None

    def _tun(self, aktion):
        """Führt `aktion` aus. Reißt die Verbindung ab, wird sie neu aufgebaut."""
        for _ in range(VERSUCHE_JE_MAIL):
            try:
                if self.imap is None:
                    self.verbinden()
                    if self.ordner:
                        self._wieder_oeffnen()
                ergebnis = aktion()
                self.abrisse = 0
                return ergebnis
            except (imaplib.IMAP4.abort, OSError) as fehler:
                grund = fehler
                log.info("Verbindung zu GMX abgerissen (%s), verbinde neu.", fehler)
                with contextlib.suppress(Exception):
                    self.imap.shutdown()
                self.imap = None
            except imaplib.IMAP4.error as fehler:
                raise EinzelFehler(antwort_text(fehler)) from fehler
        self.abrisse += 1
        if self.abrisse >= ABRISSE_BIS_ABBRUCH:
            raise Abbruch(f"Die Verbindung zu GMX reißt immer wieder ab. ({grund})")
        raise EinzelFehler(f"Die Verbindung reißt hier immer wieder ab ({grund})")

    def ordnerliste(self):
        """Alle Ordner als (IMAP-Name, Trennzeichen)."""
        self.ordner = None
        try:
            typ, zeilen = self._tun(lambda: self.imap.list())
        except EinzelFehler as fehler:
            raise Abbruch(f"GMX liefert die Liste der Ordner nicht. ({fehler})") from fehler
        ergebnis = []
        for zeile in zeilen if typ == "OK" else ():
            if not zeile:
                continue
            kopf, literal = zeile if isinstance(zeile, tuple) else (zeile, None)
            treffer = re.match(rb'\(([^)]*)\) (?:"((?:\\.|[^"\\])*)"|NIL) (.*)', kopf, re.S)
            if not treffer:
                if literal is None and not kopf.strip(b") "):
                    continue        # Rest nach einem Literal
                raise Abbruch(f"Unerwartete Ordnerliste von GMX: {kopf!r}")
            merkmale, trenner, name = treffer.groups()
            if literal is not None:
                name = literal
            elif name.startswith(b'"'):
                name = re.sub(rb"\\(.)", rb"\1", name.strip()[1:-1])
            if {b"\\noselect", b"\\nonexistent"} & set(merkmale.lower().split()):
                continue
            ergebnis.append((name.decode("ascii", "surrogateescape"),
                             re.sub(rb"\\(.)", rb"\1", trenner or b"").decode("ascii", "replace")))
        if not ergebnis:
            raise Abbruch("GMX hat keine Ordner gemeldet.")
        return ergebnis

    def _oeffnen(self, name):
        geschuetzt = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
        try:
            typ, daten = self.imap.select(geschuetzt, readonly=True)    # EXAMINE
        except ValueError as fehler:       # auch UnicodeEncodeError: Name mit unerlaubten Zeichen
            raise EinzelFehler("Der Ordnername enthält unerlaubte Zeichen") from fehler
        if typ != "OK":
            raise EinzelFehler(f"GMX öffnet den Ordner nicht ({antwort_text(daten[0])})")
        gueltig = self.imap.response("UIDVALIDITY")[1][0]
        if daten[0] is None or int(gueltig or 0) < 1:
            raise EinzelFehler("GMX nennt Anzahl oder Nummernkreis der Mails nicht")
        return int(daten[0]), int(gueltig)

    def _wieder_oeffnen(self):
        name, gueltig = self.ordner
        try:
            jetzt = self._oeffnen(name)[1]
        except imaplib.IMAP4.abort:
            raise
        except (EinzelFehler, imaplib.IMAP4.error) as fehler:
            raise OrdnerFehler(f"Nach einem Abriss ging der Ordner nicht mehr auf ({antwort_text(fehler)})") from fehler
        if jetzt != gueltig:       # die Nummern meinen jetzt andere Mails
            raise OrdnerFehler("GMX hat den Ordner neu nummeriert")

    def ordner_oeffnen(self, name):
        """Öffnet nur lesend. Ergebnis: (Anzahl Mails, UIDVALIDITY, {UID: Größe})."""
        self.ordner = None

        def aktion():
            anzahl, gueltig = self._oeffnen(name)
            groessen = {}
            if anzahl:
                typ, zeilen = self.imap.uid("FETCH", "1:*", "(UID RFC822.SIZE)")
                if typ != "OK":
                    raise EinzelFehler(f"GMX liefert keine Mailliste ({antwort_text(zeilen[0])})")
                for zeile in zeilen:
                    uid = re.search(rb"\bUID (\d+)", zeile or b"")
                    groesse = re.search(rb"\bRFC822\.SIZE (\d+)", zeile or b"")
                    if uid and groesse:
                        groessen[int(uid.group(1))] = int(groesse.group(1))
            return anzahl, gueltig, groessen

        ergebnis = self._tun(aktion)
        self.ordner = (name, ergebnis[1])
        return ergebnis

    def mail_holen(self, uid):
        """Ergebnis: (Inhalt, Eingangsdatum) oder None, wenn die Mail inzwischen weg ist."""
        def aktion():
            typ, daten = self.imap.uid("FETCH", str(uid), "(UID INTERNALDATE BODY.PEEK[])")
            if typ != "OK":
                raise EinzelFehler(f"GMX liefert die Mail nicht ({antwort_text(daten[0])})")
            for i, teil in enumerate(daten):
                if not (isinstance(teil, tuple) and b"BODY[]" in teil[0].upper()):
                    continue
                rest = daten[i + 1] if i + 1 < len(daten) and isinstance(daten[i + 1], bytes) else b""
                angaben = teil[0] + b" " + rest
                nummer = re.search(rb"\bUID (\d+)", angaben)
                if nummer and int(nummer.group(1)) == uid:
                    return teil[1], eingangsdatum(angaben)
            typ, treffer = self.imap.uid("SEARCH", "UID", str(uid))
            if typ == "OK" and str(uid).encode() not in (treffer[0] or b"").split():
                return None
            raise EinzelFehler("GMX liefert die Mail ohne Inhalt")
        return self._tun(aktion)


def antwort_text(antwort):
    if isinstance(antwort, BaseException):
        antwort = antwort.args[0] if antwort.args else ""
    if isinstance(antwort, bytes):
        antwort = antwort.decode("utf-8", "replace")
    return str(antwort)[:200]


# ---------------------------------------------------------------- Ablage auf dem Laufwerk

class Ablage:
    """Zielordner: Mails/, Uebersicht.csv, Letzter-Lauf.txt und _verwaltung/."""

    def __init__(self, ziel, kennung):
        self.ziel = Path(ziel)
        self.kennung = kennung
        self.verwaltung = self.ziel / "_verwaltung"
        self.marke = self.verwaltung / "sicherung.json"
        self.standdatei = self.verwaltung / "stand.jsonl"
        self.stand = {}          # (Ordner, UIDVALIDITY, UID) -> Eintrag
        self.inhalte = {}        # (Ordner, SHA-256) -> {Datei: Eintrag}
        self.vergeben = set()    # (Ordner, UIDVALIDITY, Datei)
        self._vorhanden = {}     # Datei -> Größe, wie zuletzt auf dem Laufwerk gesehen
        self._defekt = set()
        self._defekt_liegt_noch = False
        self.unlesbar = 0

    def pruefen(self):
        """Ist es wirklich das Sicherungslaufwerk, und lässt es sich beschreiben?"""
        self._kennung_pruefen()
        try:
            ersetzen(self.verwaltung / "schreibprobe", b"")
        except OSError as fehler:      # Windows meldet Schreibschutz nur als „Zugriff verweigert“
            raise ZielFehler(f"Auf das Laufwerk kann nicht geschrieben werden: {fehler}") from fehler

    def _kennung_pruefen(self):
        try:
            passt = json.loads(self.marke.read_text("utf-8"))["kennung"] == self.kennung
        except (OSError, ValueError, KeyError, TypeError) as fehler:
            raise ZielFehler(f"Der Sicherungsordner {self.ziel} ist nicht da. Ist das Laufwerk angeschlossen "
                             "und eingeschaltet?") from fehler
        if not passt:
            raise ZielFehler(f"In {self.ziel} liegt eine andere Sicherung.")

    def laden(self):
        self.pruefen()
        try:
            zeilen = self.standdatei.read_text("utf-8", "replace").split("\n") if self.standdatei.exists() else []
        except OSError as fehler:
            raise ZielFehler(f"Der Sicherungsordner ist nicht lesbar: {fehler}") from fehler
        bekannt = set()
        for zeile in zeilen:
            try:
                eintrag = json.loads(zeile)
                bytes.fromhex(eintrag["sha256"])
                dt.datetime.fromisoformat(eintrag["datum"])
                if {"von", "an", "betreff", "anhaenge", "datei", "groesse"} <= eintrag.keys():
                    self._merken(eintrag)
                    bekannt.add(unicodedata.normalize("NFC", eintrag["datei"]))
            except (ValueError, KeyError, TypeError):
                continue        # leer, beschädigt oder nach einem Stromausfall nur halb geschrieben
        self.aufnehmen()
        self._nachtragen([d for d in self._vorhanden if unicodedata.normalize("NFC", d) not in bekannt])
        self._nachlesen()

    def _nachtragen(self, dateien):
        """Mails auf dem Laufwerk, die im Stand fehlen, etwa weil er nach einem Stromausfall beschädigt ist."""
        nummer = max((uid for ordner, _, uid in self.stand if not ordner), default=0)
        for nummer, datei in enumerate(sorted(dateien), nummer + 1):
            pfad = self.ziel / datei
            try:
                inhalt, zeit = pfad.read_bytes(), time.localtime(pfad.stat().st_mtime)
            except OSError as fehler:
                log.warning("Nicht lesbar: %s (%s)", datei, fehler)
                self.unlesbar += 1
                continue
            eintrag = {"ordner": "", "gueltig": 0, "uid": nummer, "sha256": hashlib.sha256(inhalt).hexdigest(),
                       "groesse": len(inhalt), **self._angaben(inhalt, zeit)[0], "datei": datei}
            self._anhaengen(eintrag)
            self._merken(eintrag)

    def aufnehmen(self):
        """Sieht auf dem Laufwerk nach, welche Mails wirklich da sind."""
        self._kennung_pruefen()
        self._vorhanden.clear()
        wurzel, offen = self.ziel / "Mails", []
        try:
            if wurzel.exists():
                offen.append(wurzel)
            while offen:
                with os.scandir(offen.pop()) as eintraege:
                    for d in eintraege:
                        if d.is_dir():
                            offen.append(d.path)
                        elif d.name.endswith(".eml"):
                            self._vorhanden[Path(d.path).relative_to(self.ziel).as_posix()] = d.stat().st_size
                        elif d.name.endswith(".eml.teil"):      # Rest eines abgebrochenen Laufs
                            os.unlink(d.path)
        except OSError as fehler:
            raise ZielFehler(f"Der Sicherungsordner ist nicht lesbar: {fehler}") from fehler

    def _nachlesen(self):
        """Liest täglich ein Dreißigstel der Dateien ganz nach und holt versäumte Tage auf. Ohne Merker, also nach dem
        Wechsel von Version 1.0 oder auf ein kopiertes Laufwerk, liest es einmal alles nach."""
        merker, heute = self.verwaltung / "geprueft", dt.date.today().toordinal()
        try:
            zuletzt = int(merker.read_text("ascii"))
        except (OSError, ValueError):
            zuletzt = heute - PRUEFTAGE
        gruppen = {tag % PRUEFTAGE for tag in range(max(zuletzt, heute - PRUEFTAGE) + 1, heute + 1)}
        for eintrag in {e["datei"]: e for e in self.stand.values()}.values():
            if int(eintrag["sha256"][:8], 16) % PRUEFTAGE not in gruppen or not self._datei_da(eintrag):
                continue
            try:
                if not self._heil(eintrag):
                    log.warning("Beschädigte Datei gefunden: %s", eintrag["datei"])
                    self._aussondern(eintrag)
            except OSError as fehler:
                log.warning("Nicht lesbar: %s (%s)", eintrag["datei"], fehler)
                self.unlesbar += 1
        # Liegt noch etwas Beschädigtes unter seinem alten Namen, wird morgen dasselbe noch einmal nachgelesen.
        fertig = not self.unlesbar and not self._defekt_liegt_noch
        if gruppen:
            with contextlib.suppress(OSError):
                ersetzen(merker, str(heute if fertig else max(zuletzt, heute - PRUEFTAGE)).encode("ascii"))

    def _heil(self, eintrag):
        return hashlib.sha256((self.ziel / eintrag["datei"]).read_bytes()).hexdigest() == eintrag["sha256"]

    def _aussondern(self, eintrag):
        """Aus der beschädigten .eml wird .defekt. Geht das nicht, gilt sie trotzdem als fehlend."""
        self._kennung_pruefen()
        self._vorhanden.pop(eintrag["datei"], None)
        self._defekt.add(eintrag["datei"])
        pfad = self.ziel / eintrag["datei"]
        try:
            os.replace(pfad, pfad.with_suffix(".defekt"))
        except FileNotFoundError:
            pass
        except OSError:
            self._defekt_liegt_noch = True

    def _merken(self, eintrag):
        self.stand[eintrag["ordner"], eintrag["gueltig"], eintrag["uid"]] = eintrag
        self.inhalte.setdefault((eintrag["ordner"], eintrag["sha256"]), {})[eintrag["datei"]] = eintrag
        self.vergeben.add((eintrag["ordner"], eintrag["gueltig"], eintrag["datei"]))

    def _datei_da(self, eintrag):
        if eintrag["datei"] in self._defekt:
            return False
        groesse = self._vorhanden.get(eintrag["datei"])
        if groesse is None:              # Umlaute können vom Laufwerk anders zurückkommen
            try:
                groesse = os.stat(self.ziel / eintrag["datei"]).st_size
            except OSError:
                return False
        return groesse == eintrag["groesse"]

    def gesichert(self, ordner, gueltig, uid):
        eintrag = self.stand.get((ordner, gueltig, uid))
        return eintrag is not None and not 0 < eintrag.get("kurz", 0) < KURZ_OFT and self._datei_da(eintrag)

    def platz_pruefen(self, bedarf):
        try:
            frei = shutil.disk_usage(self.ziel).free
        except OSError:
            return
        if frei < bedarf + RESERVE:
            raise ZielFehler(f"Das Laufwerk ist voll, frei sind nur noch {frei / 1e9:.1f} GB.")

    def speichern(self, ordner, trenner, gueltig, uid, inhalt, eingang, kurz=False):
        """Ergebnis: True, wenn dafür eine neue Datei entstanden ist. `kurz`: Der Mail fehlt offenbar das Ende."""
        summe = hashlib.sha256(inhalt).hexdigest()
        eintrag = {"ordner": ordner, "gueltig": gueltig, "uid": uid, "sha256": summe, "groesse": len(inhalt)}
        alt = self.stand.get((ordner, gueltig, uid), {})
        if kurz:
            eintrag["kurz"] = 1 + (alt.get("kurz", 0) if alt.get("sha256") == summe else 0)
        # Dieselbe Mail ist schon da, wenn GMX neu nummeriert hat. Zwei gleiche Mails bleiben aber zwei Dateien.
        bekannt = next((e for e in self.inhalte.get((ordner, summe), {}).values()
                        if (e["datei"] == alt.get("datei") or (ordner, gueltig, e["datei"]) not in self.vergeben)
                        and self._brauchbar(e)), None)
        if bekannt:
            eintrag = {**bekannt, "kurz": 0, **eintrag}
        else:
            if alt:                                          # Datei fehlt oder ist beschädigt
                self._aussondern(alt)
            angaben, datum, absender = self._angaben(inhalt, eingang)
            pfad = self._schreiben(self._pfad(ordner, trenner, uid, datum, absender, angaben["betreff"]), inhalt, summe,
                                   lambda p: (ordner, gueltig, p.relative_to(self.ziel).as_posix()) in self.vergeben)
            with contextlib.suppress(OSError, OverflowError, ValueError):
                os.utime(pfad, (datum.timestamp(),) * 2)
            eintrag.update(angaben, datei=pfad.relative_to(self.ziel).as_posix())
        self._anhaengen(eintrag)
        self._vorhanden[eintrag["datei"]] = len(inhalt)
        self._defekt.discard(eintrag["datei"])
        self._merken(eintrag)
        return not bekannt

    def _brauchbar(self, eintrag):
        try:
            return self._datei_da(eintrag) and self._heil(eintrag)
        except OSError:
            return False

    @staticmethod
    def _angaben(inhalt, eingang):
        """Angaben für Dateiname und Übersicht. Eine kaputte Mail wird trotzdem gesichert, nur ohne sie."""
        try:
            nachricht = mail_lesen(inhalt)
            datum = mail_datum(nachricht, eingang)
            von = kopfzeile(nachricht, "From")
            name, adresse = email.utils.parseaddr(von)
            angaben = {"von": von, "an": kopfzeile(nachricht, "To"), "betreff": kopfzeile(nachricht, "Subject"),
                       "anhaenge": anhaenge(nachricht)}
            absender = name or adresse or von
        except Exception:
            datum = mail_datum({}, eingang)
            angaben, absender = {"von": "", "an": "", "betreff": "(nicht lesbar)", "anhaenge": []}, ""
        return {**angaben, "datum": datum.isoformat(timespec="seconds")}, datum, absender

    def _pfad(self, ordner, trenner, uid, datum, absender, betreff):
        lesbar = ordner_lesbar(ordner)
        teile = lesbar.split(trenner) if trenner else [lesbar]
        if teile[0].upper() == "INBOX":
            teile[0] = "Posteingang"
        # Windows verträgt im ganzen Pfad höchstens 259 Zeichen; Reserve für „_2“ und „.teil“.
        # 57 davon brauchen „Mails“, das Jahr und der kürzeste Dateiname.
        je_ordner = max(8, min(50, (245 - 57 - len(str(self.ziel))) // len(teile) - 1)) if WINDOWS else 50
        verzeichnis = self.ziel.joinpath("Mails", *(sauber(t, je_ordner) for t in teile), f"{datum.year:04d}")
        laenge = 245 - len(str(verzeichnis)) if WINDOWS else 999
        kopf, ende = f"{datum:%Y-%m-%d_%H%M}", f"_{uid}"
        mitte = kuerzen(f"_{sauber(absender, 30)}_{sauber(betreff, 65, 'ohne Betreff')}",
                        max(0, min(97, laenge - len(kopf) - len(ende) - 4)))
        return verzeichnis / (kopf + mitte.rstrip(" ._") + ende + ".eml")

    def _schreiben(self, pfad, inhalt, summe, vergeben):
        """Schreibt erst eine .teil-Datei. So gibt es nie eine halbe .eml-Datei."""
        self._kennung_pruefen()
        try:
            pfad.parent.mkdir(parents=True, exist_ok=True)
            frei, nr = pfad, 1
            while frei.exists():
                if hashlib.sha256(frei.read_bytes()).hexdigest() == summe and not vergeben(frei):
                    return frei
                nr += 1
                frei = pfad.with_name(f"{pfad.stem}_{nr}.eml")
            self.platz_pruefen(len(inhalt))
            ersetzen(frei, inhalt)
            return frei
        except OSError as fehler:
            self._einordnen(fehler)

    def _anhaengen(self, eintrag):
        self._kennung_pruefen()
        try:
            with open(self.standdatei, "ab+") as datei:
                if datei.tell() and datei.seek(-1, os.SEEK_END) >= 0 and datei.read(1) != b"\n":
                    datei.write(b"\n")
                datei.write(json.dumps(eintrag, ensure_ascii=False).encode("utf-8") + b"\n")
        except OSError as fehler:
            self._einordnen(fehler)

    def festschreiben(self):
        """Erst danach steht der Stand sicher auf dem Laufwerk und nicht nur im Zwischenspeicher von Windows."""
        try:
            if self.standdatei.exists():
                with open(self.standdatei, "rb+") as datei:
                    os.fsync(datei.fileno())
        except OSError as fehler:
            raise ZielFehler(f"Auf das Laufwerk kann nicht geschrieben werden: {fehler}") from fehler

    def _einordnen(self, fehler):
        """Ist das ganze Laufwerk weg oder voll, oder klemmt nur diese eine Datei?"""
        if fehler.errno in (errno.ENOSPC, errno.EDQUOT):
            raise ZielFehler(f"Auf das Laufwerk kann nicht geschrieben werden: {fehler}") from fehler
        self.pruefen()
        raise EinzelFehler(f"Datei ließ sich nicht schreiben ({fehler})") from fehler

    def uebersicht(self):
        """Uebersicht.csv für Excel, neueste zuerst. Ergebnis: (Mails auf dem Laufwerk, dort fehlende, erneuert)."""
        def zelle(text):        # Excel darf Text aus fremden Mails nicht als Formel ausführen
            text = str(text)[:1000]
            return "'" + text if text.lstrip()[:1] in ("=", "+", "-", "@") else text
        # Jede Datei nur einmal, auch wenn GMX den Ordner neu nummeriert hat.
        alle = {e["datei"]: e for e in self.stand.values()}.values()
        eintraege = sorted(filter(self._datei_da, alle), key=lambda e: e["datum"], reverse=True)
        teil = self.ziel / "Uebersicht.teil"
        try:
            with open(teil, "w", encoding="utf-8-sig", newline="") as datei:
                tabelle = csv.writer(datei, delimiter=";")
                tabelle.writerow(["Datum", "Von", "An", "Betreff", "Anhänge", "Datei"])
                for e in eintraege:
                    datum = dt.datetime.fromisoformat(e["datum"]).strftime("%d.%m.%Y %H:%M")
                    tabelle.writerow([datum, *map(zelle, (e["von"], e["an"], e["betreff"], ", ".join(e["anhaenge"]))),
                                      e["datei"].replace("/", os.sep)])
            os.replace(teil, self.ziel / "Uebersicht.csv")
            erneuert = True
        except OSError as fehler:
            log.warning("Uebersicht.csv nicht erneuert: %s", fehler)
            erneuert = False
        # Verloren ist eine Mail nur, wenn auch keine andere Datei denselben Inhalt hat, etwa nach dem Verschieben.
        da = {e["sha256"]: e for e in eintraege}
        verloren = sum(not self._datei_da(e) and not (e["sha256"] in da and self._brauchbar(da[e["sha256"]])) for e in alle)
        return len(eintraege), verloren, erneuert

    def bericht(self, text):
        try:
            ersetzen(self.ziel / "Letzter-Lauf.txt", text.replace("\n", os.linesep).encode("utf-8-sig"))
            return True
        except OSError as fehler:
            log.warning("Letzter-Lauf.txt nicht erneuert, der Inhalt dort ist alt: %s", fehler)
            return False


# ---------------------------------------------------------------- Ablauf der Sicherung

class Lauf:
    """Stand der laufenden Sicherung."""

    def __init__(self):
        self.neu = 0
        self.bestand = {}            # Ordner -> (lesbarer Name, Anzahl, UIDVALIDITY, UIDs) im letzten Durchgang
        self.fehler = []             # Fehler ganzer Ordner im letzten Durchgang
        self.gescheitert = {}        # (Ordner, UIDVALIDITY, UID) -> Grund; in diesem Lauf nicht noch einmal versuchen
        self.andere_groesse = 0
        self.verschwunden = 0        # so viele Mails waren beim Abruf schon weg
        self.nochmal = True          # ein weiterer Durchgang ist nötig


def durchgang(postfach, ablage, lauf):
    """Geht einmal durch alle Ordner und holt, was auf dem Laufwerk fehlt."""
    vorher, lauf.bestand, lauf.fehler, lauf.nochmal = lauf.bestand, {}, [], False
    liste = postfach.ordnerliste()
    for stelle, (ordner, trenner) in enumerate(liste, 1):
        lesbar = "Posteingang" if ordner.upper() == "INBOX" else ordner_lesbar(ordner)
        zustand.update(schritt=f"Ordner {stelle} von {len(liste)}: {lesbar}", nr=0, von=0)
        try:
            anzahl, gueltig, groessen = postfach.ordner_oeffnen(ordner)
        except EinzelFehler as f:
            lauf.fehler.append(f"{lesbar}: {f}")
            lauf.bestand[ordner] = lesbar, 0, 0, None
            continue
        lauf.bestand[ordner] = lesbar, anzahl, gueltig, set(groessen)
        fehlend = [u for u in sorted(groessen)
                   if not ablage.gesichert(ordner, gueltig, u) and (ordner, gueltig, u) not in lauf.gescheitert]
        if fehlend:
            log.info("%s: %s Mails, davon neu: %s", lesbar, anzahl, len(fehlend))
        for nr, uid in enumerate(fehlend, 1):
            zustand.update(nr=nr, von=len(fehlend), neu=lauf.neu)
            try:
                mail, abweichend = postfach.mail_holen(uid), False
                if mail and len(mail[0]) != groessen[uid]:        # zur Sicherheit ein zweites Mal
                    erste, mail, abweichend = mail, postfach.mail_holen(uid), True
                    if mail and mail[0] != erste[0]:
                        raise EinzelFehler("GMX hat sie zweimal verschieden geliefert")
                if mail is None:            # inzwischen gelöscht oder verschoben, der nächste Durchgang klärt es
                    lauf.nochmal = True
                    lauf.verschwunden += 1
                    continue
                kurz = abweichend and len(mail[0]) < groessen[uid] and abgeschnitten(mail[0])
                lauf.neu += ablage.speichern(ordner, trenner, gueltig, uid, *mail, kurz)
                if not ablage.gesichert(ordner, gueltig, uid) and kurz:
                    raise EinzelFehler(f"Ihr fehlt das Ende. GMX nennt {groessen[uid]} Bytes, liefert aber nur {len(mail[0])}. "
                                       "Der nächste Lauf holt sie noch einmal")
                lauf.andere_groesse += abweichend
            except OrdnerFehler as f:
                lauf.fehler.append(f"{lesbar}: {f}")
                lauf.nochmal = True
                break
            except EinzelFehler as f:
                lauf.gescheitert[ordner, gueltig, uid] = f"{lesbar}, Mail Nr. {uid}: {f}"
            if nr % 50 == 0 or nr == len(fehlend):
                log.info("  %s: %s von %s geholt", lesbar, nr, len(fehlend))
        if len(groessen) < anzahl:
            lauf.fehler.append(f"{lesbar}: GMX meldet {anzahl} Mails, die Liste enthält nur {len(groessen)}")
    if lauf.bestand != vorher:
        lauf.nochmal = True


def bilanz(ablage, lauf):
    """Zählt zum Schluss auf dem Laufwerk nach. Ergebnis: (Zeile je Ordner, Fehler)."""
    ablage.aufnehmen()
    zeilen, fehler = [], list(lauf.fehler)
    for ordner, (lesbar, anzahl, gueltig, uids) in lauf.bestand.items():
        if uids is None:
            zeilen.append(f"{lesbar}: NICHT GESICHERT")
            continue
        fehlt = [(ordner, gueltig, u) for u in sorted(uids) if not ablage.gesichert(ordner, gueltig, u)]
        zeilen.append(f"{lesbar}: {max(anzahl, len(uids))} bei GMX, {len(uids) - len(fehlt)} gesichert")
        fehler += [lauf.gescheitert[k] for k in fehlt if k in lauf.gescheitert]
        offen = sum(k not in lauf.gescheitert for k in fehlt)
        if offen:
            fehler.append(f"{lesbar}: {offen} Mails fehlen auf dem Laufwerk. Kommt das öfter vor, löscht sie "
                          "vielleicht der Virenscanner")
    for (ordner, gueltig, uid), grund in lauf.gescheitert.items():
        uids = lauf.bestand[ordner][3] if ordner in lauf.bestand and lauf.bestand[ordner][2] == gueltig else ()
        if uids is not None and uid not in uids and not ablage.gesichert(ordner, gueltig, uid):
            fehler.append(f"{grund}. Jetzt ist sie bei GMX nicht mehr in diesem Ordner")
    if ablage.unlesbar:
        fehler.append(f"{ablage.unlesbar} gesicherte Dateien ließen sich nicht nachlesen, siehe protokoll.log")
    return zeilen, fehler


def sichern(einstellungen, kennwort):
    """Sichert alles, was noch fehlt. Ergebnis: True, wenn die Sicherung vollständig ist."""
    ablage = Ablage(einstellungen["ziel"], einstellungen["kennung"])
    zustand.update(schritt="Gesicherte Mails werden geprüft")
    ablage.laden()
    zustand.update(schritt="Verbindung zu GMX")
    beginn = dt.datetime.now()
    postfach = Postfach(einstellungen["adresse"], kennwort)
    lauf, abbruch = Lauf(), None
    try:
        postfach.verbinden()
        # Während der Sicherung kann jemand Mails verschieben. Fertig ist sie erst,
        # wenn zwei Durchgänge hintereinander dasselbe Postfach gesehen haben.
        for nr in range(1, DURCHGAENGE + 1):
            log.info("Durchgang %s", nr)
            durchgang(postfach, ablage, lauf)
            if not lauf.nochmal:
                break
        else:
            lauf.fehler.append("Im Postfach hat sich die ganze Zeit etwas geändert. Den Rest holt der nächste Lauf")
    except Abbruch as f:
        abbruch = f
    finally:
        postfach.trennen()

    zustand.update(schritt="Zum Schluss wird nachgezählt", nr=0, von=0)
    ablage.pruefen()             # Laufwerk weg oder vertauscht: dort auch keinen Bericht schreiben
    ablage.festschreiben()
    zeilen, fehler = bilanz(ablage, lauf)
    gesamt, verloren, erneuert = ablage.uebersicht()
    ergebnis = "ABGEBROCHEN" if abbruch else "UNVOLLSTÄNDIG" if fehler else "vollständig"
    if verloren:
        ergebnis += f", ABER {verloren} früher gesicherte Mails fehlen auf dem Laufwerk oder sind beschädigt"
    text = [f"GMX-Sicherung {einstellungen['adresse']}",
            f"Lauf vom {beginn:%d.%m.%Y %H:%M:%S} bis {dt.datetime.now():%H:%M:%S}", "",
            f"Ergebnis: {ergebnis}", f"Neu gesichert: {lauf.neu}", f"Insgesamt auf dem Laufwerk: {gesamt}", "",
            *zeilen]
    if lauf.andere_groesse:
        text += ["", f"Hinweis: Bei {lauf.andere_groesse} neuen Mails nennt GMX eine andere Größe, als es liefert. "
                     "Sie kamen zweimal gleich an und sind so gespeichert."]
    if lauf.verschwunden:
        text += ["", f"Hinweis: {lauf.verschwunden}-mal war eine Mail schon gelöscht oder verschoben, bevor sie geholt war."]
    if not erneuert:
        text += ["", "Hinweis: Uebersicht.csv ist nicht auf dem neuesten Stand. War sie in Excel offen?"]
    if abbruch or fehler:
        text += ["", "Probleme:", *([str(abbruch)] if abbruch else []), *fehler[:200]]
        if len(fehler) > 200:
            text.append(f"... und {len(fehler) - 200} weitere")
    berichtet = ablage.bericht("\n".join(text) + "\n")
    zustand.update(neu=lauf.neu, gesamt=gesamt, verloren=verloren, probleme=len(fehler), bericht=berichtet)
    for f in fehler[:20]:
        log.warning("%s", f)
    log.info("Ergebnis: %s. Neu gesichert: %s, insgesamt: %s, Probleme: %s", ergebnis, lauf.neu, gesamt,
             len(fehler) + bool(abbruch))
    if not (erneuert and berichtet):
        ablage.pruefen()         # nur in Excel geöffnet, oder ist das Laufwerk weg?
    if abbruch:
        raise abbruch
    return not fehler


@contextlib.contextmanager
def sperre(name, text):
    """Verhindert, dass etwas zweimal zugleich läuft. Sie endet mit dem Programm, auch nach einem Absturz."""
    with open(PROGRAMM / name, "a+b") as datei:
        datei.seek(0)
        try:
            if WINDOWS:
                import msvcrt
                msvcrt.locking(datei.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(datei, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as fehler:
            raise LaeuftSchon(text) from fehler
        yield


def _zustand_schreiben():
    teil = PROGRAMM / "zustand.teil"
    teil.write_text(json.dumps({**zustand, "zeit": time.time()}), "utf-8")
    os.replace(teil, PROGRAMM / "zustand.json")


def zustand_lesen():
    try:
        stand = json.loads((PROGRAMM / "zustand.json").read_text("utf-8"))
        return stand if isinstance(stand, dict) else {}
    except (OSError, ValueError):
        return None          # wird gerade geschrieben oder gibt es noch nicht


@contextlib.contextmanager
def herzschlag(kennung):
    """Schreibt jede Sekunde nach zustand.json, wie weit die Sicherung ist. Das Fenster liest dort mit."""
    fertig = threading.Event()

    def schlagen():
        while True:
            with contextlib.suppress(OSError):      # das Fenster liest gerade
                _zustand_schreiben()
            if fertig.wait(1):
                return

    alt = zustand_lesen() or {}
    zustand.clear()
    zustand.update(verloren=0, verlust_gemeldet=alt.get("verlust_gemeldet", 0) if alt.get("kennung") == kennung else 0)
    zustand.update(kennung=kennung, laeuft=True, beginn=time.time(), schritt="Sicherung startet")
    faden = threading.Thread(target=schlagen, daemon=True)
    faden.start()
    try:
        yield
    except Abbruch as fehler:
        zustand.update(fehler=str(fehler))
        raise
    except BaseException as fehler:
        zustand.update(fehler=f"Unerwarteter Fehler: {fehler!r}")
        raise
    finally:
        fertig.set()
        faden.join()
        zustand.update(laeuft=False)
        for _ in range(20):
            try:
                _zustand_schreiben()
                break
            except OSError:
                time.sleep(0.1)


@contextlib.contextmanager
def wach():
    """Hält den PC wach, solange gesichert wird. Der Bildschirm darf ausgehen."""
    if WINDOWS:
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(0x80000001))
    try:
        yield
    finally:
        if WINDOWS:
            ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(0x80000000))


# ---------------------------------------------------------------- Windows: Zugang und tägliche Aufgabe

class _Block(ctypes.Structure):
    _fields_ = [("laenge", wintypes.DWORD), ("daten", ctypes.POINTER(ctypes.c_char))]


def _windows_schutz(daten, verschluesseln):
    """DPAPI: Nur dieses Windows-Konto auf diesem PC kann die Daten wieder lesen."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes, kernel32.LocalFree.restype = [ctypes.c_void_p], ctypes.c_void_p
    aufruf = crypt32.CryptProtectData if verschluesseln else crypt32.CryptUnprotectData
    zeiger = ctypes.POINTER(_Block)
    aufruf.argtypes = [zeiger, ctypes.c_void_p, zeiger, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, zeiger]
    aufruf.restype = wintypes.BOOL
    puffer = ctypes.create_string_buffer(daten, len(daten))
    ein = _Block(len(daten), ctypes.cast(puffer, ctypes.POINTER(ctypes.c_char)))
    aus = _Block()
    if not aufruf(ctypes.byref(ein), None, None, None, None, 1, ctypes.byref(aus)):    # 1 = ohne Fenster
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(aus.daten, aus.laenge)
    finally:
        kernel32.LocalFree(aus.daten)


def kennwort_speichern(kennwort):
    if WINDOWS:
        ersetzen(PROGRAMM / "zugang.bin", _windows_schutz(kennwort.encode("utf-8"), True))


def kennwort_laden():
    if not WINDOWS:
        return getpass.getpass("App-Passwort: ")
    try:
        return _windows_schutz((PROGRAMM / "zugang.bin").read_bytes(), False).decode("utf-8")
    except OSError as fehler:
        raise AnmeldeFehler("Das gespeicherte App-Passwort ist nicht lesbar. Bitte die Einrichtung "
                            "noch einmal starten.") from fehler


def powershell(befehl, **werte):
    """Werte gehen als Umgebungsvariablen hinein, damit Sonderzeichen in Pfaden nichts anrichten."""
    try:
        lauf = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                               "$ErrorActionPreference = 'Stop'; " + befehl],
                              env={**os.environ, **werte}, capture_output=True, text=True, timeout=120,
                              encoding="oem", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired as fehler:
        raise Abbruch("Windows antwortet nicht. Bitte den PC neu starten und es noch einmal versuchen.") from fehler
    if lauf.returncode:
        raise Abbruch("Windows hat einen Schritt abgelehnt: " + " ".join(lauf.stderr.split())[:400])
    return lauf.stdout.strip()


def pythonw():
    ohne_konsole = Path(sys.executable).with_name("pythonw.exe")
    return str(ohne_konsole if ohne_konsole.exists() else sys.executable)


def _aktion():
    return {"GMX_PY": pythonw(), "GMX_ARG": f'"{Path(__file__).resolve()}" sichern --automatisch', "GMX_NAME": AUFGABE}


def aufgabe_pflegen(uhrzeit):
    """Legt die Aufgabe neu an, wenn sie fehlt, abgeschaltet ist, anders eingestellt oder auf ein altes Programm zeigt."""
    if powershell("$a = Get-ScheduledTask | Where-Object TaskName -eq $env:GMX_NAME; "
                  "if ($a -and $a.State -ne 'Disabled' -and $a.Actions[0].Execute -eq $env:GMX_PY "
                  "-and $a.Actions[0].Arguments -eq $env:GMX_ARG -and $a.Triggers[0].Enabled "
                  "-and $a.Triggers[0].DaysInterval -eq 1 "
                  "-and ([datetime]$a.Triggers[0].StartBoundary).ToString('HH:mm') -eq $env:GMX_ZEIT) { 'gut' }",
                  GMX_ZEIT=uhrzeit, **_aktion()) != "gut":
        aufgabe_anlegen(uhrzeit)


def aufgabe_gehoert_anderen():
    """Nach dem Wechsel von der ZIP- zur Setup-Fassung darf das alte Entfernen.cmd nichts mehr anfassen."""
    return powershell("$a = Get-ScheduledTask | Where-Object TaskName -eq $env:GMX_NAME; "
                      "if ($a -and $a.Actions[0].Arguments -ne $env:GMX_ARG) { 'anders' }", **_aktion()) == "anders"


def aufgabe_anlegen(uhrzeit):
    powershell(
        "$a = New-ScheduledTaskAction -Execute $env:GMX_PY -Argument $env:GMX_ARG -WorkingDirectory $env:GMX_DIR; "
        "$t = New-ScheduledTaskTrigger -Daily -At $env:GMX_ZEIT; "
        "$t.StartBoundary = ([datetime]$env:GMX_ZEIT).ToString('s'); "       # Ortszeit, auch nach der Zeitumstellung
        "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Days 3); "
        "$u = [Security.Principal.WindowsIdentity]::GetCurrent().Name; "
        "$p = New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited; "
        "Register-ScheduledTask -TaskName $env:GMX_NAME -Action $a -Trigger $t -Settings $s -Principal $p -Force "
        "| Out-Null",
        GMX_DIR=str(PROGRAMM), GMX_ZEIT=uhrzeit, **_aktion())


def aufgabe_starten():
    powershell("Start-ScheduledTask -TaskName $env:GMX_NAME", GMX_NAME=AUFGABE)


def aufgabe_entfernen():
    powershell("$a = Get-ScheduledTask | Where-Object TaskName -eq $env:GMX_NAME; "
               "if ($a) { $a | Stop-ScheduledTask; $a | Unregister-ScheduledTask -Confirm:$false }", GMX_NAME=AUFGABE)


def fenster_zeigen():
    if WINDOWS:
        subprocess.Popen([pythonw(), str(Path(__file__).resolve().with_name("gmx_fenster.py"))])


class _Laufwerk:
    """Ein angeschlossenes Laufwerk, wie es im Fenster zur Auswahl steht."""

    def __init__(self, wurzel, name="", dateisystem="", frei=None, netz=False):
        self.wurzel, self.dateisystem, self.frei, self.netz = wurzel, dateisystem, frei, netz
        self.name = name or "Laufwerk"
        self.system = wurzel[:2].upper() == os.environ.get("SystemDrive", "C:").upper()
        self.fat = dateisystem.upper().startswith("FAT")


def laufwerk_ansehen(wurzel):
    """Name, Dateisystem und freier Platz. Ohne eingelegten Datenträger bleibt alles leer."""
    if not WINDOWS:
        return _Laufwerk(wurzel)
    ctypes.windll.kernel32.SetErrorMode(1)       # kein Windows-Fenster „Bitte Datenträger einlegen“
    name, system = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
    if not ctypes.windll.kernel32.GetVolumeInformationW(wurzel, name, 261, None, None, None, system, 261):
        return _Laufwerk(wurzel)
    try:
        frei = shutil.disk_usage(wurzel).free
    except OSError:
        frei = None
    return _Laufwerk(wurzel, name.value, system.value, frei, ctypes.windll.kernel32.GetDriveTypeW(wurzel) == 4)


def laufwerksbuchstaben():
    if not WINDOWS:
        return []
    bits = ctypes.windll.kernel32.GetLogicalDrives()
    wurzeln = [f"{chr(65 + i)}:\\" for i in range(26) if bits >> i & 1]
    return [w for w in wurzeln if ctypes.windll.kernel32.GetDriveTypeW(w) in (2, 3, 4)]    # ohne CD und RAM-Disk


# ---------------------------------------------------------------- Befehle

def ziel_pruefen(ziel, adresse):
    """Taugt der Ordner? Ergebnis: Kennung einer früheren Sicherung desselben Postfachs oder None."""
    if not ziel.is_absolute():
        raise ZielFehler("Bitte ein Laufwerk oder einen Ordner auswählen.")
    if len(str(ziel)) > 100:
        raise ZielFehler("Der Pfad ist zu lang für Windows. Bitte höchstens 100 Zeichen.")
    if {PROGRAMM, Path(__file__).resolve().parent} & {ziel, *ziel.parents}:
        raise ZielFehler("In diesem Ordner liegt das Programm. Bitte einen anderen auswählen.")
    marke = Ablage(ziel, "").marke
    try:
        if marke.exists():
            alt = json.loads(marke.read_text("utf-8"))
            if alt["adresse"] != adresse:
                raise ZielFehler(f"In {ziel} liegt schon die Sicherung von {alt['adresse']}.")
            return alt["kennung"]
        if not Path(ziel.anchor).exists():
            raise ZielFehler(f"Das Laufwerk {ziel.anchor} ist nicht da.")
        if laufwerk_ansehen(ziel.anchor).fat:
            raise ZielFehler(f"Das Laufwerk {ziel.anchor} ist mit FAT32 formatiert. Dort passen zu wenige Dateien in "
                             "einen Ordner. Bitte ein Laufwerk mit NTFS oder exFAT nehmen.")
        # Nach einem Abbruch beim Anlegen darf ein leerer Ordner _verwaltung übrig sein.
        reste = [marke.parent, marke.with_name(marke.name + ".teil")]
        if any(p not in reste for o in (ziel, marke.parent) if o.exists() for p in o.iterdir()):
            raise ZielFehler(f"Der Ordner {ziel} ist nicht leer. Bitte einen neuen Ordner auswählen.")
    except (OSError, ValueError, KeyError, TypeError) as fehler:
        raise ZielFehler(f"Der Ordner {ziel} ist nicht lesbar: {fehler}") from fehler
    return None


def ziel_finden(einstellungen):
    """Windows gibt einem USB-Laufwerk manchmal einen anderen Buchstaben. Die Kennung verrät, welches es ist."""
    ziel = Path(einstellungen["ziel"])
    for wurzel in (ziel.anchor, *laufwerksbuchstaben()):
        kandidat = Path(wurzel, *ziel.parts[1:])
        with contextlib.suppress(ZielFehler):
            Ablage(kandidat, einstellungen["kennung"])._kennung_pruefen()
            return str(kandidat)
    return None


def ziel_anlegen(ziel, adresse, behalten=None):
    """Eine neu ausgewählte Sicherung bekommt immer eine neue Kennung. Sonst wären eine von Hand kopierte und ihr Original
    nicht zu unterscheiden. Sie wird beim nächsten Lauf ganz nachgelesen."""
    vorhanden = ziel_pruefen(ziel, adresse)
    kennung = vorhanden if vorhanden == behalten else None
    if kennung is None:
        kennung, marke = uuid.uuid4().hex, Ablage(ziel, "").marke
        try:
            marke.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(FileNotFoundError):
                marke.with_name("geprueft").unlink()
            ersetzen(marke, json.dumps({"adresse": adresse, "kennung": kennung}).encode("utf-8"))
        except OSError as fehler:
            raise ZielFehler(f"Der Ordner {ziel} ließ sich nicht anlegen: {fehler}") from fehler
    return kennung


def einstellungen_laden():
    try:
        einstellungen = json.loads((PROGRAMM / "einstellungen.json").read_text("utf-8"))
        return {name: str(einstellungen[name]) for name in ("adresse", "ziel", "kennung", "uhrzeit")}
    except (OSError, ValueError, KeyError, TypeError) as fehler:
        raise Abbruch("Die Sicherung ist nicht eingerichtet.") from fehler


def einrichten(adresse, ziel, kennwort, uhrzeit="12:00", bisher=None, melden=lambda text: None):
    """Prüft erst alles, speichert es dann und legt die tägliche Aufgabe an. Leeres Kennwort: das alte bleibt.

    `bisher` ist die Kennung, die im Ziel schon liegen muss, wenn es nicht neu ausgewählt wurde.
    """
    adresse, ziel = adresse.strip().lower(), Path(ziel)
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]+", adresse):
        raise Abbruch("Bitte die ganze GMX-Adresse eingeben.")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", uhrzeit):
        raise Abbruch("Bitte die Uhrzeit so angeben: 12:00")
    with sperre("laeuft.lock", "Gerade läuft eine Sicherung. Bitte warten, bis sie fertig ist."):
        def laufwerk():
            with contextlib.suppress(OSError):
                return ziel_pruefen(ziel, adresse), os.stat(ziel.anchor).st_dev
        vorher = laufwerk()
        if bisher and (not vorher or vorher[0] != bisher):
            raise ZielFehler("Das Laufwerk wurde gewechselt. Bitte noch einmal auswählen.")
        melden("Anmeldung bei GMX")
        kennwort = kennwort.strip() or kennwort_laden()
        postfach = Postfach(adresse, kennwort, geduldig=False)
        try:
            postfach.verbinden()
            postfach.ordnerliste()
        finally:
            postfach.trennen()
        if laufwerk() != vorher:
            raise ZielFehler("Das Laufwerk wurde gewechselt. Bitte noch einmal auswählen.")
        melden("Tägliche Sicherung wird angelegt")
        einstellungen = {"adresse": adresse, "ziel": str(ziel), "kennung": ziel_anlegen(ziel, adresse, bisher),
                         "uhrzeit": uhrzeit}
        Ablage(ziel, einstellungen["kennung"]).pruefen()
        aufgabe_anlegen(uhrzeit)
        kennwort_speichern(kennwort)
        ersetzen(PROGRAMM / "einstellungen.json", json.dumps(einstellungen, ensure_ascii=False, indent=2).encode("utf-8"))


def befehl_sichern(automatisch):
    kennung, vollstaendig, verlust = None, False, False
    try:
        with sperre("laeuft.lock", "Es läuft schon eine Sicherung."):
            einstellungen = einstellungen_laden()
            kennung = einstellungen["kennung"]
            with herzschlag(kennung), wach():
                if automatisch:       # Nach dem Aufwachen braucht ein Netzlaufwerk manchmal etwas.
                    for _ in range(LAUFWERK_SUCHEN):
                        gefunden = ziel_finden(einstellungen)
                        if gefunden:
                            einstellungen["ziel"] = gefunden
                            break
                        zustand.update(schritt=f"Das Laufwerk mit {einstellungen['ziel']} ist nicht da. Bitte anschließen, "
                                               "dann geht es von selbst weiter.")
                        time.sleep(10)
                try:
                    vollstaendig = sichern(einstellungen, kennwort_laden())
                finally:              # Verlorene Mails sofort melden, aber nicht jeden Tag wieder
                    if automatisch and "gesamt" in zustand:
                        verlust = zustand["verloren"] > zustand["verlust_gemeldet"]
                        zustand["verlust_gemeldet"] = zustand["verloren"]
                if vollstaendig:
                    with contextlib.suppress(OSError):
                        ersetzen(PROGRAMM / "letzter_erfolg", kennung.encode("ascii"))
        if verlust:
            fenster_zeigen()
        elif automatisch and not vollstaendig:
            warnen(kennung)
        return 0 if vollstaendig else 1
    except Exception as fehler:
        if verlust:
            fenster_zeigen()
        elif automatisch and not isinstance(fehler, LaeuftSchon):
            warnen(kennung)
        raise


def letzter_erfolg(kennung):
    """Zeitpunkt der letzten vollständigen Sicherung in diesen Ordner in Sekunden oder None."""
    datei = PROGRAMM / "letzter_erfolg"
    try:
        return datei.stat().st_mtime if datei.read_text("ascii") == kennung else None
    except (OSError, ValueError):
        return None


def warnen(kennung):
    """Öffnet das Fenster, aber erst, wenn es mehrere Tage nicht geklappt hat."""
    if time.time() - (letzter_erfolg(kennung) or 0) >= WARNUNG_NACH_TAGEN * 86400:
        fenster_zeigen()


def nachsehen():
    """Läuft bei jeder Anmeldung. Bemerkt auch, wenn die Windows-Aufgabe gar nicht mehr startet."""
    time.sleep(3600)         # nach dem Urlaub darf die Sicherung erst nachgeholt werden
    try:
        einstellungen = einstellungen_laden()
    except Abbruch:
        return 0
    with contextlib.suppress(Abbruch):
        aufgabe_pflegen(einstellungen["uhrzeit"])
    stand = zustand_lesen() or {}
    if not (stand.get("laeuft") and time.time() - stand.get("zeit", 0) < 60):
        warnen(einstellungen["kennung"])
    return 0


def entfernen():
    ordner = "Der Ordner mit diesem Programm kann jetzt weg. Vorher bitte nachsehen, dass keine Mails darin liegen."
    if WINDOWS and aufgabe_gehoert_anderen():
        print(f"Die Sicherung gehört inzwischen zu einer anderen Installation und läuft weiter.\n{ordner}")
        return 0
    for name in ("zugang.bin", "einstellungen.json"):
        with contextlib.suppress(FileNotFoundError):
            (PROGRAMM / name).unlink()
    if WINDOWS:
        aufgabe_entfernen()
        # Offenes Fenster und Autostart beenden, sonst bleiben Dateien liegen.
        powershell("Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $env:GMX_ICH -and $_.ExecutablePath "
                   "-and [IO.Path]::GetDirectoryName($_.ExecutablePath) -eq $env:GMX_DIR "
                   "-and $_.CommandLine -match 'gmx_(fenster|sicherung)\\.py' } | "
                   "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
                   GMX_ICH=str(os.getpid()), GMX_DIR=str(Path(sys.executable).parent))
    print("Aufgabe und Zugang sind gelöscht. Die gesicherten Mails liegen weiter auf dem Laufwerk.\n"
          f"Bitte auch das App-Passwort bei GMX löschen.\n{ordner}")
    return 0


def protokoll_oeffnen(name):
    PROGRAMM.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    # delay: Lässt sich die Datei nicht öffnen, wird trotzdem gesichert, nur ohne Protokoll.
    datei = logging.handlers.RotatingFileHandler(PROGRAMM / name, maxBytes=1_000_000, backupCount=2, encoding="utf-8",
                                                 delay=True)
    datei.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(datei)


def main(argumente=None):
    parser = argparse.ArgumentParser(description="Sichert alle E-Mails eines GMX-Postfachs als .eml-Dateien.")
    parser.add_argument("befehl", choices=("sichern", "entfernen", "nachsehen"))
    parser.add_argument("--automatisch", action="store_true", help=argparse.SUPPRESS)
    wahl = parser.parse_args(argumente)

    protokoll_oeffnen("protokoll.log")
    if sys.stdout:            # pythonw hat keine Konsole
        with contextlib.suppress(AttributeError, ValueError):
            sys.stdout.reconfigure(errors="replace")
        konsole = logging.StreamHandler(sys.stdout)
        konsole.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(konsole)
    try:
        return {"entfernen": entfernen, "nachsehen": nachsehen,
                "sichern": lambda: befehl_sichern(wahl.automatisch)}[wahl.befehl]()
    except Abbruch as fehler:
        log.error("ABGEBROCHEN: %s", fehler)
        return 2
    except KeyboardInterrupt:
        log.error("Angehalten. Beim nächsten Start geht es dort weiter.")
        return 2
    except Exception:
        log.exception("Unerwarteter Fehler")
        return 3


if __name__ == "__main__":
    sys.exit(main())
