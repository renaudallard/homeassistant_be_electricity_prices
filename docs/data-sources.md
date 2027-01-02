# Data sources: ENTSO-E and backfill

This document covers the out-of-band data sources the integration reads
besides the supplier tariff cards: the ENTSO-E day-ahead spot client
(`api.py`), which supplies the `spot` term that dynamic and spot-indexed
contracts multiply into their formula; the recorder backfill (`backfill.py`),
which writes historical price and cost statistics into Home Assistant's
long-term-statistics store so the Energy dashboard and Statistics card can show
history that predates the entry's first live tick; and the Synergrid solar
production profile (`synergrid.py`, Part 3), for the optional SPP-weighted
custom injection; the CREG home charging rate (`creg_ev.py`, Part 4); and the
federal excise read from the law (`excise_law.py`, Part 5). The first two feed the same `pricing.compute_breakdown` engine
the live coordinator uses, so a backfilled past hour is priced exactly as the
live tick would have priced it at the time.

Related documents:

- [coordinator.md](coordinator.md): the refresh lifecycle that calls the spot
  client every hour and owns the spot caches this document references.
- [pricing-model.md](pricing-model.md): how `compute_breakdown` consumes the
  `spot` value and the injection rate.
- [provider-framework.md](provider-framework.md): `SupplierSnapshot`,
  `DynamicRates`, and `fetch_for_month` (the per-month archive path backfill
  reuses).
- [entities.md](entities.md): the price and cost sensors whose entity ids become
  the statistic ids backfill writes to, and the `backfill_statistics` service.
- [architecture.md](architecture.md): where these two modules sit in the module
  map.

## Part 1: the ENTSO-E day-ahead client (`api.py`)

### Why it exists

Dynamic contracts price energy as `factor * spot + base` against the ENTSO-E
Belgian day-ahead (SDAC) spot curve, and a handful of static contracts index
only their injection credit to the same curve (see the spot-indexed injection
invariant in [pricing-model.md](pricing-model.md)). `api.py` is the single
place that turns the ENTSO-E REST endpoint into a `dict[datetime, float]` of
slot-start (UTC) to EUR/kWh. It holds no caching, no scheduling, and no
knowledge of contracts: the coordinator owns all of that and calls this client.

### Endpoint, domain, and auth

| Constant | Value | Source |
| --- | --- | --- |
| `ENTSOE_BASE_URL` | `https://web-api.tp.entsoe.eu/api` | `const.py` |
| `ENTSOE_BE_DOMAIN` | `10YBE----------2` (BE bidding zone EIC) | `const.py` |

The client is constructed with the user's ENTSO-E API key and Home Assistant's
shared `aiohttp` session (`api.py`). The key is passed on every request as
the `securityToken` query parameter (`api.py`). There is no separate login
step; ENTSO-E authenticates per request.

### The query it builds

`fetch_day_ahead(period_start, period_end, *, quarter_hourly=False)` builds a
GET against `ENTSOE_BASE_URL` with these parameters (`api.py`):

```
documentType = A44          # day-ahead prices publication
in_Domain    = 10YBE----------2
out_Domain   = 10YBE----------2   # in == out for a price document
contract_MarketAgreement.type = A01   # the day-ahead auction, not intraday (A07)
periodStart  = YYYYMMDDhhmm  (UTC)
periodEnd    = YYYYMMDDhhmm  (UTC)
securityToken = <api key>
```

`_fmt` (`api.py`) converts the caller's datetimes to UTC and formats them as
`%Y%m%d%H%M`, the compact stamp ENTSO-E expects. The request carries a 30-second
total timeout (`api.py`). It goes through `checked_request` (`providers/_pdf.py`),
like the energy-charts and SMARD requests: a redirect is followed only to an https
address on a public host, checked before it is asked.

### Response handling and error modes

```
resp.status == 401          -> EntsoeAuthError("ENTSO-E rejected the API key")
resp.status >= 400          -> EntsoeError("HTTP <status>")
aiohttp.ClientResponseError -> EntsoeError("<class> <status>")
aiohttp.ClientError         -> EntsoeError(str(err))  (redacted)
TimeoutError                -> EntsoeError(str(err))  (redacted)
```

The body of an error answer, and the start of an energy-charts or SMARD answer
that is not JSON, go to the debug log only (`_answered`, `api.py`). That text is
whatever the server chose to send, and the message reaches `last_error`, the
Repairs card and diagnostics.

These messages do not name ENTSO-E, and neither does a "No matching data"
acknowledgement's `EntsoeError("no data (<reason>)")`: whoever shows one
does. `fetch_day_ahead_or_fallback` raises `ENTSO-E: <message>; fallback:
<each keyless failure>`, the backfill logs its own `ENTSO-E: %s`, and the
coordinator puts the message on `last_error` as it is. A label at each of the
three layers read `ENTSO-E: ENTSO-E: ENTSO-E HTTP 503` on the sensor.

Two exception types are defined (`api.py`):

- `EntsoeAuthError`: the key was rejected or exhausted. The coordinator raises
  the "rotate your token" Repairs card on this.
- `EntsoeError`: any transport or parsing failure. The coordinator keeps serving
  cached spots on this rather than tearing the tick down, from the persisted
  curve too, so an outage spanning a restart is survivable. It tears the tick
  down only when no cache on hand still covers today.

### The keyless fallback

`fetch_day_ahead_or_fallback` (`api.py`) tries ENTSO-E first. The local days
it did not answer, all of them on an `EntsoeError` or the ones a successful
answer left empty, go to `fill_missing_days` (`api.py`), which asks
`EnergyChartsClient` and then `SmardClient` (`api.py`), each for the days still
empty and kept for those days alone. It returns the prices *and* every source
that supplied them, each named once and in the order they are asked whichever
day it served, joined by `+`, which reaches the `current_price` sensor as
`spot_source`: `entsoe`, `energy-charts`, `smard`, `entsoe+energy-charts`,
`entsoe+smard` or `energy-charts+smard`.

Every source is read in EUR/MWh. energy-charts names its unit (`"unit": "EUR /
MWh"`), and an answer naming another is refused (`_parse_energy_charts`), so the
days go on to SMARD: a price read on the wrong scale passes every bound and
bills every spot leg at a tenth or a thousandth of itself. An answer naming
none is read as before. SMARD's files name no unit and ENTSO-E's unit tags are
not read; the live check holds the keyless prices' scale against the index the
cards print (`docs/ci-and-testing.md`).

### One keyless curve per installation

energy-charts and SMARD are free services every installation shares as its
backup, and every entry asks for the same Belgian curve, so `fill_missing_days`
(`api.py`) asks them once per installation rather than once per entry:

- **Recent days are held.** `_shared_days` keeps yesterday onwards, on the
  auction's own grid (every keyless request asks for quarter-hours) with the
  source that answered. A caller billing hours reads them through `_on_grid`,
  which sums each hour's slots in time order and divides, the arithmetic the
  parsers apply to an hourly request, so the floats are the same. Only a day
  holding every hour of its own length (`_local_day_hours`: 23 on the
  spring-forward day, 25 on the fall-back Sunday) is shared: one still filling
  in, or cut by a request that did not start at local midnight, would be served
  short to every entry. Older days, a backfill's year, are not held; each entry
  asks for them once and keeps them itself.
- **A miss is remembered for 20 minutes.** `_missed_days` records a recent day a
  source had nothing for, or failed on where the day is tomorrow, and that source is not asked for it
  again for `_MISS_TTL`: tomorrow before the auction no longer costs one request
  per entry per tick.
- **Requests in flight are shared.** `_inflight` lets entries refreshing at once,
  all of them at startup, await one request instead of each spending
  energy-charts' two a minute. It is shielded, so one caller giving up does not
  cancel it for the others.

ENTSO-E is not shared: an entry with a key asks it itself every time, which is
what notices a revoked key and raises its Repairs card.

### The keyless setting

An entry with no key can opt in to `keyless_spots` (`CONF_KEYLESS_SPOTS`,
`const.py`). `fetch_day_ahead_or_fallback` is then called with no key: ENTSO-E
is not asked, the keyless sources answer the whole window, and a failure reads
`day-ahead: <each cause>`. The historical walk (`_walk_historical_spots`,
`coordinator_spots.py`) skips its ENTSO-E week chunks and hands every missing
range to `_fill_spots_from_fallback` at once, one request per grid, which is
what energy-charts' two requests a minute allows.

The key was also the test for "can this entry be priced on the day-ahead at
all": a month-indexed card, a variable signing cohort, the earlier contracts of
a switch and the compare pages each bill the card's printed figure without one,
and a frozen feed-in leg the signed formula at the index that figure is printed
at. All of them ask `spots_available` (`spot_stats.py`)
instead, a key or the setting, so an entry on the setting is priced exactly as
one with a key. The setting is a household fact like the key
(`_HOUSEHOLD_BLANKS`, `contract_periods.py`), so an earlier contract inherits
it. Off by default: an entry with neither keeps the printed figures, and every
"no ENTSO-E key" fallback described in the provider notes means an entry with
neither.

`last_error` is cleared on the next good spot fetch only when it starts with
one of `SPOT_ERROR_PREFIXES` (`api.py`), `ENTSO-E:` or `day-ahead:`. Matching
the text rather than keeping a flag is deliberate: a card fetch's error can
overwrite a spot error, and a flag set by the spot fetch would then clear it.

A successful answer leaves days empty when ENTSO-E publishes late: from 11:00
the live fetch asks for today and tomorrow, and ENTSO-E answers with today
alone until it publishes. A source that fails or comes back empty
(energy-charts answers `no content available` before the auction is out, SMARD
serves the slot as `null`) adds nothing, without an error, and the next tick
asks again. A day held only in part is not filled. Once tomorrow is held, the
live cache stops refetching for the day, and until then a source that had
nothing for it is not asked again for 20 minutes (`_MISS_TTL`), so the fill
costs one energy-charts request per installation every 20 minutes, plus two
SMARD requests while energy-charts has nothing either, only until a source
publishes.

**SMARD** is the Bundesnetzagentur's portal and the source energy-charts
republishes the BE series from, so the two answer with the same prices while
being separate services. Filter 4996 under `chart_data/4996/DE` is the Belgian
day-ahead although the path names DE. Its quarter-hour index lists one file
per week, from Monday at local midnight, and each holds `[ms, EUR/MWh]` pairs
with `null` for a slot not published yet; a window costs the index plus the
week files it touches, so two requests live and about 44 for a year. Before
the 15-minute MTU (2025-10-01) the quarter-hour file repeats the hour's price
four times, so `_bucket_slots` keeps slots before `SMARD_QUARTERS_FROM`
(`const.py`) hourly whatever the grid asked for, as energy-charts publishes
them. Measured before adoption on 2026-10-21: identical to energy-charts on
every slot of four windows, hourly and quarter-hourly, including the MTU
change and the 25-hour fall-back day. No rate limit is announced or has been
seen, so a 429 is an ordinary failure rather than a cooldown.

Five properties are load-bearing:

- **`EntsoeAuthError` is deliberately not caught.** A rejected or exhausted
  token has to keep raising its Repairs card; answering from a keyless source
  instead is how an entry runs for months on a credential nobody renews.
- **The config flow's key check does not use it** (`flow_schemas.py` calls
  `EntsoeClient` directly). That check exists to tell an invalid key from an
  unreachable server, and a fallback answering for it would let a user finalise
  an entry whose key never worked. A test asserts on the source of that
  function to keep it that way.
- **One series, so no blending hazard.** ENTSO-E publishes BE as a PT60M *and*
  a PT15M series for the same period and the parser must not mix them;
  energy-charts and SMARD return one series each, so an hour is simply the mean
  of the slots inside it. Both go through the same `_bucket_slots` (`api.py`).
- **It rejects the same non-finite points the XML parser does.** `json.loads`
  accepts the `NaN` / `Infinity` / `-Infinity` literals by default and overflows
  a long numeric literal such as `1e400` to `inf`, so without a finiteness
  test (`finite_number`) a malformed response reaches the spot cache as a
  real-looking number. An integer literal of 309 digits or more it reads as an
  int no float holds, on which `float()` raised OverflowError out of the
  fallback and the tick: it is skipped the same way.
  Since the two sources are interchangeable to every caller, the value then
  spreads exactly as `parse_day_ahead_xml` warns: through `factor*spot + base`,
  through `_mean_of_month` into a spot-monthly contract's whole flat rate, and
  through the backfill into recorder statistics, which outlive the response.
  `_spot_is_sane` does not catch it, since that runs only when the cache is
  restored from disk. Skipped rather than raised, matching the rule for a
  `null` gap: one unusable point costs its own slot, not the whole window.
  The same rule covers a finite instant the platform cannot represent (`1e18`
  seconds, a negative year), which `fromtimestamp` refuses with an `OSError` or
  `ValueError` that no caller of the fallback catches.
- **The historical walk does not use it per chunk.** `/price` is rate-limited
  to **two requests per minute per client IP** (token bucket, burst 2). The
  walk chunks by week because ENTSO-E wants it that way, and routing every
  chunk through `fetch_day_ahead_or_fallback` therefore asked the fallback 35
  times for a year-to-date backfill: two chunks answered and the rest came back
  HTTP 429 the moment ENTSO-E went down. `_ensure_historical_spots` instead
  drives `EntsoeClient` directly, collects the chunks it could not answer, and
  makes ONE fallback request spanning them
  (`coordinator_spots.py:_fill_spots_from_fallback`) -- the endpoint takes
  plain dates with no length cap, so a full year is 0,4 MB in a single call.
  The response is filtered back to the days that actually failed, so hours
  ENTSO-E did serve keep the source of record rather than being overwritten
  with a second source's view of the same auction. The live single-window
  fetch still goes through `fetch_day_ahead_or_fallback`, where per-call
  fallback is exactly right.

**The rate limit is honoured, not assumed.** A 429 carries `Retry-After` (an
integer count of seconds; measured `retry-after: 29`), and the endpoint asks
clients to obey the header rather than assume a fixed rate, because the limit
is tuned down under load. `_retry_after` (`api.py`) reads it, defaulting to
60 s for anything unusable (absent, an HTTP-date, a negative) rather than to
zero, and capping at 15 minutes so a hostile or mistaken value cannot park the
source for the year. The count is capped before it becomes a `timedelta`: one
of more than 999999999 days raised a bare `OverflowError` out of the 429, past
the fallback's `EntsoeError` catch. Until the cooldown expires
`fetch_day_ahead` refuses without sending a request: a request inside the
window cannot succeed, and it is itself what the server counts. The cooldown
is MODULE state (`api.py`), because the limit is per client IP: every config
entry on the host, and the compare page, share one bucket, so an
instance-level cooldown would have the second entry walk into the 429 the
first one just earned.

The endpoint takes plain dates on the Brussels day, inclusive at both ends, so
the client resolves the Brussels days the UTC window spans (`BELGIAN_TIME`,
`const.py`, whatever zone Home Assistant is set to) and trims the
response back afterwards. A range it holds no data for answers **200 with a
plain-text body** (`end must be >= start`), not JSON, which the parser rejects
as `EntsoeError` rather than letting a decode error escape. So are a body
nested deeper than the decoder's stack, on which `json.loads` raises
RecursionError, and an integer of more than 4300 digits, a ValueError of its
own, at energy-charts and at SMARD alike: neither is a `JSONDecodeError`, and
either escaped the fallback before SMARD was asked. Gaps arrive as
`null` and are skipped, leaving the slot absent -- which every caller already
reads as "no data" -- rather than coerced to a free hour.

