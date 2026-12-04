# LLM-Agenten-Forschungsradar

Der Sammler sucht täglich wissenschaftliche Veröffentlichungen zu LLM-Agenten und erzeugt einen maschinenlesbaren Index für das Freitagsbriefing. Der Katalog enthält Titel, Identifikatoren, bibliografische Ereignisse und Quelllinks. Er speichert keine Autorenlisten, E-Mail-Felder, Abstracts, Volltexte oder Zugangsdaten.

## Betrieb

Python 3.11 oder neuer unter Linux. Der Sammler verwendet die Standardbibliothek.

```bash
python3 -m unittest discover -s tests -v
python3 radar.py --verify
python3 radar.py --bootstrap
python3 radar.py
```

Der Initialabruf wertet den 28. November bis 4. Dezember 2026 aus. Der reguläre Abruf wiederholt täglich 30 Kalendertage in Europe/Berlin. Ein von GitHub geplanter Standard-Runner startet um 10:23 UTC. Der Workflow ist auf ein öffentliches Repository beschränkt. Quellfehler führen zu Exitcode 2 und bleiben in den Berichten erhalten. Die GitHub Action speichert diese Berichte, bevor sie den Teillauf als fehlerhaft meldet.

Kostenlose Schlüssel für OpenAlex und Semantic Scholar sind optional und werden, sofern vorhanden, aus GitHub Actions Secrets gelesen. Die übrigen Endpunkte werden öffentlich abgefragt. Ratenbegrenzungen und Verifikationspflichten erscheinen im Protokoll.

## Ergebnisse im Repository

| Pfad | Inhalt |
| --- | --- |
| `data/source-probes.json` | Liveproben für arXiv, Crossref, OpenAlex, Semantic Scholar, OpenReview und DBLP |
| `data/catalogue.json` | Quellenbeobachtungen mit Hash und Versionshistorie |
| `data/audits/` | Abdeckung, Roh- und Ausschlusszahlen pro Quelle und Abfrage |
| `data/windows/` | Treffergruppen mit Provenienz und offene Relevanz- oder Datierungsfälle |
| `data/briefing.json` | Wochenindex mit Abdeckungsstatus und Pfaden zu allen sieben Tagesdateien |
| `data/briefing/` | Tagesdateien mit Kandidaten und Links zur Originalquelle |

## Abdeckung

Die Ergebnisse umfassen die verfügbaren Seiten aller konfigurierten Suchen ohne Ausgabelimit für Treffer. Sie hängen von Suchbegriffen, Indexverzögerungen, Datumspräzision und Anbieterzugang ab. Crossref ergänzt bibliografische Titelabfragen, OpenReview ergänzt öffentlich zugängliche Datensätze für ausgewählte Konferenzen und ACL Anthology liefert Proceedings für ausgewählte Veranstaltungsreihen. Offizielle Institutsfeeds ergänzen Meldungen. Bei arXiv werden auch bereits bekannte IDs im rollierenden Fenster erneut abgefragt. Frühere, bislang unbekannte Arbeiten mit einer neuen Revision können fehlen. Jahr und Monat allein gelten nicht als Nachweis eines bestimmten Veröffentlichungstags. Der Freitagsindex trennt Veröffentlichungsereignisse von Metadatenereignissen.

Der tatsächliche Abnahmestand des Einrichtungsversuchs steht in `audit-2026-12-04.md` im Auslieferungspaket.
