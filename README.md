# GMX-Sicherung

Speichert alle Mails eines GMX-Postfachs samt Anhängen auf ein Laufwerk, danach jeden Tag von selbst.
Für Windows 10 und 11. Bei GMX wird nur gelesen, nichts gelöscht oder verschoben.

## [⬇ Herunterladen](https://github.com/alsharmani0/gmx-sicherung/releases/latest/download/GMX-Sicherung-Setup.exe)

1. **Datei herunterladen und doppelklicken.** Warnt Windows: *Weitere Informationen* > *Trotzdem ausführen*.
   Danach öffnet sich ein Fenster.
2. **GMX öffnen** anklicken und anmelden. Oben auf die Initialen klicken, dann:
   - *E-Mail-Einstellungen* > *E-Mail empfangen* > *POP3/IMAP* > einschalten
   - *Account verwalten* > *Login & Sicherheit* > *App-Passwörter* > neues anlegen und kopieren
3. **GMX-Adresse und App-Passwort eintragen, Laufwerk auswählen, „Einrichten und sichern“ anklicken.**

Mehr ist nicht zu tun. Steht im Fenster „Alles gesichert“, ist alles fertig. Beim ersten Mal kann das Stunden dauern. Sobald dort
„Sicherung läuft“ steht, kann das Fenster zu. Der PC muss an bleiben.

![Das Fenster](windows/fenster.png)

## Gut zu wissen

- Die Sicherung läuft jeden Tag, wenn der PC an und dasselbe Windows-Konto angemeldet ist. War er aus, holt sie es nach.
  Klappt es drei Tage lang nicht, öffnet sich das Fenster von selbst.
- Auf dem Laufwerk liegt jede Mail als eigene Datei (`.eml`), nach Ordner und Jahr sortiert. `Uebersicht.csv` ist
  eine Liste für Excel, `Letzter-Lauf.txt` der letzte Bericht.
- Das Laufwerk braucht NTFS oder exFAT, nicht FAT32.
- Was bei GMX gelöscht wird, bleibt in der Sicherung.
- Anderes Laufwerk: im Fenster unter *Einstellungen* auswählen. Es lädt dann alles neu, von Hand kopieren ist nicht nötig.
- Die Mails liegen unverschlüsselt auf dem Laufwerk. Das App-Passwort speichert Windows verschlüsselt, nur für dieses
  Windows-Konto.
- Das ist eine Sicherungskopie, kein Archiv nach den Regeln des Finanzamts (GoBD).
- Entfernen: Windows-*Einstellungen* > *Apps* > *GMX-Sicherung* > *Deinstallieren*. Die Mails bleiben. Danach das
  App-Passwort bei GMX löschen.

## Wenn Windows die Datei ganz blockiert

Ist „Smart App Control“ an, lässt Windows 11 Setup-Dateien ohne gekaufte Signatur nicht zu. Ausschalten ist nicht
nötig, aus der ZIP-Datei läuft das Programm trotzdem (ab Version 1.1):

1. [ZIP-Datei](https://github.com/alsharmani0/gmx-sicherung/releases/latest/download/GMX-Sicherung.zip) laden.
   Rechtsklick > *Eigenschaften*. Steht unten *Zulassen*, dort anhaken > *OK*. Sonst blockiert Windows auch den Inhalt.
2. Erst dann: Rechtsklick > *Alle extrahieren*. Den Ordner dorthin legen, wo er bleiben kann, und später nicht verschieben.
3. Darin `Starten.cmd` doppelklicken. So öffnet sich das Fenster auch später wieder.

Zum Entfernen erst `Entfernen.cmd` starten, dann den Ordner löschen. Vorher nachsehen, dass keine Mails darin liegen.

Wer Version 1.1 oder neuer mit der Setup-Datei installiert hat, kann Smart App Control danach wieder einschalten, das
Programm läuft weiter. Nur zum Aktualisieren und Deinstallieren muss es kurz aus sein. Auf älteren Ständen von Windows 11
bietet Windows das Einschalten nicht mehr an, sobald es einmal aus war. Dann zuerst alle Windows-Updates installieren.

## Für Entwickler

Python ab 3.9 ohne weitere Pakete. `gmx_sicherung.py` sichert, `gmx_fenster.py` ist das Fenster. Tests:
`python3 -m unittest`. GitHub Actions baut die Setup-Datei und bedient sie auf Windows mit Maus und Tastatur gegen
einen nachgebauten Mailserver (`windows/probe*.p*`). Eine neue Fassung entsteht mit einem Tag wie `v1.1`.