Measured before adoption: identical to Nord Pool (the NEMO that ran the
auction) on all 96 daily slots across four days including days with 7 and 25
negative slots; 100 slots on the DST fall-back day and 92 on spring-forward;
a full month in one request with zero nulls; history back to 2023, which is
what lets it serve the year-to-date backfill as well as the live curve.

Two subtleties are load-bearing:

- `TimeoutError` is caught explicitly alongside `aiohttp.ClientError`
  (`api.py`). On Python 3.11+ the `aiohttp.ClientTimeout` fires
  `asyncio.TimeoutError`, which is no longer an `aiohttp.ClientError`; without
  the second alternative a slow ENTSO-E response would bubble a bare
  `TimeoutError` through the config wizard and the coordinator's error
  categorisation.
- Credential redaction. `aiohttp` client errors stringify with the full request
  URL, which carries `securityToken=<api_key>`, and that message reaches
  user-visible surfaces (the `current_price` `last_error` attribute, the
  `snapshot_stale` Repairs card, the HA log). `_redact` (`api.py`) replaces
  the literal key and applies `_TOKEN_RE` (`api.py`) to scrub the token from
  any URL text before the error is raised.

### Why `defusedxml`

XML parsing goes through `defusedxml.ElementTree` rather than the stdlib
`xml.etree`, in BOTH `api.py` (`api.py`) and `synergrid.py`, which parses the
remote workbooks, the load profile's XML sheet included (`_sheet_cells`).
`defusedxml>=0.7` is declared in `manifest.json` requirements.

Be precise about what this buys, because it is easy to overstate: the stdlib
parser already refuses an EXTERNAL entity, raising `ParseError` rather than
fetching the URL, so the classic XXE file-read is not the exposure. What the
stdlib DOES do is expand nested INTERNAL entities, which is a memory DoS on a
document we do not control. `defusedxml` refuses the DTD outright.
`test_workbook_xml_entity_expansion_is_refused` pins that distinction: on the
stdlib parser the payload expands and parsing continues, so a test written
against an external entity would have passed either way and proved nothing.
`defusedxml` rejects hostile constructs with `DefusedXmlException`, which is not
a `ParseError` subclass, so `parse_day_ahead_xml` catches it separately and wraps
it as `EntsoeError` (`api.py`) so a hostile payload surfaces as a categorised
error instead of an unhandled exception out of the coordinator tick.

### The SPP download never touches the loop

`synergrid._download` streams a ~52 MB workbook to a temp file. Every filesystem
call on that path goes through `asyncio.to_thread`: creating the temp file,
writing, closing (which flushes) and unlinking. Chunks accumulate into a 4 MB
buffer first, so the offload happens roughly a dozen times rather than once per
64 KB network read.

This matters on the SD-card installs Home Assistant is commonly deployed to: once
the kernel starts throttling dirty pages a write can block long enough for HA to
log a blocking-call warning and for every other integration's callbacks to stall
behind it.

### Parsing is offloaded to a thread

After the HTTP body is read, parsing runs under `asyncio.to_thread`
(`api.py`). The A44 document is small today (roughly 100 KB hourly, larger
under PT15M), but offloading guarantees XML parsing can never stall HA's event
loop during a coordinator tick.

### The Acknowledgement trap (HTTP 200 with no data)

An `Acknowledgement_MarketDocument` carries no `TimeSeries`, and returning `{}`
for it would silently blank the dynamic price table. A rejected token is not
answered that way: ENTSO-E returns HTTP 401 (with an acknowledgement reading
`999 Authentication failed.`, measured in October 2026), which
`fetch_day_ahead` raises as `EntsoeAuthError` before parsing. A 200
acknowledgement reading `No matching data found` is ENTSO-E holding nothing
for the window, a late publication for instance. `parse_day_ahead_xml`
(`api.py`) raises it as a plain `EntsoeError`, so the live fetch falls back to
energy-charts, SMARD and then the cached curve as on any outage, the historical
walk asks the keyless sources for the window, and the config flow's key check
reports `cannot_connect`. Any other
acknowledgement still raises `EntsoeAuthError`, whose Repairs card asks for a
new key: a quota answer has not been seen, and a key problem must not be
papered over. The reason is read from the document's `Reason` block by
`_ack_reason` (`api.py`).

### Resolution handling: PT60M vs PT15M and aggregation

ENTSO-E publishes the Belgian curve at 15-minute granularity since the SDAC
15-minute MTU go-live (2025-10-01; see the note at `const.py`). The parser
handles three resolutions via `_resolution_to_timedelta` (`api.py`):

| Token | Step |
| --- | --- |
| `PT60M` | 1 hour |
| `PT15M` | 15 minutes |
| `PT30M` | 30 minutes |

Any other resolution (for example PT5M) is skipped for that `TimeSeries`
rather than aborting the whole document, because other series in the same
publication may still be usable (`api.py`).

A `TimeSeries` whose `contract_MarketAgreement.type` is present and not `A01`
is skipped as well: an intraday auction's series has the day-ahead's resolution,
and the averaging below would blend the two. The request already asks for `A01`
only; an unpinned A44 answers with every contract a zone publishes.

Points are accumulated into `(sum, count)` buckets keyed first by the resolution
step in seconds, then by slot key (`api.py`). Bucketing per resolution is
critical: in 15-minute day-ahead zones ENTSO-E returns both a PT60M and a PT15M
series for the same delivery period, and blending "1 hourly point + 4 quarter
points" into one unweighted mean would mis-price every hour (`api.py`).
Within a single resolution, duplicate points still average, which is the correct
handling of a corrected re-publication.

The slot key depends on the caller's `quarter_hourly` flag (`api.py`):

- `quarter_hourly=False` (default): each point is folded into its UTC
  hour-start (`replace(minute=0, second=0, microsecond=0)`). Sub-hourly points
  in the same hour are averaged. Most consumers (YTD billing, hourly-billed
  suppliers) assume hourly keys.
- `quarter_hourly=True`: each point is keyed by its own native start instant.
  Used for suppliers that bill per quarter-hour (Engie Dynamic). A PT60M source
  still yields hourly keys either way.

Final assembly prefers the native resolution for the requested grid
(`api.py`): in hourly mode it iterates resolutions largest-step-first and
uses `dict.setdefault`, so the hourly product wins and a finer series only fills
keys the hourly one does not cover; in quarter mode it iterates smallest-step
first. Overlapping series therefore never blend into one key.

### Carry-forward fill

IEC 62325-451-3 / A44 lets a publication omit any `Point` whose price is
unchanged from the previous position ("carry forward"). The parser collects only
the explicit points first, then forward-fills across the whole interval
(`api.py`) so the caller never sees a gap it would interpolate
as a stale neighbour hour. Fill is forward-only: if position 1 itself is missing,
every position before the first explicit point contributes nothing, and the
affected hours simply do not appear in the output dict. Downstream code treats a
missing key as "no data for that hour" (`current_price` falls back to the
nearest hour; sensors go unknown), which is the correct degradation when the
upstream document is genuinely unspecified for the slot.

Three things bound what a document can make the parser do, because both the
point count and the prices come from the document itself:

- **Every `Period` is read.** `findall`, not `find`: a `TimeSeries` that splits
  its window into consecutive `Period` blocks used to lose every slot after the
  first one.
- **The span is capped** at 31 days' worth of slots for the resolution
  (`_MAX_PERIOD_SLOTS`). The `timeInterval` end drives the forward-fill loop, so
  an out-of-range end allocated without limit: a 100-year PT15M interval
  produced 3.5 million slots and about a gigabyte of RSS, an OOM on typical
  hardware. A day-ahead publication covers a day or two.

  The cap has to bound the **loop**, not just the interval. It first applied
  only to the count inferred from `timeInterval`, while the loop ran to
  `max(inferred, max(explicit))` — so a single `<Point>` with an out-of-range
  `<position>` walked straight past it. Measured on an otherwise ordinary
  document carrying one `<position>3000000</position>`: 3 000 000 slots,
  870 MB of peak memory and 163 s of CPU, versus 744 slots, 0,21 MB and 0,04 s
  once the total itself is clamped. Whatever the document claims, one parse
  must cost a bounded amount of work.
- **Non-finite prices are rejected.** `float()` accepts `NaN`, `Infinity` and
  `-Infinity`, and overflows a long literal such as `1e400` to `inf`, so a
  malformed price entered the spot cache looking real. It then spreads:
  `factor*spot + base` is `nan`, the month mean propagates it so a spot-monthly
  contract's flat rate goes `nan`, and the backfill writes it into recorder
  statistics where it outlives the document. `1e400` is the case to care about:
  a plausible upstream typo rather than a hostile literal.
- **A period the calendar cannot carry is an `EntsoeError`.** A year-9999
  `timeInterval` passes the timestamp check and overflowed the date arithmetic
  of the forward-fill loop on the second position, as a bare `OverflowError`
  the coordinator's `EntsoeError` handler never saw, so the tick took the
  generic failure path and the entry went unavailable instead of serving its
  cached curve. So did a period in the calendar's first or last year one step
  later, in the local-day arithmetic every caller does on the curve:
  `9999-12-31T23:00Z` is already 10000-01-01 in Brussels, and the fallback's
  split of the answer by local day raised it. The period is checked once,
  before the loop.

The interval length is inferred from `timeInterval` end minus start, rounded up
so a window that is not an exact multiple of the resolution keeps its trailing
sub-hour slot, with the explicit positions used as a floor (`api.py`).

### Timezone handling

`_parse_iso_utc` (`api.py`) parses each `timeInterval` boundary with
`datetime.fromisoformat` (after normalising a trailing `Z`). A44 timestamps are
UTC by spec, but if a document ever omits the zone, a naive value is treated as
UTC rather than the HA host's local time (`api.py`). Everything in this
module works in UTC; the coordinator and the backfill convert to Home Assistant's
own local time (and its DST-aware day boundaries), never here, and a zone that does
not keep Belgian time raises `time_zone_not_belgian`. A malformed
timestamp is wrapped as `EntsoeError` (`api.py`) so the coordinator keeps
serving cached spots instead of the `ValueError` escaping uncategorised, and so
is one `fromisoformat` reads but whose conversion to UTC leaves the calendar
(`0001-01-01T00:30+01:00`), which raised a bare `OverflowError`.

### Unit conversion and return shape

ENTSO-E publishes prices in EUR/MWh. The parser divides each `price.amount` by
1000 to get EUR/kWh at the point where it is read (`api.py`). The return
shape is:

```python
fetch_day_ahead(...) -> dict[datetime, float]
    # key:   slot-start, timezone-aware UTC
    #        (top-of-hour by default; native 15-min instant if quarter_hourly)
    # value: EUR/kWh (already converted from the source EUR/MWh)
```

A malformed `price.amount` or `position` raises `EntsoeError`
("malformed point in document", `api.py`).

### How the coordinator drives this client (caching and dedup)

`api.py` itself is stateless. All caching lives in the coordinator, which
constructs a fresh `EntsoeClient` per call (`api.py`,
`coordinator_spots.py`). Two paths use it:

- Live curve, `_fetch_spot_prices` (`coordinator_spots.py`). Windows the request
  on the local (Europe/Brussels) day so a 00:00 to 02:00 local query does not
  drop yesterday's UTC tail; anchors both endpoints on local midnight converted
  to UTC so the fetched window matches the actual local-day hour count, which
  matters on the DST fall-back Sunday (25 local hours). It requests tomorrow only
  once `now_local.hour >= 11` (ENTSO-E publishes the day-ahead curve around 12 to
  13 CET). Results are cached in `_spot_cache` keyed by `_spot_cache_day`, with a
  separate `_spot_cache_includes_tomorrow` flag set from what the response
  actually carries, not what was requested, so a pre-publication tick that came
  back with today only will retry tomorrow on the next hourly tick
  (`coordinator_spots.py`). An answer is merged into what the cache holds for
  the requested days, winning for the hours it covers, so a fallback that
  answers for six hours does not empty the rest of a day already cached; a
  cache on the other grid (hourly against quarter-hour) is dropped instead. `quarter_hourly` is derived from
  the energy leg the tick prices on (`_billing_snapshot`, `coordinator_spots.py`):
  the cohort-spliced one once a tick has built it, since a cohort can put a
  quarter-hourly leg on a card of another kind, and the loaded snapshot's before. A
  cached curve on the other grid from that leg is fetched again rather than served. The curve is
  persisted under the `spot_cache` payload key and restored with
  `_spot_cache_day` left `None`, so the first tick still fetches and merges its
  answer over it as above, and slots that no longer cover today or tomorrow are
  dropped on load. `_fallback_spots` serves it whole when a fetch fails.
- Historical backfill, `_ensure_historical_spots` (`coordinator_spots.py`).
  Ensures `self._historical_spots` covers every hour of the local days in a range,
  fetching only the missing spans. It considers a day "present" when at least 20
  of its 24 hours are cached (`coordinator_spots.py`), tolerating both the
  carry-forward gaps ENTSO-E occasionally leaves and the 23/25-hour DST seam days
  without re-fetching every tick. Missing spans are fetched in week-sized chunks
  (`coordinator_spots.py`). A negative cache, `_spot_day_retry_at` with a TTL, marks
  stable past days that stay short after a fetch so subsequent ticks skip them
  (`coordinator_spots.py`); today and yesterday are always re-fetched. An
  `EntsoeAuthError` marks its chunk's stable past days the same way, so a
  revoked key or an exhausted quota
  backs off instead of re-pulling the year every tick. A window NEITHER source
  could serve -- ENTSO-E 5xx or holding nothing for it, with the keyless fallback down or rate-limited --
  is held too, but on the shorter `_SPOT_OUTAGE_TTL` of 3 hours: the data
  exists and the servers come back, so holding it for half a day would leave
  the year-to-date missing an energy term long after the outage cleared.

`_historical_spots` is persisted to HA storage (`STORAGE_VERSION = 2`,
`const.py`) and reloaded on restart (`coordinator_persist.py`). The reload is
gated on a "tuple" match (supplier / contract / region): spots collected while
the entry was dynamic are dropped after an options-flow swap to a static supplier
rather than being re-saved indefinitely (`coordinator_persist.py`). Persisted keys
are ISO strings; a naive one is treated as UTC on load (`coordinator_persist.py`).
It is fetched from the first day of the year-to-date window's quarter
(`quarter_start`, `spot_stats.py`), though no hour before the window is billed:
a month index reads the whole month and a quarter's (Luminus ComfyFlex, a Bolt
variable card on its quarter path) the whole quarter the window opens in, whether it is the entry's own or that of a card the comparison pages
price on this cache. It is kept for a trailing year (`_prune_historical_spots`,
`coordinator_spots.py`), not cut at 1 January: the projection and the compare
page credit a static card's per-slot feed-in on the past year's closed days,
and the walks read each hour or month by its own key, so December kept beside
January bills nothing extra.

## Part 2: recorder backfill (`backfill.py`)

### Why it exists

A freshly configured entry only starts writing statistics from its first live
coordinator tick, so the Energy dashboard and Statistics graph card would show no
price history before that moment. `backfill.py` reconstructs the missing history:
for each past hour it looks up the tariff card that applied to that month, prices
the hour with `compute_breakdown` exactly as the live tick would have, and pushes
the result into the recorder's long-term statistics store. It reads the same
sources as the live coordinator: per-month tariff cards via `_snapshot_for_month`
and ENTSO-E historical spots via the coordinator's persistent cache
(`backfill.py`).

### Two entry points

