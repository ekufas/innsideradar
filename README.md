# Innsideradar

**Nettside:** https://ekufas.github.io/innsideradar/ – viser neste handledag og hvilke aksjer modellen anbefaler å kjøpe og selge.

## Modellen (momentum + innsidekjøp)

- Score = momentum-persentil (kurs siste 12 mnd utenom siste måned) + inntil 50 poeng for innsidekjøp − 10 ved netto innsidesalg.
- Handler kun én dag per kvartal: første handelsdag etter siste handelsdag i mars, juni, september og desember.
- Antall aksjer = porteføljeverdi / 15 000 kr (maks 8). En aksje beholdes så lenge den er blant de 2 × N beste.
- Månedlig sparing går i et indeksfond og brukes ved neste handledag.
- Legg inn porteføljen din i `portfolio.yaml`, så viser nettsiden konkrete ordre (antall aksjer og beløp).
- Varsler (ntfy): en uke før handledagen (selg fondsandeler) og på kvartalets siste handelsdag (endelige ordre).

Innstillingene ligger under `model:` i `config.yaml`.

---

## Innsidedata (grunnlaget for innsidescoren)

Screener innsidehandler på Oslo Børs, Euronext Expand og Euronext Growth, og rangerer selskapene der innsiderne ser ut til å kjøpe fordi de mener aksjen er for billig.

Verktøyet henter alle meldinger om meldepliktig handel fra Newsweb, tolker dem og filtrerer bort støy (aksjeprogrammer, opsjoner, styrehonorar i aksjer, gaver og overføringer). Hver gjenværende handel får en score, og selskapene rangeres. Det lages rapporter for dag, uke, måned og år, og verktøyet kan sende push-varsel til mobilen.

> Dette er et screeningverktøy, ikke investeringsråd. Innsidere tar også feil.

## Hvordan scoren regnes ut

**Per handel (0–100):**

| Faktor | Vekt | Hvorfor |
|---|---:|---|
| Økning i egen beholdning | 25 | Et kjøp som dobler beholdningen viser mer overbevisning enn et som øker den med 2 % |
| Kjøpsbeløp (NOK, log-skala) | 20 | Kjøp som "svir" teller mest |
| Rolle | 15 | CEO/CFO > styreleder > styremedlem > øvrig ledelse > ansattvalgt |
| Kjøp etter kursfall | 15 | Innsiderne er uenige med markedet |
| Beløp mot daglig omsetning | 10 | Viser om kjøpet er uvanlig stort for akkurat denne aksjen |
| Lite selskap | 10 | Signalet er sterkest der analytikerdekningen er svakest |

Type handel gir en multiplikator: kjøp i markedet ×1, tegning i emisjon ×0,5, program eller annet ×0. Kjøp under 50 000 kr halveres. Rutinekjøp (samme innsider, samme måned flere år på rad) halveres også.

**Per selskap:** Selskapets score er den beste handelen pluss 25 % av den nest beste. Eldre kjøp teller gradvis mindre (halveringstid 60 dager). I tillegg:

- Bonus når flere ulike innsidere kjøper (klyngekjøp): +8, +14 eller +18
- Bonus når både ledelse og styre kjøper: +5
- Bonus når samme innsider kjøper på flere dager: +4
- Trekk for netto innsidesalg, flere selgere eller salg fra CEO/CFO
- Trekk hvis kursen allerede har steget mer enn 30 % siden første kjøp

Nivåer: **Sterkt** ≥ 70, **Moderat** ≥ 55, **Svakt** ≥ 40. Alle vekter og terskler ligger i `config.yaml`.

