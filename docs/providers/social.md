# Provider: social

This document is the maintainer reference for the social tariff extractor
(`providers/social.py`). A household granted protected status ("client
protégé", "beschermde afnemer") pays the social tariff whoever supplies it:
one price per meter register for the whole country, set each quarter by the
CREG. Read this alongside the framework and pricing references:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the `SupplierSnapshot` / `*Rates` dataclasses, the shared `_pdf`
  helpers, and the fetch / probe / `fetch_for_month` contracts.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes
  the energy, DSO, tax, and injection overlays this extractor produces.
- [../data-sources.md](../data-sources.md), Part 5: the excise read from the
  law, which includes the protected customer's rate.

## Overview

| Property | Value | Source |
| --- | --- | --- |
| Extractor id | `social` (`SUPPLIER_SOCIAL`) | `const.py` |
| Label | `Social tariff (CREG, protected customers only)` | `social.py` |
| Region(s) served | All three | `REGION_DSO_KEYS` |
| Publication form | One CREG PDF per quarter, `E-TSS-FR-<year>-Q<n>.pdf` | `_CREG_URL` |
| Archive | Every quarter from Q4 2022, the oldest the CREG still serves | `fetch_for_month`, `FIRST_QUARTER` |
| Probe | None: the 24 h TTL refetches it | `EXTRACTOR` |

## Contracts

The price is the same whoever supplies the household, but the feed-in credit
is not: no law or regulator sets it, the CREG card says so ("Le tarif
d'injection n'est pas calculé par la CREG" on Engie's), and each supplier pays
its own or none. A survey of every supplier and every distribution operator
acting as social supplier in October 2026 found two that publish it:

| Contract | Label | Feed-in |
| --- | --- | --- |
| `social_engie` | Supplied by Engie | Engie's social card, `E_SOCIAL_R_GREY_C_F_00_<V\|W\|B>_F` on its document service |
| `social_luminus` | Supplied by Luminus | Luminus's social card, "Tarif social Electricité" on its price-list archive |
| `social_other` | Supplied by another supplier or the network operator | None |

Fluvius, the social supplier in Flanders, states that it pays none
("ontvang je bij de sociale leverancier geen vergoeding"). TotalEnergies'
social card prints no feed-in rate and is offered on meters read once a year.
No other supplier or operator publishes one, so `social_other` credits
nothing rather than a guess.

All three are `kind="variable"`: the price moves each quarter whatever the
signing date, so no signing cohort applies (`one_card_for_all`,
`holds_signing_card`): `_cohort_legs` (`cohort.py`)
freezes nothing for it, whatever start date the entry names.

## Price

`parse_creg` reads the four registers in the order the card prints them:
single, day, night and exclusive night. Each table opens on its energy row and
closes on its total, and the network is one "Composante réseau" row since 2026
and a distribution plus a transport row before. The rows have to add up to the
total before and after VAT, and every VAT-inclusive figure has to match its
ex-VAT one at the rate the card states ("TVA 6% comprise"), or the card is
refused.

The card says its components are "uniquement communiquées à titre
d'information" and recommends billing the total, so the snapshot keeps the
total exact: the network is the VAT-inclusive total minus the VAT-inclusive
energy component, and the energy leg is the rest.

| Field | Value |
| --- | --- |
| `energy` | `VariableRates`: the four registers' energy part, no standing charge |
| `dsos` | One overlay for every operator of the region: the network part, flat, on the single register, the day and night ones only where they differ, and the exclusive night register's own |
| Impact bands | The network part in all three: it is the same in every band |
| `prosumer_eur_per_kva_year` | 0 in Wallonia: the CWaPE exempts a protected customer |
| `taxes.federal_excise` | The protected customer's excise, `excise_law.protected_excise` |
| `taxes.region_connection_fee` | Wallonia only, read off the supplier's social card |

The quarter's own card is fetched for every month, and `valid_until` is the
month's last day: the excise and the supplier's card both change monthly, so
the snapshot is the month's, not the quarter's.

Under Wallonia's Impact tariff a day/night meter pays the day price in the PIC
and MEDIUM bands and the night price in ECO, the mapping `_routed_rate`
applies to every card. Engie's Walloon social card heads its prices that way
since April 2026 ("Bihoraire / IMPACT (19) Heures pleines / PIC-MEDIUM |
Heures creuses / ECO", the head of Engie's own cards), so `_for_month` reads it
with the same pattern (`_IMPACT_PAIR_RE`, `_engie_cards.py`) into
`day_night_under_impact`, and a `social_engie` entry on Impact is banded
whatever its meter answer, the mono one included. That moves a mono answer
either way with the quarter: the Q2 2026 card prices the single register below
both others (23,767 against 25,468 and 24,257 c/kWh), the Q4 2026 one at the
day price, so a 3500 kWh evening-weighted year comes out 44,58 EUR dearer on
April's prices and 14,67 cheaper on October's. The CREG card and Luminus's
social card say nothing about Impact, so `social_luminus` and `social_other`
keep the meter's routing, the single price in every band on a mono meter.

## Excise

A protected customer pays a special excise of its own, which the CREG card
leaves out ("Ces tarifs ne comprennent pas ... accise spéciale").
`excise_law.protected_excise` answers it per delivery month:

| From | EUR/MWh before VAT | Source |
| --- | --- | --- |
| before 2023-04-01 | 0 | exempt: the Q4 2022 CREG card says so ("Les clients protégés sont exonérés de la cotisation énergie, de l'accise spéciale ...") |
| 2023-04-01 | 0 | the law of 19 March 2023, article 14, for its transition to 30 June 2023 |
| 2023-07-01 | 23,62 | the law of 19 March 2023, article 9 |
| 2026-08-01 | 1 | the law of 30 May 2026, article 38, read from Justel |

The first three are closed history and are typed in
(`_PROTECTED_CLOSED`, `excise_law.py`); the last is read from the law, and so
is any later step. A month from August 2026 is not known while the law has not
been read, and is never billed at the rate it replaced: billing it at the old
rate would over-bill, and without the excise it would under-bill every kWh.
`build_snapshot` then leaves the excise at 0 and sets
`TaxOverlay.protected_excise_unread`, `resolve_federal_excise` fills the rate
and clears the flag once the law is held, and the tick refuses to publish a
card still carrying it (`UpdateFailed`), raising the `excise_law_unread`
Repairs card until it is read.

Two suppliers print this rate wrong on their social card: Engie and
TotalEnergies print 1,06 c€/kWh from August 2026, ten times the law's 0,106.
Neither is read for it.

`resolve_federal_excise` takes the protected rate for a social snapshot instead
of the household one, per delivery month, so a Q3 2026 card bills July at
23,62 and August at 1.

## Rules that do not apply

The network component replaces the distribution operator's tariffs, so three
rules are skipped for a social snapshot:

- the VREG network ceiling (`resolve_vreg_network_ceiling`), which caps the
  Flemish capacity and network terms the social tariff does not have;
- Sibelga's power term (`omits_brussels_power_term`), which the social cards
  of both Engie and Luminus leave out in Brussels, where they print the excise
  alone;
- the network of the delivery year (`billed_outside_its_year`,
  `network_year.py`): a December card held into January keeps the CREG's
  component, since the regulator's sheet of the new year holds the commercial
  tariffs.

## Comparison and archive

Nobody can switch to the social tariff: it follows a protected status, not a
choice. So it is never a candidate on the comparison pages, neither the 1:1
quote (`_compare_supplier_options`, `compare_flow.py`) nor the ranking
(`_sweep_candidates`, `flow_contracts.py`), while a social tariff entry can still compare itself
with the commercial offers. A Flemish one is asked whether its meter is still
analog: the social card stays as published, and the offers it is compared with
are quoted on Fluvius's analog kWh rate and the capacity tariff's 2,5 kW minimum.

The project's card archive keeps it like any card, so a past month is one
small JSON row in `be_price_cards` rather than a CREG PDF and a supplier card.
GitHub's runners are not served the law, so a row for a month from August 2026
carries `protected_excise_unread` and no excise, and the integration fills the
protected rate from the law it holds when it reads the row
(`resolve_federal_excise`). The live check leaves these rows out of its federal
levy, VREG ceiling and network consensus (`_OFF_MARKET_SUPPLIERS`,
`scripts/live_check.py`): they are right and agree with no market card.

## Feed-in

`parse_engie` reads the "Injection" row (single, day, night) and the three
formulas, `0,0500 + (0,0632 x EPEXDAM)` for the single register in October
2026, spelled `0,0500 + 0,0632 x EPEX DAM` (no parentheses, a space) on the
cards before March 2024. The card prints its rates at last month's EPEXDAM but leaves the index
itself out, so the formulas are bound by arithmetic: the three printed rates
have to imply one index. The leg is `month_indexed` and carries one pair per
register (`factor` / `base` for the single one, `factor_peak` / `base_peak` and
`factor_offpeak` / `base_offpeak` for day and night, `_register_coefficients`
in `injection.py`), so every register resolves on the delivery month's mean
where the entry has an ENTSO-E key, and the printed rates stand in until the
month settles (below). The card limits its feed-in to a
digital or bidirectional meter.

The arithmetic does not catch factors moved onto an index quoted in c€/kWh, which
still fit the rates, so `_engie_units_hold` reads the units the card states as well:
"Les cotations journalières EPEXDAM sont exprimées en €/MWh" ahead of the formulas on
every card ("EPEX DAM" up to January 2024), and from October 2025 "Le résultat de ces
formules est un montant exprimé en c€/kWh" under them, the sentence Engie's own cards
print (`_result_holds`, `_engie_cards.py`). The cards before it print none and read as
they did. A card naming another unit, a card for October 2025 on without the sentence,
or one no longer naming the index's unit, is credited its printed rates, as one
printing no formula is.

The Walloon card's feed-in row sits under the same "Bihoraire / IMPACT" head as
its prices since April 2026 ("Injection 9,935 11,687 4,836" in October 2026),
so the leg carries `day_night_under_impact` too. `resolve_impact_feed_in`
(`_resolve.py`) keeps it for an entry on the Impact tariff alone, since the
paths that credit a feed-in know the meter and not the DSO mode, and such an
entry is credited the night figure in ECO and the day one in PIC and MEDIUM on
every meter but a night circuit (`_tou_injection_rate`, `injection.py`), on its
register's month formula where one resolves. A mono meter was credited the
Normal figure every hour: 298,05 EUR where the head gives 200,57, on 3000 kWh
of solar export over 2026. The compare estimate and the projection average the
pair over the three bands by the household's export shape
(`_impact_pair_bands`), and the two band sensors, which price a meter register,
carry the credit of the current slot rather than a constant. An entry on the
bi-hourly tariff keeps its registers.

Engie's document service counts its month offset back from the newest card it
serves, which on the 1st, before the new month's card is out, is still last
month's. So `fetch_for_month` checks the month the card names ("contrats
conclus en Octobre 2026", `text_mentions_month` in `_validity.py`) and a card
naming another month leaves that month without a card rather than billing it
on the wrong one. The live fetch takes the newest card as it is.

`parse_luminus` reads the feed-in row, "Tarif de l'énergie injectée" since
2026 and "Compensation pour l'énergie injectée" before, and off a sheet of its own
on the January 2027 card, whose "Estimation annuelle du tarif de l'énergie injectée"
under it is no rate (`card_sheets`, `_luminus_sheets.py`, [the Luminus
page](luminus.md#the-sheets-of-january-2027)). That card's consumption row is
"Énergie fournie + énergie verte" under "Prix de l’énergie (c€/kWh)", and an
operator's row not filled in, "AIEG - - -", gives no connection fee, which is
disclosed as missing. The card a change of
rate falls in (June 2025) prints two dated rows, and the first, "jusqu'au" the
end of its own month, is the month's. The footnote and the date each take the
blanks before them: spelt as runs of blanks of their own between optional
pieces, a long run of blanks was split between them in every way before the
figures failed
(`test_a_crafted_luminus_feed_in_row_is_read_in_time_linear_in_its_length`). The card indexes
it on the delivery quarter's Belpex and prints it on the previous quarter's,
the one figure known while the quarter runs, with a formula per register:
"Compteur mono-horaire = 0,0644 x Belpex - 1,5900", 0,0794 by day and 0,0414 by
night. `_luminus_indexed` reads them with the helpers ComfyFlex's feed-in is read
with, and keeps them where they give the three printed rates back at the index
the card names. The leg is `month_indexed` like ComfyFlex's, so the running
quarter's months are credited on their own mean where the entry has a day-ahead
source, which is what Luminus says it applies to a period whose quarter is not
known yet, and as printed without one.

`settle_month` settles both in place, the regulated price being final from the
start. An Engie month settles on the EPEXDAM the next month's card is printed at:
that card does not name it, but its rates tell it through their formulas
(`printed_injection_index`, `_settle.py`), to the cent of the index Engie's own
cards name on each of the 37 months archived. A Luminus month settles on the index
of its quarter, "Belpex = 131,39 €/MWh (valeur de l'indice du 3ième trimestre
2026)", named by the first card of the quarter after. Until that card is out, or
while it still names another period, the month stays `provisional`. Credited as
printed for good, the third quarter of 2026 paid 4,48 c/kWh at Luminus where its
index gives 6,87, and the second quarter of 2025 6,21 where it gives 3,34.

Both cards print the quarter's CREG prices on their consumption row, and that
is what dates them: a card whose row is not the quarter's CREG price is
refused. The CREG's card is out weeks before its quarter and theirs on the day
or after, so in a month's first five days (`MONTH_START_HOLD_DAYS`) the live
card takes the feed-in and the Walloon fee off the supplier's card of the month
before, held to that month's CREG card (`_terms_before`), beside the new
regulated price.

## Live check

`_check_social` (`scripts/live_check.py`) walks every contract in every region
on its own bounds rather than the shared snapshot validation, which expects a
capacity term in Flanders and a household excise: the card has to be the
running quarter's, every operator of the region has to carry the overlay, the
single register's price has to sit between 8 and 80 c/kWh (a unit slip is a
factor of ten), the Engie and Luminus contracts have to carry a feed-in rate,
and a Walloon card the connection fee. The excise is not checked there: the
runners are not served the law, so the card carries `protected_excise_unread`.

## Tests

`tests/test_social.py`, on seven CREG cards from Q4 2022 to Q1 2027 (every
layout), the Walloon social cards of Engie for September 2023 (the older formula
spelling) and
October 2026, and those of Luminus for June 2025 (two dated feed-in rows) and
October 2026, and in `tests/test_luminus_sheets.py` the one it put online for
January 2027. Parsed beyond the fixtures when this was written: all seventeen
CREG quarters, Engie's Walloon social card monthly back to November 2022 and
Luminus's quarterly back to October 2022.