| Function | Trigger | Behaviour |
| --- | --- | --- |
| `backfill_range` (`backfill.py`) | `backfill_statistics` service | Always runs over the requested range; `clear=True` first deletes the whole of each price series it can price every hour of the range for. |
| `backfill_if_missing` (`backfill.py`) | fire-and-forget task from `async_setup_entry` | Probes the recorder at the Jan 1 anchor, on the first sensor it writes that the recorder compiles (`current_price`, else the next price sensor, else the cost), and on the running cost as well when the recorder compiles it and no retry is pending, and runs only when one of them holds nothing; when a card read failed, again an hour later and then less often until those days are written, carrying on at the next setup when Home Assistant stopped during a wait (`_backfill_retry_from`, kept in the coordinator's store). A probe the recorder did not answer is asked again on the same waits, never taken for no statistics, and a running cost whose meter or chain reads failed (`noting_failed_reads`), or whose sensor has no live row yet to join, is not imported and retried the same way. |

There is no backfill button. Backfill is reached either automatically
at setup or through the `backfill_statistics` service, wired in `__init__.py`
(service handler `_async_backfill_service` at `services.py`, automatic
scheduling at `__init__.py`). The service handler validates that a snapshot
is loaded and raises a localized `ServiceValidationError` otherwise, matching the
window services (`__init__.py`).

`backfill_if_missing` tolerates entry removal mid-flight: because it runs as a
background task the user can delete the entry between scheduling and execution,
so it bails when `async_get_entry` returns `None` or `runtime_data` is no longer
a coordinator (`backfill.py`).

### Statistic ids and the two statistic shapes

The statistic id is the sensor's entity id, resolved from the entity registry by
unique id `f"{entry_id}_{key}"` via `_stat_id` (`backfill_window.py`). When the
entity is not registered yet (the auto path can fire before platform setup
completes), the sensor is skipped silently and reported with a 0 count rather
than fabricating a slug that would diverge from a user-renamed entity.

Two families of statistics are written:

| Sensor keys | Kind | Metadata | Row fields | Unit |
| --- | --- | --- | --- | --- |
| `current_price`, `energy_component`, `network_component`, `taxes_component`, and `injection_price` (injection regime only) | `mean` | `mean_type=ARITHMETIC`, `has_sum=False` | `StatisticData(start, mean, min, max)` | `EUR/kWh` |
| `current_year_cost` | `sum` | `mean_type=NONE`, `has_sum=True` | `StatisticData(start, state, sum)` | `EUR` |

These are `async_import_statistics` external statistics (`source="recorder"`),
not internal long-term statistics derived from a live sensor state. The key list
(`_PRICE_SENSOR_KEYS`, `backfill.py`) is maintained by hand in lockstep with
`sensor.py`, deliberately, because the backfilled values come straight out of
`compute_breakdown`, not from the live entities, so coupling this module to the
entity-construction tuples would buy nothing.

The `min`/`max` on the price rows are set equal to the `mean`: each backfilled
hour carries a single computed price, so the arithmetic mean statistic has no
intra-hour spread to record.

### Reconstructing past consumption from the recorder

Only the price (`mean`) sensors are pure functions of the tariff and spot. The
`current_year_cost` sensor also needs how many kWh the household consumed and
injected each past hour. `_backfill_cost_sensor` (`backfill_cost.py`) recovers
that from the recorder: it reads both sides through `_metered_sides`
(`meter_hourly.py`), the reader the live hourly walk bills from, as per-UTC-hour
kWh. The register pairs, a totals sensor standing in for a broken pair, the
hours a silent side leaves out of both and the spread of a meter read once a
day therefore apply to the backfilled hours as they do to the live ones, and a
wiring that cannot be billed accrues the fees alone. The recorder helpers treat their date
arguments as local-day boundaries, so the code passes the local dates of the
first and last UTC hour, keeping the query window aligned with the backfill's
`_hour_iter` grid (`backfill_window.py`).

### Billing each past hour at its historical rate

Both backfill passes cache one `SupplierSnapshot` per month via
`_month_snapshot_cache` (`cohort.py`, called at `backfill.py`), so a 365-day window
touches at most 12 archive fetches. `_snapshot_for_month` asks the
repository's own card archive first for a closed month (`_archived_card_from_github`, the
`be_price_cards` tree that `.github/workflows/archive_cards.yml` writes daily and mirrors the supplier
archives into), then the extractor's `fetch_for_month` archive for a month the project's does not
hold or holds only as the estimate a month-indexed card printed while it ran (see
[provider-framework.md](provider-framework.md)), and falls back to the current live snapshot only
when neither holds the month, with the federal levies that month owes (`_proxy_for_month`), and
for a withdrawn product the network of that month's year (`past_last_card`).
Only a 404 or a 410 is a month the archive does not hold. Any other failure, and an answer that
is no row (empty, cut short, a proxy's or a login page), is a failed read: the month is asked for
again on the next tick past `_MONTHLY_FAILURE_TTL`, and the first such answer is logged as a
warning (`_no_row`, `snapshot_months.py`), but for a login page it was redirected to, which is a debug
line like an error status. The walk back for a card to stand in
(`newest_archived_card`, `snapshot_stand_ins.py`) goes on past such an answer to the month before
and ends only where the archive does not answer, which leaves open what that month holds.
A live row whose card names another month than the one asked counts as a row the archive does
not hold (`names_other_month`, `providers/_validity.py`): the archive files a live card under
the month its title names, so such a row was written over, as the replay of 3 November 2026
did to four October rows with November's cards (issue #156). A row mirrored from a supplier's
archive is not held to it, since Ecopower's dynamic card stays in force across months, nor
is a card with no end date naming an earlier month (`names_earlier_month`), which the archive
files under each month a Bolt card was seen in force in as well.
A row holding a figure that is not a finite number of its unit's size counts as one the
archive does not hold too (`_archived_snapshot_from_dict`, `snapshot_codec.py`): the archive is
billed as it reads, and a broken or tampered row would bill a NaN, a string or 987 EUR/kWh. A
rate per kWh is held within 2 EUR either side of zero, a yearly, monthly or one-off sum within
10.000 EUR, a factor within 100, a fraction within 1, a quantity in kWh within
100 million and a wait in months within 600, since a date is counted on by it
(`_MAX_PER_KWH` and the rest, `snapshot_figures.py`), where the 4.894 rows on file on 6 November 2026 run
-0,04 to 0,44 EUR/kWh, 0 to 1.089 EUR, 0 to 9,22, 0 to 0,33 and 12 to 1.000.000. The figures
are found from the dataclasses' annotations, so a field added later is held too, as a rate per
kWh unless `_FIGURE_BOUNDS` names its unit. The regional green levies are held closer, 0,05
EUR/kWh in Flanders and Brussels and 0,06 in Wallonia (`REGIONAL_LEVY_CEILINGS`), where the
5.300 rows on file on 2 December 2026 print at most 0,0225, 0,0295 and 0,0339: energie.be's
December 2026 dynamic card was read with 0,0817 of Flemish levies (issue #188). The archiver
holds the row it writes to the same bounds (`_write_card`, `scripts/archive_cards.py`), so a
misread card is that walk's failure rather than a row every installation then refuses. The card
is named in `unparsed.json` like one that would not parse: a live card with the pages it was found
on, so a parser fix reading the card from them makes it a row from the kept copies, and a past
month's as the supplier's archive's, which the daily backfill asks again while the month is one of
its last twelve, or for a withdrawn product back to its first signing card within the retention
(`_backfill_depth`), and that archive serves it; an older month only a dispatched backfill reaches.
A month's card whose network table lacks the entry's area while printing
others (`_short_of`) keeps its own energy, taxes and fees and takes that one
area's overlay from the nearest card of the same calendar year that prints it
(`_with_nearest_area`, `snapshot_areas.py`), the earlier of two equally near
months first. Never from another year: network
tariffs change on 1 January, and Wallonia's of 2026 are not even shaped like those
of 2025, so where no card of the year prints the area the month is still dropped.
Flanders is the case for every month before 2025. The cards up to December 2024
print the ten operators of those years (Gaselwest, Imewo, Intergem, Iveka,
Iverlek, PBE, Sibelgas and Fluvius Antwerpen, Limburg and West), which became
today's eight on 1 January 2025, and only the rows under a name that carried on
are read: Antwerpen, Imewo, Limburg and West (Engie and OCTA+ print Imewo bare or
in brackets on those cards, and their readers take three). None of the other six
maps onto one of today's areas one to one, so none is mapped: Gaselwest merged
into West, Iverlek and PBE into Zenne-Dijle, Halle-Vilvoorde was formed from
municipalities of Iverlek, Sibelgas and PBE, and the areas that only changed
name swapped municipalities too (Fluvius, Gaselwest annual report 2024; the
regulator's BESL-2024-77, -79 and -80). Kempen, the former Iveka, took Essen and
Merksplas from Antwerpen and Vosselaar from West and gave Grobbendonk to
Antwerpen; Midden-Vlaanderen, the former Intergem, gave Affligem to
Halle-Vilvoorde, and takes Zwijndrecht from Antwerpen from 2026; Imewo took De
Haan and Nazareth from Gaselwest, Jabbeke from West and Zelzate from Antwerpen.
So an entry on Halle-Vilvoorde, Kempen, Midden-Vlaanderen or Zenne-Dijle has no
network before 2025 and its backfill leaves those months out, and an entry in a
municipality that changed operator is billed those months on the row of its
area's namesake rather than of the operator it was on.
A card with no network table at all is not searched for and its month is dropped
as before: the search would ask the supplier's archive for every earlier month of
its year, up to eleven downloads, to bill a network never read.
The running month takes part both ways. Its own card, where the walk reads it
short, receives the area from a closed card of its year, so that month to date is
billed at the full-card figure rather than dropped (the suppliers on
`require_every_area` refuse a short running card instead,
`running_month_short_of_an_area`). The price of the current
hour is untouched: it comes from the live card as fetched, which this search never
completes. And the running month lends its area to a closed month whose nearer
cards lack it, but its card is never written to the store, so the first tick
after a restart drops that month until the warm-up refresh reads it again.
The order is fixed, and a nearer month not read yet (a failed read, or one the
first tick's `cached_only` may not fetch) ends the search with the card short, so
the month is left out until it is read rather than billed on a farther card; the
backfill counts a failed read there as the month's own and runs again for it.
Each lookup goes through the same month cache, so the walk fetches no month twice.
Only the callers billing a month ask for this (`nearest_area`, `month_card`): a
cohort reads its signing month's card for the energy and a credit, which bill no
network, and does not look around it, nor does the backfill or the bill_cost
action when it checks that card could be read (`signing_card_not_read`,
`signing_card.py`).
For each hour, the code converts the UTC hour to local time, picks that month's
snapshot, looks up the hour's spot (or `None`), and calls
`compute_breakdown(snap, dso, region, local, spot, meter, dso_mode)`
(`backfill.py`). On the price pass an hour whose energy leg is priced on the
spot and has none is skipped, because `factor * spot + base` needs both terms
(`_energy_needs_spot`, `backfill.py`). The cost pass does not skip it: the
hour's network and taxes do not depend on the day-ahead, so it bills them
through `compute_network_and_taxes` with no energy term, as the live walk
does, and counts the hour under `energy_hours_unpriced`, which the run logs
(`backfill_cost.py`). `KeyError` / `ValueError` (a missing DSO row for an
archived month, or a non-static rate kind reaching the static path) skips that
hour's price rows, and on the cost pass its metered charges, counted as
unpriced too, rather than tearing the whole backfill down.
Both passes walk their hours through `_in_turns` (`meter_hourly.py`),
which hands the event loop a turn after every 24 of them. Once the month cards
are cached neither pass awaits anything that actually waits, and a year of
hours would otherwise hold Home Assistant's loop for the whole run. The year to
date of a contract billed on the spot is walked the same way (`_ytd_hourly_energy`,
`ytd_energy.py`), and a ranking walks one per such contract.

The injection credit reuses `_historical_injection_rate` (`injection.py`,
called at `backfill_cost.py`), the same coordinator helper the live YTD path uses, so a
monthly-indexed, spot-indexed, or fixed injection rate is resolved identically in
both places.

### Spot provisioning for backfill

`_ensure_dynamic_spots` (`backfill.py`) reuses the coordinator's
`_ensure_historical_spots` so the bulk-fetch logic (week-sized chunks, present
threshold, negative cache) stays in one place. It returns two maps, the hourly
spots and each hour's 15-minute slots, the second filled only for a floored
feed-in formula, which an hour's mean does not price
(`_injection_needs_spot_quarters`, `injection.py`), and both empty when no
spot is needed. Spots are fetched when any of four asks for them (`backfill.py`):
the energy leg as it is priced, the signing cohort's when there is one
(`_energy_needs_spot` on `_cohort_energy_leg`), a feed-in credit priced per
slot on the spot (`_injection_needs_spot`) or on the month's spot mean
(`_injection_needs_month_spot`), and a contract held earlier in the year that
settles on the day-ahead (`periods_need_spots`, `contract_periods.py`). A
static-energy contract whose injection is itself spot-indexed (either Cociter
variable card) still needs spots so its feed-in credit lands in the backfilled
rows and no sum-chain step appears at the backfill-to-live seam.
It feeds `_ensure_historical_spots` local dates (`dt_util.as_local(...).date()`,
`backfill.py`) to match the live coordinator's local-day anchoring, and starts
on the first day of the window's month or quarter where the leg it asked of
reads that period's mean (`index_window_start`, `spot_stats.py`): a window
opening on a contract start date in mid-month otherwise averaged the month from
that date. It prices that one contract, so it fetches no more than its index
reads, where the live tick fetches the window's whole quarter for the
comparison pages too.

That fetch asks on the entry's own source, so on an entry holding none it does
nothing. `_backfill_range` then has the coordinator fetch what the earlier
contracts in its window settle on (`_ensure_previous_spots`,
`coordinator_costs.py`), on the key or the keyless setting one of them kept, as
their daily pricing does. The `bill_cost` and `energy_rate` actions price the
entry's own contract alone and do not ask for it.

### The `current_year_cost` cumulative-sum invariant

`current_year_cost` is a cumulative `TOTAL` sensor that resets on Jan 1. The
recorder renders the Energy dashboard's cost change as `sum - prev_sum` and
ignores `last_reset` for imported statistics, so the sum must never drop
mid-series: a drop back toward zero would render as a large spurious negative
cost. Two rules enforce this:

- The cost series must stay within a single calendar year. `backfill_range`
  anchors the cost accumulation on Jan 1 of the end year (`cost_anchor_utc`,
  `backfill.py`) and never crosses a year boundary; a multi-year request only
  backfills the end year's cost (`backfill.py`). The price `mean` sensors are
  unaffected and keep the full requested window.
- The accumulator starts from Jan 1 but only emits rows on or after
  `emit_from` (`backfill.py`), so a mid-year `start` still carries the correct
  year-to-date sum instead of restarting from zero and clashing with the existing
  head of the series.
- The imported rows continue the recorded chain. HA's live compile does not
  restart `sum` when `last_reset` moves to 1 January: its reset branch keeps the
  running total and only zeroes the state it measures from
  (`sensor/recorder.py`), so on an entry that ran through last year the row
  before 1 January holds last year's whole bill. Each row is built with
  `sum = state`, the year-to-date bill, and `_import_cost_rows`
  (`backfill_cost.py`) shifts them by what the chain held before the window
  (`_chain_before`): the whole `sum` of a row from an earlier cycle, or a row of
  this cycle's `sum` less the bill it already counts. That row is found by a
  read by month, whose end the recorder moves to the next month's start, so on
  1 January in Brussels it returns January as well; a month from the window's
  start on is dropped before the last one is taken. A window opening at a
  contract start in the middle of a month gets that month's row too, which
  may hold no hour before the start, and the last hour is then taken from the
  month before. A first backfill, with nothing recorded before it, imports the
  rows as built. `tests/recorder/test_backfill_year_join.py` pins both against
  a real recorder, the new year in Brussels as well, and
  `tests/recorder/test_backfill_seam.py` the window opening mid-month.
- A window ending on or before Jan 1 of the *current* year rebuilds the price
  sensors only. The two rules above keep one request inside one year, but a
  finished past year's series would then sit immediately before the current
  year's in the same statistic id, and the join is exactly the drop the
  invariant forbids. Setting `last_reset` on the imported boundary row does not
  help: it was measured, and a row carrying the new year's `last_reset` still
  reported `change = -1197`. So the cost leg is skipped and the service response
  carries a `skipped` note saying why (`backfill.py`). Representing a past
  year would mean abandoning the per-year restart and importing a
  lifetime-cumulative sum instead, which is a different design.
- The backfill ends up with what the live sensor bills. `_stand_in_spans`
  (`backfill_window.py`) names, before either pass runs, the days no card of
  their own can be had for: an earlier contract whose supplier's cards cannot
  be read, a closed month whose card read failed and is waiting out its
  marker, a closed month whose card lacks the entry's network area while a
  nearer card of its year failed to read, so the search for it
  (`_with_nearest_area`, `snapshot_areas.py`) stopped there
  (`nearer_card_not_read`, `snapshot_months.py`, which names that card's
  month), and every month of a contract whose signing month is one
  (`month_card_failed`, `snapshot_months.py`, which tells a failed read from a
  month no archive holds, since `month_card` answers None for both), and a
  month of this year a custom entry taking its network off its region's sheet,
  or a withdrawn product past its last card's year, has none of it for,
  neither a sheet of that year or an earlier one nor the card archive's copy,
  the running month included (`network_sheet_unread`,
  `snapshot_resolve.py`, asked by `network_months_not_read`, which the
  bill_cost action asks too; a month of an earlier year is not one, since a
  regulator may never have published that year's sheet: with none, a
  custom entry's is billed on the running year's). An
  earlier contract no archive kept a card of its days for is priced on the stand-in the live walk
  uses, imported at once so the anchor probe finds its
  row on the next restart; the response lists it under `stand_in` and a
  warning names it. A read that failed just now is a retry, not a stand-in:
  the live sensor bills those days on their own cards again once they can be
  read, and keeps an earlier contract's last pricing on its own cards
  meanwhile (`keep_settled`, `contract_periods.py`), so every run leaves those
  days out of the price series and lists them under `retry`. The automatic backfill
  (`retry_later`) keeps the first of them on the coordinator and runs again
  from it after `_RETRY_AFTER` (an hour), each wait twice the last up to
  `_RETRY_AT_MOST` (a day), until none is left, which a signing day that keeps
  failing holds up for twelve hours (`_DAY_HOLD`, `signing_card.py`); that day is in the
  coordinator's store while a retry is pending, so a restart during the wait
  carries on at the next setup. A service call's response says to call it
  again. The cost leg is written whole on every run: a running total missing
  days would carry every later hour short. The automatic retry writes it from
  the cost anchor rather than from the day it starts at, since the walk
  re-prices the months before that day on today's card and settings, and rows
  written only from there would step by whatever changed since the first run.
- A closed month weighted on a Synergrid curve that could not be downloaded,
  with none held to stand in, is written on the plain mean or the printed
  feed-in, as the live sensor shows it then. The run marks it first
  (`watch_again`, `price_history.py`), and the daily price history check writes
  it again once the curve is in. Only months the run covered whole, on the
  entry's present terms: the check prices no others.

**The `sum` chain has to be handed over to the live compile.** `current_year_cost`
is `state_class: TOTAL`, so HA's own sensor platform compiles statistics under the
same statistic id the backfill imports into, and it resumes its running sum from
the newest `statistics_short_term` row (`sensor/recorder.py`: `_sum =
last_stat.get("sum") or 0.0`), a table `async_import_statistics` never writes.
Left alone, the live rows stay on a chain of their own, which for a sensor set up
this year starts at zero, so the first compiled hour after the backfill reports
`change = 0 - <year to date>` and the Energy dashboard's Cost card shows roughly
**minus one annual bill** for that hour. So the recorder moves them:
`_import_cost_rows` (`backfill_cost.py`) reads a live row of the cycle at the
window's end (`_live_anchor`: the sensor's last hour before it, or else its
first five minutes from it on, whichever carries the `last_reset` of the rows'
cycle) and queues
`async_adjust_statistics` from the first imported hour, by the distance between
the two chains, ahead of the import. Within a cycle the compile adds to `sum`
exactly what the state moves by, so every live row stands the same distance from
its state and one shift moves them all, short-term and hourly, the rows of a new
cycle after New Year's midnight included; the import then writes its hours over
the live ones. A row compiled before the adjustment reaches the recorder's queue
is moved with the rest, and one compiled after it resumes from a moved one, so
no compile can fall between a read and a write. Read and written back from the
integration, one that did stayed on the old chain, and the next hour fell by the
whole year's bill. A row of another cycle stands that cycle's whole bill away
from the rows: after an edit that moved the window, or on 1 January when its
first hour saw no tick, the newest rows stay the cycle before's until the
sensor's next five minutes compile, and joined to one of them the hour after the
last one written rose by that bill. A sensor with no live row of the cycle yet
has nothing to move, and one
compiled after the import would start a chain of its own, so nothing is imported
until there is one: a new sensor's first five minutes are compiled within five
minutes, the automatic backfill runs again an hour later, and the service
response says so under `skipped` (`UNJOINED`). A sensor the recorder never
compiles, disabled or excluded from it, is left out (`_compiled`), since no run
would find the row; so is a price sensor the recorder never compiles, from the
price rows and from a `clear`. The shift is relative, so two joins that read before either
was written, the automatic backfill's and a service call's, moved the live rows
twice: one join per sensor runs at a time (`_join_lock`), and it holds until the
recorder has committed what it queued (`async_block_till_done`).
`tests/recorder/test_backfill_seam.py` pins the wait for the first live row, and
for the first of a moved window, a compile before the backfill and two joins on a busy recorder against a real
recorder, `tests/recorder/test_backfill_slow_run.py` a run that crosses an hour
and New Year's midnight.

`_backfill_cost_sensor` runs one running total per hour (`backfill_cost.py`)
rather than one end-of-day number, so the recorder draws a smoothly growing YTD
line. Fixed fees (the supplier's yearly fixed fee, the energy-fund monthly charge
times 12, the DSO data-management annual charge, and the Brussels Brugel OSP fee)
are prorated per hour as `annual_static / days_in_year / hours_per_local_date`
(`backfill.py`). Dividing by that day's actual UTC-hour
count makes every local day, including the 23-hour and 25-hour DST seam days, sum
to exactly `annual / days_in_year`, matching the live per-day proration at the
seam. The Walloon prosumer fee (compensation regime, gated to Wallonia at
`backfill_cost.py`) is prorated the same way against `days_in_full_month`. The
Flemish capacity tariff is spread like the static fees, its year's charge over
`days_in_year` on the peak the live coordinator bills (`_billed_peak_kw`,
`_billed_peaks_by_month`, `_capped_capacity_year_eur`), so it meets the live `_ytd_capacity` at the seam. Under compensation the energy term
is netted per meter register, as on the live walk: `_NetAllocation`
(`spot_stats.py`) nets each register's injection against its consumption,
prices the net at its slices' rates, weighted by the RLP profile when it is
loaded, and floors each register at zero on its own, because a Walloon
reversing meter forfeits surplus injection past consumption.
A welcome credit (see [pricing-model.md](pricing-model.md#welcome-credits)) is
subtracted per day through the same `_welcome_credit_eur` the live walk calls,
off the signing month's card and capped against the same three running
components, so the imported series meets the sensor at the end of every day;
without it the two met at a step of everything credited so far, 49,32 EUR on a
quarter of a 200 EUR card.

### The requested window is clamped to now

`_normalize_window` floors both ends to whole hours and caps the end at the
current hour. `compute_breakdown` evaluates any hour for a fixed / variable /
TOU / Impact contract, so an end date in the future used to write real-looking
price rows for hours that have not happened, and kept the cost sensor's fee,
capacity and prosumer accrual running through them. The `backfill_statistics`
service schema puts no upper bound on `end`, so a mistyped year was enough: an
end one year out produced 8760 phantom hours. The `end=None` default always
stopped at now; an explicit end now gets the same bound.

The start has a lower bound too. A start before local midnight on
`_BACKFILL_FIRST_MONTH`, 1 February 2022, is refused with the translated
`backfill_start_too_early` `ServiceValidationError`. That is the oldest month
any configuration can be priced on figures of its own, measured live on
6 November 2026 through each supplier's own archive: Luminus's price-list
archive serves its ComfyFlex card from February 2022, energy, network and
excise read, and nothing its parser reads for the five months before; Mega,
OCTA+ and Cociter give nothing for January 2022, Eneco nothing for January
2022. The card archive keeps November 2023 onwards (`_KEEP_MONTHS`,
`scripts/archive_cards.py`), and the CREG's social tariff quarters and the
excise held for any month start in October 2022 (`FIRST_MONTH`,
`excise_law.py`). Without the bound a mistyped year walked every hour on the
event loop (1,111,935 hours for a 1900 start, 4.6 s of stall), looked up a card
for every closed month, and on a dynamic contract asked ENTSO-E for every week. The
bounds are compared before anything is converted to UTC, and an end before the
start is raised to it, since converting a date in year 1 or 9999 can overflow
where an aware comparison cannot.

`_backfill_range` then holds the end to the newest hour the recorder has
compiled (`_compiled_until`, `backfill_window.py`), read off its newest
statistics run, or an hour before the clock when that cannot be read. The
recorder inserts an hour's own rows when it compiles that hour, without an
upsert, so an imported row that got there first made the insert fail and the
recorder rolled back the whole period for every entity, run marker included,
never compiling it again. It compiles an hour ten seconds after it ends, and
after a restart only once startup is over, so the current hour was not
enough. `tests/recorder/test_backfill_window.py` pins both against a real
recorder.

### Idempotency and replay

`async_import_statistics` upserts on `(statistic_id, start)`, so re-running
`backfill_range` over a window simply overwrites those hours; a re-run is always
safe (`backfill.py`). `backfill_if_missing` avoids redundant work by probing
the recorder itself rather than persisting a separate "backfill done" flag that
would go stale across DB resets or supplier changes. `_existing_stat_window`
(`backfill_window.py`) queries `statistics_during_period` over a 2-day window from
the Jan 1 anchor: a single-hour probe could read empty when a dynamic contract
genuinely lacks the Jan 1 00:00 spot and would then re-run the whole-year
backfill on every restart, whereas a short window still reads empty after a real
DB reset (self-healing preserved) but tolerates a legitimately-absent leading
hour. The running cost is probed too: a run imports it last, in one piece
from the anchor, after a walk of the year that takes minutes on a small host,
so a reload or a restart during that walk, or an error in it, left the price
rows the probe found and no cost, and the year's cost was never written. The
next setup runs the year again. A pending retry needs no such probe, since it
writes the running cost whole. The one thing the probe cannot see is a run
that left days out for want of a card read and wrote the rest, 1 January
included, so the first of those days is kept in the coordinator's store
(`_backfill_retry_from`, `coordinator_persist.py`) until a run has written
them: a restart or a reload during a wait cancels the task, and the next setup
runs it from that day whatever the probe finds, or from the anchor when that is
earlier and holds nothing.

### `clear=True` is series-scoped and guarded

The recorder's only public deletion primitive here is `async_clear_statistics`, queued for its own thread, which
is series-scoped, not range-scoped: `_clear_all` (`backfill_window.py`) deletes the
entire series for the given statistic ids. `backfill_range` therefore refuses the
narrow-window-plus-clear combination: if `clear=True` and the window starts after
the end year's year-to-date start (Jan 1, or the contract start date an entry bills
from), it raises `ServiceValidationError` (`backfill.py`), because the wipe would
remove the head of the running cost's year while the re-import only repopulates the
requested range, leaving those rows gone for good. A window ending by the start of
this year, or by such a contract start, is not refused, since the cost is not written
there. The other losses of the same kind are left to the description's warning: the
rows of earlier years, those of this year before such a contract start, and those after
the window's `end`, which on a window that is not refused are the whole price history
since. The hours the recorder compiles between the start of a run up to now and its
delete are no such loss: `_write_back_since` (`backfill.py`) writes them once the
recorder says the delete is through, and the hour the delete falls in once it is over,
which the recorder compiles from the five-minute rows left after it.
The `services.yaml` description and every locale's strings warn about this
destructive scope. Without `clear`, no deletion happens and the upsert alone
overwrites the requested hours.

That guard only covers windows starting AFTER the anchor. The mirror case is a
window reaching back BEFORE it: the price series are re-imported over the whole
requested range, but the cost series is deliberately re-imported over the end
year only, so a series-scoped wipe destroyed every prior year of cost history
and never put it back, and a run that cannot price the cost writes none of it. The
cost sensor is therefore always left out of the wipe. That is safe: `async_import_statistics` upserts on
`(statistic_id, start)`, so the re-imported year still lands over whatever was
there.

A price series is wiped only once its rows are built, just before their import, and
only where every hour of the window has one (`wipe_at`, `_backfill_price_sensors`).
Days left out for a card that could not be read, or hours without a day-ahead price,
would otherwise be deleted by a run that cannot write them back; the series is then
listed under `not_cleared`, and the hours that could be priced are overwritten.

### `after_dependencies` on `energy`, `file_upload`, `recorder` and `utility_meter`

`manifest.json` declares
`"after_dependencies": ["energy", "file_upload", "recorder", "utility_meter"]`. Unlike
`dependencies`, this does not force those integrations to exist; it only orders
setup so that when they are configured they load before this integration.
`energy` and `recorder` matter to this module:

- `recorder` provides every statistics primitive backfill uses:
  `async_import_statistics` and `StatisticData` / `StatisticMetaData` /
  `StatisticMeanType` (`_recorder_models`, `backfill_window.py`),
  `statistics_during_period` for the missing-probe (`backfill_window.py`),
  `async_clear_statistics` for the destructive path (`_clear_all`, `backfill_window.py`),
  and the hourly-kWh reconstruction that reads past consumption. Loading after
  the recorder ensures its statistics tables are ready when the automatic
  backfill task fires at setup. None of them is imported at module scope, so
  the integration loads on an installation without the recorder; the probe and
  the wipe are wrapped in `try/except ImportError` (`backfill_window.py`) so a
  bare HA degrades gracefully instead of crashing, and
  `test_the_package_loads_without_the_recorder` (`tests/test_backfill.py`)
  holds every module to that, the ones Home Assistant loads on its own included.
- `energy` is the consumer: the Energy dashboard reads the `current_year_cost`
  sum series and the price means this module writes. Ordering after it keeps the
  dashboard's expectations satisfied on first load.

`utility_meter` is read by the setup flow, not by this module: a YAML-rooted
helper's settings are looked up to pre-fill the day and night meter sensors
(`flow_prefill.py`), only once utility_meter is set up, so its package is not
imported on the event loop when it is not.

## Part 3: the Synergrid SPP and RLP profiles (`synergrid.py`, `synergrid_rlp.py`)

### The RLP profile

The residential load profile (RLP0N) is the other Synergrid profile Belgian
cards index on: Eneco's Belpex-RLP-M is "het gewogen gemiddelde van de Belpex
Day Ahead Market noteringen voor de betreffende maand, waarbij de
wegingscoefficienten worden bepaald door het RLP verbruiksprofiel", the profile
itself being "een rekenkundig gemiddelde van de RLP verbruiksprofielen voor alle
distributienetbeheerders". `fetch_rlp_blends` (`synergrid_rlp.py`) downloads
the workbook Synergrid's download page lists as "RLP0N <year> Electricity all
DSOs", one column per DSO sub-area. For 2027 that is
`synergrid.be/images/downloads/SLP-RLP-SPP/2027/RLP/Curves RLPU.xlsx`, 4,8 MB,
the address asked first; Synergrid has moved the file every year, so when it
answers an HTTP error `_listed_url` reads the year's link off the download page
instead. A link qualifies when its path carries the year, in the folder or the
file name, and its file name or the text it is shown under carries "rlp",
"elec", "all" and "dso": 2027's file name lost both, which its link text and
folder keep. To 2026 the workbook was binary, `RLP0N <year> Electricity all
DSOs.xlsb`, about 3,4 MB, read with `pyxlsb`, the one runtime dependency added
for it; 2027's is XML, streamed with the stdlib parser the SPP sheet is
(`_sheet_cells`). The file is named after its address's extension, which picks
the reader, and each is held as [what a workbook may unpack to](#what-a-workbook-may-unpack-to)
says. Both carry the same `RLP96UbyDGO` sheet laid out alike, which
`_rlp_groups_from_rows` reduces to its distinct DSO curves, and each DSO
**blend** the caller asks for is built from those as one hourly curve keyed by
LOCAL (month, day, hour), all from the one download.

The 2027 folder also holds `RLP Electricity.xlsx`, 32,8 MB: the model the DSO
curves are computed from, three cluster curves and a row of coefficients per
DSO, beside one DSO's estimate. Curves RLPU is its "RLP by DGO rounded to 10
decimals and total sum equals to one": on 8 December 2026 its Fluvius, Walloon
and Sibelga columns were the three cluster curves to the tenth decimal in every
quarter-hour but the year's last, which takes what brings each to a sum of one
(0,3% of that quarter for Fluvius), and its AIESH column the estimate the model
saves for AIESH, the same way. So the per-DSO file is read, and the model is
not.

The workbook lists one column per DSO sub-area but only three curves are
distinct (Fluvius, the Walloon DSOs with the small ones, Sibelga); the same
Fluvius curve appears eight times. Suppliers read that sheet four ways, and
each reproduces its OWN published values, so the blend is a parameter rather
than a single rule (the first three checked to the cent against the published
2026 tables, January to August, the fourth against Bolt's printed quarters):

- `distinct` weights the three distinct curves equally. This is Eneco's
  Belpex-RLP-M; averaging the columns as printed instead weights Flanders eight
  to one and misses Eneco by up to 2,2 EUR/MWh in summer.
- `columns` weights every column, i.e. each distinct curve by its number of
  sub-areas (8 Fluvius, 15 Walloon, 2 Sibelga in the 2026 file; 8, 12 and 2 in
  2027's). This is
  energie.be's Belpex_RLP, which its card defines with the same words as Eneco
  but publishes the column reading of, and the Epex RLP M of OCTA+'s cards up to
  December 2026, whose monthly values octaplus.be/prixelec lists.
- `flanders` is the Fluvius curve alone, found by a column name starting
  "Fluvius". Energy Knights sells in Flanders only and bills the customer's own
  DSO; a sheet with no Fluvius column is refused rather than guessed.
- `wallonia` is the Walloon DSOs' curve alone, found by a column name starting
  "ORES". Bolt's variable cards print a quarterly index, "Belpex Q3 2026", that
  this curve's quarter mean reproduces in every region, to 0,01 EUR/MWh at
  quarter-hour resolution for all six indices of the third quarter, and the
  same curve weights each month's own register means a Bolt variable month is
  billed on (`month_registers.py`); a sheet with no ORES column is refused the
  same way.

Two further choices, common to every blend, were settled the same way:

- The Belpex HOURLY quotation (the mean of the hour's quarters) is weighted by
  the hour's local-time weight; the quarter-level reading is a touch further off.
- The Year / Month / Day / h columns are Belgian local time with DST; keying the
  weights on UTC hours instead, as the SPP parser does for its own UTC column,
  is off by up to 0,7 EUR/MWh from April on.

`spot_stats._rlp_month_mean` applies the weights the same way, and the parser
refuses a sheet whose weights do not sum to about one over the year. Local
keying has one more consequence at the changeovers: the spring day has no
02:00 row (23 hours), and the autumn day's 02:00 key holds both instants'
quarters (0,000173 against 0,000086 for its neighbours in the 2026 file), so
`_rlp_hour_weight` hands each of the two UTC hours that read as 02:00 half of
it, while the per-day walk of the static year-to-date path, which is by wall
clock, takes the key whole. The same download and temp-file discipline as the
SPP file applies. The coordinator fetches the profile for
an entry whose energy leg carries `rlp_indexed` (Eneco Zon & Wind Flex and Flex
One, Energy Knights Essentia up to December 2026, energie.be Variabel, Frank Energie Variabel, and the
custom monthly-average mode with its **Belpex RLP** box ticked) and holds an
ENTSO-E key, and
for every entry on the compensation regime, whose yearly net it spreads over the
year by that profile (`_NetAllocation`, see the pricing model). It refreshes the
profile monthly and `_energy_month_spot` picks the weighted mean over the plain
one for an RLP-indexed leg in the live tick, the year-to-date walk, the backfill
and the compare page.

The curve is keyed without its year, and a load profile follows its own year's
calendar: on 2026's curve the days of 2025 took the weights of other weekdays,
and the index of a 2025 month moved by 0,3 to 7,8% by blend (0,2 to 5,2 EUR/MWh
over May to October 2025). The coordinator holds the running year's curve, or
the newest the store keeps while Synergrid has not published it, and that one
stands in for a later year. A statistics backfill reaching into an earlier year
cuts its hours at 1 January (`_contract_segments`, `backfill_window.py`) and
weights the RLP index of each earlier year's on that year's own file
(`rlp_weights_for_year`, `coordinator_profiles.py`), fetched as a past year's
Brugel or Fluvius sheet is; a year whose file cannot be had falls back to the
curve held, which the bill_cost action names in `profiles_not_read`
(`rlp_year_curve` and `spp_year_curve` say whether a curve is the year's
own). A row the store holds for an earlier year stands whatever its age
(`_row_stands`), since a year's file is revised while it runs and not after:
on the running year's monthly rule last year's curve was downloaded again
once it was 30 days old, and a failed download set it aside for the curve
held. A failed download of an earlier year is tried again only after
`_CLOSED_YEAR_RETRY_TTL`, twelve hours (`_failed_lately`), rather than on
every backfill or bill_cost call reaching into it. Nothing else reads it
there: a compensation net is spread over the curve held, since the cost
series never reaches into an earlier year, so a card that is not RLP-indexed
fetches no earlier year. Only the year before the running one is kept beside
it (`_kept_year`), so an older year's curve lives for the run that fetched it.

The first contract year a capped welcome credit is held to also reaches into
the year before (`first_year_charges`): signed in April 2026, it runs to
March 2027. Its walk is cut at 1 January (`_year_pieces`, `first_year.py`) and
each piece billed on its own year's curve, the pieces' charges added up. The
earlier year's is taken from the store and never downloaded there
(`rlp_weights_held_for_year`), since the walk runs on every tick and a past
year's download, tried twice a day while it fails, has no place there; held by
an entry that ran that year, or fetched by a backfill into it, it is there. A
walk whose index curve is not the entry's own blend, a candidate's on the
compare page, is not cut.

### Where the profiles are kept

Both curves live in one store shared by the whole installation
(`{DOMAIN}_profiles`, `_profile_store`), not in the per-entry cache. They are
national: every entry that wants one wants the same bytes. The per-entry cache was still
rewritten whole on every hourly tick when they rode it, so carrying a 193 KB curve there wrote it
24 times a day, once per entry holding it, for something that changes monthly.
With the three RLP blends kept for the compare page that had reached 771 KB a
tick and 18 MB a day per entry, on hardware that is usually a Raspberry Pi
writing to an SD card. The shared store is written only when a profile is
actually fetched, and `_load_profile_cache` fills the in-process cache from it
once per HASS, before the entry's own blob is read, so a new entry or one whose
blob was discarded finds what another entry downloaded rather than fetching
again. Only the running year's curves and the previous year's are kept
(`_kept_year`), the previous one for `_stored_year` to fall back on: older rows
are dropped before each save and skipped on load, so the file no longer grows
by about 0,77 MB a year. A blob written before this carries the curves still and
`_seed_profile_cache` adopts both shapes it ever had, one curve under `weights`
and one per blend under `blends`, writing them through to the shared store so the
restart after an upgrade still has them. Removing the last entry deletes the
store (`async_remove_profile_store`, called from `async_remove_entry`); removing
any other leaves it for the entries still using it.

Every blend comes out of one download. The four are reductions of the same
sheet and the read is the expensive half (16 s against 2 s apiece on a Raspberry
Pi 5 over the 2026 file; 2027's XML sheet takes 11,4 s of CPU on an amd64
server where 2026's binary one takes 8,7 s, so about 21 s on that Pi, off the
event loop), so `fetch_rlp_blends` groups the sheet into its
distinct DSO curves once and combines them per blend, and the coordinator keeps
and persists all of them. The entry's own blend is its energy leg's
(`_rlp_blend_for`), defaulting to `distinct` for a compensation entry with no
RLP energy leg; that one is what every sensor beside it reads.

The others exist for the compare page, which prices cards the household is not
on. A card is billed on the index its own card names, and the blends are
different indices rather than one at several resolutions: on the August 2026
Belgian day-ahead curve three of them stood at 133,44 (`distinct`), 134,93 (`columns`)
and 135,66 (`flanders`) EUR/MWh, against a plain arithmetic mean of 129,32. All
three sit in a single Flanders ranking, so reading the entry's own for every row
priced most of them 2,2 EUR/MWh away from what they bill, which is enough to
reorder neighbouring rows on a page whose whole job is the order.
`month_index_weights` (`coordinator_profiles.py`) therefore looks up the blend the
quoted contract's own months name, and
`_ytd_hourly_energy` takes it as `rlp_index_weights` beside the household's own
`rlp_weights`: the first is the published index a month leg resolves against,
the second is the load shape a compensation net is spread over and a bi-hourly
day split by. The entry's own bill wants the same curve for both unless an earlier
month was billed on a card naming another profile than the one priced today, or
the only one to name any (Luminus BasicFlex, October 2026): `month_rlp_blend`
reads it off the month cards for every path that prices those months, the tick's
walks and the comparison's own row (`walk_index_weights`), the backfill, bill_cost
and energy_rate, and `month_index_weights` for the cards a comparison quotes, the own
contract quoted against itself included: a switch recorded this year leaves its row
the months since, and another settlement another index. An
earlier contract after a recorded supplier switch is priced the same way, live
(`price_previous_periods`, `contract_periods.py`) and in the backfill, whose
context carries the two as `rlp_index_weights` and `rlp_weights`
(`_BackfillContext`, `backfill_window.py`). All of these read only the blends
the entry loaded. The comparison pages read further for the cards they quote (`quoted_rlp_weights`,
`coordinator_profiles.py`): a blend the entry does not hold is taken from what
the installation holds, every curve any entry fetched and those the nightly
ranking fetches (`fetch_quoted_profiles`), since an entry whose own card names
no RLP index loads none and its RLP-indexed alternatives were ranked on the plain
mean, 14 to 28 EUR a year low at October 2026's prices. The views the pages take
their month means on carry those curves (`_detached_spot_view`,
`compare_inputs.py`), so the coordinator's own pricing is untouched. Where
nothing holds the blend the quote falls back to the plain arithmetic mean, the
same answer an entry with no profile at all gets, and says so: the one-off
quote's note names the card and the ranking tags its row `NO PROFILE`
(`profile_missing`). Its year to date is left out where a month of it is still
to settle on that curve (`_on_load_curve`, `year_gaps.py`). A Bolt variable card whose
feed-in is credited stays whole at the quarter it prints instead, for want of that curve
or of the solar one (`_day_ahead_for`, `compare_household.py`), but beside an own contract on
such a card (`_quoted_whole`). The dialog never downloads; the nightly
ranking fetches every blend, one download for all of them, before it prices,
and never twice inside the refresh window. It does so only for an entry with a day-ahead source:
without one no month index is resolved whatever curve is held, so a row is never
tagged for a missing profile there; the page says once that every
month-indexed feed-in is credited at the index the month's card was printed at (`IndexGaps`,
`compare_table.py`).

Both `_compute_current_year_cost` call sites of the comparison pages
(`compare_year.py`) pass it, the household's own
row included, where it says the same thing as the default it would fall back
to. That uniformity is the guard:
`test_every_compare_year_to_date_call_passes_the_profiles` reads the source and
holds every call to the list, and it is what caught the one-off quote page still
pricing its target row on the household's blend after the ranking page had been
fixed.

### The SPP profile

### Why it exists

Belgian SPP-indexed injection contracts do not pay the plain monthly average of
the day-ahead price; they pay the **SPP-weighted** average, weighting each
quarter-hour by the national solar production profile (SPP) Synergrid publishes.
The plain mean over-credits injection, because solar produces (and the meter
injects) mostly in the cheap midday hours the SPP down-weights: measured over a
high-solar month the plain mean ran ~22% above the SPP-weighted value. When the
expert custom monthly-average mode opts into SPP-weighted injection, the
coordinator computes that weighted average itself from the profile plus the
ENTSO-E prices it already caches. A Bolt variable injection entry with a
day-ahead source (an ENTSO-E key or the keyless setting) loads it too: its
variable settlement credits each month's feed-in at the SPP-weighted mean over
each meter register's and CWaPE band's hours (`month_registers.py`).

### What it fetches and how

Synergrid publishes the profile as a public, no-login workbook at
`synergrid.be/images/downloads/SLP-RLP-SPP/<year>/SPP_ex-ante_and_ex-post_<year>.xlsx`,
the 2026 address, with the same fallback to the download page's link as the RLP
file, which is where the 2025 workbook is found. The file is ~52 MB, almost entirely the ex-post sheet the fetcher never touches:
`fetch_spp_weights` streams the download to a temp file (never into memory) and
parses only the ex-ante sheet with the stdlib `zipfile` +
`ElementTree` (no new dependency), keeping peak memory around 20 MB whatever
the sheet holds ([what a workbook may unpack to](#what-a-workbook-may-unpack-to)). The sheet is
resolved by name-prefix and the value column by header text (`_SHEET_PREFIXES`,
`_VALUE_HEADERS`), so a layout change degrades to an empty result rather than a
wrong one. 2026 names them `SPP_ex-ante_2026` and `SPPExanteBE`. 2025's sheet,
`Ex-ante 2025 (IP8)`, carries one curve per grid area beside the national model,
`ModelBE`, which is the one read: 2025's suppliers settled on a national figure,
and on it the twelve months of 2025 reproduce the Belpex-SPP-M Energy Knights
publishes to 0,004 EUR/MWh, its own two decimals. 2024's sheet has the areas
alone, and Energy Knights published 8 to 11 different figures a month by area
that year, so it is refused at its header row rather than read off one area. The
2025 sheet is four times 2026's, an 18 s parse on a Raspberry Pi off the event
loop against 5 s. The 15-minute weights
are aggregated to hourly, keyed by UTC `(month, day, hour)` to line up with the
coordinator's hourly spot cache. Any failure (download, format drift, a 404 for a
not-yet-published year) returns `{}` so the caller falls back to the plain mean.

### Caching and use

The coordinator refreshes the profile at most monthly (`_SPP_REFRESH_DAYS`; the
ex-ante file is revised in-year) via `_ensure_spp_weights`, and keeps the
weights in the shared `{DOMAIN}_profiles` store so a restart does not force a
fresh download. When the current year cannot be fetched and the entry holds
nothing, as after a restart, it takes the newest earlier year that store keeps
(`_stored_year`, the RLP profile does the same), which is the curve a process
that never restarted would still hold. That year stays the one held, so the
current year is asked for again after `_SPP_RETRY_TTL`.
An entry that adopts the shared row rather than downloading carries the row's own
stamp (`_shared_profile` hands it back beside the weights, as `_shared_rlp_blends`
does per blend), so it asks again when the row is due and not thirty days after the
adoption: stamped as fetched today, a row adopted on its 29th day was held to 59.

A statistics backfill reaching into an earlier year credits it on that year's
own curve (`spp_weights_for_year`, `_build_context`), as the load profile takes
that year's own (`rlp_weights_for_year`): both are keyed without their year. A
solar profile follows the sun rather than the weekday calendar, but Synergrid
estimates it again each year, and on 2026's curve the months of 2025 came out
0,01 to 0,14 EUR/MWh off Energy Knights' figures. The curve held stands in for
a later year and for an earlier one whose file cannot be had or read, 2024's
among them.

Two things bound what a cold profile costs. **The first tick never waits on
one**: it runs inside config-entry setup, and the RLP workbook alone is 18 s of
download and parse on a Raspberry Pi while every compensation entry wants it,
so the tick schedules `_fill_profiles` (`coordinator_prices.py`) and prices the
plain arithmetic mean meanwhile -- the same degradation a failed fetch already
has. **And one file serves every entry**: `_shared_profile`
(`coordinator_profiles.py`) keys a process-wide row by `(kind, year, blend)`
behind a lock, so N entries scheduling their fill at the same moment cost one
download rather than N. The row carries the instant it was fetched and is
re-used only inside the caller's own refresh window, so an entry set up a month
later still gets a fresh file; a closed year's row is re-used whatever its
age. The rows are written to the shared
`{DOMAIN}_profiles` store, which is what survives a restart.
`_spp_weighted_month_mean` then computes `sum(price * weight) / sum(weight)` over
the delivery month for the injection index, while energy keeps the plain mean.
Both the live injection sensor and the year-to-date credit use it. The
comparison pages credit an SPP-indexed feed-in on the entry's curve, else the
installation's (`quoted_spp_weights`), as they do the load profile; the nightly
ranking of a household on the injection tariff fetches it before pricing, and a
row priced without it is credited at the index the month's card was printed at and tagged.

### The ex-ante caveat

Only the **ex-ante** (forecast) profile is public for the running year; the
realized ex-post lags and is not published for the current month. So the
SPP-weighted value is much closer than the plain mean but not the exact settled
figure a supplier prints on its card. Scraped SPP-indexed suppliers (DATS 24,
EBEM, Ecofix Flexy) are unaffected: they print the realized value and the
integration reads it into `InjectionRates.current` directly.

### What a workbook may unpack to

Every workbook read here is a zip: Synergrid's two, and the Fluvius and CWaPE
sheets of parts 6 and 8. A zip states how large each member unpacks to, and
nothing holds it to that: `ZipFile.read` inflates up to 2 GiB in one call
before it compares the result with the size stated, so a cap on the stated
sizes caps nothing (a 261 KB workbook stating 1.180 bytes inflated 256 MiB).
Every member is read through `WorkbookZip` (`synergrid.py`) instead, which
counts the bytes really inflated, a workbook's members together, and refuses
the workbook past a budget sized on what its reader reads of the real
workbooks, measured on 6 November 2026:

| Reader | Budget | Read of the real workbooks |
| --- | --- | --- |
| SPP | 160 MiB | 9,5 MB of 2026's, 40,6 MB of 2025's |
| RLP | 64 MiB | 20,8 MB of each from 2024 to 2026 |
| RLP, XML | 160 MiB | 47,6 MB of 2027's (8 December 2026) |
| Fluvius | 1 MiB | 39 to 43 KB of each sheet from 2023 to 2026 |
| CWaPE | 2 MiB | 54 to 175 KB, RESA's the most |

Before `ZipFile` opens a workbook, `_check_directory` holds its central
directory to 256 KiB, where the real ones take 0,8 to 13 KB: `ZipFile` reads
the whole directory as it opens, an object per entry, and a 64 MiB one holds
1,4 million entries. The size is what bounds them, since `ZipFile` reads
entries until it has read that many bytes, whatever count the directory
states. ZIP64 records are refused, since `ZipFile` would take the size from
them and no workbook needs them, and so is a member compressed any way but
stored or deflated: Python 3.13's `ZipFile` inflates an lzma or bzip2 member
whole on its first read. An encrypted member, a directory naming a zip
version past `ZipFile`'s and a stream that does not inflate are refused as a
workbook that does not read, where `ZipFile` would raise errors the fetchers
here, which never raise, do not catch. pyxlsb is handed the bounded zip in
place of
the `ZipFile` its `open_workbook` makes, so its whole-member reads are held to
the RLP budget.

The Fluvius and CWaPE sheets, and every workbook's shared strings, are parsed
whole and read one level deep: the rows of the sheet's data, a row's cells, the
strings of the table (`sheet_rows`, `_shared_strings`). A search of every
descendant went through what is nested again for each level, and a workbook of
1,1 kB holding 20.000 rows in one another took 8 s.

The ex-ante sheet streams, and the parse drops each element from its parent
once read: a cleared element still hangs off its parent, and a sheet of empty
rows inside the budget held 470 MB that way. Since the tree runs up to a chunk
ahead of the events, nothing is looked up in it: a cell's value is read off
its value's own end event. A sheet of more rows than a year's quarter-hours
under a header (`_SPP_MAX_ROWS`, 40.000 against the 35.137 of 2024) or nested
deeper than `_SHEET_MAX_DEPTH` is refused, so the work a sheet of empty rows asks
for is bounded with the memory. A row's cells are held until the row ends, so a
row of more than `_SPP_MAX_CELLS`, 128, is refused too, where the widest real
ex-ante row takes 32 (2025's). The load profile's XML sheet streams through the
same reader (`_sheet_cells`), held to `_RLP_MAX_ROWS`, to `_RLP_MAX_COLUMNS` cells
a row and to the width its names row sets: a cell past that width, or naming no
column, refuses the sheet, as the binary sheet is refused past the width it
declares (`_xml_rows`).

pyxlsb builds every row of the RLP sheet as wide as the dimension the sheet
declares, and every row up to the last one a record numbers, empty ones
included: a 596 byte file declaring four billion columns ran 27 s and took
1,4 GB. So `_rlp_rows` holds the declared width to `_RLP_MAX_COLUMNS`, 64,
before a row is built, where every sheet from 2024 to 2026 declares 32, and
counts the rows as they come against `_RLP_MAX_ROWS`, 40.000, where those
sheets hold 35.041 to 35.139.

pyxlsb also walks every record of the sheet as it opens it, and keeps every
column record ahead of the data: a 153 KB file of three and a half million of
them held 376 MB for 132 s inside the budget. So the sheet is scanned before
pyxlsb is handed it (`_check_rlp_records`, the vet `WorkbookZip.allow` takes),
each record's type and size read as pyxlsb's reader reads them, and refused
past 64 column records, past `_RLP_MAX_RECORDS`, the 2.600.000 records of
40.000 rows of a row record and 64 cells, or at a record running past its end.
The real sheets hold 1.261.502 to 1.265.018 records, three of them column
records, so one inside the bounds walks at most about twice the records a
real one does. The scan takes 1,1 s on a sheet whose parse takes 17 to 18 s
of CPU on a Raspberry Pi.

## Part 4: the CREG home charging reimbursement rate (`creg_ev.py`)

### Why it exists

Circular 2024/C/77 lets an employer repay the electricity an employee puts
into a company car at home at a flat rate per metered kWh, free of tax and
social contributions, as long as the rate stays under a maximum the SPF
Finances sets per region and per quarter from the CREG's monthly prices. It
is a ceiling and an option, not the rate everyone is paid: the legal basis
stays the employee's actual cost, an employer may pay less, and one that
ignores where its staff live is held to the lowest of the three regions for
the whole year. No supplier card prints it and it is not part of the all-in
price, so it is its own sensor, `ev_home_charging_rate`, computed from the
CSV the CREG publishes beside its page. Some households have no company car,
so the sensor is opt-in: a box on the meters step
(`CONF_EV_HOME_CHARGING_RATE`, default off) creates it, and an entry that
never ticked it never contacts creg.be.

### What it fetches and how

`creg.be/sites/default/files/assets/Prices/CREG_Tariff_EV.csv`: one row per
month, `Year;Month;` then a monthly price and a three-month mean per region,
Flanders, Brussels, Wallonia in that order, in cents with a decimal comma,
behind a byte-order mark. A quarter's rate is the mean of the monthly prices
of the three months ending three months before it: May to July for
`Q4/2026`. `parse` computes it from the monthly prices and rounds it to the
hundredth of a cent, which is what each addendum to the circular shows the
SPF doing, rather than reading the mean column: the CREG rounds that column
from unrounded prices, and it once disagreed with the circular, 36,18
against 36,17 for Wallonia in Q2/2025. Computed this way it matches all 21
figures the circular and its addenda published from Q1/2025 to Q3/2026. The
prices are read by position, because the headers name the meter each series
is computed on and that wording is more likely to change than the layout. A
row that does not read as year and month, or a price outside 5 to 100 c/kWh,
is skipped on its own, and a quarter missing one of its three months is not
priced.

### Caching and failure

`ensure_rates` runs in the tick of an entry with the box ticked, after the
snapshot, and fetches the file once per quarter, under one module lock so the
entries that tick together cost one download. The table and the quarter it was
read for are kept in one installation-wide store (`{DOMAIN}_creg_ev`), read
once per process before anything is fetched, so a restart or reload inside a
quarter reuses it rather than reading creg.be again, and a sensor whose quarter
was already read stays available after a restart while creg.be is down. A
stored table that does not price the quarter it names in every region is
ignored. Removing the
last entry deletes the store. `rate_for` and `history` read
the table synchronously, for the tick's record and the sensor's attributes. A
failure logs, records a six-hour backoff and keeps the previous table, so a
quarter already fetched keeps answering while the CREG is down; a first fetch
that fails leaves the sensor unavailable. A file that answers but does not
price the running quarter yet counts as a failure too: kept for the quarter,
it would leave the sensor unavailable for three months after the CREG added
the row. So does one that prices it in some regions only, an empty or odd
cell in the new month: its table is kept, so the regions it prices answer at
once, and the file is read again after the backoff until every region is
priced. Nothing here raises, for the reason `brugel.py` gives.

## Part 5: the federal excise, read from the law (`excise_law.py`)

### Why it exists

The special excise on electricity is a federal levy, one household rate for
the whole country in any month, so a card printing another figure is out of
date rather than different. The law that sets it is article 419, i), of the
programme law of 27 December 2004, and Justel publishes its consolidated text.
Reading the rate there means the bill follows the law, including the steps it
has already voted, instead of a constant someone has to move each January.

### What it fetches and how

One page, `EXCISE_LAW_URL` (`const.py`): the French consolidated text of the
programme law, about 630 KB in ISO-8859-1, which the page declares and
`fetch_text` decodes. `parse` cuts article 419 out of it and reads the two
household rates under "consommation non-professionnelle": the protected
residential customer's ("a) client protégé résidentiel") and everyone else's
("b) autres"). Each rate is the ordinary excise plus the special one, in EUR
per MWh, followed by the steps the law lists ("A partir du 1er janvier 2027:
..."). The date the current wording took effect comes from the page as well:
Justel brackets every passage an amendment wrote and titles the opening
bracket with the amendment and its entry into force, so the innermost bracket
around a rate dates it.

The household rate before that wording is in Justel's archived copy of the
law as it stood before the amendment, `EXCISE_LAW_ARCHIVE_URL` (`const.py`),
read by `parse_archive` into a `Schedule`: the excise by annual volume ("pour
la tranche de 0 à 3 MWh", the last band open above its bound), the energy
contribution beside it, which has to be one figure across the bands, and the
days it was in force. Its end is the date the archive's note gives article
419 ("En vigueur jusqu'au 01-08-2026"). Its bracket's footnote (an archived
copy numbers its brackets and dates each number in a footnote) dates the law
that wrote it and links that law's page by its dossier number, which
`after_transitions` reads (`law_url`): a rate that law fixed for a while in
its own articles rather than in the wording ("pour la période du 1er avril
2023 jusqu'au 30 juin 2023 inclus", article 15 of the law of 19 March 2023,
42,5755 EUR/MWh on the first band) was billed instead of the schedule, so the
schedule starts the day after the last one (1 July 2023), not on that law's
entry into force. The quarterly notices article 420 provides for are not on
Justel either; the archived cards show none was issued in its days. The
first band (47,48 EUR/MWh, 5,03288 c/kWh with VAT, printed to four decimals
or five) is on every monthly card of Luminus, Eneco, Engie and OCTA+ from
July 2023 to September 2025, Cociter's from December 2023, Bolt's from
February 2024, EBEM's from January 2025 and every card of the project's
archive but the social tariff from October 2025 to July 2026, where the
April to June 2023 cards of the first four print the transition's (42,5755
EUR/MWh, 4,5130 c/kWh with VAT). Both pages are read once, after a
successful read of the law, and asked for again with each daily read until
the schedule is held; a failure on either holds nothing, and so does a page
of that law where no such transition is read (`no household transition`),
since the schedule would then be billed from April 2023. Only a card
standing in for one of its months is billed it (`_stand_in_levies`,
`snapshot_resolve.py`); a month's own card is billed as printed.

Anything that is not the article as expected raises rather than reading half
of it: no article, no electricity paragraph, a rate banded by volume (which
the household rate was before August 2026), two rates where one is expected,
steps out of order, a rate outside the plausible range, or a date or number
that does not convert (31 April), all as `ExciseLawError` so the backoff below
applies. So does an archived copy whose schedule's bracket links no law, and a
page of that law that does not give its dossier number.

The page is parsed in the coroutine that fetched it, so what is read of it
costs its length and no more. Article 419 is cut out with `str.find` and
refused past 120,000 characters (`_MAX_ARTICLE_CHARS`), over four times the
29,148 of the archived copy, before anything else reads it. The brackets and their
superscripts (`_superscripts`), the footnotes (`_footnotes`), the archive's
note, the tags (`strip_tags`, `providers/_markup.py`) and the marks a rate is
dated by (`_amendment`) are each read in one pass, and the transition is
looked for up to the next citation of the household rate. Read as they were
before, a page of article names, brackets, stray tags or raw marks made each
one read the rest of the page again from every place it could start.

### Caching and failure

`ensure_excise_law` runs in every entry's tick, before the card is resolved,
and reads the page once a day for the whole process. The table is kept in each
entry's store (the `excise_law` key) and restored only into a kind nothing
holds yet, since another entry may already have read the law. A failure keeps
what is held and retries after six hours; it is logged as a warning while
nothing is held, since every card then bills its own excise, and at debug
level once the law has been read. A page that comes back and does not parse
logs a warning: a layout change, or the bot check Justel serves GitHub's
runners instead of the law. Nothing here raises.

`standard_excise` answers for a month with the rate in force on its first day,
or `None` before the first step held, which is every month before August 2026,
since the consolidated text is only the wording in force.
`resolve_federal_excise` (`providers/_resolve.py`) then bills the card as
printed, which is also what happens while the law has never been read, unless
the card stands in for the month and `household_schedule` holds its wording.
A professional card standing in for a month before November 2026 takes the
rates typed from the professional cards of December 2023 to October 2026
(`professional_schedule`), which Justel no longer prints; the custom
supplier's stay as typed on the entry.

`protected_excise` answers the protected residential customer's rate the same
way, for the social tariff (`providers/social.py`). No card prints it reliably,
so its two closed rates are typed in beside the law they came from (exempt
until July 2023, then 23,62 EUR/MWh until July 2026, `_PROTECTED_CLOSED`), and
a month from August 2026 is `None` until the law is read: a social tariff card
then carries `protected_excise_unread`, and the coordinator publishes nothing
for it, with the `excise_law_unread` Repairs card, until it is.

A residential card that prints neither federal levy, or prints the excise and
heads the energy contribution without its figure as Engie's Basic cards of
January to May 2025 do, carries `federal_levies_unread` and 0 for what it leaves
out. The resolver keeps a printed excise and bills the rest from the law: the
archived wording's schedule and contribution for a month it covers
(`_stand_in_levies`, `snapshot_resolve.py`), the rate of the text in force from
August 2026 (`resolve_federal_excise`). With neither held the flag stays, and
the coordinator publishes nothing for a running card without its excise, with the
same Repairs card in its own wording. A past month still flagged bills the 0.

The parser is tested on the page as Justel served it on 2026-10-09
(`tests/fixtures/justel_loi_programme_2004_fr.html`), which every test holds
in place of the network, the archived copy on the one served on 2026-10-15
(`tests/fixtures/justel_loi_programme_2004_fr_arch070.html`) and the law of
19 March 2023 on the same day (`tests/fixtures/justel_loi_2023_03_19_fr.html`).

## Part 6: the VREG network ceiling and capacity floor, read from Fluvius's tariff sheet (`fluvius.py`)

### Why it exists

The VREG's `maximumtarief` caps what a Flemish digital-meter connection pays
in distribution charges per kWh: the capacity term and the per-kWh network
term together, excluding data management (see
[the pricing model](pricing-model.md#the-flemish-network-ceiling)). It is one
rate for the whole of Flanders per calendar year, and the cards disagree about
it: four print the current figure, Mega and Bolt the 2023 and 2024 one, and
ten print none. vreg.be answers nothing from this host, so the figure is read
from the copy Fluvius publishes of the tariffs the regulator approved.

### What it fetches and how

Fluvius's "Netkosten afname elektriciteit" page lists one workbook per network
area and year, each through a publication page of its own named after the
area and the year it covers, in either of the two wordings Fluvius has used:
`fluvius-<area>-distributienettarief-afname-elektriciteit-01012026-31122026`
up to 2026 and
`distributienettarieven-elektriciteit-afname-fluvius-<area>-01012027-31122027`
from 2027 (`_PUBLICATION_RE`). `fluvius.py`
takes the first such page for the year, follows its link to the `.xlsx`, and
reads the first worksheet with `defusedxml`, through the helpers `synergrid.py`
already uses and its bounded zip reader, on a budget of 1 MiB inflated (see
[what a workbook may unpack to](#what-a-workbook-may-unpack-to)), in a worker
thread: a sheet is XML read whole and walked in Python, and one crafted inside
the old cap held the event loop for 6,8 s. The sheet must title itself the
year's "Tarieflijst periodieke distributienettarieven". Two rows are read: the
capacity rate's ("Gemiddelde maandpiek"), whose only figure sits in the
column a peak-metered low-voltage connection is billed on, and the
"Maximumtarief" row, whose figure in that column is the ceiling. The column is
found that way because up to 2024 a transformer-station column also headed
"piekmeting" comes first. Every area's sheet prints the same figure:
0,3395 EUR/kWh excluding VAT in all eight for 2027, 0,3276168 for 2025 and
2026, 0,1920264 in 2023 and 2024. A figure outside 0,1 to 1 EUR/kWh is a
misread and refused.

The minimum monthly peak the capacity term is billed on is not printed in kW.
The remarks under the table state it as a yearly minimum contribution
("Laagspanningsklanten met piekmeting betalen een minimale bijdrage van 140,31
euro/jaar"), which divided by the same column's capacity rate and rounded to
the hundredth the cents allow gives the floor: 2,50 kW on every sheet from
2023 to 2027. A floor outside 0,5 to 10 kW, or a sheet without the sentence,
leaves the floor unread and the ceiling stands.

An entry on an analog meter (see
[the pricing model](pricing-model.md#analog-meters)) also reads its own area's
sheet, through the publication page named after the area, in either wording.
Antwerpen, Limburg and West have such pages from 2023; the other five areas
only from 2025, when they took the names the DSO keys stand for. Before it the
listing names the operators merged into them (Gaselwest, Imewo, Intergem,
Iveka, Iverlek, PBE, Sibelgas), which match no key one to one. From it `parse_analog_surcharge` reads what an analog meter pays per
kWh over a peak-metered one: the "kWh-tarief" in the column of the "Vaste term"
row's first figure (the analog meter's, headed "analoge meter", "klassieke
meter" up to 2024) less the "kWh-tarief" in the capacity rate's column, 0,0257935
EUR/kWh excluding VAT on Antwerpen in 2026. It refuses the sheet when the
public service rates ("kWh-tarief normaal", "kWh-tarief exclusief nacht") or
the surcharges row differ between the two columns, since the kWh rates would
then not be the whole difference, and a figure outside 0 to 0,2 EUR/kWh.

A custom entry that ticks **Take them from Fluvius's tariff sheet for my area**
reads its area's whole peak-metered column instead of typing it
(`parse_area_terms`, `AreaTerms`): each register's kWh rate is the network
use, public service and surcharge rates added up, beside the capacity rate
and the data management fee, all excluding VAT. On Zenne-Dijle for 2026 that
is 0,0553921 and 0,0501456 EUR/kWh, 56,12 EUR/kW and 17,85 EUR a year, the
5,87, 5,32, 59,49 and 18,92 every card prints with 6% VAT. They are put on
the basis the entry typed on (`on_card_basis`), as the ceiling is, so a
household typing VAT-inclusive figures at a 0 rate takes them grossed.
Refused: a rate missing from the capacity rate's column, or a figure
outside its bounds.
`ensure_area_terms` reads it in the tick and the backfill like the analog
rate, for every year a window spans, with the same year-before stand-in,
backoff and store (`cached_area_terms`, the `area` part of `held_table`).
The live check reads every area's through `read_area_terms`, which raises on
a network error where the integration logs, and holds it to the cards (see
"Network figures" in [ci-and-testing.md](ci-and-testing.md)). The card
archive reads them the same way every day and keeps each month's in
`network.json`, which stands in for a month until the entry reads that
month's own sheet (`network_archive.py`), ahead of an earlier year's sheet
held and of the figures typed (`_sheet_fields`, `snapshot_resolve.py`).
No archive holds a card for a custom entry, so the entry as it stands bills
every month, and one of another year, December backfilled in January, takes
the sheet that covers it rather than the running year's (`_proxy_for_month`).
A month no sheet covers, one of 2025 in Brussels or Wallonia, stays on the
running year's sheet, and the figures typed bill it only while none is read,
as on an earlier Walloon contract that ended before 2026, for which no grid is
asked.

A withdrawn product takes the same overlay, off the same sheets, for a month
of a later year than its last card's (`past_last_card`, `snapshot_resolve.py`):
that card prints its own year's network and no later card comes to bring the
next one's. The months of the card's own year keep its table. That year is
the one of the day before `Contract.withdrawn`, the last day the product was
sold (`last_card_year`), which the backfill's hold reads too. Brugel's sheet
and the CWaPE's grids stand in for a withdrawn product's months in Brussels
and Wallonia the same way.

A card whose reader found it printing an earlier year's network table says
which year (`SupplierSnapshot.network_year`), and a month of a later year on
it takes the same overlay: Belvus's cards of January to April 2026 print
Fluvius's 2025 table, where every other supplier's card of those months has
2026's, so its cards of those months name the year before in any year. Bolt's
Walloon and Brussels cards of January 2027 print 2026's rows for every area but
ORES, so its cards of those regions name the year before in every month from
then on. OCTA+'s print 2026's table in Flanders and Wallonia alike, and do the same
in both. Eneco's and EnergyVision's Walloon cards of January 2027 do not print the
2027 grids as the CWaPE replaced them on 10 December 2026, for ORES and AIEG on Eneco's and
for AIEG alone on EnergyVision's, and name the year before for the same effect. The
product carries `Contract.earlier_network_cards` for the regions concerned, so an
entry on it there reads its area's sheet like a withdrawn product's. The backfill's
hold does not wait for that sheet: until it is read, the card's table bills.

Any other card billed in a year other than its own takes the same overlay
for a month of that year, once the regulator's sheet of the month's own year
is read (`network_year.py`): a supplier's December card still pricing in
January prints the year before's table, while the operators' tariffs change
on 1 January, and a card standing in for a month of an earlier year, as a
backfill bills a month no archive holds, prints its own year's. The card's year is the last day it states, the month its
title names, or else the year of an Ecopower label such as `2026-11`, whose month is the one its
index settled but whose year is the card's (`card_year`), and a card naming none of them is left alone, as is the social tariff's, whose network component is the CREG's. Only the
delivery year's own sheet counts here: Fluvius's area sheet of that year
(`held_area_terms`), Brugel's final sheet (`own_network_terms`), or a CWaPE
grid that began in that year, the transport grid on its own. The sheet of
another year would bill what the card already prints or a year the month
was not billed in, so until the month's own is out the card's table stands,
as it does for a year with no sheet to read: Fluvius's area sheets go back
to 2023 for Antwerpen, Limburg and West and to 2025 for the other areas,
Brugel serves no final sheet for 2025, and the CWaPE's grids are read from
2026 (`FIRST_YEAR`, `cwape.py`). The tick
reads the running year's sheet for such an entry only, and on 31 December the
next year's, off which its table bills the hours of 1 January
(`_ensure_network_sheets`, `coordinator_tick.py`), the backfill each
year it walks, an earlier contract's card each year of the contract it
does not price (`_delivery_year_sheets`, `period_cards.py`), and both
comparison pages the running year's for a quoted card (`_resolve_quoted`,
`compare_household.py`), all through
`ensure_delivery_year_sheet` (`snapshot_resolve.py`), and the sheet
figures are in the stamp the coordinator re-resolves on (`sheet_network`),
so a sheet read after the card reaches it on the next tick.

Wase Wind's cards print no network table at all, so its reader takes every
area's off these sheets for the card's year (`ensure_area_terms`,
`held_area_terms`), grossed at the VAT rate the card states, and refuses the
card while an area has none. Until Fluvius lists the year's sheets the year
before's stand in, and the card says so through `network_year`, so a month of
the later year takes its own sheet once it is read, as on Belvus's.

### Caching and failure

`ensure_tariff_sheet` runs in the tick of a Flemish entry, before the card
is resolved, and for every year a backfill window spans, and so does
`ensure_analog_surcharge` on an analog meter, or for a year with days before
the recorded replacement of one, and for every year an earlier
contract held on one covers, before it is priced or backfilled
(`ensure_period_analog_rates`). It reads the year before off
the same listing when the listing has no sheet for the year yet, or the one it
has no longer reads, which leaves a layout change last year's rate rather than
none:
`cached_analog_surcharge` answers the year's figure, else the latest earlier
one held, never a later one. The listing is kept five minutes, and so is a
failure to fetch it (`_fetch_listing`): the sheets one tick or one backfill
reads are found from one download, and a Fluvius that does not answer costs
one timeout, after which nothing more is asked, the year before included. A
sheet read is held for the life of the process; a failure is held for six
hours. A year's sheet the listing links that does not read, or whose page no
longer links a workbook, is logged as a warning, as an area's is: a reader to
fix. A next year not listed yet is a debug line, since it heals once Fluvius
publishes it, and so is a closed year. The running year's missing from the
listing is a warning too (`_log_unlisted`): 2026's and 2027's were up before
those years began, so by then its page is named another way, as 2027's was,
and the bill goes on at the year before's figures. What was read is also kept in each entry's store (the `fluvius_sheets`
key, `held_table`) and restored before the stored card is resolved, beneath
what the process reads again (`restore`), so a restart while fluvius.be does
not answer bills the figures last read rather than none. An analog meter whose
area sheet is not read is billed the peak-metered kWh rate, its capacity
charge still the flat one, and logged: as a warning for this year's, which
heals once the sheet is read, and quietly for a closed year that has none.
`cached_network_ceiling` answers the ceiling of the year's sheet, else of the
latest earlier sheet held, never a later one: the 2025 and 2026 sheets print
the same figure, so the year before stands in from 1 January until the new
sheet is read, and for a year whose sheet no longer reads. `tariff_sheet_held`
says whether the year's own sheet is held; while it is not, a card printing a
higher ceiling than the one standing in keeps its own, its year's, and a card
printing a lower one or none is given the stand-in. Only before any sheet is
held does `resolve_vreg_network_ceiling` leave the card exactly as printed,
which is what the integration did before the sheet was read.
`capacity_floor_kw` answers the floor of the year's sheet, else of the latest
earlier sheet held, else `VREG_CAPACITY_FLOOR_KW` (`const.py`), for the billed
peak (`coordinator_peak.py`), the minimum the ceiling cannot cut below
(`fees.py`) and the fixed-peak default of the meter step. Nothing
here raises, for the reason `brugel.py` gives. The live check reads this
year's and last year's sheet through the same module, files
`_federal: Fluvius <year> tariff sheet unreadable` when this year's ceiling
or minimum contribution cannot be read, and compares the cards' printed
ceilings against it. It also reads this year's analog kWh rate off each of
the eight area sheets through `read_analog_surcharge`, which raises on a
network error where the integration logs, and files
`_federal: Fluvius <year> analog kWh rate unreadable` when an area's does not
read or lands outside 0 to 0,2 EUR/kWh; a fetch that heals on its own passes,
as for the sheet.

The parser is tested on the 2026 Zenne-Dijle sheet and the 2023 Antwerpen one
as Fluvius served them on 2026-10-19 (`tests/fixtures/fluvius_*.xlsx`), the
other six areas' 2026 sheets as served on 2026-11-14 for Wase Wind's tests, and
`parse_analog_surcharge` was run on every area's sheet of 2025 and 2026 and the
2023 and 2024 sheets of all ten operators of the time. The two wordings of the
pages are tested on the listing as served on 2026-12-08, trimmed to its
publication links (`fluvius_listing.html`), with the 2027 Antwerpen sheet it
linked; the three readers were run on every area's 2027 sheet that day.

## Part 7: Sibelga's network, read from Brugel's tariff sheet (`brugel.py`)

Brugel publishes Sibelga's distribution tariffs once a year as one PDF stating
"prix hors TVA", at
`https://brugel.brussels/publication/document/notype/<year-1>/fr/Tarif-distribution-<name>-<year>.pdf`.
The name was `Elec` for 2026 and is `Electricite` for 2027, so both are asked
(`_sheet_urls`), the later first, and the next only when one answers that it
does not serve the file. A file that fails is asked again after six hours, and
one that does not answer holds the multi-year grid and the year before back for
an hour (`_HOST`), so a Brugel that is down costs one timeout at a time and a
file that never comes does not keep the others from being read. On
2026-12-09 no year before 2026 was served under either name.
Every Brussels entry reads it for the power term of Sibelga's fixed charge
(`ensure_power_term`, `cached_power_term`), which Bolt's cards leave out. A
custom Brussels entry that ticks **Take them from Brugel's tariff sheet**
takes its whole network from the same text (`_parse_network`,
`NetworkTerms`, `cached_network_terms`), so it costs no request of its own.

Every row ends in one figure per column: MT main and backup supply, then BT
with a peak meter, BT without one and BT without metering. A residential
connection is BT without a peak meter, the fourth figure (`_bt_figure`). The
kWh rows of the peak-metered block above carry the same labels and print that
column as a dash, which is how the block a household is billed on is told
apart. The two power-term rows are read as the last figure on the label's line,
from the start of its digits, the gap to it stopping at the next copy of the
label (`_LE13_RE`, `_GT13_RE`): tried from each digit of a long run, or run on
from every label of a line of them, a crafted sheet cost the square of its
length. Read, for 2026, excluding VAT:

| Row | Figure |
| --- | --- |
| heures pleines, kWh HI | 0,0572325 EUR/kWh |
| heures creuses, kWh LO | 0,0343395 EUR/kWh |
| soldes régulatoires | 0 EUR/kWh |
| obligations de service public | 0,0217516 EUR/kWh |
| pensions non capitalisées | 0,0007664 EUR/kWh |
| redevance de voirie | 0,0087329 EUR/kWh |
| impôt des sociétés et autres prélèvements | 0,0054389 EUR/kWh |
| tarifs de transport | 0,0214403 EUR/kWh |
| mesure et comptage | 13,90 EUR/year |
| puissance mise à disposition, up to 13 kVA / above | 47,24 / 94,48 EUR/year |

The five charges per kWh below the table are added to each register's rate,
which is how the cards print them: 0,0939223 EUR/kWh by day and 0,0710293 by
night, the night one also an exclusive-night circuit's, and the metering term
with each band's power term, 61,14 and 108,38 EUR a year. With 6% VAT that is
the 9,96 and 7,53 c/kWh and 2,27 c/kWh of transport every commercial Brussels
card printed in October 2026, and the 64,80 to 64,81 EUR a year those that
print the whole fixed charge print. Every row is required: a sheet that
stops printing one, or prints it under another label, gives no network and the
entry keeps the figures it typed, rather than billing a network short of a
charge. Refused too: a night rate above the day one, a rate above 0,5 EUR/kWh,
and a metering term outside 1 to 500 EUR a year. The Brugel OSP fee is not on
the sheet and stays as typed.

Only the final sheet gives the network: the 2025 to 2027 grid that stands in
for the power term prints its later pages' figures apart from their labels.
`cached_network_terms` answers the year's network, else the latest earlier one
held, never a later one. Nothing Brugel's module reads is kept over a restart,
and Brugel has no listing to find the year before on, so `ensure_custom_network`
(`snapshot_resolve.py`) reads the year before's sheet when the year's network
is not held: from 1 January until the new sheet is out, last year's stands in.
The tick asks for this year, and on 31 December for the next one too, the
backfill for every year its window spans and
`ensure_period_analog_rates` (`contract_periods.py`) for every year an earlier
custom contract covers. `_resolve_brugel_network` (`snapshot_resolve.py`) puts
the figures on the basis the entry typed on (`on_card_basis`), before
`resolve_brussels_power_term`, which then leaves the yearly charge alone since
the band above 13 kVA is set. The live check reads the sheet through
`read_network_terms`, which raises where the download or the reader fails,
and holds it to the cards, and the card archive keeps each month's in
`network.json`, which stands in for a month until its own year's final
sheet is read, ahead of an earlier year's.

The parser is tested on the 2026 sheet as Brugel served it on 2026-11-05
(`tests/fixtures/brugel_elec_2026.pdf`) and the 2027 one as served on
2026-12-09 (`tests/fixtures/brugel_elec_2027.pdf`): 54,30 and 108,59 EUR a year
of power term, 15,21 of metering, 0,096929 EUR/kWh by day and 0,0725733 by
night with the charges below the table, and 0,0239311 of transport.

## Part 8: a Walloon operator's network, read from the CWaPE's approved grids (`cwape.py`)

The CWaPE approves each Walloon operator's periodic tariffs and publishes them
year by year as a workbook and a PDF, "Tarifs périodiques de distribution
d'électricité - Prélèvement", beside one grid for the transport costs every
operator re-invoices, "Tarifs de refacturation du transport". A custom Walloon
entry that ticks **Take them from the CWaPE's tariff grid for my operator**
takes its network from them instead of typing it.

Both are found through the documents service the CWaPE's tariff page is built
from: `https://www.cwape.be/rest/documents?_format=json` with
`documents_types[]=202` (an operator's tariffs for consumption) and `210`
(transport), close to 2 MB of JSON parsed off the event loop (`parse_listing`):
1,9 MB for 496 documents on 6 November 2026, growing by 50 to 110 KB a year.
`json.loads` builds some twenty times what it reads, and a 63 MiB body took
14,7 s and 1,7 GB, so a listing past 8 MiB (`_MAX_LISTING_CHARS`) is refused
before it is parsed.
Each record carries its type, its operator (`field_grd`: 213 AIEG, 214 AIESH,
453 ORES, 225 RESA, 224 REW, 452 all of them), the years it applies to
(`field_date_application`, `2026 - 2026`) and its file. The operator's file
name is checked against its id (`_names`), so an id that came to mean another
operator is not billed for it. Only records for one year are read, and only
from 2026, the first year of the 2026 to 2029 tariff structure with its Impact
bands: the 2025 grids print another layout, and a month of a year before
2026 is billed on the running year's grids where the entry read them.

A grid the CWaPE approves again is listed beside the one it replaces, with
the same type, operator and years: on 30 November 2026 AIESH's and RESA's 2027
to 2029 grids were published again, and AIESH's July 2025 grid for 2027 billed
0,0053442 EUR/kWh short of the new one on every register and band. So each
record also carries the day it was published, the date in the creation field
of the teaser the listing renders (`rendered_entity`), and each grid read
carries it too (`published`). Every grid listed for a year is still read,
since a later publication may cover another part of the year: the 2016
transport grid was published for January, then one for February to
December a month later; 2017's for January and February, then March to
December; 2025's for the whole year, then one from 1 March; and AIEG's,
AIESH's and REW's 2023 grids for March to December, then January and
February the day after, where ORES's and RESA's 2023 grids each cover the
whole year. Between grids beginning on the same day the one published last is
billed (`valid_on`), so the one replaced bills only while its successor has
not read. A file corrected goes in the record of the first and keeps its date,
as the workbook RESA's 2028 grid gained in December 2026 did: of two grids of
one day the one read last is billed. A process that read the replaced grid
holds a year it covers, so each operator's year asks the listing again once a
day (`_RELIST_S`, `_checked`) for a grid published since. Each day's grid is
read off its workbook, else its PDF: RESA's new 2028 electricity grid was
first published as a PDF alone, beside the workbook of the one it replaces.
The workbook it gained prints `#REF!` for the days it is valid and gives no
grid, so a day's PDF is read too where none of its workbooks gave one
(`_grid_documents`), and not where one did, since it would be billed as the one
read last. The eleven grids of 2026 to 2028 published as both agree to the
rounding the PDF prints at.
RESA lists its 2028 gas grid among these,
titled as electricity, so a file named "GAZ" is left out.

An operator's grid is read off its workbook (`parse_grid`), the sheet titled
"Prélèvement basse tension": the first is the higher voltages', with the same
labels and codes. A workbook is opened through the bounded zip reader of
`synergrid.py`, on a budget of 2 MiB inflated (see
[what a workbook may unpack to](#what-a-workbook-may-unpack-to)), and a sheet
it lists more than once is read once, at its first listing: each listing was
a parse of its own, and 22 KB listing one sheet 2000 times ran 234 s. REW publishes its workbook in the old binary `.xls` format no
reader here opens, so its PDF's low-voltage page is read instead, through
pdfplumber (`extract_pdf_text_layout`), which keeps each row whole. Each row is
split at its market code (`E210` and the like) into its label and its figures,
one per column, "Configuration tarifaire incitative" then "standard":

| Row | Code | Column |
| --- | --- | --- |
| Heures normales, pleines, creuses | E210 | standard, the last |
| Heures PIC, MEDIUM, ECO (rouges, orange, vertes on AIESH's grids of 30 November 2026) | E210 | incitative, the first |
| Exclusif de nuit | E210 | the only one |
| Terme fixe | E270 | standard, the last |
| Tarif prosumer | E250 (E260 at REW) | the only one |
| Obligations de service public, redevance de voirie, impôt sur les sociétés, autres impôts, soldes régulatoires | E215, E891, E850, E890, E410 | the only one |

The five charges are added to every rate per kWh, which is how the cards print
them. AIEG prints its other local taxes as "V", variable by municipality, which
the CWaPE's summary bills as nothing, and so does this. With 6% VAT the five
operators' 2026 rates are the CWaPE's own summary of the 2026 tariffs to the
rounding it prints at, 0,00001 c/kWh: on ORES 11,98070 c/kWh single, 13,27278
and 7,38666 by day and night, 16,57474, 10,83219 and 5,08965 in the Impact
bands. The fixed terms are the summary's to the cent: AIEG's 18,39 and AIESH's
16,91 EUR a year are 19,49 and 17,92 with VAT, as all but one of the cards of
January 2026 print them, a cent under the summary's 19,50 and 17,93, which
that one prints. The prosumer rates with VAT are those the cards print, 85,84
EUR per kVA on ORES. Every rate is
required: a row the grid stops printing refuses it, as a night rate above the
day one, the Impact bands out of order or a figure out of bounds do.

The transport grid is read off its workbook (`parse_transport`): the "Heures
normales" rate under `E520` in its last column, "Tous les raccordements", which
every low-voltage connection without a peak meter is billed, with the three
rates below it, `E976` (renewables support), `E930` (public domain surcharge)
and `E650` (regulatory balances), each the last of its row: 0,0258728 EUR/kWh
for 2026, the summary's 2,74252 c/kWh with VAT. In 2025 it changed on 1 March,
and the CWaPE published a grid for each period.

Each grid states the days it is valid ("Période de validité : du 01.01.2026 au
31.12.2026"). `cached_network` answers the grid valid on the delivery month,
else the latest that began before it, never one that begins after, and the same
for the transport grid, so from 1 January until a year's grids are read the
year before's stand in, and each stands on its own: on 2 December 2026 the
CWaPE lists every operator's 2027 grid but no 2027 transport grid, so the
2026 transport grid is billed beside each operator's 2027 grid until it is.
`ensure_network` reads what is not held, once per document for the life of the
process, the listing and a document that did not read being kept six hours (one
that does not answer keeps the others waiting for an hour, since all are on one
site, and they are asked before it is again),
its warning showing the document's address as the listing gives it escaped and
cut to 500 characters, and the error cut too; and
where a year's documents do not cover every month of it, it reads the year
before's of the kind that is missing. Once a year has begun, a kind neither
listed nor held for it is logged as a warning, once per listing read
(`_warn_of_unlisted`): the CWaPE is late, as with 2024's transport grid of
20 February 2024, or names or files it another way. A grid valid for part of the year is
billed every month after it as the latest begun, and the year counts as not
covered, so the listing is asked again every six hours for a grid that would
take over: RESA's 2027 workbook of July 2025 said its low-voltage sheet was
valid until 31 January 2027, its other sheet and its PDF until 31 December,
and its grid of 30 November 2026, valid all year, replaced it.
`_resolve_cwape_network` (`snapshot_resolve.py`) puts every
register and Impact band, the fixed term and the prosumer rate on the basis the
entry typed on (`on_card_basis`); the entry's meter and tariff mode decide
which it bills, and `fees.py` bills no fixed term on Impact. The live check
reads every operator's grid and the transport grid through `read_listing` and
`read_network`, which raise where the integration logs, and holds them to the
cards. The card archive reads them through `read_grids` and `read_transports`
and keeps each month's in `network.json`, off both grids or not at all, since
a month written off one alone would leave the other's fields out. Until a
year's transport grid is listed the year before's stands in, as it does for
an installation, and the next run after it is listed writes the month again;
a listed one whose read fails, or which no longer reads, keeps the months
written.
A field the month's own grids, as the entry read them, leave unset is taken
from it, ahead of an earlier grid held.

The parser is tested on the five operators' 2026 grids, ORES's and RESA's for
2027 and the 2026 transport grid as the CWaPE served them on 2026-11-05
(`tests/fixtures/cwape_*`), and on the listing of that day trimmed to the
records of 2025 to 2027; and on AIESH's 2027 grids of July 2025 and of 30
November 2026, RESA's new 2027 grid and the two 2025 transport grids as
served on 2026-12-02, with the listing of that day trimmed to the records of
2025 to 2029.

## Part 9: the Flemish energy fund, read from vlaanderen.be (`energy_fund.py`)

### Why it exists

Only a natural person domiciled at the connection is a residential customer for
the Flemish energy fund, and pays nothing. Every other low-voltage connection
pays the non-residential rate, a second home among them. The residential cards
print the domiciled figure, so an entry whose household says on the `domicile`
step that nobody is domiciled at the address (issue #197) needs the other rate.
Most Flemish cards print it, under as many labels ("sans domicile",
"niet-gedomicilieerd", "Résidence secondaire", "niet-residentieel"), but Wase
Wind's print no fund at all and Dots' December 2026 cards still printed 2025's
9,88 for 2026's 10,07, so it is read from the one publisher instead. So does a
professional product no longer sold (Mega's Off-peak Fixed) from the year after its
last card, which prints its own year's rate.

### What it fetches and how

`ENERGY_FUND_URL` (`const.py`), the Flemish government's "Tarief van de
bijdrage energiefonds" page, a table with a column per calendar year (2023 to
2027 on 10 December 2026) and a row per category. `parse` finds the table
holding a header row of "Tarief in euro per maand (YYYY)" cells and the row
labelled "Niet-residentiële afnemer", and refuses a table where the two do
not pair up, the years are not ascending or a rate falls outside 1 to 100 EUR
a month. Tables, rows and cells are split on their opening tags rather than
matched to their closing ones, so a page of unclosed tags costs one pass, and
the page is read under a 1 MiB cap (it runs to 84 KB).

### Caching and failure

The card archive reads the page in its daily run as well (`read_rates`) and keeps
every year it gave in `law.json` under `energy_fund`, a year the page no longer
gives kept as written, and `ensure_energy_fund_archive` reads it daily beside the
page, through `archive_table.py`, where the entry lets the card archive be read.
A year the page gives answers before the archive's.

`ensure_energy_fund` runs in the tick of an entry that may bill the rate alone
(`reads_energy_fund_table`, `contract_periods.py`): one whose own settings or a
contract recorded before a switch say nobody is domiciled at the connection,
an Engie Empty House entry included, since its comparison quotes bill it. It
runs before the card is resolved, once a day under one lock, so entries
ticking together read the page once. A failure keeps what is held and is
retried after six hours. A page that comes back and does not read logs a
warning every time, since a new year waits on it; one that does not come back
logs one only while nothing is held, since the card's own figure is billed
until a year has been read. A read that holds no rate for the running year, as on a
1 January before the page lists it, logs a warning as well, once with each
daily read. The table is held per year for the process, kept in the entry's
store (the `energy_fund` key) and restored only into a year nothing holds
yet. `resolve_domicile` bills the rate of the delivery month's year, so a
month of 2026 takes 10,07 and one of 2027 10,61, and `_reresolve_snapshot`
stamps the running year's rate, so a page read after a restart reaches the
card in hand on the same tick.

The parser is tested on the page as served on 2026-12-10
(`tests/fixtures/vlaanderen_energiefonds_tarief.html`).
