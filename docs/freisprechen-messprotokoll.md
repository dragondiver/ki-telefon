# Freisprechen über Elektra: Messprotokoll M3 und M5

Gehört zu ki-telefon#8. Florian hat am 16.12.2026 entschieden: M3 und M5 werden
gemessen, das Ruckeln wird nur nach Gehör beurteilt. M1, M2 und M4 sind am
20.09.2026 gemessen. Die Messungen laufen am Gerät und sind Handproben; kein
Skript ersetzt sie. Dauer etwa 15 Minuten.

## Vorher

1. Elektra und nicht das Küchen-Display muss das Gerät bekommen. Das Display im
   Ruhebildschirm lassen und kurz vorher kein Gespräch dort führen. Das Telefon
   schickt `verleihen` ohne Gerätename, die Bridge wählt das Gerät mit dem
   letzten Gespräch.
2. Elektra ist an, im WLAN und im Leerlauf (kein Radio, kein eigenes Gespräch).
3. Auf dem Pi das Log mitlesen (Florian, Terminal auf telefon-ki):

   ```
   journalctl -u kitelefon -f | grep -E "Verleih|Netz-Audio|Waehlscheibe|Freisprechen|Gerät"
   ```

   Die Zeilen, auf die es ankommt: `Gerät verliehen`, `Gerät zurückgegeben`,
   `Waehlscheibe: Ziffer 1 — Freisprechen ein`, `... — zurueck zum Hoerer`,
   `Netz-Audio verloren — zurueck zum Hoerer (#38)`, `Verleih beendet: <Grund>`,
   `Mikro-Wachhund: ... kein Neuleihen, zurueck zum Hoerer (#92)`.

## M3: Ziffer 1 im Gespräch

1. Die Telefon-KI anrufen, kurz ein paar Sätze wechseln.
2. An der Wählscheibe die 1 wählen. Erwartet: Das Gespräch läuft ohne Abbruch
   auf Elektra weiter; im Log `Freisprechen ein` und `Gerät verliehen`.
3. Auf Elektra ein, zwei Sätze mit der Figur reden.
4. Noch einmal die 1. Erwartet: zurück im Hörer, das Gespräch läuft weiter; im
   Log `zurueck zum Hoerer` und `Gerät zurückgegeben`.
5. Wieder die 1 (zurück auf Elektra), dann am Hörer auflegen. Erwartet: das
   Gespräch endet, Elektra ist frei. Prüfen: Elektra reagiert danach wieder auf
   das Wort, Log `Gerät zurückgegeben`.

Bestanden, wenn 2, 4 und 5 so eintreten.

## M5: Elektra verliert die Verbindung

1. Die Telefon-KI anrufen, mit der 1 auf Elektra schalten (wie M3, Schritt 2).
2. Elektra vollständig ausschalten (sie hat einen Akku, das Netzteil abziehen
   reicht nicht) oder das WLAN abschalten, während die
   Figur redet oder auf eine Antwort wartet.
3. Erwartet: Das Gespräch fällt in den Hörer zurück und geht dort weiter. Die
   Bridge hält das Gerät noch etwa 40 s für verbunden, deshalb kommt kein
   `Verleih beendet`. Im Log steht stattdessen
   `Mikro-Wachhund: ... kein Mikrofon-Frame auf dem Netz-Audio — kein Neuleihen,
   zurueck zum Hoerer (#92)`, danach `Netz-Audio verloren — zurueck zum Hoerer`
   und `Gerät zurückgegeben`. Es darf kein zweites `Gerät verliehen` und keine
   Ansage auf Elektra kommen. Mit der Stoppuhr notieren, wie lange es bis zum
   Rückfall dauert. Erwartet: 5 bis 8 s nach dem Ausschalten, wenn Elektra
   gerade zuhörte (5 s Schwelle plus bis zu 3 s Prüftakt). Stirbt sie mitten
   in einer Antwort: Rest der Antwort (nach Schätzung der geschickten
   Tonlänge) plus 3 s, danach noch einmal 5 bis 8 s. Das Telefon sieht das
   Gerät so lange als spielend und zählt die 5 s erst ab dem Ende der
   Wiedergabe.
4. Das Gespräch am Hörer normal beenden. Elektra wieder einschalten und prüfen,
   dass sie danach wieder auf das Wort reagiert und ein neues Freisprechen
   (M3, Schritt 2) geht.

Bestanden, wenn das Gespräch im Hörer weiterläuft und nicht hängt oder abbricht.

## Ruckeln und Dazwischenreden (nur nach Gehör)

Etwa drei Minuten Freisprechen aus zwei Metern. Dabei ins Wort fallen. Notieren:

- Knacksen in der Wiedergabe: ja/nein, wann
- Aussetzer direkt nach einer Antwort: ja/nein
- Beim Dazwischenreden: bricht die Figur ab oder spricht sie weiter?

Die Messung vom 20.09. lief vor der Vollduplex-Firmware. Ändert sich das Bild,
passt das README der rundfunk-Bridge ("halbduplex") an. Ruckeln allein ist ein
Fall für rundfunk (Firmware), nicht für dieses Repo.

## Ergebnis eintragen

Als Kommentar in ki-telefon#8 (oder Florian sagt es Claude, der schreibt es auf):

```
Messung <Datum>, Gerät Elektra
M3 Ziffer 1 hin / zurück / Auflegen: bestanden | nicht bestanden (Log-Zeile)
M5 Rückfall in den Hörer: bestanden | nicht bestanden, Dauer bis Rückfall: <s>
Ruckeln nach Gehör: Knacksen <ja/nein>, Aussetzer <ja/nein>, Dazwischenreden <Verhalten>
```

Bestehen M3 und M5, wird das Issue geschlossen. Zeigt eines einen Fehler, bekommt
es einen Auftrag mit Prüfkriterium.