## Kom i gang på egen maskin

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m innsideradar doctor                      # sjekk at Newsweb og Yahoo svarer
python -m innsideradar backfill --from 2023-01-01  # historikk første gang (tar en stund)
python -m innsideradar backtest                    # hvordan ville rangeringen truffet historisk?
python -m innsideradar report --period weekly      # lag rapport -> reports/siste-weekly.html
python -m innsideradar show PROT                   # alle innsidehandler i ett selskap
```

Daglig bruk: `python -m innsideradar run`. Den henter de siste 10 dagene og lager riktige rapporter for datoen: dagsrapport på hverdager, ukesrapport på mandager, månedsrapport den 1. og årsrapport 2. januar. Den sender også varsel hvis det er satt opp.

## Automatisk kjøring med GitHub Actions (gratis)

1. Lag et nytt repo på GitHub og push denne mappen dit.
2. Kjør `backfill` lokalt først, og commit `data/innsideradar.sqlite`. Alternativt kan du la Actions bygge opp historikken gradvis.
3. Workflowen `.github/workflows/innsideradar.yml` kjører hver dag kl. 18:15 norsk tid. Database og rapporter lagres på grenen `data` (én commit som overskrives hver gang), så du kan lese `reports/siste-daily.md` der i GitHub-appen.
4. Valgfritt, push-varsel: installer ntfy-appen, abonner på et hemmelig, tilfeldig emnenavn, og legg samme navn inn som repo-secret `NTFY_TOPIC`.
5. Valgfritt, nettside: slå på GitHub Pages (Source: GitHub Actions) og sett repo-variabelen `PUBLISH_PAGES=true`. Rapportene inneholder bare offentlig informasjon.
6. Valgfritt, Claude-tolking: legg inn `ANTHROPIC_API_KEY` som secret og sett `llm.mode: fallback` i `config.yaml`.

Du kan også kjøre workflowen manuelt fra Actions-fanen og velge rapporttype.

## Datakilder og begrensninger

- **Newsweb** (`api3.oslo.oslobors.no`, kategori 1102) er det samme APIet som newsweb.oslobors.no bruker. Det er ikke offisielt dokumentert og kan endres. `doctor` viser om formatet fortsatt stemmer.
- **Tolkingen** er regex-basert og dekker de vanligste norske og engelske malene. Meldinger med tabeller, PDF-skjema eller flere innsidere i samme melding blir ofte ikke tolket. Antallet vises nederst i hver rapport. Med `llm.mode: fallback` sendes bare disse meldingene til Claude.
- **Kurser** kommer fra Yahoo Finance (`TICKER.OL`). Noen få tickere avviker. De kan legges inn i `symbol_overrides`.
- Rapporten bruker publiseringsdatoen, ikke selve handelsdatoen. Backtesten går inn dagen etter meldingen og trekker ikke fra kurtasje eller spread.
- **Backtest på Oslo Børs 2023–2026** (ca. 1 700 innsidekjøp i markedet) viste svak og ustabil meravkastning i snitt. Det var noe bedre resultater for CEO-kjøp, kjøp på 1–10 MNOK og handler med score over 70 på 1–3 måneders sikt, men utvalgene er små. Bruk rangeringen som en idéliste, ikke som en fasit.
- Enkelte aksjer er svært illikvide. Rapporten advarer når daglig omsetning er under 300 000 kr.

## Struktur

```
innsideradar/
  newsweb.py      Newsweb-klient (liste, melding, vedlegg)
  parser.py       Tolking av fritekst: kjøp/salg, antall, kurs, beholdning, rolle, type
  llm_parser.py   Valgfri tolking med Claude
  prices.py       Yahoo-kurser og beregninger (kursfall, omsetning, avkastning)
  store.py        SQLite
  scoring.py      Score per handel og rangering per selskap
  report.py       HTML/Markdown/JSON-rapporter og oppfølging av tidligere signaler
  backtest.py     Hendelsesstudie på historikken
  pipeline.py     Oppdatering (hent -> tolk -> lagre -> kurser)
  cli.py          Kommandolinje
tests/            Parsertester på ekte meldingstekster + ende-til-ende med simulerte data
```
