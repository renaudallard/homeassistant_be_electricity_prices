<p align="center">
  <img src="logo.svg" alt="BE electricity - real-time prices" width="640"/>
</p>

<p align="center">
  <a href="https://github.com/renaudallard/homeassistant_be_electricity_prices/releases/latest">
    <img src="https://img.shields.io/github/v/release/renaudallard/homeassistant_be_electricity_prices?label=version&style=flat-square&sort=semver" alt="Latest release"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_electricity_prices/releases">
    <img src="https://img.shields.io/github/downloads/renaudallard/homeassistant_be_electricity_prices/total?style=flat-square&label=downloads" alt="GitHub release downloads"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_electricity_prices/actions/workflows/validate.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_be_electricity_prices/validate.yml?style=flat-square&label=hacs%20%2F%20hassfest" alt="Validate"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_electricity_prices/actions/workflows/test.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_be_electricity_prices/test.yml?style=flat-square&label=tests" alt="Tests"/>
  </a>
  <a href="https://www.home-assistant.io/">
    <img src="https://img.shields.io/badge/Home%20Assistant-2026.2.3%2B-41BDF5?logo=home-assistant&logoColor=white&style=flat-square" alt="Home Assistant"/>
  </a>
  <a href="https://hacs.xyz">
    <img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=flat-square" alt="HACS"/>
  </a>
  <a href="./LICENSE">
    <img src="https://img.shields.io/github/license/renaudallard/homeassistant_be_electricity_prices?style=flat-square" alt="License"/>
  </a>
  <a href="https://www.paypal.me/RenaudAllard">
    <img src="https://img.shields.io/badge/PayPal-Donate-blue.svg?logo=paypal&style=flat-square" alt="PayPal"/>
  </a>
</p>

---

Home Assistant integration that exposes the **all-in real EUR/kWh paid** for
Belgian electricity, taking into account every component of a Belgian bill
(energy + transport + distribution + levies + VAT) plus the Flanders
capacity tariff billed on the monthly peak.

Energy prices are fetched **live** from each supplier's own published
tariff card. **No supplier EUR value is hardcoded in the source**: the only
EUR rates in it are excise rates of the law that Justel's consolidated text
does not print, or did not when they took effect (the protected customer's
closed ones, the household's and the protected customer's of August to October
2026, the household steps of the law of 25 October 2026, and the professional
ones of December 2023 to October 2026). The household excise is read from the law
itself, and the Flemish network ceiling from Fluvius's yearly tariff sheet. A
supplier is one
Python module, split into a few helpers for the larger ones, that knows where
to find that supplier's publication and how to read it. If yours is missing,
**open an issue asking for it** rather than
writing the module: a tariff card carries a dozen things that are easy to read
almost right -- which column a meter type bills on, whether a figure is per
year or per month, whether a levy carries VAT -- and getting those wrong
mis-prices a bill quietly. Reviewing that costs more than writing it. There is a
[supplier request](https://github.com/renaudallard/homeassistant_be_electricity_prices/issues/new?template=supplier_request.yml)
form that asks for the four things it takes: the supplier, the product, a link
to the card, and the regions it is sold in.

> Targets Home Assistant **2026.2.3 or newer** (the minimum declared in `hacs.json`). CI runs the
> suite on a current release as well.

## Highlights

Each of these has a section of its own further down; this is the scan.

**Prices**

- **Live tariff cards** — every supplier figure comes from the supplier's own published card. No supplier EUR value is hardcoded.
- **Whole-bill view** — energy, distribution, transport, levies and VAT in one EUR/kWh, not just the commodity.
- **Dynamic contracts** — `factor x spot + base` against the Belgian day-ahead price, per hour or per quarter-hour depending on how the supplier bills. See [What the integration computes](#what-the-integration-computes).
- **Monthly-indexed contracts** — `factor x this month's mean spot + base`, for cards that settle on a month rather than an hour.
- **Time-of-Use and Tarif Impact** — peak / off-peak / super-off-peak cards, and the Walloon three-band CWaPE tariff, each priced on its own schedule.
- **Flanders capacity tariff** — billed the way Fluvius bills it, on the mean of your last twelve monthly peaks, floored per month at 2,5 kW. Worth 52 to 60 EUR per kW per year and invisible on the price graph, so it lands in the cost sensors and `capacity_cost` rather than in the per-kWh price.
- **Solar** — compensation regime, injection tariff, or neither.

**Costs over time**

- **Year-to-date cost** — your running bill since 1 January, each kWh priced at the tariff that applied when you used it. See [Sensors](#sensors) and [When the year-to-date looks too low](#when-the-year-to-date-looks-too-low).
- **Month-to-date cost** — the same for the month in progress.
- **Rolling year cost** — roughly what a year on this contract costs: the volume your meter recorded over the last 365 days, priced once at today's tariffs. An indication, not a forecast.
- **Projected year-end cost** — what this calendar year's bill will stand at on 31 December: the year so far as billed, and the rest of it on last year's same days at today's card. An indication, not a forecast.
- **Statistics backfill** — on first install the integration fills Home Assistant's long-term statistics from your recorder history, so the energy dashboard is not blank. See [the backfill service](#be_electricity_pricesbackfill_statistics-service).

**Choosing a contract**

- **Ranked comparison of every alternative** — prices every contract sold in your region against your own settings and sorts them cheapest first, with your own row badged and every gap signed. Optionally once a day in the background, publishing the best saving as a sensor.
- **One-off contract comparison** — quotes one supplier and contract against your settings, including your own contract (except on the social tariff or the expert custom supplier, neither of which can be a comparison target), which answers *what would this cost me on a bi-hourly meter* and *what would it cost off the compensation regime*. Your own contract is quoted at the rates you signed, with what is left of your own welcome credit and any loyalty discount you are owed, never as a new signer on today's card. Both live under [Reconfiguring later](#reconfiguring-later).
- **Signing-cohort pricing**: set a contract start date and past months bill at the rate you actually signed, not at today's card, for the suppliers listed under `current_year_cost` in [Sensors](#sensors), and for every supplier through the project's [card archive](#the-card-archive) for a signing month it holds, from August 2026 on (May 2026 for Ecofix, November 2026 for Dots Energy), within the 36 months it keeps. The months of the year before the start date or the tariff card month, whichever is later, which the year-to-date counts unless you bill it from the start date, bill on their own month's card. A variable contract's settled months bill the formula you signed even without an ENTSO-E key. The months still open bill it on the month's own spot mean with a key, and without one keep the card's printed rate with the standing charge you signed; Engie's Easy Variable, indexed on an ENDEX101 its card names in advance, bills the formulas you signed at each month's printed value, key or not. The feed-in credit follows the formula you signed, and where the contract fixes its feed-in price for the term too (Mega's and Engie's fixed ranges, Trevion Groene Energie Vast, EnergyVision's fixed-injection card) the price you signed at. OCTA+'s cards up to March 2025 index it on the monthly Belpex, and a contract signed on one keeps that formula when the later cards moved to Belpex SPP. Eneco's Zon & Wind Flex cards up to March 2023 are indexed per quarter on Belpex-RLP, and Eneco still bills a contract signed on one on that card's formulas and standing charge: each month bills at its quarter's Belpex-RLP as Eneco's indexation document lists it, key or not, and a quarter it does not list yet bills on the quarter's mean to date with a key, on the month card's printed rate without. Wase Wind and the social tariff are left out: their card of the month applies to every customer, whenever they signed. See [Configuration](#configuration).
- **Renewal reminder** — set your contract's end date and a timestamp sensor carries it, so an automation can remind you before the contract rolls over.

**Running it**

- **Cheapest / most-expensive window services** — ask for the best N-hour block of the day from an automation.
- **Tomorrow-available trigger** — a binary sensor that flips when tomorrow's prices land.
- **Keyless day-ahead prices** — ENTSO-E is down: prices keep coming from [energy-charts.info](https://energy-charts.info), and from [SMARD](https://www.smard.de) where energy-charts cannot answer either, until it recovers. Both need no key and publish the same prices (CC BY 4.0, Bundesnetzagentur | SMARD.de, credited on the sensor while either is in use). They also fill a day ENTSO-E has not published yet, typically tomorrow's curve when ENTSO-E is late, and the hours ENTSO-E did serve stay on ENTSO-E. The `spot_source` attribute on `current_price` names every source behind the curve: `entsoe`, `energy-charts`, `smard`, or a mix such as `entsoe+energy-charts`; an entry that fetches no curve carries none. With no key at all, tick *Use keyless day-ahead prices* at the key step and the entry prices off these two alone (a key is still recommended, since they are free services every installation shares as its backup), a dynamic contract included, exactly as it would with a key: wherever this README says what an ENTSO-E key does, the keyless setting does the same. With neither, a monthly-indexed card bills its printed figure until a next card printing the closed month's index settles it, while a feed-in formula with no printed figure (one settled per slot, or the custom supplier's) stays uncredited and its price unknown. See [Getting an ENTSO-E API key](#getting-an-entso-e-api-key).
- **Self-healing** — last-known prices keep serving through an outage, and Repairs cards explain anything that needs you. See [Failure mode](#failure-mode).
- **Catalog drift detection** — a daily check that tells the maintainer when a supplier changes its lineup.
- **Expert custom formula** — type a card in by hand when a supplier is not covered.
- **ENTSO-E key validated at setup**, and a **translated UI** (EN, NL, FR, DE).

## Supported providers

| Supplier | Contracts | Source |
| --- | --- | --- |
| **Aspiravi Energy** | Eco Plus Flex *(monthly Belpex mean, mono / bi / excl. night, for members of its partner cooperatives)* · a closed month settles on the mean the next card prints for it, energy and feed-in | Flanders only · [`aspiravi.py`](./custom_components/be_electricity_prices/providers/aspiravi.py) · [notes](./docs/providers/aspiravi.md)
| **Belvus** | Belvus Dynamisch *(quarter-hourly Belpex_15M, for a digital meter read per quarter hour)* · Flex Online · Smart Plus *(both indexed monthly on the RLP-weighted Belpex, single rate, the feed-in on the SPP-weighted one)* · a closed month of Flex Online and Smart Plus settles on the indices the next card prints for it, energy and feed-in · the older cards of January to August 2026 are read too, with Smart Plus's first formula (Belpex_RLP × 1,037 + 12,21 €/MWh) for a contract signed in January or February 2026, and the months of January to April billed on Fluvius's network sheet of their year, since a card of those months may print the year before's table, as 2026's print the 2025 one; the Energiedelen fee is not modelled | Flanders only · [`belvus.py`](./custom_components/be_electricity_prices/providers/belvus.py) · [notes](./docs/providers/belvus.md)
| **Bolt** | Bolt Fixe · Bolt Plenty Fixe · Bolt Variable · Bolt Plenty Variable · Bolt Online · Bolt Plenty Online · all six as **pro** contracts · Bolt Dynamique, Dynamique Online, Plenty Dynamique and Plenty Dynamique Online are the Variable, Online, Plenty Variable and Plenty Online cards on dynamic settlement: pick that contract and tick Bill per quarter-hour · a fixed card reissued within its month (March 2026's, from the 14th) is read as the current card, and a past month is billed on the card in force on its last day · the variable cards print their rates at the last closed quarter's RLP-weighted Belpex per meter register and bill each month on its own (issue #223): with a day-ahead source (an ENTSO-E key or the keyless setting) every register and CWaPE band is billed on the month's own RLP-weighted mean over its hours, the weekday 07:00-22:00 day the card's one table for all regions is computed on, the running month to date; without one the printed rates stand and a closed quarter's months settle on the indices the next quarter's card prints, and a card whose quarterly index table does not give back its own monthly price is refused, so the card held before keeps billing; the cards of January 2027 are for one region each and print one price for every register and no such table; Plenty Online has one for Flanders alone, so a Walloon or Brussels entry keeps the card it holds and is told none is published for its region; those of Wallonia and Brussels still print 2026's network prices for every operator but ORES, so an entry there takes them from the regulator's sheet of the year, and while Bolt prints no table the last quarter of 2026 stays at its printed rates without a day-ahead source; or they are settled per quarter-hour on request · the fixed cards credit the feed-in per quarter-hour, and so does a variable card on its quarter-hourly settlement; on its variable one it is credited per meter register (the single one on a Walloon day/night meter, whose night register runs 11:00-17:00 as well, and the one per CWaPE band on the Walloon Impact tariff), at the month's own SPP-weighted means with a day-ahead source, else at the figures the card prints, settled like the consumption on the next quarter's card, and a month before the card archive holds the variable cards (September 2026) is credited its own month's with a day-ahead source that holds the month from its first day to its last, else its own quarter's, read off the fixed card of the quarter after · the Plenty cards run an offer for contracts signed in their month, a lump with a feed-in bonus until September 2026 and a cut per kWh with one since October, on the cards that print it (each at its own rate, the professional Plenty Fixe card's before VAT, a basis read off its Dutch edition, Plenty Fixe in Flanders only), credited at the first year's settlement off the card of the month you signed and to no contract signed in another | [`bolt.py`](./custom_components/be_electricity_prices/providers/bolt.py) · [notes](./docs/providers/bolt.md)
| **Cociter** | Tarif Variable (BELIX) · Tarif Variable Trihoraire *(BELIX on the CWaPE 3-band schedule)* · Tarif Dynamique (quarter-hourly BELPEX) | Wallonia only · [`cociter.py`](./custom_components/be_electricity_prices/providers/cociter.py) · [notes](./docs/providers/cociter.md)
| **DATS 24** | *withdrawn on 2026-08-01, marked † in the picker for the households EnergyVision took over on 2026-09-01 on the same contract and tariff:* Elektriciteit Groen Variabel *(BE_spotRLP-indexed monthly, the feed-in on BE_spotSPP in Flanders; priced on the formulas of the card the household signed, set as the tariff card month (DATS 24's order confirmation names it as Versie MM/YYYY), from April 2023 to July 2026, or with no signing month on the last card, July 2026's, each re-indexed on the month billed with an ENTSO-E key or the keyless setting, while without either every month after July 2026 bills the July card's printed rate and every earlier one its own card's, an index a month behind; a contract start date is the day DATS 24 began supplying, not 2026-09-01, the day EnergyVision took over, which would bill every month before September 2026 on its own card instead (in 2026 their feed-in factors run from 0,0665 to 0,0766 against the 0,068 of a December 2025 card); EnergyVision publishes no card for these contracts, so a change it made to the formula would not be seen; the one-off 50 EUR korting the cards of August 2024 to June 2025 and September 2025 to July 2026 print is taken off the bill at the first anniversary of the contract start date, off the card signed and never off the last card standing in for a month with no card of its own, and from a September 2025 signing on that anniversary falls after the transfer, where EnergyVision settles it on the same contract)* | Flanders + Wallonia · [`dats24.py`](./custom_components/be_electricity_prices/providers/dats24.py) · [notes](./docs/providers/dats24.md)
| **Dots Energy** | Dots Dynamic *(quarter-hourly EPEX SPOT BE)* · Dots Dynamic Insights *(the same index, with a P1 dongle and an app; its balancing contribution is billed at the bound the card prints, folded into both the energy and the feed-in formula)* · both for a digital meter read per quarter hour; the Dynamic Green option is billed to a household that took it (setup step 7), the dongle and the Energiedelen fee are not modelled | Flanders only · [`dots.py`](./custom_components/be_electricity_prices/providers/dots.py) · [notes](./docs/providers/dots.md)
| **EBEM** | Groen Variabel (BelpexRLP0 monthly, mono / bi / excl. night) · Groen B@sic+ (BelpexRLP0 monthly, single rate, online-only) · Groen Dyn@mic (Belpex 15-min, SMR3) | Flanders only · [`ebem.py`](./custom_components/be_electricity_prices/providers/ebem.py) · [notes](./docs/providers/ebem.md)
| **Ecofix** ⚠️ *(cards are page images since August 2026, read in CI)* | Motion (quarter-hourly Belpex 15M) · Motion Online (same index, own coefficients and a 10 €/yr standing charge, online-only) · Flexy (BELPEX-RLP-M monthly variable) · Flexy Online (same index, own coefficients and the same 10 €/yr charge, online-only) · Be Motion and Be Motion+ (quarter-hourly Belpex 15M, three-year contract) · Be Flexy and Be Flexy+ (BELPEX-RLP-M monthly variable, three-year contract) | Flanders + Wallonia · [`ecofix.py`](./custom_components/be_electricity_prices/providers/ecofix.py) · [notes](./docs/providers/ecofix.md) · **see the note below the table**
| **Ecopower** | Groene Burgerstroom (50% fixed + 50% Belpex DA, indexed monthly) · Dynamische Burgerstroom *(quarter-hourly EPEX DA)* | Flanders cooperative, Flanders only · [`ecopower.py`](./custom_components/be_electricity_prices/providers/ecopower.py) · [notes](./docs/providers/ecopower.md)
| **Elegant** | Budget Flex *(one year, indexed monthly on EPEXDAMREK, the plain Belpex mean, mono / bi / excl. night)* · Budget Fix *(fixed for a year)* · the feed-in credit of both is indexed monthly on EPEXDAMREK · *withdrawn on 2027-01-01, marked † in the picker for households still on them:* Flex *(open-ended)* and ComfortFlex *(one year)*, indexed the same way, and Zeker & Vast *(fixed for a year)*, the feed-in credit of all three indexed monthly on EPEXDAMSPP, the SPP-weighted Belpex mean · a closed month settles on the indices Elegant publishes for it at elegant.be/indexatie, energy and feed-in, back to November 2025 | Flanders only · [`elegant.py`](./custom_components/be_electricity_prices/providers/elegant.py) · [notes](./docs/providers/elegant.md)
| **Eneco** | Zon & Wind Fix One · Zon & Wind Flex · Zon & Wind Flex One · Zon & Wind Dynamisch · *withdrawn on 2026-10-30, marked † in the picker for households still on it:* Zon & Wind Vast | Flanders + Wallonia (Dynamisch since its October 2026 card) · [`eneco.py`](./custom_components/be_electricity_prices/providers/eneco.py) · [notes](./docs/providers/eneco.md)
| **energie.be** | Dynamisch *(quarter-hourly EPEX)* · Variabel *(monthly Belpex_RLP)* · Vast | Flanders only. · [`energiebe.py`](./custom_components/be_electricity_prices/providers/energiebe.py) · [notes](./docs/providers/energiebe.md)
| **Energy Knights** | Agilior Online *(quarter-hourly Belpex_15)* · Agilis Online *(hourly Belpex_h)* · Essentia Online *(monthly Belpex_RLP, and since January 2027 the plain monthly Belpex)* · all three as **Green** · *withdrawn on 2026-10-01, marked † in the picker for households still on them:* Optima Online and Optima Online Green *(quarter-hourly Belpex_15, for an EMS trading on the imbalance market; what the trading earns is not modelled)* | Flanders only · [`energyknights.py`](./custom_components/be_electricity_prices/providers/energyknights.py) · [notes](./docs/providers/energyknights.md)
| **EnergyVision** | Dynamisch *(quarter-hourly Belpex)* · 3 jaar vast *(Flanders and Wallonia)* · 5 jaar vast *(Flanders and Wallonia)* · 1.800 kWh vast *(all three regions)* · vaste injectieprijs 3 jaar · Laadpunt · Goedkope groene stroom *(the first 1.000 kWh a year at a fixed rate and the rest on the month's Belpex-RLP-M; cards from October 2026, not in EnergyVision's listing)* · Groene stroom *(Brussels, monthly Belpex-RLP-M)* · *withdrawn on 2026-11-01, marked † in the picker for households still on it:* 1 an fixe *(Wallonia)* · *withdrawn on 2025-10-01, marked †:* Goedkope stroom *(the first 1.000 kWh a year at a fixed rate and the rest on the month's Belpex-RLP-M, priced off its last card of September 2025 with each month's own index, levies and network; the 1 c€/kWh feed-in floor only from a June 2025 signing on, or with no contract start date or tariff card month set, so a household supplied from June 2025 on a card signed before it sets the tariff card month; no welcome credit)* · the feed-in is on a card of its own since January 2027; the dynamic one's promise of at least 1 c€/kWh over a month is not credited | Flanders unless marked. The 1.800 kWh card is sold in all three regions and prices the same energy leg in each, but the Walloon card prints its own standing charge, which has moved between none and 70 EUR/yr in 2026 where the other two charge 50 EUR/yr. In Brussels EnergyVision trades as **Brusol** and publishes on its own site, and there the card is sold only to households with EnergyVision/Brusol panels on the roof; Groene stroom is Brusol's own product, any Brussels household can take it, and its cards up to September 2026 charged 250 EUR/yr, 230 on domiciliëring, which the setup flow asks about because those months still bill on it; the October 2026 card no longer prints the reduction · [`energyvision.py`](./custom_components/be_electricity_prices/providers/energyvision.py) · [notes](./docs/providers/energyvision.md)
| **Engie** | Easy Fixed · Easy Variable · Direct Online · Basic Online · Dynamic *(with its green electricity option, see setup step 7)* · Empower Fixed · Empower Variable · Empower Flextime *(TOU)* · Flow · Empty House · the same nine as **pro** contracts, minus Basic Online, the pro Direct Online with its green electricity option too | All three regions, Basic Online is Flanders + Wallonia only · [`engie.py`](./custom_components/be_electricity_prices/providers/engie.py) · [notes](./docs/providers/engie.md)
| **Frank Energie** | Dynamisch · Dynamisch HV · Dynamisch JN *(its cards from November 2026 waive the subscription for a contract's first year: billed at the October card's 27,96 EUR a year and credited back over that year to a contract signed on one of them)* · Dynamisch Slim · Dynamisch Plus *(since October 2026)* · each settled per hour, or per quarter-hour when switched to it in Frank's app · Variabel · Variabel HV · Variabel JN *(its cards from November 2026 waive the subscription the same way, on its own October card's)* · Variabel Slim · Variabel Plus · the five priced on the month's Belpex RLP_BE and crediting the feed-in on the month's M BELPEX SPP_BE · Variabel Analoog Injectie *(since January 2027, the card Frank moves a home with solar panels and no digital meter to; tick Analog meter with it: the standard tier's price at 36,67 EUR a month, no feed-in price; the prosumer tariff the grid operator bills such a home is not counted)* · *withdrawn on 2026-11-01, marked † in the picker for households still on it:* Dynamisch VT *(titled Korting until September 2026)* · Variabel VT | Flanders only · [`frank.py`](./custom_components/be_electricity_prices/providers/frank.py) · [notes](./docs/providers/frank.md)
| **Luminus** | Comfy · Comfy+ · ComfyFlex · ComfyFlex+ *(indexed on the delivery quarter's Belpex, re-priced on the quarter with an ENTSO-E key, and a closed quarter's months, key or not, settle on the index the next quarter's card names)* · MaxxFix · MaxxFlex · BasicFix · BasicFlex · SmartFlex *(TOU, with a Happy Sunday band on summer Sundays from October 2026)* · Dynamic · most months run a new-customer campaign tied to the month you sign, either a share of the energy cost (33% on the September 2026 Comfy card) or a volume of free energy (750 kWh as a cashback after 12 months, valued at the mono-hourly rate the card's terms name: its printed rate, or from October 2026 on MaxxFlex and ComfyFlex+ the card's own annual estimate), and it is billed from the card of your contract start month and to no contract signed in another, nor to a household Luminus already supplied (another Luminus contract is compared without it, and yours is billed without it when the switch you recorded left one of Luminus's), which the archive can only supply from September 2026 on: Luminus's own tariff archive serves a past month without its campaign, so a contract signed before then is priced with no campaign at all · the cards reissued on 29 October 2026 print no green energy and cogeneration cost and fold it into the energy price in a footnote, over unchanged figures, while Luminus's own page still bills it on top: October still bills it, read from the archive's card of the same quarter that prints it, and from November 2026, whose cards raised every formula base by about that cost, it is billed inside the energy price and no longer on top for contracts signed on those cards, while a contract signed before keeps it on top at the newest figure a card printed (October 2026's), unless a rate it bills (on Dynamic, the formula's base) was left blank on the signing rate step and filled from the current card with no signing card held, which bills it inside that card's figure instead | Flanders + Wallonia only · [`luminus.py`](./custom_components/be_electricity_prices/providers/luminus.py) · [notes](./docs/providers/luminus.md)
| **Mega** | Smart Fixed/Flex · Zen Fixed · Online Fixed/Flex · Cosy Fixed/Flex · Off-peak Impact *(Wallonia, CWaPE 3-band)* · Dynamic · *withdrawn on 2026-10-30, marked † in the picker for households still on them:* Off-peak Fixed · Off-peak Flex · the Flex and Impact cards index monthly on the RLP-weighted Belpex, the SME cards on the plain mean; most of the range grants a first-year ristourne, credited after the twelve, thirteen or fourteen months its card names, or by the day from the first invoice on the residential cards since October 2026, its per-kWh half priced on what your first twelve months drew once they are over and your meter recorded them, and the residential cards up to September 2026 and the pro ones, but for SME and, since July 2026, both Smart Flex, price it on whether the household pays by direct debit; the cards that grant the ristourne add a first-year bonus on the export since March 2025 (the Smart ones since September 2024, Dynamic's never), credited with the ristourne to a household on the injection regime once a year of its feed-in is measured, and for the whole contract on the Online Fixed cards since October 2026 and the Zen Fixed cards since November (three years on Zen Fixed, for as long as the contract runs on its Walloon card), and on every residential card since January 2027 (for as long as the contract runs on Smart Flex and Online Flex) · **pro**: SME Fixed/Flex · Smart Fixed/Flex · Online Fixed · Cosy Fixed/Flex · Dynamic · Zen Fixed · *withdrawn on 2026-11-01, marked †:* Off-peak Fixed | All three regions · [`mega.py`](./custom_components/be_electricity_prices/providers/mega.py) · [notes](./docs/providers/mega.md)
| **OCTA+** | Boost Fix · Boost Fix Impact *(Wallonia, CWaPE 3-band)* · Boost Fix Plus · Boost Fix Plus Impact *(Wallonia)* · Boost Flex · Boost Flex Plus · Basic Online · Smart Variable · Dynamic · Dynamic Plus · *withdrawn on 2027-01-01, marked † in the picker for households still on them:* Eco Boost Fix · Eco Boost Fix Impact *(Wallonia)* · Eco Boost Flex · Eco Dynamic · *withdrawn on 2026-10-01:* Fixed · Fixed Impact *(Wallonia)* · Eco Fixed · Flux · Eco Flux · the cards since January 2027 print no feed-in price, so a contract signed on one is credited none, while one signed before keeps the formula of its own card where a contract start date is set; they still print 2026's network prices, so an entry takes those of the year from the regulator's sheet · the Fixed, Fixed Impact and Flux cards of July 2025 to September 2026 and the Dynamic ones of February to September 2026 grant a credit note after a year on the card (30 to 180 EUR), credited at the first anniversary of a contract signed or renewed on one of them (not on March 2026's Fixed cards, which keep it to the first six days) | Flanders + Wallonia only · [`octaplus.py`](./custom_components/be_electricity_prices/providers/octaplus.py) · [notes](./docs/providers/octaplus.md)
| **Social tariff (CREG)** *(protected customers only)* | Supplied by Engie *(feed-in from Engie's social card)* · Supplied by Luminus *(feed-in from Luminus's social card)* · Supplied by another supplier or the network operator *(no feed-in credit)* | All three regions · [`social.py`](./custom_components/be_electricity_prices/providers/social.py) · [notes](./docs/providers/social.md)
| **TotalEnergies** | Electricité Fixe/Variable · myComfort · myComfort Fixe · myComfort Smart and Smart Fixe *(TOU, three bands of hours the same every day: 17:00-22:00, 07:00-11:00 with 22:00-01:00, and 01:00-07:00 with 11:00-17:00; sold since December 2026, in all three regions)* · myDynamic · myEssential · myEssential Fixe · *withdrawn on 2026-12-01, marked † in the picker for households still on them:* Impact *(Wallonia)* · myDrive, read off their November 2026 cards · the **pro** contracts proComfort · proComfort Fixe · proDrive · proEssential · proEssential Fixe, whose cards bill the green energy contribution apart from the energy price and share one VAT-exempt feed-in offer for sites under 100 MWh a year with a digital meter, printed on each card until September 2026 and since then on a card of its own, "Injection Variable Pro" · since October 2026 the feed-in price is on a card of its own beside each product card (`INJECTION_<product>`), read with it: the monthly Belpex formula on every product but myDynamic, which credits the hourly one · a card served in Dutch is read like its French edition, and the Dutch card stands in when the French address serves the wrong document · every month's card is kept beside the live one from October 2025 (March 2026 for Electricité Fixe and Variable, April 2026 for Impact) and read for a past month, in Wallonia from January 2026 and myDynamic in Brussels from April 2026 · a closed month settles on the rates the next cards print: the energy of a variable card, where another card of the range is printed at the same index and that index is the month's own (the variable cards are on the plain monthly Belpex since January 2027 and on the Belpex_M_RLP before, so December 2026 stays at its estimate without a day-ahead source), and the feed-in of every product but myDynamic, the fixed ones included, and a withdrawn product's last month, which no card of its own follows, on myComfort's next cards | All three regions · [`totalenergies.py`](./custom_components/be_electricity_prices/providers/totalenergies.py) · [notes](./docs/providers/totalenergies.md)
| **Trevion** | Groene Energie Vast · Groene Stroom Flex *(monthly Belpex_RLP_VL)* · Groene Energie Dynamisch · Groene Energie Dynamisch Plus · Energreen · FlexiO Max *(monthly Belpex_RLP_VL, for a FlexiO EMS+; the flexibility fee the EMS+ earns is not modelled)* · *withdrawn on 2026-10-01, marked † in the picker for households still on them:* LifePowr *(monthly Belpex_RLP_VL since June 2026, quarter-hourly Belpex 15 MTU before; replaced by FlexiO Max)* | Flanders only · [`trevion.py`](./custom_components/be_electricity_prices/providers/trevion.py) · [notes](./docs/providers/trevion.md)
| **Wase Wind** | Vol dynamisch *(quarter-hourly Belpex, the feed-in on the same index)* · Vast-dynamisch *(half the energy on the quarter-hourly Belpex, a fixed feed-in in 2026, on the quarter-hourly Belpex from 2027)* · both for a digital meter read per quarter hour · Vast-variabel *(half the energy on the month's Belpex mean, mono / bi / excl. night, a fixed feed-in in 2026, on the month's Belpex mean from 2027)* · Vast *(fixed prices, mono / bi / excl. night, a fixed feed-in; sold from 2027, so until then an entry on it prices on the card published for January)* · Vol dynamisch energiedelen *(from 2027, for a connection in an energy community: the quarter-hourly Belpex with the certificates in the price, Vol dynamisch's feed-in, read off its two cards; until 2027 an entry on it prices on January's)* · the cards print neither a network table nor the federal levies, so the network is read off Fluvius's sheet for each area and the excise is the law's; Vol dynamisch's Energiedelen fee is not modelled | Flanders cooperative, sold in eighteen municipalities around the Waasland · [`wasewind.py`](./custom_components/be_electricity_prices/providers/wasewind.py) · [notes](./docs/providers/wasewind.md)
| **Expert: custom formula** *(no public card)* | Dynamic (`factor × spot + base`) · Monthly average (`factor × monthly-mean spot + base`) · Fixed / manual rate | All three regions; the tax step shows only the boxes your region bills: the green levy box takes GSC + WKK in Flanders and the green-energy contribution in Wallonia and Brussels, and the connection-fee box (the Walloon redevance de raccordement, VAT-exempt) appears on Walloon entries only · [`custom.py`](./custom_components/be_electricity_prices/providers/custom.py)

### The social tariff

A household granted protected status (*client protégé*, *beschermde afnemer*)
pays the social tariff whoever supplies it: one price per meter register for
the whole country, set each quarter by the CREG and published at creg.be. Pick
**Social tariff (CREG, protected customers only)** as the supplier and the
contract naming who supplies you. The price is read from the CREG's
quarterly card and replaces the energy, the network charges and the standing
charge altogether, so there is
no capacity term, data management fee or prosumer tariff. On top of it you
pay the special excise at the protected customer's rate, which the law sets
(1 € per MWh before VAT since August 2026, read from Justel like the household
rate), and in Wallonia the connection fee; you are exempt from the energy
contribution and the Flemish energy fund. Under Wallonia's Impact tariff a
day/night meter pays the day price in the PIC and MEDIUM bands and the night
price in ECO. Engie's Walloon social card states that mapping since April 2026,
so with Engie it holds on a single-rate meter too. Past months back to October
2022 bill on their own quarter's card.
The contract you pick also tells the comparisons whose customer you are: a
credit for new customers alone is not quoted for the supplier that has you.

Feed-in is the part no rule sets: each supplier pays its own or none. Engie and
Luminus print it on their social card and those two contracts credit it;
Fluvius, as social supplier, says it pays none, and no other supplier or
network operator publishes a rate, so the third contract credits nothing
rather than a guess. Both cards print their rates, single and day/night alike,
at the index of the period before and give the formulas behind them: Engie's on
the delivery month's EPEXDAM, Luminus's on the delivery quarter's Belpex. Once
the month or the quarter is over, it settles on its own index, which the next
card tells, key or not; until then it is credited on the month's own mean with a
key or the keyless setting, and as printed without either. In Wallonia Engie's
feed-in row sits under the same head as its prices, so under the Impact tariff
its night figure is credited in ECO and its day figure in PIC and MEDIUM, on a
single-rate meter too.

Until the law has been read once (Justel unreachable on the very first start),
a social tariff entry publishes nothing and a Repairs card says why, since
leaving the excise out or billing the household rate would both be wrong.

**Not supported, and why:**

- **Sparki** and the six **Energy Together** brands (HOA Energy, Servolt
  Energie, Evident Energie, Power2You, Prijspunten Energie, Smappee Smiles)
  publish electricity tariff cards, and the gas integration reads their gas
  cards, but no reader for their electricity cards exists yet. Ask for one with the supplier request form below.
- **Yuso** prices the energy commodity alone, with network tariffs and taxes
  passed through; see the question about business-only suppliers below.

> [!WARNING]
> **Ecofix publishes its cards as page images, and has since August 2026.**
> Nothing in the integration can parse a document with no text in it, so the
> prices come from this project's own reading of the card's pixels: the card
> archive runs a reader built for these cards once a day, files what it read,
> and your entry uses that. It stops by itself when Ecofix publishes a readable
> card again, because what makes a card unreadable is measured on every fetch
> rather than held as a flag against the supplier.
>
> **The comparison pages use that reading too**, and say so. A supplier whose
> card cannot be read used to show up as an error on the ranking, which is the
> one screen that exists to tell you whether to switch to it. Its row is now
> priced from the same reading your own entry uses and tagged `OCR`, and the
> one-off quote adds a line naming the supplier and saying where the figure
> came from. In the first days of a month, until the archive has read its card,
> only your own contract is priced, on the month before's. A price you might
> act on should never hide that it was read off a picture.
>
> **Ecofix Digi is billed on Motion, Flexy, Be Motion and Be Flexy.** Their
> cards charge 5,99 € a month for it beside the yearly fee, 71,88 € a year, and
> Ecofix puts it in every such contract. The Online contracts do without it, and
> the cards of Be Motion+ and Be Flexy+ print no price for it. If you type the
> yearly fee you signed yourself, add it there: 131,88 € for a fee of 60 €.
>
> **Check the taxes against your own card.** The energy formula and the
> yearly fee survive as live text and are read exactly, and the DSO tables
> read off the image are right: those tariffs are set for the calendar year, so
> a picture taken in July still prints September's. The tax block is the one
> that has moved. Ecofix's September 2026 card still carries the federal scheme
> that ended on 1 August, an excise of 0,0503288 with a 0,0020417 contribution
> beside it, where most suppliers' cards for the same month carry a flat
> 0,04876 and no contribution. Neither is billed. Both are federal levies set
> by law rather than by your supplier, so the integration bills what the law
> sets for the month being billed: the contribution was abolished on 1 August
> and is dropped, and the excise is billed at the flat 0,04876. That is the
> 0,0036105 €/kWh, about 12,64 € a year on 3.500 kWh, the stale block used to
> cost you. The daily live check still compares every
> supplier's federal block against the rest and reports a card that drifts. A
> figure the reader could not read whole is left out rather than guessed. If you would rather type the numbers in yourself, the
> **Expert: custom formula** supplier takes them, though its federal levies
> follow the law the same way, unless the entry is marked a business.
>
> The full story — what changed in their generator, what Ecofix said about it,
> the measurements, and the current formulas to copy — is in
> [docs/providers/ecofix.md](./docs/providers/ecofix.md).

Missing a supplier? Ask for it with the
[supplier request](https://github.com/renaudallard/homeassistant_be_electricity_prices/issues/new?template=supplier_request.yml)
form rather than sending a module — see the note at the top of this file for
why. One module, its registration and a fixture-based test is all it takes to
add one; what takes the time is reading the card correctly.

**Why isn't a business-only supplier like Yuso listed?** Not because it is
business-only — professional tariffs *are* supported, see below — but because
Yuso's cards price the energy commodity alone (platform fee plus green/CHP
certificates) and state that network tariffs and taxes are passed through
one-for-one, billed separately by the grid operator. There is no all-in price to
assemble from such a card, for a household or a business alike. The same applies
to any supplier that publishes commodity-only pricing. If you know your own
formula and grid/tax rates, the **Expert: custom formula** supplier lets you
enter them by hand (see below).

**Professional (B2B) tariffs.** Bolt, Engie, Mega and TotalEnergies publish full
professional tariff cards carrying the same DSO and tax tables as their
residential ones, printed **excluding VAT**, and the integration reads them. Pick the supplier, then a *Pro* contract on the contract step, and two
extra settings appear:

- **Prices include VAT** — professional electricity is taxed at 21%. Leave this
  on if your business cannot deduct VAT; turn it off if it can, and every price,
  fee and cost sensor reports the ex-VAT amount you actually bear. Injection
  is credited as the card prints it, excluding VAT, either way: the cards add
  VAT only for a business liable to it, which owes it to the state. A residential contract is always priced with its VAT, whether its
  card prints prices with it or, like Ecopower's, without, so the setting is
  hidden for them.
- **Estimated yearly consumption** — the Engie, Mega and TotalEnergies
  professional cards print the federal special excise as a degressive schedule (bands at
  20 000, 50 000 and 1 000 000 kWh/year) billed *per tranche*, so the rate
  applied is the blend of every band your year's volume spans rather than
  the band it lands in: at 30 000 kWh on the cards from November 2026 that
  is 0.0104 EUR/kWh before VAT (20 000 kWh at 0.0111 and 10 000 at
  0.0090), not 0.0090. Bolt's professional cards printed a single flat excise up to
  October 2026, so the setting does not change what those months bill per
  kWh; from November 2026 they print the schedule too. The household excise was
  degressive too until July 2026 (lower above 20 000 kWh/year), and the
  residential cards that print the table bill a month before August 2026 the
  same way. Once a full year of your own meter is recorded, that measured
  volume is used instead of this figure.

Scope limits, taken from the cards themselves: they price **low-voltage**
(*basse tension* / *laagspanning*) connections only, with injection up to 10 kVA
and consumption up to 1 000 000 kWh/year. Medium- and high-voltage connections,
contracted-power demand charges and reactive-power billing are out of scope —
they depend on per-site contract terms no public card lists.

**Expert: custom formula (no public card).** Some products can't be scraped
because the supplier publishes no public, machine-resolvable tariff card — the
Yuso day-ahead offer, or a one-off group-purchase deal like the Mega iChoosr /
Samen Overstappen *groepsaankoop*. For those, the last entry in the supplier
dropdown lets a knowledgeable user type the pricing themselves: a dynamic
`factor × spot + base` formula, a monthly-average variant that bills a flat rate
equal to `factor × the delivery month's mean spot + base`, or a plain fixed
rate, each with an optional never-negative injection floor (on by default for
the monthly average) — plus the regulated DSO
and tax values, which are identical for every supplier on your grid. You can
also say which supplier the contract is with. The prices of this contract stay
as typed: naming it tells a
[supplier switch](#switching-supplier-during-the-year) and the comparisons whether you stay with the same supplier, since some cards charge
a customer who leaves early and some credits are for new customers only. The
network step can take the DSO values off the published tariff sheet instead:
tick **Take them from Fluvius's tariff sheet for my area** in Flanders,
**Take them from Brugel's tariff sheet** in Brussels or **Take them from the
CWaPE's tariff grid for my operator** in Wallonia, and they follow each
1 January change by themselves, read off the sheet of each delivery year.
Until the entry has read that year's sheet, what the card archive kept of
the month's sheet stands in (see [The card archive](#the-card-archive)), then
the latest earlier sheet held, and the figures typed only until one of them
is read. A month no sheet covers, as those of 2025 in Brussels and Wallonia,
is billed on this year's sheet once the entry has read it. The log warns once
the year has begun and Fluvius or the CWaPE lists no sheet for it, since the bill then goes on at
an earlier one's rates. Brugel's sheet does not print the Brugel
OSP fee, which stays as typed. In Wallonia the operator's approved grid
gives the rates, Impact bands, fixed term and prosumer rate, and the CWaPE's
transport grid the transport, each standing on its own, from 2026, the first
year of the current Walloon tariff structure. The two
federal levies among them follow the law as they do on every card (see
[The federal levies come from the law](#the-federal-levies-come-from-the-law-not-from-your-card)):
from August 2026 the energy contribution is dropped whatever you type, and
the excise is billed at the rate the law sets for the month. Those are
the residential figures: a business (a Yuso customer, say) owes the
professional excise, and owed the contribution until 1 November 2026, so tick
**Business contract** on the tax step and the two levies you type are billed as
typed. The box also puts the
entry in the professional segment, so the comparisons quote it against
professional cards, excluding VAT when the VAT rate you typed is 0 and
including it otherwise. At 0 the figures read from the regulators, the
Flemish network ceiling, Brugel's power term and the network sheet the
network step takes, are billed excluding VAT too, like the ones you typed.
Without the box a 0 rate stands for figures typed with VAT, and the comparisons
quote a card printed without it, such as Ecopower's, with the VAT a household
pays. Coefficients
are entered excluding VAT and the VAT rate grosses them up; its box starts at
the month's residential rate. The spot and the base
are both in EUR/kWh, so a formula printed in c€/kWh on a Belpex in EUR/MWh has to
be converted: (0.1068 × Belpex + 1.5) c€/kWh is a factor of 1.068 and a base of
0.015. An injection formula works the same way and keeps the sign of its base:
(0.07 × Belpex − 2) c€/kWh is a factor of 0.7 and a base of −0.02. In the
monthly-average mode a card that prints one formula per meter takes each in its
own boxes, peak and off-peak on a bi-hourly or digital meter and exclusive
night on a night circuit, a box left blank taking the energy factor or base.
Tick **Index on the residential load profile (Belpex RLP)** when the card's
index is a Belpex RLP (Belpex_M_RLP, Belpex-RLP-M) rather than the plain monthly
mean: the month is then weighted by Synergrid's residential load profile,
averaged over every network operator's column, the blend TotalEnergies' cards
solve to. The profile is fetched live and the plain mean stands in until it is
read. TotalEnergies' Groepsaankooptarief variabel 10-2026 card is the case: its
October indicative rates solve to 181,85 EUR/MWh, the weighted mean comes to
181,6 and the plain one to 174,2. A fixed
contract takes a flat feed-in rate or a formula, which it settles on the
delivery month's mean as the monthly-average mode does: a fixed price for
consumption often comes with a feed-in credit on the month's average spot.
That formula needs the day-ahead prices, so the setup asks for an ENTSO-E key
or the keyless box right after the feed-in step; without either it is never
credited.
Every per-kWh box refuses a figure no
real one reaches, which is how a figure typed in c€/kWh shows up. This trades away the whole point of the live-extractor model: there is no
card to refresh and no drift check, so the numbers are a static snapshot you must
keep current yourself, the network ones aside where the network step takes them
off the published sheet, and a monthly-average rate is a running estimate until
the month closes. For injection, the monthly-average and fixed modes offer an optional
**SPP-weighted** setting: it fetches Synergrid's national solar production profile
and weights the monthly day-ahead mean by it (as SPP-indexed contracts do) instead
of a plain average — much closer for a solar prosumer, since the plain mean
over-credits injection by weighting the cheap midday hours the same as the rest.
It uses the published *ex-ante* profile, which is the one the suppliers' own
settled indices are computed on: measured over January to August 2026 this
reproduces the Belpex-SPP-M Energy Knights publishes to 0,007%. Three suppliers
(EBEM, Trevion and Ecopower) weight the quarter-hour prices instead of the hourly
ones and so publish a value about 1 EUR/MWh lower; their closed months are settled
on the figure their own card prints rather than on this mean (EBEM's up to
November 2026, as its cards no longer print it). Elegant's EPEXDAMSPP is
the series EBEM and Trevion publish, and its closed months are settled the same way,
on the value Elegant publishes for the month. It falls back to the plain mean if the profile
can't be fetched. A backfill reaching into an earlier year weights its months on that
year's own profile, which for 2025 reproduces Energy Knights' published figures to
0,004 EUR/MWh; 2024's is published per grid area only and is not read, so its months
are weighted on the current year's.

### How often the integration polls

The coordinator ticks once an hour. On each tick it runs the supplier's
**`probe()`** — a cheap freshness check that returns a key (`Last-Modified`,
`ETag`, or the resolved PDF URL) — and only re-runs the full PDF fetch when
that key changes from what we last fetched. This catches a supplier
publication within an hour at near-zero ongoing bandwidth instead of a
fixed 24-hour schedule. Suppliers that have no usable probe (energie.be, Engie
and Luminus, where no cheap freshness key is exposed, the social tariff and Dots Energy) keep the time-based
24-hour TTL, except that a card past the last day it states, or past the
month its title names when it states no day, is asked for again at the next
hourly tick, so the new month's card is picked up on the 1st rather than up
to a day later. Mega's professional cards and EnergyVision's Brussels cards
take the same TTL, since their probe has no key to give. DATS 24, whose one
product is withdrawn, reads its last card once and holds it; its past months
still come from its archive.

## What the integration computes

For every hour, an all-in EUR/kWh built up as

```
all_in = (energy + distribution + transport + levies) × (1 + VAT) + VAT-exempt levies
```

Each component comes from the supplier's tariff card and the configured DSO.
For dynamic contracts the energy term is `factor × spot + base`, where `spot`
is the Belgian day-ahead price from the ENTSO-E Transparency Platform —
published at 15-minute resolution since the SDAC switch of Oct 2025. The
integration aggregates it to hourly except for suppliers that bill per
quarter-hour (Belvus Dynamisch, Cociter, Dots Energy, EBEM, Ecofix, Ecopower Dynamische Burgerstroom, energie.be, Energy Knights Agilior Online, Optima Online and their Green twins, EnergyVision, Engie, OCTA+, Trevion and Wase Wind Vol dynamisch, Vol dynamisch energiedelen and Vast-dynamisch, plus Bolt, Frank Energie and the custom supplier's dynamic formula with the quarter-hour box ticked), which keep the
native 15-minute slots. A contract start date on an older card that named the hourly index
(OCTA+ before 2026, Engie Dynamic and Ecopower Dynamische Burgerstroom before October 2025)
keeps that card's formula, settled on the grid of the current card.

VAT is applied to each component and a VAT-exempt levy (the Walloon connection
fee) is added at face value, so `energy_component + network_component +
taxes_component` always equals `current_price` to the cent.

### The VAT rate

Residential electricity carries 6% VAT. Most cards print their prices with it
included and say so ("Prix 6% TVA comprise", "inclusief 6% btw"), and those cards
are priced at the rate they state. Some do not state one (Bolt, energie.be,
OCTA+ since June 2026, and TotalEnergies' Brussels variable cards since
September 2026, whose text lost the digit), so their formula is priced at the rate of the month being
billed, as are the regulated figures published without VAT (the flat excise, the
Flemish network ceiling and the Brussels power term). That month's rate is the one
the cards themselves agree on, read from the project's card archive (see
[The card archive](#the-card-archive)): if the law changes the rate, the cards
change with it, and so does every price they leave without one. A contract that locks its
signing-month formula is billed at the VAT of the month delivered, not the month
it was signed in. Professional contracts use the standard 21%.

### The federal levies come from the law, not from your card

Two items in that `levies` term are set by federal law rather than by your
supplier: the **special excise** and the **energy contribution**. One rate
applies to every residential customer in the country in a given month (a
protected customer on the social tariff owes a rate of its own, see
[The social tariff](#the-social-tariff)), so the month being billed decides
them, not the month your card was printed in.

From **1 August 2026** the law set a flat excise of **4,876 c€/kWh** including VAT (4,6 excluding) and
abolished the energy contribution, folding it into that rate. The integration
reads the excise from the law itself, article 419 of the programme law of 27
December 2004 as consolidated on Justel (ejustice.just.fgov.be), once a day,
and bills it for every month the law sets. A card that still prints
the old pair is not billed as printed. Four suppliers were still printing some
of it in September 2026: Ecofix, whose card is an image of its July card, and
Aspiravi printed the whole old pair, Cociter the contribution beside the new
excise, and TotalEnergies a rounded excise with the contribution. Together the two
corrections are worth about 12,64 € a year at 3.500 kWh on an Ecofix or
Aspiravi contract.

From **1 November 2026** the law of 25 October 2026 on the energy norm
(Moniteur belge of 30 October 2026) lowers it to **4,4732 c€/kWh** including
VAT (42,20 € per MWh excluding), then to 39,20, 36,20 and 34,20 € per MWh
excluding VAT each 1 January from 2027 to 2029, where the law before it had 43,
40 and 38. Justel had not consolidated that law yet when it took effect, so the
integration holds its figures too and lays them over an older reading of the
text. The months of August to October 2026 keep 4,876, which Justel no longer
prints, since a consolidated text only has the wording in force.

Two limits worth knowing. **Professional contracts keep their own excise**,
because that scheme bands it by annual volume and is a genuinely different
rate. Their energy contribution follows the law all the same: the law of
25 October 2026 struck it from a business's bill too from 1 November 2026, so
Engie's professional cards of November 2026, which still print it, are not
billed it. And **the correction covers the months the law sets**: each January
step is billed from its own month because the law states it. The figures that
look ahead, the rolling year cost and the comparison page, price the coming
twelve months once at today's tariffs, today's excise included, so they take
a step only once its month has come. Your card's own excise is used for the months
before August 2026, which the correction leaves alone, except where a later
card stands in for a month whose own card no archive kept (TotalEnergies
before the first card it kept and the integration reads: October 2025 for
most, January 2026 in Wallonia, March 2026 for Electricité Fixe and Variable,
and April 2026 for Impact and for myDynamic in Brussels; Ecofix before
August 2026 but for May): that month is billed the excise table and the
energy contribution the law set then, read once from Justel's archived copy
of the same article, from July 2023, since the law that wrote that table set
another rate on its first band until June 2023 (read from that law too);
an earlier month keeps the card's. Where the card prints
the degressive table of the time, a household above 20 000 kWh a year is
billed the blend over its volume; Cociter's card prints only the first tranche
and energie.be's and Frank's say the excise is degressive without the other
rates, so those bill the first tranche on every kWh. The card's excise is
also used for as long as the law has never been read. Once read it is kept
across restarts, so that only happens while Justel (ejustice.just.fgov.be) cannot
be reached from your Home Assistant at all, and a warning in the log says so
every six hours until it can. The contribution stays dropped: it was
abolished, not set for a period.

The daily live check compares every supplier's federal block against the rest
and reports a card that drifts (the social tariff is left out of this and of
the network comparison below: it bills the protected rate and no network
rows), which is how a supplier that corrects itself
gets noticed: Bolt and Trevion both did between August and September. It
also reads article 419 from Justel the way the integration does, and reports
a page that no longer reads, a running month it gives no rate for, and a
month whose cards agree with each other but not with what the integration
bills from the law.

The network rows are compared the same way, per DSO: distribution, transport,
metering, capacity and prosumer figures are set by the regulators, so a card
printing another figure than the rest is reported. Unlike the federal levies,
network figures are billed as each card prints them, with three exceptions taken
from the regulator instead: the VREG network ceiling in Flanders, read off
Fluvius's tariff sheet of the year, Sibelga's power term in Brussels where
a card leaves it out, and your area's network on a card that may print other
prices than the ones in force, once the regulator's sheet of the year is
read: Bolt's in Wallonia and Brussels, OCTA+'s in both regions and Eneco's and
EnergyVision's in Wallonia from January 2027 on, and Belvus's of January to April.
The comparison leaves those cards out.
The report names the cards whose households pay a figure the others do not.

## Sensors

All sensors share one device per config entry.

### Always created

| Sensor | Description |
| --- | --- |
| `current_price` | All-in EUR/kWh **now**. Attributes carry today's and tomorrow's slot-by-slot prices, the four cheapest and four most expensive hours of today (not necessarily consecutive), the snapshot's publication month and age, `card_read_by_ocr` while a card is being read off its pixels, and, on a contract priced on the month's index, `energy_index_mtd_eur_per_kwh`: the index the energy component is built on so far this month, where the card prints its price on an estimate of it. See [docs/entities.md](./docs/entities.md). |
| `next_hour_price` | All-in EUR/kWh for the next hour. |
| `today_average` | Daily average all-in EUR/kWh. |
| `today_min` / `today_max` | Daily extremes. |
| `tomorrow_average` | Average all-in EUR/kWh for tomorrow. Empty until ENTSO-E publishes the next-day curve (~13:00 CET) for dynamic contracts; available all day for fixed, variable and monthly-indexed contracts, except on the last day covered by a monthly card, where next month's rates are not published yet. Tracks `tomorrow_prices_available` exactly: the sensor has a value when that binary sensor is on. |
| `tomorrow_min` / `tomorrow_max` | Tomorrow's extremes. Same availability as `tomorrow_average`. |
| `energy_component` | Energy-only EUR/kWh now (VAT-inclusive). |
| `network_component` | Distribution + transport EUR/kWh now (VAT-inclusive). |
| `taxes_component` | Levies EUR/kWh now (VAT-inclusive). |
| `fixed_fee_eur_per_year` | Supplier's flat annual subscription fee (EUR/year), parsed from the tariff card. |
| `energy_fund_eur_per_month` | Flemish Energiefonds in EUR/month, as the card prints it for your contract (€0 outside Flanders, €0 for a domiciled residential customer in Flanders, and the non-residential figure on a professional contract). With **Domicile** unticked (setup step 8), the non-residential rate the Flemish government publishes for the year instead. |
| `current_year_cost` | Running bill **since 1 January**, or since your contract start date if you tick that option. Every kWh is priced at the tariff that applied when you used it: past months bill on their own card where the supplier archives historical cards (Aspiravi / Belvus / Bolt fix / Cociter / DATS 24 / EBEM / Ecopower / Elegant / Eneco / energie.be / Energy Knights / EnergyVision / Engie / Frank / Luminus / Mega / OCTA+ / social tariff / TotalEnergies / Trevion / Wase Wind), and for every supplier from August 2026 on (May 2026 for Ecofix, November 2026 for Dots Energy) through the project's [card archive](#the-card-archive), on the current one as a stand-in where neither has it (with that month's own federal levies), dynamic contracts replay each hour's actual spot, and annual fees pro-rate across the year. Under the Walloon compensation regime injection nets against consumption and the energy term is floored at zero, so a value that stops moving while you keep injecting is that floor rather than a stalled sensor. Changed supplier during the year? Record the switch and each contract is billed on its own supplier's cards for its own days, listed in the `previous_contracts` attribute: see [Switching supplier during the year](#switching-supplier-during-the-year). Configured in the **Energy meters** step. A refresh the recorder does not answer keeps the last figure rather than publish a year priced at fees alone. Coverage and cost attributes (`hours_seen` / `hours_priced` / `hours_elapsed`, `days_seen` / `days_priced` / `days_elapsed`, `injection_hours_uncredited` / `injection_days_uncredited`, `capacity_ytd_eur`, `fees_ytd_eur` and the rest) say how complete the figure is: read them with [When the year-to-date looks too low](#when-the-year-to-date-looks-too-low), and see [docs/entities.md](./docs/entities.md) for the full list. |
| `current_month_cost` | The same bill as `current_year_cost` over the running month, which is the period a household budgets in and the one an invoice covers. Priced as its own window rather than sliced off the year, so under the Walloon compensation regime it nets **that month's** registers and twelve of these do not add up to the yearly figure; on every other regime they do, a first-year welcome credit included: the month takes the year's credit to date less the year's to the day before the month. What the year prices again on every tick can still set them apart: it bills each of the last eleven closed months' Flemish capacity charge on the twelve-month mean at that month's end, whichever contract supplied it, counting a month the peak history did not reach at today's mean, and an older month whose twelve peaks are not all held on today's mean, and it reads a volume tier off today's yearly volume and prices a month no card was kept for on the card in hand. Carries the same breakdown attributes as `current_year_cost`, counted over the month only, with `_ytd` in a name read `_mtd` (`consumption_mtd_kwh`, `injection_mtd_kwh`, `capacity_mtd_eur`, `fees_mtd_eur`, `standing_charges_mtd_eur` and the rest). `welcome_credit_eur` is the credit the month's figure carries and `previous_contracts_eur` the earlier contracts' share of the month. To chart the month by part, add `energy_component_mtd_eur`, `green_component_mtd_eur`, `network_taxes_mtd_eur` (the network and the other taxes of the same kWh), `capacity_mtd_eur`, `standing_charges_mtd_eur` and `previous_contracts_eur`, and take off `injection_credit_mtd_eur`, `welcome_credit_eur` and `loyalty_discount_eur`, each where it is listed; `fees_mtd_eur` is the capacity, standing and prosumer charges together, so it goes in instead of them and not beside them. Under the compensation regime the parts of the kWh count what was drawn and the bill charges the net, so they do not add up to it. Home Assistant keeps no history of these attributes: a template sensor on one does. Resets on the 1st. See [docs/entities.md](./docs/entities.md). |
| `tomorrow_prices_available` | Binary sensor. ON when the price table covers at least one hour with tomorrow's local date **and** the supplier's published validity still covers tomorrow. Useful as a trigger for dynamic-tariff automations that should only fire after ENTSO-E publishes the next-day curve (~13:00 CET). For fixed/variable contracts it is ON throughout the month, midnight included, but flips OFF on the last day of a month whose card stops at month-end, since next month's rates are not published yet. A dynamic contract whose card stops at month-end turns ON that day too once ENTSO-E publishes, and on the days after it while next month's card is late, up to the 7 days past its end that make the card stale: its tomorrow is the day-ahead curve on the current card's formula, which next month's card may still change. A card that states no validity date is taken to end with the month its title names (Bolt, TotalEnergies). A product the supplier has withdrawn stays ON on its last card, which is the one every day is priced off. |
| `projected_year_consumption` | kWh your meter will have recorded by 31 December: what it recorded from 1 January to yesterday, plus what it recorded over the same remaining days last year, so the rest of the year follows your own season rather than an average day. Last year's days a reading in January closes the gap over, as in a history imported from readings weeks apart, are shared out from that reading. Without last year's history, an entry that already loads Synergrid's residential load profile (an RLP-indexed card, or the compensation regime) extrapolates this year's days on that profile once 90 of them are recorded; the profile is never downloaded just for this. Otherwise unknown. Moves once a day. The `volume_basis`, `ytd_kwh` and `remaining_kwh` attributes say which method was used and how the figure splits. |
| `projected_year_cost` | Shown as *Rolling year cost*. Roughly what a year on this contract costs in EUR, priced once at today's tariffs against the volume your meter recorded over the last 365 days (`rolling_year_consumption`), or, short of a year of readings, against the yearly volume you entered or an estimate; the `volume_basis` attribute says which. It covers the last 365 days, not the calendar year that `current_year_cost` and the `projected_year_*` kWh sensors cover. An indication for ranking contracts, not a forecast of your settlement: tariffs move and your usage will not repeat exactly. A card that settles on a monthly Belpex index, or one your ENTSO-E key or signing cohort re-prices on it, holds this month's index for the year (Luminus ComfyFlex and ComfyFlex+ the quarter's), the way a variable card holds its printed rate. Unknown on a dynamic contract, early in a month whose index is not known yet, and under the compensation regime, with a feed-in meter wired, until a full year of your feed-in is recorded, since a shorter window cannot be netted against a year; with no feed-in meter wired the year is billed gross, as `current_year_cost` bills it. A feed-in credit that follows the spot price per slot is credited on the day-ahead prices of the past year's closed days, each hour weighted by what you exported in it, as the comparison page credits it, so the figure does not move with each day's prices. It needs a full year of both: the day-ahead is fetched from 1 January (or from the first day of the quarter your contract started in, if you bill from the contract start) and then kept for a year, so until a full year of day-ahead prices and of your own feed-in is held (in an installation's first year, and after a change of contract) the credit is left out and the attributes say so; the comparison page and the daily ranking leave it out too, the page's note says so and the ranking tags the row. See [docs/entities.md](./docs/entities.md). |
| `projected_year_end_cost` | What this calendar year's bill will stand at on 31 December, in EUR: the bill `current_year_cost` walks, run on to 31 December over last year's same remaining days (the days `projected_year_consumption` and `projected_year_injection` read them from), each month to date on its own card and the months after this one on today's card. Fees, the welcome credit, a loyalty discount and any earlier contracts after a supplier switch are in it, and under the Walloon compensation regime the year is netted once, so a summer surplus pays for the winter after it rather than being forfeit. A month-indexed card holds this month's index to 31 December (Luminus ComfyFlex and ComfyFlex+ the quarter's). Unknown on a dynamic contract, on a feed-in credit that follows the spot price per slot, early in a month whose index is not known yet (energy or feed-in), and when your meter's history does not cover last year's remaining days; the `energy_basis` and `volume_basis` attributes say which. A gap in last year's history is shared out over its days, as the projected volumes share it, a gap that a reading in January closes included; an hourly-billed contract reads last year's hours as recorded, so a gap that last year's remaining days begin or end in leaves it unknown once it is longer than the few missing days a measured window allows. The `days_seen`, `days_priced` and `days_elapsed` attributes (`hours_*` on an hourly-billed contract) count the year's days as `current_year_cost` does, so a stretch the recorder lost, which both bill without its energy, shows here too. Moves once a day, and when the card or this month's index does. |
| `rolling_year_consumption` | kWh your meter recorded over the last 365 days, today's live reading included: the volume `projected_year_cost` prices. Up to 15 missing recorder days are scaled across; with more missing it is unknown rather than part of a year. A meter's outage counts once: Home Assistant puts its energy on the first day back, which is shared out over the missing days, as is each reading of a history imported from readings weeks apart, unless the outage outlasted the recorder's `purge_keep_days` and the energy was lost. The `volume_basis` attribute says how many days were measured. |

### Conditional

| Sensor | Created when | Description |
| --- | --- | --- |
| `capacity_cost` | Region = Flanders, not on an exclusive-night circuit | This month's capacity cost in EUR (`billed_peak_kw × DSO_capacity_rate × days in the month / days in the year`), billed per day as the supplier bills it, so a 31-day month costs a little more than a 30-day one and the year adds up to the yearly rate. It is capped at the VREG network ceiling of the year, read off Fluvius's tariff sheet and kept across restarts, the year before's standing in until Fluvius publishes the year's, unless your card prints a higher one, its own year's: capacity plus the per-kWh network term never costs more than that ceiling times your yearly volume, though the capacity charge never drops below its 2.5 kW minimum. `billed_peak_kw` is the mean of your last twelve monthly peaks, each floored at 2.5 kW first, which is what Fluvius charges on, so this stays steady through the year rather than tracking whichever month you are in. This charge also accrues into `current_year_cost`, so the two are consistent rather than the capacity term being invisible in the running bill. Carries `billed_peak_kw`, `months_counted`, `monthly_peaks_kw` and `capacity_rate_eur_per_kw_year` attributes; `capacity_rate_eur_per_kw_year` is the DSO's capacity rate this cost is worked out at, in EUR per kW per year, before the network ceiling and with VAT when your costs include it: your card's, the one you typed for a custom supplier, or Fluvius's sheet where that one is billed, and unknown while there is none; `monthly_peaks_kw` lists the months in the mean, keyed by each month's first day, with the peak as measured (before the 2.5 kW floor), the running month among them once its peak reaches the mean of the others, or when it closes; `months_counted` reaches 12 after a full year of history, and until then the mean covers only the months measured so far (earlier months can be added with **Configure → Import monthly peaks from Mijn Fluvius**, and a DSMR meter's with **Load past monthly peaks**), none before the month the analog meter was replaced in where you entered that day. The `billed_peak_kw` of `current_year_cost` is the mean of what your current contract's days this year were billed on, so it can differ from this one. With a fixed peak, `billed_peak_kw` is the value you entered (at least 2.5 kW) and `months_counted` reads 0 with `monthly_peaks_kw` empty, since no mean is taken. On an analog meter it is the flat charge Fluvius bills on 2.5 kW, with no ceiling, and `months_counted` reads 0 with `monthly_peaks_kw` empty. |
| `monthly_peak_kw` | Region = Flanders, not on an exclusive-night circuit | Running monthly peak power in kW (resets the 1st), reported as measured, so it reads 0 with a fixed peak or an analog meter, which measure nothing and add no month to the history. With a fixed peak the months measured before stay, and count again when you return to the sensor; ticking **Analog meter** drops them, so the meter Fluvius later puts in its place starts a mean of its own. Where you entered the day it was replaced, the months before that day's month are left out of the mean but kept, since a sensor could only have measured them on the analog meter, and the days before it are billed on the flat 2,5 kW. Version 0.28.5 and earlier banked the fixed value into each month as if measured; the first start after upgrading drops the months holding exactly your fixed value. If you changed the fixed value since, the months at the older one stay: run **Configure → Reset the monthly peak** once to clear them. The 2.5 kW regulated minimum is a billing rule and is applied to `capacity_cost` instead, so a quiet household now reads its true peak here rather than 2.5. State class is `MEASUREMENT` (mandated by HA for the POWER device class), so the long-term-statistics graph defaults to the **mean** aggregation. To see the true monthly peaks, switch the statistic-graph card to **Max** under Developer Tools → Statistics. The month's last day gets one more reading a minute before midnight, so a peak set in its final hour is still banked. **Configure → Reset the monthly peak** drops the rolling max so the next tick rebuilds it, and clears the monthly peaks banked so far, so the twelve-month mean behind `capacity_cost` starts over (use after a misconfigured sensor inflated the peak). It used to be a button on the device page, which any user could press; only an administrator can open **Configure**, and the old button is removed from your entities by itself. |
| `prosumer_cost` | Wallonia, compensation regime + `solar_kva > 0` | Monthly compensation fee in EUR (`solar_kva × (DSO_prosumer_rate + supplier_forfait) / 12`). Most suppliers bill only the regulated DSO rate; Cociter Tarif Variable and Variable Trihoraire, Mega and OCTA+ add a supplier-side PV forfait (already TVAC) on top, held at the card you signed on like the yearly fee. Only valid for Walloon installations certified before 2024-01-01; ends 2030-12-31. |
| `price_peak` / `price_offpeak` | Bi-hourly meter, or digital (smart) meter on a fixed, variable or monthly-indexed card | The contract's **constant** day and night all-in rates, both readable at once. `current_price` follows the clock and holds whichever band applies now, which the Home Assistant energy dashboard cannot use: configuring a grid source with two tariffs asks for one price entity per tariff, permanently. These are those two. A card priced on the month's index has one rate per band for the whole month, so these show it at the month's mean. Unavailable on a contract with no constant band rate, which is every dynamic and time-of-use one. Not created on the Walloon *Tarif Impact* DSO tariff, whose distribution follows the CWaPE bands and has no day or night rate, except on an *Expert: custom formula* entry. |
| `injection_price_peak` / `injection_price_offpeak` | Bi-hourly or dynamic (smart) meter, injection regime | The feed-in credit of each register. A card that prints a day and a night injection rate (Trevion Groene Energie Vast, the Engie and Luminus social tariff cards, Bolt's variable cards on the variable settlement in Flanders and Brussels, and a contract signed on a Luminus card of January to June 2025 or on an Engie Easy Fixed, Easy Variable or Flow card up to February 2025) gives each its own, on the delivery month's index where the card gives a formula per register; every other card credits both registers on one formula or rate, so both show the current credit, the same figure as `injection_price`, which is what lets the Energy dashboard price each return register off its own sensor. Both or neither: a card carrying only one of the pair is read as having none. |
| `injection_price` | Injection regime | EUR/kWh paid for energy fed back to the grid. A card that indexes the credit per settlement slot follows the spot slot by slot, per quarter-hour on Bolt's fixed cards although their price table is hourly; one that indexes it on the delivery month is resolved against that month's own mean; a flat card shows its printed figure. Without an ENTSO-E key or the keyless setting a card that indexes the credit on the month shows the figure it prints, where it prints one, or on a contract with a start date or a tariff card month the formula you signed at the index that figure was printed at, and the figure on the card you signed where the two cards name different indices; a credit settled per slot is unknown. Carries `today`/`tomorrow` arrays of the credit per slot on every card that prices the feed-in, flat ones included, for the injection chart below. See [docs/entities.md](./docs/entities.md). |
| `projected_year_injection` | Compensation or injection regime | The same for feed-in, read off your injection meter. Its fallback is Synergrid's solar production profile, used only where the entry already loads it (a feed-in indexed on Belpex SPP, or a custom entry weighting its feed-in on SPP). |
| `rolling_year_injection` | Compensation or injection regime | The same as `rolling_year_consumption` for feed-in, read off your injection meter. |
| `contract_end_date` | A contract end date is set | Timestamp of your contract's end date (`device_class: timestamp`), so an automation can remind you to renew before it rolls over. Changes no billed rate. It does bound the projections: `projected_year_cost` reads it to report how much of the 365 days it prices today's contract still covers, and `projected_year_end_cost` how much of the rest of this year. Stays available even when a supplier fetch fails. |
| `potential_saving` | *Compare every supplier daily* is ticked, and your contract has an alternative of its kind in your region to rank against | EUR a year the cheapest alternative would save you against your own contract, from the nightly ranking. Negative means nothing on the market beats what you have. Attributes carry the volume it was priced on and where that came from (`volume_basis`; a home with no meter wired, or with less than 90 days of readings, is ranked on 3.500 kWh) and the whole ranking, each row with its annual cost and its year-to-date figure (none on 1 January until the new year's first ranking), or `ytd_gap` for what that one lacks: `card` when the card of one of the year's months is in no archive your entry reads, could not be read or has no price for your home, `index` when a month settles on day-ahead prices or a Synergrid profile that are not held, or on a formula its card does not print, `meters` when an earlier contract of the year read other meters, `unread` when Home Assistant's recorder did not answer for your meters. On your own row, beside a figure, `card` or `index` means that a month of it is billed on another month's card or at another index than its own, as your sensor bills it. A row whose feed-in credit is left out carries `feed_in_uncredited: true`, and the ranking page tags it `NO FEED-IN`: its card prints no feed-in price, as OCTA+'s and Mega's since January 2027 (the social tariff and DATS 24 in Wallonia can pay none and are not tagged), or one that follows the spot price per slot while a full year of day-ahead and of your export is not held yet, and its figure is high by a year of that credit. A row whose card rewards paying by direct debit, when your own card never asked how you pay, is priced as not paying by direct debit, carries `direct_debit_assumed: true` and is tagged `NO DIRECT DEBIT`; the one-off comparison asks instead. A row whose card weights an index by a Synergrid profile the installation does not hold is priced on the plain monthly mean for an energy index, or at the index this month's card was printed at for a feed-in one, carries `profile_missing: true` and is tagged `NO PROFILE`. A row whose card is indexed on the running month or quarter, priced on its printed rate or the running mean until the period settles, carries `provisional: true` (a feed-in index counts only when you sell your export on the injection tariff) and is marked `~`, as the gas integration marks a provisional price. A row billed at the day-ahead price of each hour holds the prices of the day of the ranking for the whole year, so it and the saving move from one night to the next; it carries `dynamic: true` and the page says so under the table. Without an ENTSO-E key and the keyless setting, every feed-in that settles on a month of the day-ahead price is credited at the index this month's card was printed at, your own contract's too when its feed-in is one of them, which the ranking page says once under the table. Survives a restart, unless you changed a setting of the entry since the ranking ran (the supplier, the meter, the solar regime or any other): it is then discarded until the next nightly ranking. A night on which Home Assistant's recorder does not answer keeps the previous ranking, one on which the card you signed on cannot be read keeps last night's, and one on which it fails only for the year-to-date figures publishes the ranking without them. See [docs/entities.md](./docs/entities.md). |
| `bill_check` | An Eneco entry with an Eneco bill picked under *Check an Eneco bill* | How many lines of the last Eneco bill this entry prices otherwise, beyond the bill's rounding. Each line is in the unrecorded `lines` attribute with the price billed and the price this entry uses for the same dates. See [Checking an Eneco bill](#checking-an-eneco-bill). |
| `ev_home_charging_rate` | *Publish the CREG home charging rate for a company car* is ticked | For a company car charged at home: the most an employer may reimburse per metered kWh, free of tax and social contributions, when it pays a flat rate (circular 2024/C/77), in EUR/kWh for your region and the running quarter. Computed from the CREG's monthly prices the way the SPF Finances does in the circular's quarterly addenda, and read once a quarter. It is a ceiling, not what every employer pays: an employer may pay less, must pay the lowest of the three regions if it ignores where its staff live, or may reimburse your actual cost instead. Attributes carry the quarter and every quarter the CREG's file covers, so last quarter's kWh can be settled at last quarter's rate. Not part of `current_price`. |

## Installation

### HACS (recommended)

[![Open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=renaudallard&repository=homeassistant_be_electricity_prices&category=integration)

That button opens HACS on your own Home Assistant, already on this
integration: download it there, then restart Home Assistant and add it with

[![Add the integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=be_electricity_prices)

Both links go through [my.home-assistant.io](https://my.home-assistant.io),
which redirects to whatever address you use for Home Assistant; the first
time, it asks you for it once and remembers.

By hand, if you would rather: open HACS, search for **Belgian Electricity
Prices** — it ships in the HACS default store, so no custom repository is
needed — download it, restart, then **Settings → Devices & services → Add
integration → Belgian Electricity Prices**.

### Manual

Download the latest [release zip](https://github.com/renaudallard/homeassistant_be_electricity_prices/releases),
extract it under `<config>/custom_components/be_electricity_prices/`, and
restart Home Assistant.

`pypdf`, `pdfplumber`, `defusedxml` and `pyxlsb` are the only extra
runtime dependencies; Home Assistant installs them automatically from the
manifest.

## Configuration

The UI walks **up to twelve steps**, thirteen with the *Expert: custom formula*
supplier, depending on contract type and region. Apart from two paths no
EUR values are asked, since energy, DSO and tax rates all come from the
supplier's tariff card. The exceptions are the optional **signing-rate**
step and the **Expert: custom formula** supplier, which has no card and asks
for the whole set. Every figure you type, those, the inverter's kVA, a fixed
capacity peak and the custom VAT rate, takes a decimal comma or point, as
Belgian cards print them.

The signing-rate step appears on a fixed, dynamic or monthly-indexed contract
(a Bolt variable card billed per quarter-hour counts as dynamic) when you set a
contract start date or a tariff card month. On a variable, time-of-use or Tarif
Impact contract it asks for no rate, and the prices stay the card's. On every
contract it asks for the yearly fee, 0 for one you do not pay. It is not asked
for the social tariff nor for Wase Wind, whose card of the month applies to
every customer whenever they signed.

With a contract start date set, the step also asks for the **welcome discount**
your contract states: a percentage off the energy price during its first 12
months, 43 for 43 %. Fill it in only where the contract grants another discount
than the card. It takes the place of the card's own welcome discount, be that a
percentage, an amount or free kWh, and 0 means your contract grants none; a
bonus the card grants on the feed-in stays. The 12 months count as the card's
own do: from the start date, or from the month of a later tariff card where the
supplier grants its discount again on a renewal. With a start date before the
product was sold nothing is taken off until you fill in the month of the tariff
card you moved to it on, a card of the product's first year or one that grants
the discount again on a renewal.

The step is only for a contract whose figures differ from the
supplier's published card. Many offers, promotions sold through comparison
sites among them, have a card of their own, which is already read: leave the
step empty then. A spot factor multiplies the market price in EUR/kWh and a
base is in EUR/kWh, so a formula printed in c€/kWh on a Belpex in EUR/MWh has
to be converted: (0.1068 × Belpex + 1.5) × 1.06 c€/kWh is a factor of 1.13208
and a base of 0.0159. Per-kWh values include VAT on a residential contract and
exclude it on a professional contract and on Ecopower's cards; the yearly fee
includes VAT. When you edit an existing entry, each box also shows what the
current card gives it, so you can see whether your contract says anything
different, as long as the edit keeps the same supplier, contract and region
(recording a supplier switch never does). An edit that changes any of the
three starts the boxes empty: a rate typed for the contract being left is
dropped rather than billed on the new card.

1. **Supplier + Region** — Flanders / Wallonia / Brussels. Suppliers that
   have announced their exit from the residential market are dropped from
   the list, though an entry already on one keeps showing it so it stays
   editable. The region does *not* filter the list: pick a supplier that
   sells nothing in the chosen region and the step is re-shown with an
   error rather than the supplier being hidden.
2. **Contract** — filtered by supplier *and* region (e.g., TotalEnergies
   Impact only appears in Wallonia). Bolt's variable cards and Frank Energie's
   dynamic tiers then ask whether you are billed per quarter-hour; on Bolt the answer moves
   the contract to dynamic settlement. The same step takes the optional
   **Contract start date**, **Tariff card month** and **Contract end date**,
   and the **Bill the year-to-date from the contract start date** box. Left
   unticked, the year-to-date counts the months before the start date too.
   Those and any before the tariff card month (a renewal re-signs onto a later
   card) each bill on their own month's card. The discount a card gives on the
   first year counts from the start date, or from a later tariff card month on
   Bolt, EnergyVision, Frank Energie and OCTA+, and on Mega's household cards
   since October 2026, which do not keep it from existing customers. What the
   card before still owed you is left out then: record the renewal as a
   [supplier switch](#switching-supplier-during-the-year) to count both.
   On Eneco Zon & Wind Flex, set the tariff card month from
   "Carte tarifaire version: 01YYMM" on your bill, or from the
   [eneco integration](https://github.com/renaudallard/homeassistant_eneco)'s
   tariff card sensor (its `card_month` attribute): 012210 is October 2022.
   Ticked, a contract indexed on
   the month's mean still bills the start month at the whole month's index
   (Luminus ComfyFlex the quarter's), and the comparison pages price the
   other cards the same way, so the day-ahead prices are fetched from the
   first day of the start date's quarter; only the days from the start date
   are billed. A product the supplier no longer
   sells is still listed, marked †, for a household whose contract still runs
   on it: it bills on the last card published for it, or with a start date on
   the card of the month signed. On Bolt, EnergyVision and Mega the step also
   offers **The "Tariff card month" field holds the day I signed**: ticked,
   with the day you signed in that field, the contract is priced on the card
   in force that day once that month is over (while it runs, on the month's
   current card), which differs only in a month the supplier reissued its
   card in. Bolt's fixed cards of March 2026 are 12,98 c/kWh up to the 13th
   and 15,61 from the 14th. Unticked, a contract whose supply started in the
   card's month gets the card in force on its start date, the last day it can
   have been signed on: the first for a start on 5 March. One signed for a later
   start gets the month's last card, so tick it if you signed from the 1st to
   the 13th of March for April. Bolt's variable cards are not read by the day.
   EnergyVision put its Flemish 1.800 kWh card of
   December 2026 up again for the households signing from the 4th, its
   welcome discount 0 EUR where the first version's is 35; a month's card is
   the version in force on its last day, and today's the one in force today.
   Mega often brings out a new card within the month, mostly with another
   first-year ristourne and sometimes at another price: Cosy Fixed went from 14,62
   to 17,13 c/kWh on 6 March 2026.
   Where the integration reads only some of a
   withdrawn product's cards (DATS 24's), a signing month outside them is
   refused, with the months it reads: no card would be read for it, and each
   month would bill on its own card's formulas without a word. Home
   Assistant's date fields cannot be emptied, so once a date is set the step
   also offers **Remove the dates**: ticked, saving removes the start date,
   the tariff card month and the end date. The
   settlement question and the signing-rate
   step, where they apply, come right after it, before the DSO.
3. **DSO** — filtered by region.
4. **Meter type** — *mono* (single rate), *bi* (peak / off-peak),
   *dynamic* (smart meter), or *exclusive-night circuit* (a separate
   meter; see the section below). Dynamic, TOU (Engie Empower Flextime,
   Luminus SmartFlex, TotalEnergies myComfort Smart and Smart Fixe) and Impact contracts (Cociter Tarif Variable
   Trihoraire, Mega Off-peak Impact, OCTA+ Boost Fix Impact, Boost Fix Plus Impact
   and the withdrawn Eco Boost Fix Impact and Fixed Impact) lock the picker to
   *dynamic* — the SMR3 meter is required to bill by hour-of-day.
   A Flemish entry is also asked its **Day tariff hours**. Fluvius bills the
   day rate on weekdays from 07:00 to 22:00, except in the municipalities on
   [its list](https://www.fluvius.be/nl/aansluitingen/uren-van-het-dag-en-nachttarief),
   where the day register runs from 06:00 to 21:00. Where the list marks a
   municipality with an asterisk, the switch time was set when the meter was
   installed, so check yours. The answer moves the day/night split of the
   prices, the running bill and the comparison on a bi-hourly or digital
   meter, and changes nothing on a mono one. It belongs to the meter, so the
   contracts held before a recorded
   [supplier switch](#switching-supplier-during-the-year) are billed on it too,
   also when the switch moves you out of Flanders. Hours already written to the
   long-term statistics keep the schedule they were priced on until the
   [backfill service](#be_electricity_pricesbackfill_statistics-service)
   is run again.
   A Flemish mono, bi-hourly or exclusive-night meter is also asked whether it
   is still an **Analog meter** (off by default). On the *Expert: custom
   formula* supplier the network figures you type are billed as typed: there
   the box bills the capacity tariff on 2,5 kW and quotes the cards the
   comparison page sets against yours on the analog rates. A Flemish custom
   entry can instead tick **Take them from Fluvius's tariff sheet for my
   area** on its network step: the rates then come from Fluvius's published
   sheet of each delivery year, the analog rate included on an analog meter,
   and follow Fluvius's change on 1 January by themselves; the figures typed
   only stand in until the sheet is read. The social tariff
   has no capacity tariff and keeps the CREG's network component: there the
   box changes nothing on your own bill and only quotes the cards compared
   with yours on the analog rates and 2,5 kW. A social-tariff entry that
   recorded its switch from a commercial contract under 0.43.0, which did not
   ask it there, takes that contract's answer until you answer the box, a
   later switch to another supplier included. Tick it for a digital meter
   that does not communicate with Fluvius too: the suppliers' cards and
   Fluvius's 2027 sheets bill it as an analog one. Fluvius cannot measure an analog
   meter's peak: it bills the capacity tariff on a flat 2,5 kW (the "vaste term" of
   its tariff sheet), applies no maximum tariff, and charges every kWh,
   exclusive-night ones included, its analog kWh rate instead of the digital
   one, 2,73 c/kWh more with VAT on Fluvius Antwerpen in 2026. That rate is
   read off your area's own Fluvius tariff sheet for each year billed: a year
   Fluvius has not published yet is billed on the year before. Until a sheet
   has been read, and for 2023 and 2024 outside Antwerpen, Limburg and West,
   which Fluvius published per merged operator then, the kWh are billed the
   digital rate, though the capacity charge stays the flat one. An analog
   meter has no peak source to set, so the capacity step is skipped. The
   answer belongs to the meter: a contract kept at a
   [supplier switch](#switching-supplier-during-the-year) recorded before the
   question existed takes the entry's answer, one recorded since keeps its
   own. With the box unticked, or on the smart meter or a contract that needs
   one, the next step asks the **Day the digital meter was placed**, for a
   meter Fluvius replaced this year or the last: the days before it stay
   billed as analog while the days from it are billed on the digital meter,
   the capacity tariff on the peaks it measures from then on. A contract kept
   at a switch recorded while the box was ticked, or before it was asked, is
   billed the same way; one recorded with the box unticked keeps that answer,
   its days on the digital meter. It is never in the future; leave it empty if
   the meter was digital all this year and the last, or the box was ticked by
   mistake. It is asked once, at setup, or on the next **Edit settings** of an
   entry set up before it was asked, and an empty answer is kept, so it does
   not come back. Once Fluvius has replaced a meter you set as analog, untick
   the box in **Edit settings**, or pick the smart meter or a contract that
   needs one there or in a supplier switch, and it is asked again. **Edit
   settings** shows a day entered again on every edit while it falls in this
   year or the last, so a wrong one can be changed, or removed with **Remove
   the day**, since the date field cannot be emptied. Ticking **Analog meter** again
   drops the day, and so does a move
   out of Flanders. Hours already written to the long-term statistics keep the
   meter they were priced on until the
   [backfill service](#be_electricity_pricesbackfill_statistics-service) is
   run again.
5. **Professional contract** *(pro contracts only)* — **Prices include VAT
   (21%)** and **Estimated yearly consumption**; see *Professional (B2B)
   tariffs* above.
6. **Direct debit** *(only for a product whose cards price it, or did up to September
   2026)* — whether you pay your
   supplier by direct debit. Some cards charge a lower yearly standing
   charge when the invoice is settled that way: Brusol Groene stroom's
   cards up to September 2026 charge 250 € a year and 230 € on
   domiciliëring, and its October card no longer prints the reduction. On
   Mega it is the first-year ristourne that depends on it instead, on the
   residential cards up to September 2026, which still credit a contract
   signed by then, and on most pro cards (on Smart Flex and its pro twin up
   to June 2026): either as a larger credit (42,40 € more on Cosy Fixed) or,
   on most cards of Cosy Flex, Smart Fixed and both their pro twins, as the
   whole credit, granted to a direct-debit payer and to nobody else. On
   Luminus Comfy, Comfy+, ComfyFlex and ComfyFlex+ it is the loyalty
   discount: 5% of the energy cost in the second year of the contract and 10%
   from the third, counted from your contract start date. It comes off the
   cost sensors and your own row in the comparisons, not off the price per
   kWh, and without a start date there is none. An exclusive-night circuit gets
   none on the cards up to September 2026. The
   amounts are read off the card, not typed, and nothing else on the bill
   changes. The box is hidden on every other contract, and an answer given on
   one contract is dropped when you switch to a contract that does not ask for
   it, so it cannot come back into force later. The one-off comparison asks the
   same question when your entry has no answer and either contract on the page
   prices it, and uses your answer for that quote only, on both sides of it. The
   20 € Luminus gives once for taking direct debit up is not counted.
7. **Green electricity option** *(only where the card prices it)* — whether
   you took the green electricity option Engie and Dots Energy sell on top of
   the energy price: Engie's 100% Belgian green electricity, on its
   residential and pro Dynamic cards alike (1,060 c€/kWh with VAT, 1,000
   without on the pro card, since January 2024) and on the pro Direct Online
   card (1,000 without VAT), and Dots' Dynamic Green, "Afname groen" since
   January 2027, on Dots Dynamic and Dynamic Insights (0,419 c€/kWh with VAT). The integration reads the price off each month's card and
   adds it to the energy price of every kWh you take from the grid; the
   feed-in price does not change. Unticked, the card's price without the
   option is billed, as before the question existed. Like the direct debit
   answer, it is hidden on every other contract and dropped when you switch
   to one. Engie's pro Easy and Flow cards and its residential
   Direct Online ones up to September 2025 print the same option, and a
   contract signed on one is billed without it.
8. **Domicile** *(Flemish residential contracts only)* — whether someone is
   domiciled at the address. Flanders charges an energy fund contribution per
   connection every month: nothing for a household domiciled there, which is
   the figure residential cards print, and the non-residential rate for any
   other connection, a second home for example (10,07 € a month in 2026 and
   10,61 € in 2027, without VAT). Engie Empty House, sold to such a
   connection, bills that rate already and is not asked; the comparison
   page quotes its household that rate on the other residential cards. Unticked, the integration reads that rate
   for each year off the Flemish government's
   [tariff page](https://www.vlaanderen.be/belastingen-en-begroting/vlaamse-belastingen/energieheffingen/bijdrage-energiefonds-heffing-op-afnamepunten-van-elektriciteit/tarief-van-de-bijdrage-energiefonds)
   once a day and bills it in `energy_fund_eur_per_month` and in every cost,
   each month at its own year's rate; until the page has been read, and for
   a year it does not list yet, the card's figure is billed and a warning is
   logged. Ticked, as it is by
   default, nothing changes. Not asked on a professional card, which prints
   the non-residential rate already, on the social tariff, which exempts a
   protected customer, or on the custom supplier, whose tax step takes the
   fund as typed.
9. **DSO billing mode** *(Wallonia only, and skipped for the contracts sold on the CWaPE bands — Cociter Tarif Variable Trihoraire, Mega Off-peak Impact and OCTA+ Boost Fix Impact, Boost Fix Plus Impact and the withdrawn Eco Boost Fix Impact and Fixed Impact, which are locked to Tarif Impact)* — *Simple* / *Bi-hourly* / *Tarif Impact*. Tarif Impact uses the CWaPE 3-band hour-of-day rates and
   requires a smart meter; Simple and Bi-hourly follow the existing
   meter convention. A card that prices the same product on the bands too
   (Bolt's variable cards, OCTA+ Smart Variable since January 2027, Boost Fix, Boost Flex,
   their Plus twins and Basic Online in Wallonia, and OCTA+'s withdrawn Eco Boost Fix,
   Eco Boost Flex, Fixed, Eco Fixed, Flux and Eco Flux) bills its energy on them under Tarif Impact. Otherwise a
   day/night meter under Tarif Impact pays the night rate in the ECO band and
   the day rate in PIC and MEDIUM, and a single-rate one its single rate,
   unless the card says how an Impact connection is billed. Eneco's cards
   since January 2026, Engie's Walloon cards since November 2024 and Mega's
   Walloon fixed and variable cards since mid 2025 say it is that day/night rule, so there
   it holds whatever meter you picked, a single-rate one included. TotalEnergies' Walloon cards say their day/night
   split does not apply under Impact and bill the single rate in every band.
10. **ENTSO-E API key or keyless day-ahead prices** *(dynamic and monthly-indexed contracts, both of
   which price the commodity off spot; also offered, skippable, right after
   the Solar panels step, to every
   contract whose energy is indexed on the delivery month's mean and whose
   card prints an earlier month's figure, on any solar regime — Aspiravi Eco Plus
   Flex, Belvus Flex Online and Smart Plus, Cociter Variable and Trihoraire,
   Ecofix Flexy, Flexy Online, Be Flexy and Be Flexy+, Ecopower Groene Burgerstroom,
   Elegant Budget Flex and the withdrawn Flex and ComfortFlex, Engie's EPEXDAM cards, Luminus MaxxFlex, SmartFlex and BasicFlex,
   OCTA+ Smart Variable, Boost Flex, Boost Flex Plus, Basic Online and the
   withdrawn Eco Boost Flex, Flux and Eco Flux, Eneco Flex and Flex One, EBEM
   Groen Variabel and B@sic+, the withdrawn DATS 24 Groen Variabel, TotalEnergies Electricité Variable,
   myComfort, myComfort Smart, myEssential, the withdrawn Impact and myDrive and the professional proComfort, proDrive
   and proEssential, every Mega Flex and Off-peak Impact card, Wase Wind
   Vast-variabel, Bolt's variable cards on the month's own index of each
   register, and Luminus ComfyFlex and ComfyFlex+ on
   the delivery quarter's mean — and on
   the injection regime for a contract whose injection is itself
   index-linked, which is most static cards and not the handful it once was
   — every Bolt fixed card, a Bolt variable card billed per quarter-hour and
   both Cociter variable cards index it per slot, while
   energie.be Vast and most of the rest index it on a monthly mean; the
   *Expert: custom formula* fixed mode with a feed-in formula is asked it
   after its feed-in step)* —
   validated against the real ENTSO-E endpoint at
   submission; bad keys are rejected before the entry is saved. If ENTSO-E is
   *unreachable* rather than rejecting the key, setup no longer dead-ends: the
   wizard says so and offers to check again or to continue without verifying.
   ENTSO-E has outages lasting a day or more, and while one is running there is
   no way to tell a good key from a bad one, so blocking setup would only punish
   you for their downtime. A key accepted that way is checked for real on the
   first price refresh, and the usual repair notice appears if it turns out to
   be rejected. In place of a key you can tick *Use keyless day-ahead
   prices*: the entry then fetches the day-ahead from energy-charts.info and
   SMARD and never asks ENTSO-E, and is priced as one with a key. A blank key
   with the box unticked is rejected on the spot, without asking ENTSO-E,
   because a dynamic contract has no price at all without one of the two. A
   key is the recommended choice: see [Getting an ENTSO-E API key](#getting-an-entso-e-api-key)
   for why. For
   the injection and monthly-indexed cases both are optional and skippable:
   leave them empty to skip, and a feed-in credit with no printed figure
   (settled per slot, or the custom supplier's) stays unavailable until you add a key or tick the box through **Configure →
   Edit settings**,
   while a leg indexed on the month stays at the index the card's figure was
   printed at, an earlier month's (the previous one on most cards, up to three back on
   Ecofix's, and on Bolt and ComfyFlex the previous quarter's), until a later card
   settles the closed month or quarter where the supplier prints the index
   it closed at.
11. **Capacity tariff peak source** *(Flanders only, not asked on an
   exclusive-night circuit, whose peak is billed on the main entry: see
   [Exclusive-night meter circuit](#exclusive-night-meter-circuit), nor on an
   analog meter, billed on 2,5 kW)* — a sensor, or a fixed
   kW value (default the VREG regulated minimum, 2.5 kW, read off Fluvius's
   tariff sheet like the network ceiling). Leaving it at that
   default when your real peak is higher understates the bill by the
   difference times the per-kW rate, which is the largest single thing that
   can be wrong about `current_year_cost` without anything looking wrong on
   the price graph. Fluvius bills the
   highest **quarter-hour** average offtake of the month, and a DSMR 5B meter
   computes exactly that and publishes it on the P1 port; Home Assistant's
   `dsmr` integration exposes it as *Maximum demand current month*. Point the
   field at that entity when you have it and the figure matches the meter.
   Any other power sensor (W, kW, VA, or kVA; the unit is honoured so a
   Riemann-source sensor in W is not misread as kW) reports your *live* draw,
   which the integration samples once an hour and keeps the maximum of: that
   is an estimate, not the billed quantity, and it can miss a peak between
   samples or read a momentary spike as a quarter-hour one. The picker is
   restricted to power / apparent-power sensors so a kWh / temperature /
   unitless sensor cannot be selected. The field is auto-filled with the
   meter's monthly-peak entity when one exists, otherwise with the power
   input of any Riemann `integration` helper that feeds the Energy
   dashboard's grid source, so users with the typical P1-power →
   kWh-Riemann → dashboard chain don't have to pick the same sensor
   twice; the auto-pick refuses non-power sources. It runs at install, or
   when an edit moves the entry into Flanders; a later edit leaves a field
   you cleared empty.
12. **Connection power** *(Brussels only)* — the contractual connection power
   tier (≤ 1.44 / 1.44-6 / 6-9.6 / 9.6-13 / 13-18 / 18-36 / 36-56 / > 56 kVA).
   Brussels bills a Brugel OSP (Obligations de Service Public) annual fee
   scaled by this tier, and a connection above 13 kVA is billed Sibelga's
   own higher power term in place of the data-management charge; existing
   entries default to the 1.44-6 kVA tier.
13. **Solar panels** — inverter capacity in kVA + the regime that applies:
   - **No solar panels** *(default)* — no extra sensors.
   - **Compensation regime** — Wallonia only, installations **certified before
     2024-01-01**, valid until 2030-12-31. Needs the inverter capacity, which
     cannot be left at 0. Creates `prosumer_cost`, `projected_year_injection`
     and `rolling_year_injection`.
   - **Meter counts draw and injection apart** *(Wallonia only, off by
     default)* — tick it for a double-flow or communicating meter. CWaPE then
     bills distribution and transport on your **gross** draws instead of the
     prosumer tariff, and caps that at what the prosumer tariff plus those
     charges on your net draws would cost (article 81 of the 2025-2029 tariff
     methodology). The running bill, the backfilled series and the compare
     page bill the lower of the two; energy and the levies stay netted either
     way. Days before your meter's first reading or after its last keep the
     prosumer tariff; a day missing in between is compared, as what you drew on
     it is on the next reading. Leave it off for a meter that runs
     backwards. `prosumer_cost` keeps
     showing the tariff, which is the cap; `current_year_cost` carries
     `net_network_ytd_eur`, `gross_network_ytd_eur` and
     `network_cap_rebate_eur`, the difference taken off.
   - **Injection tariff** — post-2024 Walloon installations, Flemish smart
     meters and Brussels. Creates `injection_price`, ready for HA Energy,
     `projected_year_injection` and `rolling_year_injection`, plus the day and night
     injection price sensors on a bi-hourly or dynamic meter.
14. **Energy meters** *(optional, all four / two fields are skippable)* —
   feeds the `current_year_cost` sensor. Whichever way you wire it, every
   field wants a **cumulative** kWh reading, one that only ever climbs.
   A sensor that resets, such as a "this year" or "this month" total,
   is read right only when its reset can be told from a fall: a
   `total_increasing` sensor, whose drop below 90% of the reading before
   it is a new cycle as Home Assistant's statistics count one, or a sensor
   that publishes `last_reset`. Any other fall reads as zero, so a
   climbing reading is the safe choice. A sensor in Wh or MWh is converted,
   also on a day its unit was changed. A net register that
   counts down while you export (a `utility_meter` with `net_consumption`,
   a bidirectional meter) is not supported either: a fall reads as zero,
   so wire consumption and injection as two separate climbing sensors.
   If you fill both wirings for the same side, the day/night registers
   win; the totals field is billed instead only when the pair cannot bill
   the whole window (a register records nothing, stopped or started late)
   or records clearly less than the total (a register frozen at its last
   reading), and never when the total itself records clearly less than the
   pair.
   Without a solar regime the injection fields are not read at all, so
   wiring them only for the Energy dashboard changes nothing. A sensor that
   only updates once a day, such as a supplier portal poller, is detected
   once it has a week of such days, counting the four weeks before 1 January
   or a supplier switch only while the year or the contract holds fewer than
   seven days of its own, and each day is spread evenly over its hours, so a
   contract priced by the hour bills it at the day's average rather than at
   the hour the reading arrived. A day/night register pair read that way is
   spread register by register, the day register over the day's peak hours
   and the night register over its off-peak ones on your day/night schedule
   (in Flanders, the Day tariff hours you picked), so neither lands on the
   other's rate. The log says so once and the
   diagnostics flag it. Two ways to wire it:
   - **Day/night register sensors** (4 fields): point at the cumulative
     kWh registers from your meter. The integration reads each day's
     delta from HA's long-term statistics, so the sensor reflects
     metered totals exactly and resets cleanly on Jan 1.
   - **Cumulative total sensors** (2 fields): point at a single
     running consumption sensor and a single running injection sensor.
     The integration reads daily kWh from the recorder and recovers
     the day/night split per past day from the recorder's hourly
     statistics binned via the bi-hourly schedule (no in-process
     buckets). Useful when your P1 / digital-meter integration only
     exposes totals (the standard HA case).
   - **Mix and match**: each side (consumption, injection) is
     resolved independently. You can wire registers for consumption
     and a single total for injection, or vice-versa. A half-wired
     register pair is rejected unless a totals sensor covers that side,
     in which case the odd register is ignored, so a missing band can't
     silently undercount. Without a solar regime the injection meters are
     not read at all, so a half-wired injection pair is let through. A
     feed-in meter wired without a consumption meter credits nothing: there
     is no consumption to credit it against, so the cost rests on the fees,
     as it does with no meter wired at all.
     One sensor picked in two of the six fields is rejected too: it
     would be counted twice.
   - When both wirings are filled for the same side the day/night
     registers win while they report whole; the total stands in for a
     pair with a dead, frozen or late half, or halves reporting different
     periods. Missing inputs collapse to
     the fees-only floor, so the sensor is unknown only while a recorded
     supplier switch still has an earlier contract to price, and in the
     minutes after setup when no figure from before it applies (a new entry,
     a year or month that turned over while Home Assistant was down, or a
     setting edited since) until the background meter read lands.
   - **Auto-fill from the Energy dashboard**: if you've already
     configured a grid source in HA's Energy dashboard when you add the
     integration, the cumulative
     consumption / injection fields are pre-selected from the
     dashboard's grid meters so you don't pick the same sensor twice.
     A side the dashboard lists as more than one meter (tariff 1 and
     tariff 2 registers) is left blank: one register is not the total.
     When a `utility_meter` helper rooted at that grid source
     splits it into peak / offpeak (or jour / nuit, dag / nacht, piek /
     dal — case-insensitive, separator-tolerant) child tariffs, the
     four day/night registers are pre-selected too. Tariffs whose
     names don't map unambiguously to a day/night slot are left blank
     so a misnamed helper can't silently mis-bill. Whatever is
     pre-filled stays editable; an existing manual pick is never
     overwritten. **Edit settings** fills nothing in, so a sensor you
     cleared stays cleared.
   - The step ends with three boxes: *Compare every supplier daily* (off
     by default), *Read past cards from the project's archive* (on) and
     *Publish the CREG home charging rate for a company car* (off). The
     Eneco bill to check is picked from its own menu item, see
     [Checking an Eneco bill](#checking-an-eneco-bill).

### Getting an ENTSO-E API key

Required for dynamic and monthly-indexed contracts (energie.be Variabel,
Energy Knights Essentia Online and Essentia Online Green, EnergyVision's
1.800 kWh vast, vaste injectieprijs 3 jaar, Laadpunt, Goedkope groene stroom, Groene stroom and the
withdrawn Goedkope stroom, Frank Energie Variabel and its HV, JN, Slim, Plus and Analoog Injectie tiers and the withdrawn VT, Trevion Groene Stroom
Flex, FlexiO Max and the withdrawn LifePowr, and the custom supplier's monthly-average formula), which is where the setup flow asks
for it as a validated field, or for the keyless box in its place.
It is optional everywhere else, but two features use it when present: an
injection tariff that is itself index-linked — the hourly-spot shape
(Cociter Variable and Variable Trihoraire, every Bolt fixed card, and a Bolt
variable card billed per quarter-hour) and the monthly-mean shape (energie.be Vast on Belpex_SPP, and most
other static cards), 96 contracts across 18 suppliers between them, and the
re-price of a month-indexed contract on the delivery month's own mean, cohort
or not, for which the flow offers the key on every solar regime (Aspiravi
Eco Plus Flex, Belvus Flex Online and Smart Plus, Cociter Variable and
Trihoraire, Ecofix Flexy, Flexy Online, Be Flexy and Be Flexy+, Ecopower Groene Burgerstroom,
Elegant Budget Flex and the withdrawn Flex and ComfortFlex, Engie's EPEXDAM cards, Luminus MaxxFlex, SmartFlex and BasicFlex, OCTA+ Smart Variable, Boost Flex, Boost Flex
Plus, Basic Online and the withdrawn Eco Boost Flex, Flux and Eco Flux, Eneco Flex and Flex
One, EBEM Groen Variabel and B@sic+, the withdrawn DATS 24 Groen Variabel,
TotalEnergies Electricité Variable, myComfort, myComfort Smart, myEssential, the withdrawn Impact
and myDrive and the professional proComfort, proDrive and proEssential, every Mega Flex and Off-peak Impact
card and Wase Wind Vast-variabel), of Bolt's variable cards (Variable, Plenty, Online and Plenty
Online, residential and pro) on the delivery month's own index of each
register, as Bolt bills them, and of Luminus ComfyFlex and ComfyFlex+ on the
delivery quarter's, which is what those cards are indexed on. Both stay off without a key or the keyless setting rather than failing the entry: a
feed-in credit settled per slot goes unavailable, while a monthly one and the
re-price keep the card's printed figure, which is an earlier month's (the
previous one on most cards, up to three back on Ecofix's), or on Bolt and
ComfyFlex the previous quarter's, until a later card settles the closed month or
quarter where the supplier prints the index it closed at. A settled month needs
no key at all, so with a contract start date it bills on the formula you signed,
key or not; without a key or the keyless setting, the months not settled yet keep the printed rate
of the month's card, still with the standing charge you signed, and credit the feed-in on the formula
you signed at the index that card's own figure was printed at, or at the figure on the card you signed
where that card names another index.

**No key?** Tick *Use keyless day-ahead prices* on the key step instead. The
entry then fetches the Belgian day-ahead from energy-charts.info and, where it
cannot answer, from SMARD, the German regulator's portal it takes the series
from, and is priced exactly as an entry with a key. The difference is only
where the prices come from: with a key ENTSO-E is the source and those two
back it up, while without one they are the only sources, so an outage of both
leaves the entry on its cached curve. The setting can be turned on or off at
any time through **Configure → Edit settings**. Removing the key, or unticking
the box with no key left, also drops the day-ahead history the entry gathered,
since nothing would bring it up to date any more: the entry is then priced
exactly as one that never had either, and adding one again fetches the year
anew.

Please use a key if you can get one. energy-charts and SMARD are free public
services, and every installation of this integration shares them as its backup;
were most installations to use them as their main source, the load could get
them restricted for everyone. The box is there for those who cannot get a key.

The token is free but ENTSO-E does not auto-grant it —
you have to request access explicitly:

1. **Register** an account on the
   [ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) and
   confirm the verification email.
2. **Email** `transparency@entsoe.eu` from that address with the
   subject `Restful API access` and a one-line body asking to enable
   API access for the account. Allow 1–3 business days for the
   confirmation reply.
3. Once granted, on the Transparency Platform open
   **My Account Settings → Web API Security Token** and generate (or
   copy) the token. Paste it into the integration's *ENTSO-E API key*
   field — the config flow validates it against the real endpoint
   before saving the entry.

The token does not expire unless you regenerate it. If
`transparency.entsoe.eu` later rejects it with 401, the
`entsoe_auth_failed_<entry>` repair issue fires; paste a fresh token in
the entry's options to clear it. The key step shows on every edit of a
contract that reads a key, with the stored token filled in; submitting
it unchanged saves without asking ENTSO-E again, so an edit still goes
through while ENTSO-E is down or out of quota.

### Reconfiguring later

**Settings → Devices & services → Belgian Electricity Prices → Configure**
opens a menu of four options, one more once a supplier switch has been recorded
this year, one more on a Flemish entry billed the capacity tariff, another when
its peak is read off a sensor, another when that sensor is the meter's own
monthly peak, and one more on an Eneco entry:

- **Edit settings** — walks the same chain of steps, pre-filled with the
  current values. Change supplier, contract, region, DSO, meter, DSO
  billing mode, ENTSO-E API key, capacity peak source, or solar
  parameters — anything. Moving to another supplier or region offers the
  contract's start date, tariff card month, end date and the box billing the
  year from the start date empty, since they described the contract you left;
  a supply that began in an earlier year, which cannot be recorded as a switch, is
  set up this way with its own dates. A start date on the day of a supplier
  switch recorded this year stays, since it is when whichever contract
  followed the switch began, so correcting the supplier picked at the switch
  keeps it. The settlement question of Bolt's
  variable cards and Frank's dynamic tiers starts unticked too, as on a new setup, since your
  answer was an arrangement with the supplier you left. Picking another
  contract of the same supplier keeps the dates shown but asks the tariff
  card month again, empty, because the month shown was the old contract's and
  it wins over the start date: enter it again if the new contract was signed
  on the same card. The integration reloads automatically when you finish,
  picking the new tariff card on the next refresh. A sensor your new
  settings no longer create (the EV rate after unticking its box, the band
  sensors after leaving a bi-hourly meter, the capacity sensors after leaving
  Flanders or moving to an exclusive-night circuit) is removed rather than left
  unavailable; its history stays.
  Turning the setting back on brings it back with the entity ID, name, icon
  and area you gave it.
  A Flemish entry set up before the analog meter's replacement day was
  asked, whose meter is not set as analog, is asked it once after the meter
  step (see step 4 above): leave it empty if the meter was digital all this
  year and the last.
- **Record a supplier switch** — for a household that changed supplier
  during the year. Asks for the first day of the new contract, keeps your
  current settings as the contract you held until the day before, then walks
  the edit steps for the new one. See
  [Switching supplier during the year](#switching-supplier-during-the-year).
- **Remove the last supplier switch** — shown once a switch is recorded this
  year. Puts the entry back as it stood before the last switch was recorded,
  the contract you left becoming the current one again.
- **Reset the monthly peak**: shown on a Flemish entry billed the capacity
  tariff (not on an exclusive-night circuit). Says how many monthly peaks are
  banked and, once you submit, clears them and this month's running peak, so
  the twelve-month mean behind `capacity_cost` starts over. Use it after a
  misconfigured sensor inflated the peak, or once you moved house: past bills are
  billed on the months banked, up to 36 months back, whatever sensor or home they
  were measured on. The months cleared do not come back,
  unless **Load past monthly peaks** finds them in the meter's statistics or
  you import them from Mijn Fluvius.
- **Load past monthly peaks**: shown on a Flemish entry whose peak sensor is
  the DSMR meter's own monthly peak (`maximum_demand_current_month` of Home
  Assistant's `dsmr` integration), not an analog meter. An entry only averages
  the months it banked itself, so for its first year `capacity_cost` takes
  fewer months than Fluvius bills on. Each closed month is billed on its own
  twelve, so the eleven months before those move `current_year_cost` too, and the
  older ones serve only the bills of past periods (`bill_cost`, and past years
  written by the backfill). Where the recorder holds that sensor's
  long-term statistics, this step lists the peak of each month it recorded
  among the last 47 closed months that have none banked (before the entry was
  set up, after a reset, or while it was down at a month's end), and banks
  them once you submit. A month the entry measured
  itself is never replaced. The sensor only rises within a month, so each
  month's peak is its last hour's maximum: earlier hours can still hold the
  month before's, which the recorder carries over the hours Home Assistant
  was down after a power cut. A month whose every hour holds the last peak
  read before it was not measured and is left out. An instantaneous power sensor is not offered,
  since its hourly maximum is a spike rather than the quarter-hour peak.
- **Import monthly peaks from Mijn Fluvius**: shown on a Flemish entry that
  reads its peak off a sensor, whatever integration that is from, not on an
  analog meter. Takes the CSV file of your monthly peaks (Piekvermogen)
  downloaded from Mijn Fluvius, lists the months it would add or change, and
  banks them once you submit, among the last 47 closed months. Fluvius bills on
  its own figure, so that one replaces a month the entry measured itself, old
  and new shown side by side. A month Fluvius has no peak for yet
  ("Geen piekvermogen") or covers only in part is named and left as it is, and a
  peak under 2.5 kW is kept as measured, since the minimum is applied when the
  cost is worked out. A file with another layout or unit, with more than one
  connection (EAN) or with two peaks for one month is refused whole. The file,
  and the connection and meter numbers in it, are not kept.
- **Check an Eneco bill**: shown on an Eneco entry. Picks the eneco
  integration's Last yearly bill sensor this entry's prices are held
  against, or clears it; see [Checking an Eneco bill](#checking-an-eneco-bill).
- **Compare another supplier (one-off quote)** — a price quote against any
  supplier and contract, your own included (unless it is the social tariff
  or the expert custom supplier, which are never offered), with your region / DSO / peak
  settings held fixed for an apples-to-apples comparison. **Static
  ↔ dynamic crossings are allowed**: the flow prompts for an ENTSO-E
  API key when a side needs spot data (a dynamic or monthly-indexed
  contract, a variable one that bills the month or the quarter at its own index
  where its card prints an earlier one's, or an index-linked-injection target like
  the Cociter variable cards or energie.be Vast on the injection regime) and your
  current entry carries neither a key nor the keyless setting. The prompt offers
  the keyless box too, for that quote only. It is skippable: a quote is a one-off, so leaving it blank
  still shows you every other line of the comparison rather than stopping
  you on a page you may have no token for. Static
  contracts also let you
  override the meter type (mono, bi-hourly, dynamic or exclusive-night)
  so you can quote *what if I were on bi-hourly billing under supplier
  X*, and a target that can settle per quarter-hour (Bolt's variable
  cards, Frank's dynamic tiers) asks which settlement to quote it on. The result page lists
  the per-kWh price the yearly bill uses, a projected yearly bill computed from your
  **measured rolling-year kWh** (recorder data from the consumption
  sensor configured in the meters step, scaled up when the window is
  short, or a fallback volume when there is too little history; under the
  compensation regime with a feed-in meter holding less than a year of
  readings, both legs stay on the window measured, unscaled, while the fees
  are a full year's, since a partial window of feed-in cannot be netted
  against a scaled year of consumption), and
  a **year-to-date what-if** that re-prices your actual YTD kWh month
  by month, each on the alternative's own card of that month and at the index
  the month settled at, or on the day-ahead prices of its days where no later
  card states one yet, with pro-rated annual fees, plus
  unicode bar charts so the difference reads at a glance. Where the card or the
  index of one of the months is missing, the alternative's figure is left out
  and the note says why: a rate worked at an earlier month's index put it up to
  79 € off in December 2026. Your own
  year-to-date row is the figure your `current_year_cost` sensor bills, on
  the day-ahead prices your entry holds: an ENTSO-E token typed, or the
  keyless box ticked, on this page prices the alternative only. Under another
  solar regime picked on this page, which that sensor does not bill, your
  feed-in is worked out at the same day-ahead prices as the alternative's, in
  the yearly bill too. The note says
  when that figure bills a month on another month's card, or at another month's
  index for want of day-ahead prices. It is left out where a day or more of your
  energy or feed-in settles on day-ahead prices the entry does not hold, as the
  sensor's figure then lacks it. With the compensation regime picked on this
  page both figures spread the netted volume on Synergrid's load profile, and
  are left out where no entry of yours has fetched one and the daily ranking has
  not either. Quoted on itself your contract reads the same;
  if you switched to it this year, its months before the switch are priced like
  an alternative's, or its figure is left out. While Home Assistant's recorder
  does not answer for your meters, this page and the ranking below say so and
  read them again when you submit, rather than quote a default year. The yearly
  bill is an indication of the order of magnitude and will not match
  your settlement: it holds today's tariffs for twelve months and
  assumes your past consumption repeats, neither of which is a
  forecast. A dynamic contract is priced on the past year of day-ahead
  prices your entry holds, each hour weighted by what you drew in it, once
  a full year of those prices and of your hourly consumption is held, and
  on today's and tomorrow's prices until then; one indexed on the month, or on
  the quarter, on its index so far, whether its card prints a formula alone or
  a rate worked at an earlier month's index. That takes day-ahead prices for
  every day of the period, so an ENTSO-E key or the keyless setting; without
  them the rate the card prints stands. The page's note says which, since a
  figure on today's prices moves from day to day. It is meant for ranking one supplier
  against another, and both sides are quoted on the same volume so the
  comparison stays fair even where the absolute figure is off. Solar
  regimes are honoured: compensation nets consumption against
  injection, injection regime credits each supplier's own injection
  price against the bill. A solar step lets you quote the whole thing
  under a **different regime** ("what would I pay off the compensation
  regime?"): it moves both sides, drops or adds the Walloon prosumer
  fee accordingly, and prints your own contract priced both ways.
  Without an injection meter it asks for your gross yearly consumption
  and injection first, because a meter that runs backwards reports a
  netted figure that the injection tariff does not bill; the
  year-to-date rows are then left blank, since they replay meter
  history recorded under your configured regime.
  Submit closes the dialog without changing anything; nothing is saved.
- **Compare every contract of your kind (ranked)** — a separate menu entry from the one-off
  quote above, and a different question. It prices **every contract of your own
  kind sold in your region** against your own settings and sorts them, cheapest
  first. **Your own contract is in the table** under a `YOUR CONTRACT` badge,
  priced from the card your entry already holds rather than re-fetched — so it keeps the signing
  rate and cohort splice you are actually billed on — and **every other row
  states its gap against yours**, signed, so a minus is money you would save.
  Same-kind on purpose: a fixed rate is a contracted price while a dynamic row
  holds the day-ahead prices in front of the ranking for a whole year (today's
  and tomorrow's, weighted by your consumption, or the running month's mean for
  a card indexed on the month), so it moves with the day the ranking runs, and
  sorting the two together puts the least certain number on top and calls it
  the cheapest. The one-off quote above is the place to cross that line,
  because it explains one pair at a time and has room to say why.
  **Every indexed row is on the same month.** A card billed on the month's or the
  quarter's index usually prints a rate worked at an earlier one's, so read as
  printed the oldest index ranks first whenever prices rise: Luminus' ComfyFlex+
  stood 220 to 313 € a year too low in December 2026. Such a row is priced on the
  month or the quarter that runs, as your own contract is, once every day of it
  so far is held, which takes an ENTSO-E key or the keyless setting, asked for on
  the way in where your entry has neither. Without one every such row, yours
  included, stays on the rate its card prints. It is marked `~` either way, since
  the period can still move it. A card that states no formula, as Mega's pro Smart
  Flex in Flanders since October 2026, cannot be moved and keeps its printed rate,
  marked only where your export is sold on it, whose price does follow the month.
  **Each row is priced on the index its own card names.** Several Flemish cards
  settle on a monthly Belpex weighted by the residential load profile, and they
  do not all weight it the same way: Eneco (up to December 2026) averages the
  three regional curves, energie.be, Ecofix, Ecopower, Mega, OCTA+ (up to
  December 2026), TotalEnergies, Belvus and
  Frank Energie's Variabel tiers weight every DSO column, Energy Knights (up to
  December 2026), Trevion, EBEM and EnergyVision read the Flemish
  curve alone, and Bolt's variable cards read the Walloon curve in every
  region. Those are four different indices, about 2 €/MWh apart, and all four
  can sit in one table, so the ranking resolves each card against
  its own rather than against yours. The profiles come from Synergrid and are
  kept for the whole installation: the comparison pages use whatever any of
  your entries downloaded and never download one themselves, while the daily
  ranking below downloads them, at most once a month, for an entry with an
  ENTSO-E key or the keyless setting. A card priced without its profile says
  so: an energy index is then priced on the plain monthly mean (its year to
  date is left out where a month of it has not settled) and a feed-in
  one at the index this month's card was printed at, the one-off quote's note names it, and
  the ranking tags the row `NO PROFILE`. A Bolt variable card needs the load
  profile for its energy and the solar one for the feed-in it credits you, so
  short of one it is priced whole at the quarter it prints, never its energy on
  this month and its feed-in on last quarter, and so is a Bolt contract of your
  own under a solar regime you pick on the page. As configured, yours is priced
  as your sensors price it, and the other Bolt cards beside it the same way.
  Without either source no profile would help, since there is no day-ahead to
  weigh: every feed-in that settles
  on a month of the day-ahead price is credited at the index this month's card
  was printed at, your own contract's too when its feed-in is one of them, as your sensors
  credit it, and the note and the ranking say so once. Your own contract reads
  only the entry's own source, as your sensors do: a key typed on the
  comparison page prices the others on the month and leaves yours at that
  index, and the note then says that of your own contract alone.
  The sweep is **bounded by a clock, not a timeout** — a tariff card cannot be
  parsed halfway and abandoned — so it fetches the cheapest cards first, and
  **the table is on screen while it fills**, rows appearing and reordering as
  each card lands. A card that would not fit in the time left is skipped rather
  than started, so the page stops cleanly instead of freezing for most of a
  minute on one slow supplier; a box on the page finishes the rest from what it
  already downloaded. Measured on a Raspberry Pi on 2026-08-30, the Flanders static
  cell, the largest, priced about 15 rows in the first ten seconds, 34 in the
  first minute and 39 within the two-minute budget, the tail being Bolt and
  TotalEnergies at 13 to 45 seconds a card. Where two products share one tariff
  card the sweep reads it once and reuses the text, since the parse, not the
  download, is what the budget is spent on.
  Rows that could not be priced are **shown, not dropped**, saying whether the
  card was unreadable or the supplier unreachable, because a missing row reads
  as *not competitive* and that is the one thing it does not mean. A product
  you could not sign is left out, though the one-off quote prices it:
  EnergyVision's 1.800 kWh in Brussels, sold to homes with EnergyVision or
  Brusol panels, its Goedkope groene stroom, supplied to existing customers,
  and Engie Empty House unless you said nobody is domiciled there, which is
  asked in Flanders alone. Suppliers
  that publish nothing for your region and segment are not offered, and if your
  own contract is the only one of its kind where you live, the page says so
  instead of showing an empty table. A **year-to-date column** is offered as a
  second, slower pass: what your meters recorded this year, billed month by
  month on each contract's own card of that month and at the index the month
  settled at, as your own contract is. A month no later card has settled, the
  running one first, is billed on the day-ahead prices of its days so far.
  **The row of another contract is either right or empty.** One month on another
  month's card, or on a
  rate worked at another month's index, still makes a confident number, up to
  23% out, beside rows that are right. An empty row says what it lacks:
  `NO CARD` where the card of one of the months is in no archive your entry
  reads, could not be read just now or has no price for your home, `NO INDEX`
  where a month settles on day-ahead prices or a Synergrid profile that are not
  held here, or on a formula its card does not print. Without an ENTSO-E key or the
  keyless setting the running month of nearly every indexed contract is one of
  those, so most variable rows stay empty, and on the injection tariff most fixed
  ones too, since their feed-in is indexed. With a key or that setting, your
  entry's or typed on this page where it asks, the running month or quarter and
  the month before it are read for the rows that need them. The day-ahead of the
  whole year is only on hand where your own contract needs it. Without it, these
  stay empty from March on: a contract priced on the spot, a feed-in that follows
  it per hour, and a contract no later card settles, be it one month of it. That
  is OCTA+, Ecofix and Wase Wind's Vast-variabel every month, Luminus BasicFlex in
  2026 for October alone, and on the injection tariff the feed-in of energie.be
  Vast and EnergyVision's 3 jaar vast. Mega pro Smart Flex stays empty in Flanders
  whatever is held, as its cards there print no formula since October 2026.
  **Your own row shows what your current year cost sensor bills**, and a line under
  the table says when that rests on another month's card or index, or why the
  figure is left out. Nothing is saved.
  A tick box on the last setup step, **off by default**, runs the whole ranking
  **once a day in the background** instead of on demand. It publishes a
  **Potential yearly saving** sensor — the euro a year the cheapest alternative
  would save you, with the full ranking in its attributes — and the comparison
  page then opens on the stored answer instead of making you watch the sweep,
  with the table saying when it ran and a box to price it again on the spot.
  Off by default because it fetches tariff cards from suppliers you have no
  relationship with, which is a decision to take rather than one an update
  makes for you. It waits until the day's first update has priced your own
  contract, so on the 1st of a month your row stands on the new month's card and
  levies as the others do. It is cheap once running: seventeen of the
  twenty-one suppliers publish a freshness check, including the two slowest
  cards, so a day on which nothing was republished costs a handful of
  conditional requests rather than the minutes of fetching a cold sweep costs,
  and tariff cards move about monthly. With a day-ahead source it also
  downloads the Synergrid load profile the cards' indices are weighted by, and
  on the injection tariff the solar one, at most once a month for the whole
  installation. A negative reading on the sensor is a real answer: nothing on
  the market beats what you already have. Unlike the dialog the scheduled run
  has **no time budget and skips nothing**, because the budget only exists to
  keep a progress bar honest, and a ranking stopped early would call the
  cheapest row that *fitted* the cheapest there is.

### Switching supplier during the year

An entry prices one contract at a time, so a household that changes supplier
during the year records the switch: **Configure → Record a supplier switch**,
then the first day the new supplier supplied, as on its welcome letter or on
the old supplier's final bill. Where what the old contract cost you depends on
direct debit and your entry holds no answer, because it was set up before the
question existed, the step asks that too. It also asks whether the old contract
was a renewal, where its card may still charge you a minimum of its standing
charge for leaving early: tick it when the contract start date you filled in is
the day you renewed, and nothing is added, except on a card that charges every
contract year begun. The step's help says when to tick it after another product
of the same supplier, and when not to. A contract whose prices you typed
yourself counts as another supplier's unless you named its supplier: for the
one you hold now, that can still be done under **Edit settings**. Your current settings are kept as the contract
you held until the day before, and the edit steps that follow set up the new
one, starting from what you have now. From then on:

- `current_year_cost` is the bill across both contracts: the old one priced on
  its own supplier's cards for its own days (its own archive, or the project's
  card archive, month by month, and a month neither holds on the card it
  publishes today, with that month's federal levies, as for your own
  contract), the new one from its first day. The
  `previous_contracts` attribute lists each earlier contract with its dates
  and cost, and `previous_contracts_eur` their total. Its standing charge is
  billed by the day. Where its card asks for more of who leaves early, the
  first six months, the first year or every contract year begun, the rest is
  billed on the last day, provided you filled in the contract start date. Some
  cards count that from the contract, others from the day you became the
  supplier's customer, and some ask for it when you take another product of the
  same supplier too. Elegant's Zeker & Vast counts twelve months anew when you
  sign it again within them, or later at another time than its yearly renewal.
  Such a term no longer holds for a household's contract signed from 1 January 2027,
  whose standing charge the law bills by the day. A
  discount its card pays after a year comes off it once you held it that long,
  the day before the switch included.
- Under the Walloon compensation regime each contract nets its own injection,
  as the regulator rules for a switch during the year (CWaPE communication
  CD-14d03, section 5.1.2): a surplus banked before the switch does not offset
  consumption after it.
- The earlier contracts are priced once a day in the background, because that
  means fetching the old supplier's cards, and again as soon as the billed
  capacity peak moves in Flanders, so the old contract's capacity term follows
  your peak as your current contract's does. A contract held on an analog
  meter is billed the flat 2,5 kW charge and the analog kWh rate instead, up
  to the day Fluvius replaced the meter where you entered one, and
  one on an exclusive-night circuit no capacity charge, as each was. An earlier contract that settled on the day-ahead
  is priced on it with the key it was set up with, by the statistics backfill as well, while your current contract
  without a key or the keyless setting stays at the index its card was printed at, as it
  would had it never had one. After you record a switch,
  `current_year_cost` reads unknown until that pricing lands, usually within
  minutes, rather than a year missing a whole contract. It stays unknown while
  an earlier contract cannot be priced at all, and is tried again every hour:
  a contract the integration can never price (a supplier it no longer knows,
  or a card that does not cover your network operator) keeps it unknown, and
  the log names the contract. A pricing made while Home Assistant's database
  did not answer, which reads as a contract that used nothing, is not kept:
  the last one stands, or the figure stays unknown when there is none, and it
  is tried again the next hour. A contract whose own cards cannot be had is
  priced on your current card instead, as the next point says.
- A renewal of the same contract can be recorded this way too, so that the days
  before it stay on the card you had signed. It does not restart the years you
  have been a customer: Luminus's loyalty discount counts them from the first of
  the contracts recorded.
- A first-year credit that builds up by the day stops with the contract you
  left, unless its card promises you the rest: Mega Cosy Fixed cards since
  November 2026 do, and what was left of the ristourne is credited on your
  last day there.
- `current_month_cost` includes the old contract's days in the month of the
  switch, with the part of its welcome credit the year gave those days (under
  compensation, the credit those days earn on their own net). The comparison
  pages price *your contract* the same way, and the statistics backfill prices
  each hour on the contract that supplied it.
- A supplier that publishes its card as page images (Ecofix since August
  2026) has its days priced on the card archive's reading of that card, as
  your own contract would be, and the row says so (`card_read_by_ocr`). When
  the old supplier's card cannot be had for the day, the last pricing on its
  own cards is kept. The card of the month you left in is kept too, if it
  could still be read when those days were priced: a month whose card neither
  the archive nor the supplier has to give is billed on it, and not on the
  newer ones the supplier shows since. Where the energy price follows an index
  of the month or the quarter, as with Bolt's variable contracts, it is priced
  on the card the supplier shows now, since a later card states what it came
  to. Where the feed-in alone does, the feed-in alone is.
  Where no card can be had for its days, as for a contract you left in January
  whose supplier has no January card, they are priced on its newest archived
  card from before them, December's here: the contract's row in
  `previous_contracts` names that month (`priced_on_card_of`). With no such
  card either they are priced on your current card, without the welcome credit
  or loyalty discount of that card, and the row says so
  (`priced_on_current_card`). The statistics backfill imports those days the
  same way and says so. A card of those days is looked for again every hour
  while the old supplier's site or the card archive does not answer, and once
  a day otherwise.

Record a switch as soon as you can. Until then the new contract's days are
priced as the old contract's, and recording it later corrects the figure,
which the long-term statistics show as one step on the day you record it. A
second switch in the same year is recorded the same way. Recording a switch
unticks **Bill the year-to-date from the contract start date**; ticking it
again leaves the earlier contracts out of the year. A contract you left that
billed its year from its own start date keeps doing so: the days before it
began stay out of the year, the contracts it left out included, so a later
switch moves neither the figure nor its long-term statistics, and the
comparison pages measure both sides from that day too. The new contract's start date
cannot be set before the switch. A new contract that began on 1 January is
recorded the same way: nothing of the contract you left is in the year, but it
tells whether you were its supplier's customer already, and whatever leaving it
cost or earned you belongs to last year's bill. One that began in an earlier year
can no longer be recorded: set it up with **Edit settings**, which offers its
dates empty.

The switch step keeps your settings *as they stand* as the contract you left.
If you already set the entry up for the new contract before recording the
switch, which is the case for anyone who switched before version 0.28.1, do it
in this order: **Edit settings** back to the contract you left, then
**Record a supplier switch** with the first day of the new one, and pick the
new contract again in the steps that follow.

Each earlier contract keeps the settings it had when the switch was recorded,
the meter type, DSO billing mode, solar regime, direct debit answer and meter
sensors included, since a switch is often when those change too. Three facts
about the house are taken from the entry where the earlier contract's copy has
none: the inverter's capacity in kVA (a copy holding 0 counts as none), the
ENTSO-E API key or the keyless setting, and the connection's kVA tier. One you enter after recording
the switch, for instance when a Repairs card asks for it, then reaches the
months before it as well; one the earlier contract already held is kept.
When the meter sensors changed at the switch, the comparison pages leave out
the year to date of the contracts they quote, and say so:
those are replayed on the entry's sensors, which hold nothing for the earlier
contract's days. They do the same when the meter went from analog to digital
at the switch, or back: a quoted contract would bill the earlier days on
today's meter, where your own figure bills them on the one they ran on. A
**Day the digital meter was placed** you entered is no such case: the
quoted contracts bill the days before it as analog too.

The meter checks run on each earlier contract's own sensors over its own days,
and on the entry's sensors from the switch on, so a register rewired at the
switch is not named for the months before it. A sensor of an earlier contract
that recorded nothing, or stopped while its pair or the other side carried
on, is named on the "stopped recording" Repairs card with the supplier and
dates of the contract it belongs to; one whose history in Home Assistant
only begins after that contract ended is not, since no sensor holds those
days. Renaming a sensor moves its history to the new name and leaves the old
one empty. To point an earlier contract at another sensor, remove the switch,
correct the **Energy meters** step and record the switch again.

A switch recorded with the wrong date, or by mistake, is undone with
**Configure → Remove the last supplier switch**, which puts the entry back as
it stood before that switch was recorded: the contract you left becomes the
current one again, with the settings it had then, and anything changed since
is undone, except answers that belong to the meter: the Flemish day
hours, which every contract reads from the entry, the answer to a
question added after the switch was recorded (whether the meter counts draw
and injection apart), which is kept, and the **Day the digital meter was
placed** given since, which is kept where the contract you left holds none.
To correct the date, remove the switch, record it again with the
right date and pick the new contract again. A switch of an earlier
year is not offered: it is settled.

## Daily operation

### Refresh cadence

- **Supplier snapshot** — the coordinator runs a cheap `probe()` every
  hour and only re-fetches the full PDF when the probe key changes
  (see *How often the integration polls* above). Suppliers without a
  probe (energie.be, Engie, Luminus, Dots Energy, the social tariff), and products whose probe has no key to
  give (Mega's professional cards, EnergyVision's Brussels cards), fall back
  to a 24 h time-based TTL,
  shortened to an hour once the card's own validity has run out.
  A card a supplier puts up before its month (EBEM and Dots do on the
  last day of the month before) waits for its month: the running month is
  billed on its own card until midnight.
  Multiple entries pointing at the same
  `(supplier, contract, region)` tuple share their fetched snapshot
  through an in-memory cache, so the same PDF is never polled twice.
- **Spot prices** *(dynamic and monthly-indexed contracts)* — fetched from
  ENTSO-E at hourly resolution, or at the native 15-minute resolution for
  suppliers that bill per quarter-hour. Tomorrow's curve is picked up on the
  first tick after publication, around 13:00 CET. Past hours are backfilled
  lazily into a per-entry cache on the grid the contract settles on, so
  `current_year_cost` replays each one at its actual rate without refetching
  the same window every tick; a window neither source could answer is retried
  three hours later rather than on the next tick, and the missing hours
  forfeit only their energy term until it fills. See
  [docs/data-sources.md](./docs/data-sources.md).
- **Monthly capacity peak** *(Flanders, not on an exclusive-night circuit or an analog meter, which measure nothing)* — tracked continuously, resets on the 1st of each local month.
- **`current_year_cost`** — recomputed every coordinator tick from HA's
  recorder; no in-process counters that could drift across restarts. Past
  days come from the recorder's long-term statistics: daily statistics on
  the static per-day path (where a bi-hourly totals meter recovers its
  day/night split from that period's hourly statistics), hourly statistics
  for the contracts billed hour by hour (TOU, dynamic, monthly-indexed,
  Impact, exclusive-night). Today is read live off the meter instead, its
  cumulative reading now minus the reading at local midnight, so the
  figure keeps moving even when statistics compilation lags.
  Per-month tariff cards live in a cache keyed by
  `(supplier, contract, region, YYYY-MM)`, kept in the entry's store
  across restarts for the calendar year so far plus the signing month,
  and looked up once per month the year-to-date walk or a short month's
  area search touches. Annual fees are pro-rated to the elapsed fraction
  of the year, so on Jan 1 the sensor sits at ~0 and grows day by day
  instead of jumping to the full annual upfront.
- **Startup reads no meter.** Home Assistant waits on each integration's
  first refresh, with 300 s for all of them together, and the meter reads
  behind the costs each cover a year of hours, which on a database on a NAS
  can take minutes. So after a restart the cost and volume sensors show
  what they showed before it, and the refresh that reads the meters runs
  right after startup instead of inside it. A figure for a month or a year
  that has ended since, or after a setting was edited, reads unknown until
  then, as every cost does on a new entry. The yearly volume and the meter
  check behind the register Repairs card are read once a day and kept
  across restarts; a database too busy to answer leaves the day's figures
  as they were and is asked again on the next refresh. Every refresh reads
  each meter once, where it used to ask for each figure's window apart,
  and an ordinary one reads only the days since the day before yesterday
  and keeps the rest from earlier refreshes. The whole year is read again
  on the first refresh of each day, after a restart, when a read fails,
  when those last days hold no statistics and when the statistics no
  longer join the kept ones. An older hour corrected, or a gap filled in
  later, shows at the next day's full read: until then the totals are
  right, but the energy of a filled gap sits on the hour after it.

### Suppliers are often late

Suppliers do not all publish on the 1st. A new month's card can arrive days
later, a product's card can go missing for a while, and a card put up on the
1st can still be priced on the month before. On 1 November 2026
TotalEnergies' cards were still October's and Luminus's BasicFlex card was
missing from its address, while Luminus's other November cards were priced on
September's index, as its cards of 1 October had been on August's.

The integration expects this. The last card read keeps pricing until the new
one is out, and a month billed on an index stays provisional until the
supplier's next card or index table settles it. From the 1st to the 5th of a
month, a card that is missing or does not parse raises no Repairs card while
the entry still prices on a card: suppliers are often late then, or change
their cards, and the project's daily checks flag such a failure on their
next run, so a fix can be out before the 6th. From the 6th the
`extractor_card_missing` or `extractor_failed` card appears as below, and it
clears on the next successful refresh. An entry with no card at all raises
it at once, since its sensors have nothing to price with. A card missing for
more than a few days may have moved instead: Engie's Empty House card went to
a new address on 1 November 2026, when the product became a three-year
contract, and Elegant renamed its files the next day. For Elegant, Engie and
Luminus the integration follows such a move by itself: when the usual address
has no card, or only the month before's, it looks where the supplier's own
pages list the product's card and reads it there, as long as that card names
the running month, and logs where it found it. It never reads another
product's card or one filed under another month's product id, which is how
Luminus served an early copy titled November with October's prices. Other
suppliers still need an update of the integration to follow a move.
What happens when a card stays missing is under *Failure mode* below.

The network tariffs change on 1 January whatever the supplier publishes, and
a December card still pricing in January prints the year before's. Once the
regulator's sheet of the new year is read for your area (Fluvius's area
sheet, Brugel's sheet or the CWaPE's grid for your operator), the months of
the new year take their distribution, capacity and data management off it,
and the energy price stays the card's. Until that sheet is out the card's own
table keeps billing, as it does for every other month of the card's year.
The comparison pages read that sheet for a card they quote as well, so a
supplier late with its January card is not quoted, nor ranked, on the old
year's network. The same holds the other way round: a month of an earlier
year billed on a later card, as the history backfill bills a month the
supplier keeps no card of, or a contract you held before a recorded supplier
switch, takes that year's sheet where one is read, and the card's table
otherwise: Fluvius's area sheets go back to 2023 for Antwerpen, Limburg and
West and to 2025 for the other areas, Brugel serves no final sheet for 2025,
and the CWaPE's grids are read from 2026.

### Failure mode

If a refresh fails, the coordinator keeps serving the last known snapshot
and exposes `snapshot_age_hours`, `snapshot_stale` and `last_error` as
attributes on `sensor.<...>_current_price`. `last_error` always names the
failing exception, so a CDN timeout reads `network error fetching <url>:
TimeoutError` rather than trailing off after the colon, and a character that
cannot be sent to the frontend shows as `?`. Where a Repairs card
or the compare page quotes that error, it is shown as plain text: whatever a
supplier's server answered cannot turn into a link or an image there. Twenty-three repair issues surface
under **Settings → System → Repairs** so problems are visible without
inspecting attributes; the fetch-related ones auto-clear on the next
successful refresh:

- **`snapshot_stale_<entry>`** — the card in use was last refreshed more
  than **7 days** ago, or is more than 7 days past its validity (the date it
  states, or the end of the month its title names), which is what a supplier
  still serving an old month's card looks like. The project's card archive,
  where the entry may read it, had no better one by then (see
  [The card archive](#the-card-archive)). The card offers to fetch the card
  again: submitting it refreshes the entry at once, and the card closes only
  if that cleared it; when the fetch worked and the supplier still serves the
  old card, it says the supplier is late rather than that the card could not
  be refreshed. Not raised once the supplier has left the market (its
  `deprecated_until` has passed): the final card stays stale for good, the
  deprecation notice below already says so, and the entry stops asking the
  supplier for a card that is gone. Nor on a product its supplier withdrew,
  for the same reason: its last card never moves again, and the
  withdrawn-product notice says so.
- **`extractor_failed_<entry>`** — the supplier extractor could not parse
  the tariff card (typically a layout drift on the supplier's PDF/HTML).
  A card that states a formula, a price or a fee in a unit its cards never
  used, or whose formula no longer gives back the price it prints beside it
  (or that row's price cap, where the formula passes it), fails the same way: read on the old scale it would bill ten times off, as OCTA+'s November
  2026 cards briefly did. Where the card can do without that formula, as with
  a feed-in credit or a variable card that also prints its monthly rate, the
  formula is dropped instead and the printed rate bills, as when it cannot be
  read at all. Raised on the first failure, since a parse error will not self-heal,
  except from the 1st to the 5th of a month while a card still prices the
  entry (see *Suppliers are often late*); cached prices keep serving,
  including a card stored by an earlier version that an upgrade would
  otherwise drop, until the project's card archive holds a later card or a
  newer reading of it. With no card at all, the newest card the archive holds
  stands in, and only with the archive box unticked or nothing there do the
  sensors stay unavailable. The card asks
  to update first, since a newer version may already read the new layout,
  and to check the open issues before opening one.
- **`extractor_card_missing_<entry>`** — the supplier's site answered
  that there is no tariff card at the address the integration reads (HTTP
  404 or 410, or a web page where the card should be), or its page lists its
  other cards and not this one: the card for the month is not out yet, the
  product was withdrawn, or the supplier moved its cards. Raised on the first
  failure instead of `extractor_failed`, since
  nothing on the card changed, and held back from the 1st to the 5th as
  `extractor_failed` is; cached prices keep serving, or the archive's
  newest card stands in, as for `extractor_failed`.
  Worth an issue only if it lasts on the latest version while the supplier
  still offers the product, and none is open for it yet.
- **`extractor_unreachable_<entry>`** — the tariff card could not be
  downloaded (network timeout, reset, a transient server error, or the
  supplier's own file store refusing the download). Raised only after
  two consecutive failed refreshes, since a single CDN hiccup usually
  clears on the next tick; cached prices keep serving, or the archive's
  newest card stands in, as for `extractor_failed`.
- **`entsoe_auth_failed_<entry>`** *(dynamic and monthly-indexed contracts, and a contract whose feed-in credit alone follows the market)* — ENTSO-E
  returned 401 for the configured API key. Edit the entry's options
  and replace the key with a fresh token from
  transparency.entsoe.eu.
- **`supplier_deprecated_<entry>`** — the supplier is leaving, or has
  left, the residential market, and the card names the successor and the
  transfer date. No supplier carries it today: DATS 24 did until its one
  product was offered again as a withdrawn one (see `contract_withdrawn`
  below), since EnergyVision took its households over on the same contract
  and tariff. Before that date
  prices stay correct until the supplier stops publishing its card. After
  it the card says the transfer has happened and that the entry keeps
  showing the last prices it read, which are no longer what you are
  billed. Once the successor supplies you, record it with **Record a
  supplier switch**, dated the first day it supplied you, so the months
  before stay priced on the old supplier's cards; **Edit settings** would
  price the whole year on the successor's, and is the right choice only
  when that day was before 1 January of this year. Unlike the ones
  above, this one is not a failure and does not clear on a refresh — it
  clears when the entry points at a supplier that is still selling. The
  successor is only named when this integration can actually price it in
  your region; otherwise the card says the entry will stop updating and
  asks you to check the letter your supplier sends. Naming the successor is
  not a promise that your product is in its list: a withdrawal announces a
  supplier, not the product each customer is moved to, and DATS 24's
  customers were moved to one EnergyVision publishes no card for. So the card
  tells you to pick the product named on your letter, and what to do when it
  is not there: the **Expert: custom formula** supplier prices it from your
  own card in the meantime.
- **`contract_withdrawn_<entry>`** — the supplier has stopped selling the
  product the entry is on. These are, by supplier:

  - DATS 24 Elektriciteit Groen Variabel (transferred to EnergyVision), since 2026-08-01
  - ComfortFlex, since 2027-01-01
  - Flex, since 2027-01-01
  - Zeker & Vast, since 2027-01-01
  - Eneco Zon & Wind Vast, since 2026-10-30
  - Energy Knights Optima Online, since 2026-10-01
  - Energy Knights Optima Online Green, since 2026-10-01
  - EnergyVision 1 an fixe, since 2026-11-01
  - EnergyVision Goedkope stroom, since 2025-10-01
  - Frank Energie Dynamisch VT (Korting), since 2026-11-01
  - Frank Energie Variabel VT, since 2026-11-01
  - Mega Off-peak Fixed, since 2026-10-30
  - Mega Off-peak Fixed (pro), since 2026-11-01
  - Mega Off-peak Flex, since 2026-10-30
  - OCTA+ Eco Boost Fix, since 2027-01-01
  - OCTA+ Eco Boost Fix Impact, since 2027-01-01
  - OCTA+ Eco Boost Flex, since 2027-01-01
  - OCTA+ Eco Dynamic, since 2027-01-01
  - OCTA+ Eco Fixed, since 2026-10-01
  - OCTA+ Eco Flux, since 2026-10-01
  - OCTA+ Fixed, since 2026-10-01
  - OCTA+ Fixed Impact, since 2026-10-01
  - OCTA+ Flux, since 2026-10-01
  - TotalEnergies Impact, since 2026-12-01
  - TotalEnergies myDrive, since 2026-12-01
  - LifePowr by Trevion, since 2026-10-01

  DATS 24's households are supplied by EnergyVision on the same terms.
  The entry keeps pricing on the last card the supplier published for it,
  or with a contract start date or tariff card month on the card of the
  month signed, where that card can be read, which is right for as long as your contract
  runs on those terms, but that card never changes again, so nothing else
  would tell it apart from prices that simply did not move. A product
  indexed on the day-ahead market, its energy on the month's mean or, on the
  injection regime, its feed-in, is not right that way on an entry with no
  ENTSO-E key and the keyless box unticked: every month after the last card
  bills at the index that card was printed at, an earlier month's, and a feed-in
  credit it prints no figure for is not credited. The card then says so and
  asks for a key or the keyless box in **Edit settings**. Once the
  supplier takes that card down, the entry keeps the copy it holds, or
  reads the project's card archive for the last month the product was
  sold, and raises no card of its own about the missing file. Only when
  none of those is at hand (nothing stored, and the archive box unticked
  or the archive out of reach) do the sensors go unavailable, and
  `extractor_card_missing` then says why until a card is found. That card
  prints its own year's network tariffs, so a month of a later year takes
  its distribution, capacity and data management off the regulator's sheet
  of that year instead, the same Fluvius area sheet, Brugel sheet or CWaPE
  grid the custom supplier can take them from, the year before standing in
  until the next is published; the energy price stays the card's. If your
  supplier moves you to another product, record it with **Record a
  supplier switch**, dated the first day of the new product. The product
  is offered marked † when setting up an entry, and as a comparison target
  only on the entry already on it, for its own what-if on another meter or
  solar regime.
  Not a failure: it clears when the entry points at a product still on sale.
- **`extractor_unreadable_<entry>`** — the card downloaded fine but its
  pages carry no text layer, so no parser change here can read it (Ecofix
  since the August 2026 card). Cached prices keep serving, and it clears
  by itself the moment the supplier publishes a readable card, or once the
  project's card archive files its daily reading of this one while the
  archive box is on.
- **`extractor_unreadable_no_prices_<entry>`** — the same unreadable card
  on an entry with no cached one to stand in, such as a brand-new one, and
  none from the project's card archive, this month's or an earlier month's:
  the archive box is off, or the archive could not be reached. Every sensor on
  it reads unavailable until the supplier publishes a readable card or the
  entry can read the archive, so the card points at the
  **Expert: custom formula** supplier rather than warning about drift.
- **`card_read_by_ocr_<entry>`** — the same unreadable card, being priced
  anyway off the reading this project's daily card archive makes of its
  pixels. Not a failure and not a drift warning: the figures are the ones
  the engine read whole or did not read at all. It says so because a price
  read off a picture of a card is worth checking against your own, and it
  clears by itself the moment the supplier publishes a readable card.
- **`exclusive_night_rate_missing_<entry>`** — the entry is on an
  exclusive-night meter but the supplier's DSO table prints neither an
  exclusive-night nor an off-peak distribution rate, so the night circuit
  is billed at the day distribution rate (TotalEnergies' Flemish cards).
- **`impact_rates_missing_<entry>`** — the entry is on the Walloon Tarif
  Impact distribution mode but the card omits the CWaPE PIC / MEDIUM /
  ECO bands, so it falls back to the bi-hourly split.
- **`connection_fee_missing_<entry>`** — a Walloon card stopped printing
  the connection fee, so that term is left out of the bill rather than
  guessed.
- **`prosumer_tariff_missing_<entry>`** — the entry is a Walloon
  compensation install but its card omits the DSO prosumer tariff, so only
  the supplier's own PV forfait is billed and the network half is left out
  rather than borrowed from another supplier's card.
- **`feed_in_uncredited_<entry>`** — the entry is on the injection tariff
  and its feed-in credit is a formula on the day-ahead market that no
  printed figure stands in for (the custom supplier's fixed mode with a
  feed-in formula, a Bolt fixed contract, whose printed figure only
  illustrates the formula, or a contract signed on a card that printed none,
  such as Trevion LifePowr's of March to May 2026), and it has neither an
  ENTSO-E key nor the keyless setting, so no
  feed-in is credited. It clears once either is set. A withdrawn product says
  so on its own card instead. A card that prints no feed-in price at all, as
  OCTA+'s do since January 2027 and Mega's while the feed-in card that goes with them is
  not out, gets the same notice under its own
  title: no feed-in is credited there unless a contract start date names an
  earlier card that printed one. The social tariff and DATS 24 in Wallonia can
  pay none and get no notice.
- **`compensation_kva_missing_<entry>`** — the entry is on the Walloon
  compensation regime with an inverter capacity of 0, so no prosumer fee
  is billed at all. The solar step refuses that now; an entry saved before
  it gets this notice until the capacity is filled in. With a double-flow or
  communicating meter CWaPE bills distribution and transport on the gross
  draws instead, capped at the per-kVA fee plus the network charges on the
  net draws; the integration bills the lower of the two once the solar step
  says the meter counts draw and injection apart, and the cap needs the
  capacity too.
- **`direct_debit_unanswered_<entry>`** — the card prices a direct-debit
  payer differently and this entry has no stored answer, which an entry
  created before the question existed does not. The difference is left
  out rather than guessed, so answer it in the options to have it billed. On a
  card whose direct-debit part is a welcome credit it is raised only while
  that credit can still reach this year's bill: it needs the contract start
  date and a card of the month you signed whose credit depends on direct
  debit, since that card's credit is the one billed. It stays quiet on a
  contract signed before its product's first card, which is given no credit, and once
  the first year's credit was paid out before 1 January (or before the day
  the year is billed from), on the wait that card states. A reduction off the
  standing charge raises it every year. So does Luminus's loyalty discount,
  in the first year of the contract too, since the projected cost already
  depends on it.
- **`brussels_power_term_missing_<entry>`** — the card prints only the
  metering half of Sibelga's fixed charge and Brugel's sheet, which supplies
  the power half, could not be read. About 50 EUR a year is left out rather
  than guessed; the sheet is retried every six hours. While Brugel has not
  published a year's final sheet, the power half is taken from its 2025-2027
  tariff grid, which gives its later years, 2026 and 2027, as indicative
  figures, and the same card says so in its own wording until the final sheet
  is read.
- **`excise_law_unread_<entry>`** — a social tariff entry whose protected
  customer's excise is not known yet, because the law has not been read from
  Justel (unreachable on the very first start). Leaving the excise out or
  billing the household rate would both be wrong, so the sensors stay
  unavailable until it is read; the law is retried every six hours and the
  card clears by itself. Raised under the same id, in its own wording, for an
  entry whose card prints no federal excise at all (Wase Wind), which every
  household owes at the rate the law sets.
- **`recorder_missing_<entry>`** — Home Assistant runs without its recorder,
  which keeps the meters' history every cost is priced from. The cost sensors
  stay unknown rather than show a year priced at fees alone, the price sensors
  are not affected, and no backfill runs; the card clears once the recorder
  runs.
- **`time_zone_not_belgian_<entry>`** — Home Assistant is set to a time zone
  whose clock differs from Belgium's, UTC until a location is set for one. The
  day and night hours, the time slots and the day and month limits are read on
  Home Assistant's clock, so energy lands in the wrong hours. Set it to
  Europe/Brussels under Settings, System, General.
- **`register_pair_incomplete_<entry>`** — one register of a day/night pair
  records nothing, or stopped while its twin carries on (a rename, an
  integration swap, a meter replacement). The pair is billed only on the
  days both registers report, so the running cost reads low until it is
  rewired (high on an injection pair, whose missing days lose only their
  feed-in); the card names the sensor. A register that started long after
  its twin, as one rewired after a replacement does, is named too: the pair
  bills only from its first day, so the card stays until the pair covers
  most of the year, or a totals sensor wired on that side bills it. The
  card is read over the same window as the bill. When the totals sensor
  bills that side in full the card still names the broken register, on a
  wording that says so and that the cost is unaffected. The same card names
  a consumption or injection meter that stopped while the other side
  carries on, and of a day/night pair only the register that stopped. The
  days a consumption meter misses are billed on neither side, rather than
  as a household that used nothing while its feed-in was credited, so the
  cost reads low; the days an injection meter misses are billed on their
  consumption without the feed-in, so it reads high. An
  injection meter that recorded nothing at all is named too, and so is a
  consumption meter that compiles no statistics while its state still
  reads, whatever the solar regime: the year is then billed on today's
  reading alone. So is a meter Home Assistant records nothing for, or
  nothing any more: one the recorder's include or
  exclude filter keeps out, one disabled, or one that no longer exists, as
  after it was renamed, since the recorder moves a renamed sensor's history
  to its new id while the entry still reads the old one. Once you point
  the entry at the new sensor, the year is billed from the first day that
  sensor recorded: the days before are not billed, and `days_seen` (or
  `hours_seen`) against the elapsed ones shows how much that leaves out.

  None of those twelve is a failure either: the first four clear when the
  supplier prints the missing row again, the feed-in one once an ENTSO-E
  key or the keyless box is set, the kVA one as soon as the inverter
  capacity is filled in, the direct-debit one as soon as the question is
  answered, the Brussels one as soon as Brugel's sheet can be read, the
  excise one once the law is read, the recorder one once the recorder runs,
  the time zone one once Home Assistant keeps Belgian time, and the register
  one as soon as both halves report again.
- **`bill_check_off_<entry>`** *(an Eneco entry with an Eneco bill picked)*
  — a unit price on the last Eneco bill differs from what this entry bills
  for the same dates by more than the bill's rounding. The card names the
  lines and the `bill_check` sensor carries both prices; it clears once no
  line differs, or once the picker is cleared. See
  [Checking an Eneco bill](#checking-an-eneco-bill).

### `be_electricity_prices.refresh` service

Reads the supplier's card, the month cards of the present contract, the
card of the day you signed or started on where it is read by the day (Bolt,
EnergyVision and Mega), **and today's and tomorrow's** ENTSO-E prices again,
for every loaded entry or only the one `entry_id` names. A month stays billed on
the card held for it until the new one is read. With the card archive box off
only your supplier is asked, so a card the archive gave, or one kept with
Luminus's campaign for new customers, may stay as it is. Handy
after a tariff card update or to clear a transient fetch error without waiting
for the next hourly tick. Only an administrator can call it, as with the backfill below; an
automation can too.

Asking Home Assistant to update one of the entry's entities fetches nothing
within a quarter of an hour of the last update that did, and the entities keep
what they show; the current price still moves on at every slot boundary, and
the hourly update, an hour after the last one, always fetches. This action and
the Repairs cards' retry fetch every time. An update runs to its end even when
the automation waiting for it is turned off or starts over.

| Field | Default | Meaning |
| --- | --- | --- |
| `entry_id` | every entry | Refresh only this config entry. An id that matches no loaded entry is refused with an error. |
| `clear_history` | `false` | Also discard the cached **past** hourly prices that `current_year_cost` replays, and re-fetch them. Off by default because it re-fetches every day since 1 January (or since the first day of the quarter your contract started in, if you bill from the contract start) against a rate-limited endpoint. Only those days come back: the days before them, which `projected_year_cost` and the comparison pages credit a per-slot feed-in on, are not fetched again, so that credit is left out until a full year of day-ahead is held again. |

The entry's **Refresh tariff card** button, under its device's diagnostic
entities, fetches the card again and nothing else: the month cards and
day-ahead prices this action reads again are left alone. Any user can press it, so it
fetches at most once a quarter of an hour and otherwise says when the next
check can start.

Without `clear_history` the past day-ahead cache is left alone, which is worth
knowing when a year-to-date figure looks wrong: an ordinary refresh will not
correct a wrong hourly price in it. Little else repairs that cache either, since a
cached day already holding at least 20 of its 24 hours is never re-fetched however
wrong the values are (a restart only discards a price off the scale entirely, below
-1 or above 5 EUR/kWh), so this flag is the only way to correct one short of
deleting and re-adding the entry.

### `be_electricity_prices.cheapest_window` / `most_expensive_window` services

Return the cheapest (or most expensive) contiguous N-hour window in the
upcoming price table. Both services share the same fields:

| Field | Default | Description |
| --- | --- | --- |
| `duration_hours` | _required_ | Window length in hours (1-48), rounded to the nearest whole hour, a half rounding up. On a 15-minute contract (Belvus Dynamisch / Cociter / Dots Energy / EBEM / Ecofix / Ecopower Dynamische Burgerstroom / energie.be / Energy Knights Agilior Online, Optima Online and their Green twins / EnergyVision / Engie / OCTA+ / Trevion / Wase Wind Vol dynamisch, Vol dynamisch energiedelen and Vast-dynamisch, Bolt or Frank Energie with the quarter-hour box ticked, and the expert custom supplier with its *Bill per quarter-hour* box ticked) the window aligns to quarter-hour boundaries. |
| `entry_id` | first loaded | Optional config entry to target. |
| `earliest_start` | now | Don't consider windows starting before this time. The time is truncated down to its price slot (the hour, or the quarter on a 15-minute contract), so 14:30 still considers the 14:00 slot on an hourly contract. |
| `latest_end` | end of the cached table | Don't consider windows ending after this time. |

A time so far out that it has no UTC time, such as 1 January of year 1, is
refused with an error.

Response shape:

```yaml
start: "2026-04-30T03:00:00+02:00"
end:   "2026-04-30T06:00:00+02:00"
duration_hours: 3
resolution: "PT60M"
average_eur_per_kwh: 0.184372
hours:
  - hour: "2026-04-30T03:00:00+02:00"
    all_in: 0.18012
  - hour: "2026-04-30T04:00:00+02:00"
    all_in: 0.18391
  - hour: "2026-04-30T05:00:00+02:00"
    all_in: 0.18908
```

On the last day a monthly card covers, the table already holds tomorrow's
hours (a dynamic contract's from ENTSO-E's curve, any other's forward-filled),
and a window reaching past midnight is priced on the current card, with the
federal levies of the month those hours fall in (on 31 December the excise
the law sets for the new year, and that year's network tariffs once the
regulator has published them): the figures the `tomorrow_*` sensors show on
a dynamic contract, while on any other `tomorrow_prices_available` is off and
they are empty. On a spot-priced contract a new
positive factor or base on the energy leg moves every hour alike, so the
window it picks holds; the prices it returns may not, once next month's card
is out.

Example automation that starts EV charging at the cheapest 4 h block of the
night. On a dynamic contract its condition holds on the last day of a card
that stops at month-end too, the window then being priced on the current
card's formula. On any other contract it is off that day, so it skips that
night; drop the condition to charge anyway on the current card's figures:

```yaml
trigger:
  - platform: time
    at: "13:30:00"  # ENTSO-E next-day curve is published around 13:00 CET
condition:
  - condition: state
    entity_id: binary_sensor.<your_entry>_tomorrow_prices_available
    state: "on"
action:
  - service: be_electricity_prices.cheapest_window
    data:
      duration_hours: 4
      earliest_start: "{{ today_at('22:00') }}"
      latest_end: "{{ (today_at('06:00') + timedelta(days=1)) }}"
    response_variable: window
  - service: switch.turn_on
    target:
      entity_id: switch.ev_charger
    # Schedule the rest of the automation at window.start.
```

### `be_electricity_prices.backfill_statistics` service

Populates the recorder's long-term statistics for this entry's price
sensors (`current_price`, `energy_component`, `network_component`,
`taxes_component`, plus `injection_price` for injection-regime users)
and the `current_year_cost` running bill. The Energy dashboard and
the Statistics graph card then show price + cost history that
predates the entry's first live update tick. On an entry that recorded
a supplier switch, each hour is priced on the contract that supplied it,
and the running bill carries on across the switch. A card indexed on the
load-profile-weighted Belpex is weighted on each year's own Synergrid load
profile, so a window reaching into an earlier year downloads that year's
for it. Only an administrator can call it, as with Home Assistant's own
statistics actions; an automation can too.

The integration runs the backfill by itself on first install
(or after a database reset) covering the year-to-date window (Jan 1 of
the current local year, or the contract start date if the entry, or a
contract kept by a recorded supplier switch, bills from there) through
"now", and leaves it alone on later restarts. A restart or a reload in the
minutes it takes to price the running cost (`current_year_cost`, written
last) leaves only the price sensors written, and the next start runs it
again. The service is for re-runs after fixing a tariff card or to redo a
narrower window:

| Field | Default | Description |
| --- | --- | --- |
| `entry_id` | first loaded | Optional config entry to target. |
| `start` | Start of the year-to-date window (Jan 1 00:00 local, or the contract start date if the entry, or a contract kept by a recorded supplier switch, bills from there) | First hour to backfill, no earlier than 1 February 2022: no card this integration reads reaches further back (Luminus's own archive goes furthest; the project's [card archive](#the-card-archive) keeps the last 36 months), so a day before it could only be priced on today's card, and an earlier start is refused with an error. A start after now backfills nothing. The price sensors are written from this hour. `current_year_cost` resets at that window start, so it is backfilled only for the **end year**, accumulated from that Jan 1: a mid-year `start` still carries the correct year-to-date total, and a multi-year range backfills only the current year's running cost (avoiding a spurious negative jump at the year boundary). |
| `end` | current hour | First hour NOT to backfill (exclusive); the in-progress hour is left to the live coordinator, and so is any hour the recorder has not compiled yet, which after a restart can be several, so the window never ends later than the newest hour it has. Set it on or before the start of the year-to-date window (1 January of the current year, or the contract start date if the entry, or a contract kept by a recorded supplier switch, bills from there) and only the price sensors are rebuilt: a cost series ending there would sit immediately before the current one, and the recorder ignores `last_reset` on imported statistics, so the join would show roughly minus one annual bill on the Energy dashboard. The response then carries a `skipped` note saying so. An `end` later than that but before now limits the price sensors alone: the running cost is one total, so it is written through the current hour whatever `end` says. |
| `clear` | `false` | **Destructive.** Wipes each target statistic series in full, not just the requested range (except the cost series, which is overwritten and never wiped), while the re-import only repopulates `[start, end)` — for the price series, anything outside the window is gone. A price series with an hour in the window that cannot be priced just then (a card or a day-ahead price that could not be read) is not wiped: the hours that could be priced are overwritten, the others keep their row, and the response names the series under `not_cleared`. An hour Home Assistant finishes while the run goes on is deleted too and written back right after, and the hour you run it in is written again five minutes after it ends, or a warning in the log asks you to run it again; stop Home Assistant before then and that hour keeps the average of what was left of it. It is priced on the card and settings the entry has by then. Use it to re-run the whole default window (the start of the year-to-date window → now). To redo a narrower window after fixing a tariff card, leave it off: the re-import upserts on `(statistic_id, hour)` and already overwrites exactly those hours. With `clear` on, a window that starts after the end year's year-to-date start (1 January, or the contract start date if the entry, or a contract kept by a recorded supplier switch, bills from there) is refused, unless it ends on or before the current year-to-date start, where the cost series is neither wiped nor re-imported. |

Re-runs without `clear` are idempotent (rows are upserted by
`(statistic_id, hour)`). For dynamic suppliers the service reuses
the coordinator's ENTSO-E historical-spot cache, so a year-wide
backfill on a fresh install can take tens of seconds while the spots
land. The backfill lets Home Assistant carry on between each day of
hours, so the rest of the system stays responsive while it runs.
Response is a `{rows_written, sensors, range}` object you can
inspect from Developer Tools → Services. When the cost series could not
price every hour it also carries `energy_hours_unpriced` (hours whose
energy had no day-ahead price, or no network row on that month's card)
and `injection_hours_uncredited` (exported hours whose spot-indexed
feed-in credit had no price), and the same is logged as a warning. Unlike
the live sensor, the imported rows keep that gap until you run the
backfill again once the prices are cached.

The backfill ends up with what the live sensor shows. The days of an earlier
contract (after a recorded supplier switch) that no archive kept a card of are
billed on that contract's newest card from before them, or on today's card
where there is none, as the live sensor bills them; the response lists them
under `stand_in` with the card used and the log names them in a warning. A card read that failed
just then (a timeout, or GitHub briefly down) is different: the live sensor
bills those days on their own card again as soon as it can be read, so the
backfill leaves them out of the price sensors rather than write a stand-in,
and lists them under `retry`. That covers a past month the archive could not serve, every month of
a contract whose signing-month card could not be read, an earlier contract
whose supplier's site did not answer, and a past month whose card lacks your
network operator while a nearer card of the same year, which may print it,
could not be read. The automatic backfill runs again an
hour later, then less often, up to once a day, until those days are written,
and a restart does not lose it: the next start carries on. It waits twelve hours
for the card of the day you signed or started on (Bolt, EnergyVision and Mega),
and uses the last card of its month after that. After a service
call, call it again once those cards can be read. The running cost is written
whole on every run, and the automatic run that fills those days in rewrites it
from the start of the year, so a card or setting changed in between moves the
whole total rather than one hour of it. A recorder that does not answer, a busy
database at startup for instance, is never taken for an empty one: the
automatic backfill waits and asks again rather than start, and the running cost
is not written from meter or statistics reads that failed (the service result
says so under `skipped`). Nor is it written before `current_year_cost` has
recorded its first five minutes, since the imported year joins the sensor's own
statistics: on a fresh install whose first backfill finishes sooner, the
automatic backfill writes it an hour later. The same holds after a change that
moves the start of the year's window (the contract start, or billing from it)
and on 1 January: the sensor's first five minutes on the new window come
first. A disabled sensor, price or cost, or one the recorder excludes, is left
out of the backfill, and `clear` leaves what it holds alone; once it is enabled
or recorded again, a service call fills its history, and the next start fills
that of `current_year_cost` by itself.

An indexed contract's price history holds what the sensors showed at the
time: while a month, or a quarter, is still running its index is not out, so
they show the provisional rate, and that is what the recorder keeps. An Eneco
contract signed on a Flex card from before April 2023, for instance, is billed
on the quarter's Belpex-RLP, which Eneco lists only once the quarter is over.
Once a day the integration checks the last twelve closed months of such a
contract, energy or feed-in (one with nothing indexed for longer than that
is not checked at all, the feed-in counting only on the injection regime, and not
on a Bolt variable card settled per quarter-hour, whose credit is final slot by
slot): a month whose index has settled (the supplier
published it, or the next card names it) has its price sensors written again
on the settled price, as this action writes them, and again only if that
figure is later revised; `current_year_cost` already bills it and is left
alone (not a year's last month or quarter: with no day-ahead source that one is
settled by a card of January, after the sensor restarted, so the year closes on
the printed price, and the [bill_cost action](#be_electricity_pricesbill_cost-service) gives the settled
figure). A month still to settle two weeks after it closed is written on what
is known then (OCTA+'s and Frank's cards, and Energy Knights' up to December
2026, never name the solar-weighted mean their feed-in is credited on, which
the integration works out itself), and again once it settles; a month written settled never goes
back to a provisional rate. A mean worked out on the day-ahead counts only
once the month's prices are in. A month weighted on a Synergrid profile that
cannot be downloaded waits until it is, unless last year's is still held. A
backfill run in the meantime, a new entry's for instance, writes the plain
average of the prices, or the feed-in the card prints, and this check then
writes its whole months again with the profile. A feed-in counts only on the
injection regime, the only one with a feed-in price. It never writes a
month before it began watching (the month this version first ran in, or the
month after any setting was edited) other than those of such a backfill, nor
one before the first whole month of your
present contract (its start date, the card it was signed on, the last supplier
switch recorded), nor a month billed on today's card because no archive kept
its own, other than one of such a backfill while that card is still today's, nor
one no price sensor holds history for at either end of the month;
each price sensor is looked at on its own, so one enabled later does not keep
the others on their provisional rate. A month a card read failed on, or whose
price sensors came out an hour short, is tried again the next day. History older than that, the months
before the update included, stays as it is: run this action again over those
months, without `clear`, and it overwrites them with the settled price.

States history (the per-entity timeline shown in the **History**
view) is append-only by design and is not affected; only the
long-term statistics tables are written.

### `be_electricity_prices.bill_cost` service

For holding a supplier's bill against what this entry prices: it only
answers (tick *Return response* under *Developer tools > Actions*) and
changes nothing. Only an administrator can call it, since it reads the
meters' history.

```yaml
service: be_electricity_prices.bill_cost
data:
  entry_id: 01H...
  start: "2025-02-01"   # the first day billed
  end: "2026-01-31"     # the last day billed, before today
```

The days are one window of the year-to-date bill: each month on its own
card, fees over the days held (the Flemish capacity charge per day, each of
the last eleven closed months on the twelve-month mean at its own end where
the peak history holds it, an older one, up to 36 months back, on its own too
where the history holds all twelve of its peaks, and any other on today's
mean), and a compensation net settled over the whole window, as the meter readout that closes a bill settles it, whichever years
the days fall in. Each hour is weighted on the load and solar profiles of its
own year (`load_profile` says whether the load profile was used at all); a
year whose own Synergrid file could not be read just now is weighted on the
curve held for another year, which follows another calendar's weekdays, and
listed in `profiles_not_read` (`load 2025`, `solar 2025`), as is a year with no
curve held at all, the window then weighted on no profile. A month no card of its own is found for, from the supplier or the
[card archive](#the-card-archive), is billed on the current card, as the
year-to-date bills it, and listed in `months_on_stand_in_card`, this month
included while the current card is still last month's (a card naming no month
it is good for, as Ecopower's, is taken for this month's), but not the
months after a withdrawn product's last card, which that card bills for
good, with each month's own levies and network; a month of a Luminus
contract signed before November 2026 whose green energy cost look-back passed
a card that could not be read just now, billed without that cost or on the
card held behind it until the read works, is listed in `months_not_read`;
a month of the running year of an entry taking its network off its region's
sheet (a custom entry asking for it, or a withdrawn product past its last
card's year) whose sheet could not be read just now, billed on the figures typed or the card's
own table until the read works, is listed in `network_months_not_read`;
the month the contract was signed in, when the window reaches the months that
card prices and it could not be read just now, each month then billed on its
own card until the read works, or on that month's last card where only the one
of the day you signed or started on failed, is `signing_month_not_read` (`null`
otherwise); a
month priced on its own card because the terms it was billed at are not known,
before the card the entry names, on a contract signed in a month nothing
holds a card of, or after the month signed in on a card printing no formula, with
no signing rate typed, is listed in `months_on_own_card`
(none for an entry naming no signing month; nor is a month whose index is not
settled yet, billed at the rate its card prints on an entry with no
day-ahead source); a
meter the recorder failed to read is listed in `meters_not_read`; a meter with
no reading for some of the days, one register of a day/night pair included, is
listed in `meters_silent` with how many (`sensor.inj: 25`): it recorded
nothing, stopped, started later (panels installed in the window are named too:
the bill has no feed-in before them either), was away for a while, or had its
running total start over. The cost is then not that of the whole window, even
where the meter's next reading holds what it missed, since that is priced
where it landed. This goes by whole days: one a meter reported part of is not
missed, so a meter that goes quiet during the window's last day, or is back by
the next, is not named. The answer has the
cost on the entry's VAT basis (`cost`: VAT included, unless a professional
entry turned off *Prices include VAT*), `covered`, true when no meter is
silent, every day or hour was read and priced in full, no month is
on a stand-in card or left with a card or a network sheet not read, the card
signed on was read where the window reaches its months, no month is priced on
its own card for want of the contract's, every year had its own
profile where one was asked for and no read failed (false when a month's card lacks the
entry's network, an hour has no day-ahead for its energy, or an exported
hour had no feed-in credit), and the walk's `breakdown`: the kWh billed
(`consumption_ytd_kwh`, `injection_ytd_kwh`), the supplier's energy component
and the region's green electricity contribution of those kWh
(`energy_component_ytd_eur`, `green_component_ytd_eur`), the network and the
other taxes of the same kWh in one figure (`network_taxes_ytd_eur`), on the injection
regime the feed-in credit, the amount taken off `cost`
(`injection_credit_ytd_eur`), what the kWh cost
all in, network and taxes included and net of the feed-in credit, before a
compensation net is held at zero (`energy_ytd_raw_eur`, on the per-day walk
and on a compensation entry), the fees (`fees_ytd_eur`, made of
`standing_charges_ytd_eur`, `prosumer_ytd_eur` and `capacity_ytd_eur`, billed
on `billed_peak_kw`, the average over the days asked for of the peak each month
was billed on), the welcome credit (`welcome_credit_eur`) and, where one
applies, the loyalty discount (`loyalty_discount_eur`), on a Walloon
double-flow meter the network its net and gross draws pay and the rebate
that caps it (`net_network_ytd_eur`, `gross_network_ytd_eur`,
`network_cap_rebate_eur`), and the days or hours it saw and priced
(`days_seen`, `days_priced`, `days_elapsed`, or the `hours_` ones). A start before
1 February 2022 or before the last recorded change of contract is refused,
and so is a window of more than two years: past a year, a day of the
profile weights both of its dates on the later one's curve.

### `be_electricity_prices.energy_rate` service

For projecting a supplier's coming bill: the energy price of each month,
register by register, as this entry bills it. It only answers, and changes
nothing but the day-ahead prices and load profiles it fetches, kept as the
other actions keep them; only an administrator can call it, as `bill_cost`.

```yaml
service: be_electricity_prices.energy_rate
data:
  entry_id: 01H...
  start: "2026-02-01"   # a day in the first month
  end: "2027-01-31"     # a day in the last month
```

Each month is priced on its own card, the signing cohort spliced in, as the
year-to-date bills it, and a month after this one on the card in hand. Only
the energy component is given, on the entry's VAT basis: no network, levies,
green energy cost or fixed fees. Each register the meter bills (`single`,
`peak` and `offpeak` for day and night, `night` on an exclusive-night meter,
the band under Impact comptage) has its own price per kWh. A price that
moves within a register, a dynamic contract's by the hour, a time-of-use
card's by the slot, an index weighted on the load profile, is the mean of
the register's hours weighted on the Synergrid load profile, the same for
every household, and a Bolt variable month of an entry with a day-ahead
source is billed on its own index per register, taken on the same hours and the same
year's profile; a year whose own profile could not be read just now is
weighted on another year's where one is held, else on none, and listed in
`profiles_not_read`. The running month's index is taken on its own prices so
far, as the live price is. An hour still to come with no day-ahead price, or a
later month, takes the last closed month's price of its
register, not that of the running month's first days, and on a Bolt variable
card that month's register spreads with it. Each month in `months` has
`month`, `registers`, `provisional` (true for such a month, for every month
of a card's index that still runs, its month or its quarter, billed at the rate
the card prints included, for a closed month of a contract priced by the hour
whose day-ahead is not all held, priced on the hours that are, and for
a month after this one on a card that is not fixed) and `stand_in_card`
(true for a past month no card of its own was found for, and for this month
until its card is out, priced on the current card; not for a price the
contract locked when it was signed, which no card moves).
`signing_month_not_read` names the month the contract was signed in
when its card could not be read just now. The first month can be no earlier
than 1 January two years back, nor than the last recorded change of
contract, and the last at most 14 months after this one. A month no hour of
which can be priced, a card without the entry's network or a dynamic month
with no day-ahead held at all to price it on, fails the call.

### Diagnostics

**Settings → Devices & services → Belgian Electricity Prices →** three-dot
menu **→ Download diagnostics** dumps the active config (with the ENTSO-E
API key, the entity ids of your meter, capacity peak and Eneco bill sensors
and an entry title you typed yourself redacted), the snapshot metadata, and the full hourly breakdown
for today + tomorrow. It also summarises the replayed day-ahead cache per delivery month (hour
count, mean, min and max), the archived card labels used for past months,
and the shared-fetch failure marker when the integration has been backing
off. For each side it gives both the raw kWh of every wired meter sensor
and what the bill actually reads: the sensors it is billed off, named by
the setting that holds them (`billed_from`, which shows a totals sensor
standing in for a day/night pair), the kWh the last bill priced off them (`billed_ytd_kwh`, without a
month it left out) and whether that side reports once a day and was spread
over the hours (`read_once_a_day`), plus `silent_meter` when one side stopped
recording under the other. The year-to-date cost
split into its capacity, prosumer and standing-charge legs is not in the
dump: it lives on the `current_year_cost` sensor's own attributes.
Attach it when reporting an issue.

### When the year-to-date looks too low

A `current_year_cost` well under your real bill is almost always the kWh
side rather than the tariff side, and the integration says so in the log
rather than quietly billing what it was given. Each message names the meter
by the setting that holds it, `day_consumption_kwh` say, rather than by its
entity id, which diagnostics redact too, so the log can go into an issue as
it is. Energy left out of a day is logged once until Home Assistant restarts,
so look back to its start. Five messages are worth searching for:

- **"negative change"** — Home Assistant restarts the running total behind
  a sensor after an outage longer than `purge_keep_days`, and the restart
  lands as one large negative hour. Adding that up cancels real energy
  elsewhere in the year: a meter that moved 4687 kWh was billed for 942.
  Those hours are now ignored and the sensor's setting is named; on a consumption
  sensor the feed-in of that hour or day is left out too, rather than
  credited against no consumption. The rest of the year corrects itself on
  the next refresh, since the year is recomputed from scratch each time, but
  the period around the restart still reads low until its statistics are
  rebuilt. A change within a millionth of a kWh of zero is float rounding
  left by adjusted statistics, not a restart, and is read as zero. Nor is
  the first row of a history imported as deltas, which Home Assistant
  counts from zero and the import worked back below it: it is left out
  without a line, and read by the day the history's first day with it,
  since what that day used is not known. The same goes for the first row
  of a history imported with the meter's reading as its sum, which holds
  the whole register: its state equals its sum, where the first row Home
  Assistant compiles holds the use since the first reading it saw. A
  sensor that counts from zero, such as a Riemann integration sensor or a
  utility meter, has its state equal to its sum too until it resets: its
  first hour or day with any use is left out with it, and so is the first
  one back after an outage while it still read zero. A measured volume
  read from a month before its window names only a restart inside the
  window, under the window's dates.
- **"returned no statistics"** — one half of a day/night register pair is
  wired but produces nothing, so the pair cannot be billed and the running
  cost falls to the fixed fees, unless a totals sensor is wired on the same
  side, which is then billed instead. A sensor with `device_class: energy` but
  no `state_class` compiles no long-term statistics at all, and
  `state_class: measurement` compiles no running total, which is what the
  bill reads; both look perfectly normal in the UI. A lone
  consumption sensor of that kind, or a pair whose registers both are, bills
  the year on today's live reading alone, and the register Repairs card
  names it.
- **"has diverged"** — both halves of the pair report, but not on the same
  days: one stopped (a rename, an integration swap, a meter replacement) or
  started late. Only the days both report are billed, feed-in included, and
  `days_seen` (or `hours_seen`) says how many, rather than the surviving band
  being billed alone as though the other used nothing. A totals sensor wired
  on the same side is billed instead, since it covers both bands on every
  day, but only when it reports at least as many days as the pair still
  bills and its kWh over the days both report are at least 90% of the
  pair's: one that records fewer days, nothing at all, or rows of zero
  because it is frozen at its last reading, would bill the year short.
  The same totals sensor also takes over from a pair that reports every day
  but bills under 90% of it, which is a register frozen at its last
  reading. The two are compared from the totals sensor's first day to its
  last, since its first day back after it was away holds the days it missed.

  Both warnings are logged once a day, over the same window as the
  year-to-date bill (1 January, or your contract start date, to today; after
  a recorded supplier switch, from the switch date), and
  say what that bill does: the days both registers report, or the totals
  sensor it reads instead.

- **"accumulated before the window"** — the first hour or day of the window
  carried energy from before it, which happens when the run-up to 1 January
  (or to your contract start date) is missing from the recorder: the hour
  right before it for an hourly read, the day before for a daily one. That
  bucket is left out rather than billed, so the year no longer over-bills,
  but its own energy is lost with it. A first bucket that did not move
  carried nothing and is kept as a zero. The measured volumes read from a
  month before their window, to share out a gap the window begins in, and
  name only a bucket that carries days of the window, by the window's first
  day: one dropped before it is outside the window and is not reported.
- **"dropped from the year-to-date figure"** — a past month's archived card
  has no row for your network operator and neither has any other card of
  the same calendar year, or (on a fixed or variable contract) was a
  dynamic or time-of-use card with no flat rate a day can be billed at.
  That month is left out of the bill whole, network and taxes included,
  and its days and kWh are left out of `days_priced` (or `hours_priced`)
  and `consumption_ytd_kwh` with it. A past card whose network table lists
  other operators but not yours is otherwise billed on its own prices with
  your operator's network figures from the nearest card of the same
  calendar year that prints them; a card with no network table read at all
  is not, and its month stays out. Never
  from another year's card: network tariffs change on 1 January, so it
  would bill the month on a network it was never charged. While a nearer
  card cannot be read yet, the month stays out until it can. The running
  month is part of this both ways: its card, when a supplier's reader
  keeps it short, takes the area from an earlier card of the year, so the month so far is billed in full while the price of the
  current hour still comes from the live card as published; and it can
  lend its area to an earlier month, which the first update after a
  restart then leaves out until the cards are fetched again a moment
  later.

If the consumption meter stops (renamed, replaced, or a sensor with no
`state_class`) while the injection meter carries on, the days after it
stopped are left out of both sides and the Repairs card above names it. So
are the days before its first reading, when it was renamed or replaced during
the year: their feed-in is not credited against no consumption. A wired
consumption meter that has never recorded anything bills nothing at all. If
the injection meter stops instead, or records nothing at all, the
consumption is still billed and only the feed-in is left out, which makes
the year read high rather than low; the card names that meter too. When every
meter of an entry goes at once, as when their integration is replaced, the
card names each one that was removed, renamed, disabled or excluded from the
recorder. An
injection meter that starts later, because the panels came later in the
year, is expected, cuts nothing and is not named, and its feed-in is
credited from the day its statistics start. Without a solar regime the
injection meters are not read at all, so one that is broken or stopped
changes nothing and raises no Repairs card: wiring them only for the Energy
dashboard is fine.

If none of those appear, check the coverage attributes on the sensor:
`hours_seen` against `hours_elapsed` on an hourly-billed contract (TOU,
dynamic, monthly-indexed, Impact DSO mode or an exclusive-night meter), or
`days_seen` against `days_elapsed` on a fixed or variable one, for what the
meter recorded. `hours_priced` (or `days_priced`) below `hours_seen` (or
`days_seen`) means part of what was recorded is not fully on the bill: an
hour with no cached spot price is billed without its energy term, and a
month dropped as above is not billed at all.

On the injection regime, a feed-in credit that follows the hour's spot
price (Bolt fixed, Bolt variable billed per quarter-hour, Cociter Variable
and trihoraire) cannot be
credited for an hour the day-ahead cache holds no price for. Those hours
are credited nothing rather than a guess, and `injection_hours_uncredited`
appears and counts them, so the bill reads high by their feed-in. A custom
fixed or variable contract whose feed-in is a formula on the month's index
counts days the same way, in `injection_days_uncredited`. Past
hours are only fetched with an ENTSO-E API key or the keyless setting, which
is what these contracts need.

### Checking an Eneco bill

The [eneco integration](https://github.com/renaudallard/homeassistant_eneco)
reads each meter's last full year of bills and publishes their lines on a
Last yearly bill sensor: what was billed, over which days, at what unit price
before VAT.
On an Eneco entry, *Configure* offers **Check an Eneco bill**, as the gas
integration does: pick that sensor there and a `bill_check` sensor holds
each line against what this entry bills for the same days. Another sensor
of the eneco integration is refused, and so is a gas meter's bill (one
picked before version 2026.11.22 refused it is not checked); left
empty, nothing is checked, and a switch to another supplier drops it. Each month of a line is priced the way the year-to-date walk
prices it: on the card or the cohort that applies to that month (the tariff
card month you set, the card of the month for the network and the levies),
with your meter, network operator and VAT, and the project's card archive
for a month the supplier no longer serves. Nothing is read from the
recorder, so a bill older than your history is checked too.

The state is the number of lines off. The `lines` attribute, kept out of
the recorder, lists every line with its `label`, `section`, `start` and
`end`, the unit price `billed`, the one this entry uses (`priced`, EUR per
kWh or per year before VAT, or `[low, high]` when the entry bills those
dates at more than one rate) and a `status`:

- `ok`: within the bill's rounding. The bill prints prices per kWh to
  0,01 c€ and prices per year to 0,01 €, so its rounding moves a price by
  up to half a unit, and the card this entry reads prints its figures to
  the same digits including VAT, which moves it by less than another half
  once VAT is taken off. A gap of up to one unit (0,01 c€/kWh, 0,01 €/year)
  is put down to printing.
- `off`: further than that. Where the entry bills the line's dates at more
  than one rate, the line is off only when every one of them is beyond the
  rounding on the same side; no blend of them can then give the bill's.
- `not_compared`, with a `reason`: a line with no matching charge here, a
  flat amount (the prosumer tariff cap depends on the period's volumes), a
  line whose dates the entry bills at rates on both sides of the bill's, a
  month with no card of its own, this month included until its card is out
  (the current card would stand in for it, which is not what that month
  cost), a day before a supplier switch
  recorded on this entry (billed on the earlier contract), a meter set up
  differently from the bill's registers, a network line on a bill from
  outside Wallonia, or, while the card the contract was signed on cannot be
  read, an energy, standing charge or green energy line of the months that
  card prices (each month is priced on its own card meanwhile, which is not
  what the contract bills). The same lines are left out for good before the
  first month the entry's tariff card prices, billed on the contract you
  renewed, and where no archive holds the card you signed on.

Lines are matched on the line type Eneco hides in its electricity bills
(the same in every language), else on the French label printed on the
bill; a line neither names is left out rather than guessed. A Repairs card
(`bill_check_off`) is up while any line is off; while the signing card
cannot be read it is neither raised nor taken down, until a check that
reads it. The check runs when Home
Assistant has started, whenever the bill sensor or this entry's card
changes, and once a day, since the months a bill covers settle after it.

## Dashboard cards

The `current_price` sensor already carries the whole price curve in its
`today` and `tomorrow` attributes, so a price graph needs no second
integration (EPEX Spot, Nordpool) alongside this one, and it plots your
own all-in rate rather than the raw wholesale spot.

The built-in history and statistics cards cannot draw it: they only
render the past, while half of this curve is in the future, and the
`today` / `tomorrow` arrays are deliberately kept out of the recorder so
they never bloat the database. Use the
[ApexCharts Card](https://github.com/RomRider/apexcharts-card) (HACS,
frontend) and build the series from the live attributes with
`data_generator`, which bypasses history entirely:

```yaml
type: custom:apexcharts-card
header:
  show: true
  title: Electricity Prices
graph_span: 2d
span:
  start: day
now:
  show: true
  label: Now
update_interval: 1min
yaxis:
  - decimals: 1
series:
  - entity: sensor.YOUR_ENTRY_current_price
    name: All-in price
    type: column
    unit: c€/kWh
    float_precision: 2
    data_generator: |
      const rows = [...(entity.attributes.today || []),
                    ...(entity.attributes.tomorrow || [])];
      return rows.map(r => [new Date(r.start).getTime(), r.all_in * 100]);
```

Replace `sensor.YOUR_ENTRY_current_price` with your own entity id
(Developer Tools → States, search `current_price`). The `* 100`
converts EUR/kWh to c€/kWh; drop it to plot EUR/kWh.

`update_interval` is what keeps the **Now** marker honest. ApexCharts
only redraws when the sensor writes a new state, which here happens at each
slot boundary — once an hour on an hourly contract, every 15 minutes on a
quarter-hourly one — so without it the marker drifts up to a full slot
behind the clock.
It costs nothing because `data_generator` reads the attributes directly
and never queries the database.

Three notes on the `tomorrow` half of the chart:

- On a **dynamic** contract it stays empty until the day-ahead curve
  publishes, around 13:00 CET. The `tomorrow_prices_available` binary
  sensor on the same device says when it has arrived.
- On a **fixed or variable** contract the curve is flat by design, so
  the chart is a row of equal bars, except on a bi-hourly or smart
  (*dynamic*) meter or a time-of-use contract, where the day/night step shows, and under the
  Walloon Tarif Impact distribution mode, where the PIC / MEDIUM / ECO
  bands show as a three-level step on any meter.
- On the last day a monthly card covers it stays empty, on every
  contract still on sale but a dynamic one, until the next month's card is
  out, exactly when `tomorrow_prices_available` is off: the rates it would
  show are not published yet. A dynamic contract's fills once the day-ahead
  curve is out, on the current card's formula until next month's card is
  read.

Each row also carries the `energy`, `network` and `taxes` components, so
stacking them shows where the money actually goes — something a spot
price alone cannot tell you. Set `stacked: true` and give each component
its own series:

```yaml
type: custom:apexcharts-card
header:
  show: true
  title: Electricity Prices
graph_span: 2d
span:
  start: day
stacked: true
now:
  show: true
  label: Now
update_interval: 1min
series:
  - entity: sensor.YOUR_ENTRY_current_price
    name: Energy
    type: column
    unit: c€/kWh
    data_generator: |
      return [...(entity.attributes.today || []),
              ...(entity.attributes.tomorrow || [])]
        .map(r => [new Date(r.start).getTime(), r.energy * 100]);
  - entity: sensor.YOUR_ENTRY_current_price
    name: Network
    type: column
    unit: c€/kWh
    data_generator: |
      return [...(entity.attributes.today || []),
              ...(entity.attributes.tomorrow || [])]
        .map(r => [new Date(r.start).getTime(), r.network * 100]);
  - entity: sensor.YOUR_ENTRY_current_price
    name: Taxes
    type: column
    unit: c€/kWh
    data_generator: |
      return [...(entity.attributes.today || []),
              ...(entity.attributes.tomorrow || [])]
        .map(r => [new Date(r.start).getTime(), r.taxes * 100]);
```

On the injection regime the `injection_price` sensor exposes the same
`today` / `tomorrow` shape, with an `injection` key instead of `all_in`,
so the same card draws the injection curve after swapping the entity and
the field:

```yaml
type: custom:apexcharts-card
header:
  show: true
  title: Injection Price
graph_span: 2d
span:
  start: day
now:
  show: true
  label: Now
update_interval: 1min
yaxis:
  - decimals: 1
series:
  - entity: sensor.YOUR_ENTRY_injection_price
    name: Injection price
    type: column
    unit: c€/kWh
    float_precision: 2
    data_generator: |
      const rows = [...(entity.attributes.today || []),
                    ...(entity.attributes.tomorrow || [])];
      return rows.map(r => [new Date(r.start).getTime(), r.injection * 100]);
```

The bars can dip below zero at low spot, where you pay to inject. The
curve moves during the day on every dynamic contract, both Cociter variable
cards, every Bolt fixed card, a Bolt variable card billed per quarter-hour,
Engie Empower Flextime, and Trevion Groene Energie Vast, or a Bolt variable
card billed on its variable settlement in Flanders or Brussels, on a
bi-hourly or dynamic meter; on a flat, fixed or
monthly-indexed feed-in every bar shows the same credit, the one the sensor
reads. The chart stays empty only on a card that prints no feed-in price.
On the last day a card that stops at month-end covers, tomorrow's bars show
only where the credit is the day-ahead formula on every slot, on the current
card's coefficients; any other credit for next month is not published yet.

## Exclusive-night meter circuit

Belgian households with an electric water heater or night-storage
heater often have a separate exclusive-night meter circuit billed at
the supplier's published `exclusive_night` rate. Configure it as a
**second config entry**:

1. Add a new Belgian Electricity Prices entry alongside your primary
   one.
2. On the meter step, pick **Exclusive-night circuit (separate
   meter)**.
3. On the energy meters step, point **Total consumption (kWh)** at the
   kWh sensor wired to the exclusive-night circuit.

Energy is billed at the supplier's `exclusive_night` rate; distribution
uses the DSO's published exclusive-night rate when the supplier's card
prints it (Aspiravi, Belvus, Bolt, Cociter, DATS 24, Dots Energy, EBEM, Ecofix,
Ecopower, Elegant, Eneco, energie.be, Energy Knights, EnergyVision, Engie, Frank, Luminus, Mega,
OCTA+, the social tariff, Trevion, and TotalEnergies in Wallonia and Brussels), or Fluvius's sheet
does for a card that prints no network table (Wase Wind), falling back to the
DSO's off-peak rate where it does not, and finally to the single day rate
on a card that publishes neither. TotalEnergies' Flemish cards are that
last case: such an entry raises an `exclusive_night_rate_missing` repair
saying the night circuit is being billed at the day distribution rate,
since no figure can be substituted for a column the supplier does not
print. The supplier's own exclusive-night *energy* rate still applies; it
is only the network leg that cannot be resolved. The primary entry keeps
your day-circuit consumption on mono / bi / dynamic, and YTD works normally
on both entries.

The capacity tariff is billed on the primary entry only. Fluvius bills a
household with an exclusive-night meter one monthly peak: not the sum of the
two meters' own peaks, but the highest sum of their quarter-hour peaks in the
same quarter-hour. So the night entry asks for no peak sensor and bills no
`capacity_cost`, and the primary entry's peak source stands for the whole
household: a sensor adding both meters' quarter-hour demand gives the figure
Fluvius bills, while the main meter's own *Maximum demand current month*
leaves out whatever the night circuit drew in that quarter-hour. A household
whose exclusive-night meter is still analog keeps its analog meters until
2028 (Fluvius defers the digital meter for it) and pays the capacity tariff
as one flat amount, the minimum contribution: tick **Analog meter** on both
entries, and the primary one bills that flat charge while the night entry
bills the analog kWh rate and no capacity at all.

## Development

Architecture and internals are documented for contributors under
[`docs/`](./docs/): a module map and end-to-end data flow, the coordinator
refresh lifecycle, the pricing model, the config and options flow, the ENTSO-E
and backfill data sources, the provider framework, and one reference page per
supplier that publishes a card. Start with [`docs/README.md`](./docs/README.md).

```bash
# Under the pinned Home Assistant's own constraints, as CI installs them
ha=$(sed -n 's/^homeassistant==//p' requirements-dev.txt)
pip install -r requirements-dev.txt \
  -c "https://raw.githubusercontent.com/home-assistant/core/$ha/homeassistant/package_constraints.txt"
scripts/install_requirements.sh newest   # the integration's own, as Home Assistant installs them
ruff check .
ruff format --check .
mypy --strict custom_components/be_electricity_prices
mypy custom_components/ tests/ scripts/
python scripts/doc_ref_check.py
pytest tests/ -n auto --dist loadfile
python scripts/live_check.py    # hits real supplier endpoints
python scripts/card_finder.py elegant elegant_flex flanders   # where a card moved to
python scripts/archive_cards.py --out tmp/archive   # stores today's cards there
```

`scripts/gate.sh` runs the lint, type, doc-reference and test checks above at
once (not the live check or the archive walk, so it contacts no supplier),
plus actionlint when
`tmp/actionlint` exists, against a throwaway worktree of HEAD, so commit
first. It refuses to start unless pip, reading `requirements-dev.txt` in a
dry run that looks nothing up, finds nothing to install in `.venv`, and
prints what pip found; a URL or editable line there would still be fetched. When `GATE_REMOTE` names a host that answers over ssh
(it needs a venv at `~/be_gate/.venv`), pytest runs there on the same
snapshot while the rest runs locally: about 6 minutes a run of the suite
with an eight-thread Mac, against 13 on a Raspberry Pi alone. Unset,
everything runs locally. `requirements-dev.txt` pins the harness only: the suite runs on the newest
of the integration's own requirements the manifest allows and again on their
floor, in the gate as in CI, and CI runs it on a current Home Assistant release too.
Pass a test file (`scripts/gate.sh tests/test_ebem.py`) for a quick pass.

Tests run against fixture PDFs and HTML snippets in
[`tests/fixtures/`](./tests/fixtures/) (real supplier cards from June 2025 on,
and social tariff cards back to October 2022, one or more
per card-publishing supplier — the expert custom supplier has no card —
plus tiny HTML snippets under `tests/fixtures/discover/` for
catalog-discovery tests). Refresh a current-month fixture with the
supplier's current PDF to re-run against new data; the dated archive
fixtures are pinned to their month on purpose to guard the archive
parsers, and must not be refreshed.

A daily GitHub Actions workflow
([`.github/workflows/live_check.yml`](./.github/workflows/live_check.yml))
runs three phases against the live supplier endpoints, plus cross-checks
that file their own threads, taking the text of
any card the cards repository already holds from there so only a card that
changed since the morning's archive walk is rendered again:

- **Extractor phase** — every (contract, region) tuple is fetched and
  parsed; each fetch is tried up to three times on a transient network
  error, and the CI workflow runs the whole check up to seven times with
  escalating backoff. Only a check that fails in *every* one of those
  runs opens or updates a GitHub issue titled
  `[live-check] supplier extractor broken …`, so a slow runner timing
  out on a different supplier each time stays quiet, and a supplier that
  stays broken is commented on once a week rather than once a day.
- **Catalog phase** — the `discover()` of every supplier that implements one
  (all but energie.be, the social tariff and the expert custom supplier) is run against its
  public listing page; any product visible at the supplier but missing
  from the registry opens a separate issue
  `[live-check] new supplier products detected …` so a parser regression
  and a catalogue addition stay in distinct threads. A discovery that
  fails, or sees no product at all, files its own issue,
  `[live-check] supplier product discovery failed …`, since it means that
  supplier's new products would go unseen. A registered product the
  listing no longer names files
  `[live-check] a registered product left the supplier listing`, which is
  what a withdrawn product looks like from there.
- **Freshness phase** — for the eight supplier-families that pick a card
  from several advertised ones, the card actually resolved is compared
  against the newest one the supplier advertises. A superseded card still
  downloads and still parses, so without this a stale URL looks identical
  to a healthy run. Suppliers that construct a single URL per contract are
  excluded: there is no candidate set to choose wrongly from, so a bad
  resolution fails loudly on its own.
- **Cross-checks**: a supplier whose fetch blows its latency or size budget
  files `[live-check] supplier drift detected`, and a card whose federal tax
  block, stated VAT rate, Flemish network ceiling or regulated network figure
  disagrees with the other cards of the month compared (the running month
  once most suppliers have published it, the month before until then)
  files its own issue, as does a
  Fluvius tariff sheet the ceiling can no longer be read from, a Fluvius
  area sheet, Brugel's sheet or a CWaPE grid a custom entry takes its network
  from that no longer reads or gives other figures than the cards print, and
  a Fluvius or ORES page whose published day/night or Impact hours stop
  matching the ones the integration bills by. A TotalEnergies card
  whose Dutch edition reads differently from the French one, or stands in for
  a French card that does not read, files one too, and so does a card holding
  a figure more than three times off its contract's card of the month before
  in the archive (`[live-check] a card's figure moved far from its month
  before`), the shape a value read off the wrong row takes.

### The card archive

Most suppliers keep their past cards somewhere the integration can fetch
them from, which is what the year-to-date cost and the signing-cohort
pricing walk (the suppliers listed under `current_year_cost` in
[Sensors](#sensors)). Some do not
(Ecofix, Dots Energy), and some archive only part of their range (Bolt's
variable cards are named by version rather than by month, Frank skips a
month now and then), so a past month on those was billed on today's card.

A second daily workflow
([`.github/workflows/archive_cards.yml`](./.github/workflows/archive_cards.yml),
running [`scripts/archive_cards.py`](./scripts/archive_cards.py)) closes that
gap: it has run every morning since September 2026. It fetches every
registered (supplier, contract, region) card exactly as the integration
would, and commits what it parsed to
[`be_price_cards`](https://github.com/renaudallard/be_price_cards), a
repository shared with the gas and water integrations in which this
integration owns the `electricity/` directory, as
`electricity/cards/<supplier>/<contract>/<region>/<YYYY-MM>.json`, with the
text of every page or document that parse read under
`electricity/texts/<YYYY-MM>/`, so a card can be re-read or checked by hand
later. Every run also mirrors the last 12 months from the supplier archives
into it, for the months it does not hold yet, which fills a newly added
supplier's year with no one asking and keeps those months readable should a
supplier drop its own archive. The archive keeps 36 months, as long as a
fixed contract runs on its signing card, and a manual run can mirror up to
that many.
A withdrawn product whose households are billed on the card they signed is
mirrored further back, to the first card it prices a signing on: DATS 24's
from April 2023, as far back as the 36 months reach (November 2023 in
November 2026), up to its last card of July 2026, so they stay readable once
its own server drops them, for as long as the 36 months keep them. A
product's newest card is never dropped, so a withdrawn product keeps its last
card however long ago it was sold.

**Finding a stored card by hand.** Everything is addressed by the same
three ids the integration uses, which are the directory names under
`electricity/cards/`: the supplier (`totalenergies`, `bolt`, ...), the contract
(`totalenergies_electricite_fixe`, `bolt_fix`, ...) and the region
(`flanders`, `wallonia`, `brussels`). Browse the repository to see them.

1. **The parsed card** is one JSON per month at
   `electricity/cards/<supplier>/<contract>/<region>/<YYYY-MM>.json`, for example
   [`totalenergies/totalenergies_electricite_fixe/wallonia/2026-09.json`](https://github.com/renaudallard/be_price_cards/blob/main/electricity/cards/totalenergies/totalenergies_electricite_fixe/wallonia/2026-09.json).
   It holds the energy, DSO, tax and injection figures exactly as the
   integration stores them, plus `_seen_on` (the day it was captured),
   `_via` (`live` for a card captured while it was current, `archive`
   for one mirrored from the supplier's archive, or replaced by the settled
   copy from that archive once a month-indexed card's month had closed; a
   row settled in place, at Luminus, TotalEnergies, Bolt, Elegant and on the social
   tariff, keeps the one it had), `_worked_out` on a Bolt row settled on
   indices the archive worked out because Bolt's next card prints none (the
   quarter they are of, `Q4 2026`)
   and `_sources`: every
   page or document the parse read, each with its text file under
   `texts/` and, for a PDF, the digest of the file.
2. **The original PDF** is easiest through
   [`coverage.md`](https://github.com/renaudallard/be_price_cards/blob/main/electricity/coverage.md)
   in that repository, which names one sheet per supplier under
   `coverage/`: a row per contract and region, a column per month. Each
   month cell carries two links: `pdf`
   downloads the card from the cards repository's releases (`page` opens
   the text of the page instead, for a card parsed from a page) and
   `json` opens the parsed card above; a month marked `(mirror)` was
   copied from the supplier's own archive. Each release's notes point to
   these sheets, so a file seen on the releases page can be named too:
   search that repository for the file's name. Behind them is `pdfs.json`, which maps a digest to
   `electricity-<YYYY-MM>/<digest>.pdf` in those releases; the digest in a
   JSON's `_sources` is the same key.
3. **The text the parser read** is under `texts/<YYYY-MM>/`, named by the
   digest of the text itself and listed in the JSON's `_sources`, for
   checking a figure against the card without opening the PDF. A workbook
   the parse read, Fluvius's area sheet a Wase Wind card takes its network
   from, is kept there whole in base64: `base64 -d` on the file gives the
   `.xlsx` back. A card is filed under the month its
own label names, which is what a supplier publishing in arrears (Ecopower's
definitive card) or ahead needs. A Bolt card still current after the month it
names is filed under each month it is seen in as well, as its variable card
titled June 2026 was through July, until a card
naming that month comes. A month is rewritten only when the parse
changed, and months more than 36 before the running one are dropped.

The cards themselves are kept as well, as the real thing a parser can be
re-run against later: every PDF the archive has not seen before is uploaded
to an `electricity-<YYYY-MM>` release of that same repository. A release
holds the cards for one month, whatever day each was captured or mirrored
on, each file named by its SHA-256. A card that did not change is uploaded
once, under the first month it was filed for, and a release is kept as long
as a stored month still names one of its cards. Each stored card names
its PDF by that digest under `_sources`, and `electricity/pdfs.json` says
which release holds it. A month of cards runs to tens of MB and more, which is
why they live in releases rather than in the tree. That digest also keeps the daily
run cheap: a card whose bytes have not changed is served the text the
archive already holds instead of being rendered again. And a parser fix
reaches the stored months on its own: when the parser sources change, the
next run replays every stored month from the texts it kept, with the clock
set to the day the card was captured and no supplier contacted, and
rewrites what came out differently; a parser that now needs the card read
another way gets the kept PDF back. A month the replay cannot read again
keeps what an older parser wrote, and the run files
`[archive-cards] the replay could not read rows again`, naming each such
month and why.

The integration reads that archive first for any closed month, one small
JSON per month straight from `raw.githubusercontent.com` against a PDF
download and a parse from the supplier; the supplier's own archive answers
for a month the project's does not hold, or holds a card of another month
for, and until the project's can be read when it did not answer; the current
card stands in when neither has the month, with the federal levies of the month
it stands in for. A
card indexed on its own month at Aspiravi (Eco Plus Flex, energy and
feed-in), Cociter (Variable and Trihoraire), Elegant (Budget Flex, Flex and ComfortFlex,
energy and feed-in, and the feed-in credit of Budget Fix and Zeker & Vast), Eneco
(Flex, and the feed-in credit of every card but Dynamic, up to November 2026), EBEM (the variable
cards, up to November 2026), Engie (the EPEXDAM cards), Mega (the Flex and Impact range) or Trevion
(the monthly contracts) prints last month's index while it runs, and the
supplier settles the month on the card after it (Elegant on the monthly
series it publishes, in place on the card kept for the month, and Eneco from December 2026 on the list of its indices). Ecopower's Groene
Burgerstroom card is published once its month has closed and prints that
month's settled energy and feed-in indices, which only the month lookup
applies, since the live card stands in for the running month. A month the archive caught live on such a card is
therefore read from the supplier once it has closed, and billed on the
archive's copy, re-asked daily, until that card is out; the daily run then
replaces the archive's copy with the settled one. Luminus (MaxxFlex,
SmartFlex, BasicFlex and the monthly feed-in, and ComfyFlex and ComfyFlex+ a
quarter at a time on the index the next quarter's card names) is settled the
same way but in place: its own archive drops the new-customer campaign a live card carries,
so the card kept for the month stays whole and only its indexed rates move
to the index the next card names. TotalEnergies settles in place too, on the
card after the month: the live one while that month runs, and the copy kept
beside it after, so a month the daily run missed still settles. Bolt's variable cards are settled in place
too, a quarter at a time: a closed quarter's months move to the indices the
next quarter's card prints, one per meter register and Impact band. The first cards of
January 2027 print none, so the daily run works the indices of October to
December 2026 out from the published day-ahead prices and load and solar
profiles, once the quarter has closed and your product's January card is out: to
the digit what Bolt printed for July to September 2026, while the feed-in of a
quarter the clock changes in may come out about 0,1 c€/kWh low. With this box
off and no day-ahead source those months stay on the rates their card prints, or
on today's card where none was kept. The feed-in
on the social tariff settles in place as well, Engie's by the month and
Luminus's by the quarter. Ecofix's
Flexy cards print the formula at an earlier month's index, one to three months
back, and no later card names the month's own, so a closed month is billed on
its delivery month's mean with a key or the keyless setting and on the printed
figure without either. The request names the supplier, contract, region and month
and nothing else, and the month lookup only asks for a month the archive can
hold: a closed one, and for a supplier with no archive of its own not before May
2026, the earliest month filed for one (Ecofix's May cards, filed by hand before
the daily captures began). A signing month older than
the 36 kept, which the supplier's own archive does not hold either, bills
each month on that month's own card as an entry with no signing month does,
unless you typed the rate you signed. A signing card an installation has read is kept on disk until an
update changes the stored card format, so this matters when the entry is
new, its signing date changes, or such an update is installed.

The archive also stands in for the running month's card when that cannot be
had. An entry whose card is current keeps pricing on it. One whose card has
ended takes the archive's newest card as soon as that is a later one, whether
the supplier cannot be read or still serves the old card. It then keeps the
archive's, with any correction the archive reads of it, until the supplier
serves one that has not ended. Once the supplier could not be read for two
days, or serves a card that has ended again, the card held also gives way to the
archive's copy of it, where the supplier has put the card up again since or a
newer version of the integration has read it. The last card of a product no longer sold gives way only to a
newer version's reading, once its supplier has taken it down. An entry that
holds no card (a new one, or one whose stored card an update set aside and
which is too old to replay) is priced on the newest card the archive holds,
this month's first and back up to a year, so its sensors keep values, and the
Repairs card about the failed fetch stays up until a fetch succeeds. The card
taken counts as out of date after six days without a fetch, or a week past the
month it is used in.
The same run writes `vat.json`: for each month, the VAT rate the cards agree
on, when at least three suppliers state one rate and none states another. The
integration reads it once a day to price what a card leaves without a rate
(see [The VAT rate](#the-vat-rate)); a month the cards disagree on is left out,
and the last month they agreed on stands.
It also writes `law.json`: for each month from October 2022, the household
and the protected customer's excise the integration bills from the law,
read from Justel as an installation reads it, a dropped connection tried
again. Justel prints only the
wording in force, so a month it no longer gives keeps what was written,
and the integration bills it only for a month the law it read does not
give. Beside it, per year, the Flemish energy fund of a connection nobody
is domiciled at, read from vlaanderen.be like an installation reads it; a
year the page no longer gives keeps what was written, for an entry with
**Domicile** unticked to bill.
And it writes `network.json`: for each month of last year and this one, what
each regulator's sheet gives a custom entry taking its network from it,
every Fluvius area, Brugel's sheet and each Walloon operator's CWaPE grid
with the transport grid (a Walloon month only where both read, the year
before's transport grid standing in until the year's is listed), read as an
installation reads them. A month no longer read keeps what was
written, and such an entry, a withdrawn product past its last card's
year, or a card that may print another network table than its year's (Belvus's of
January to April, as 2026's print Fluvius's 2025 one, Bolt's in Wallonia and Brussels,
OCTA+'s in both regions and Eneco's and EnergyVision's in Wallonia from January 2027
on, and a Wase Wind card stands
on the year before's sheet while Fluvius has not listed its own year's), takes from it what its
own reading of the month's own sheet leaves unset, ahead of an earlier
year's sheet standing in and of the figures typed or printed.
The *Read past cards from the project's archive* box on the meters step,
on by default, switches all four off per entry: the integration then never
contacts GitHub, those months are priced on the current card unless this
version has already read their own, a rate a
card does not state is the last one read while the box was on, or else 6%
for a household and 21% on a professional contract, and a card published as
page images
(Ecofix's) has no prices, since the archive's reading of it is the only one.
The card the entry holds as a month ends is then kept as that month's before the
next one takes its place, for a year while you stay on that contract, or for as
long as it is the card you signed on: a supplier that keeps no past cards, such
as Dots or Bolt for its variable range, serves it no more. One that does keep
them is asked for the month where the card was last read before its last day.
A row
holds what the extractor of that day parsed, and the day after a parser
change every row is re-parsed from the texts the archive kept, so a fix
reaches past months within a day.

It is not a complete record. A stored month carries no PDF bytes of its own,
only the digest of the release file that holds the card; a supplier that
blocks the GitHub runners for a day (Mega has, the live check's timeouts
show) just misses that day's capture; and a card no parser can read
(Ecofix's page images) is read by an OCR engine built for those cards and
stored as an ordinary row, flagged so an entry served one says where the
figures came from. One that even the OCR refuses is kept as a PDF and named
on the coverage sheet with no JSON beside it, and so is a past month's card
a supplier's archive serves that its reader refuses: named under its own
month, and asked for again by every run that mirrors that month while it
has no row. The OCR reads a font only
through the glyphs it has learnt, and no Ecofix card it learnt from sets a
bold 4, 7, 8, 9, Q, X, Y or Z; a card published as page images still embeds
the fonts of the text set over its picture, so each run looks at the cards
it stored and files `[archive-cards] a card embeds glyphs the OCR library
has not learnt` when one carries such a glyph, naming the card to learn it
from. A card the OCR refuses outright files
`[archive-cards] the OCR could not read a card`.

## License

BSD 2-Clause. See [LICENSE](./LICENSE).
