# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""The ranking, as a record and as the text a step renders.

One row per candidate, the table they print as, the bar charts beside it and
the notes that qualify them: what the card did not print, what the what-if
overrode, how old the figures are. Kept apart from the arithmetic so a
wording change cannot touch a bill.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .const import SOLAR_REGIME_COMPENSATION, SOLAR_REGIME_INJECTION
from .markdown_text import escape_markdown
from .year_gaps import YTD_NO_CARD, YTD_NO_INDEX


def _populate_charts(
    placeholders: dict[str, str], *, current_label: str, compare_label: str
) -> None:
    """Render the annual / YTD bars from the numeric placeholders.

    Reads the ``current_annual`` / ``compare_annual`` (and YTD pair)
    placeholders and replaces ``annual_chart`` / ``ytd_chart`` with a
    two-row bar visualisation. Leaves them empty when either side is
    "-" so the result page still looks clean for the no-quote-yet
    case (e.g. fetch failed)."""
    for prefix, chart_key in (("annual", "annual_chart"), ("ytd", "ytd_chart")):
        cur = placeholders.get(f"current_{prefix}", "-")
        cmp_ = placeholders.get(f"compare_{prefix}", "-")
        if cur == "-" or cmp_ == "-":
            continue
        try:
            cur_v = float(cur)
            cmp_v = float(cmp_)
        except ValueError:
            continue
        placeholders[chart_key] = _bar_chart(
            ((current_label, cur_v), (compare_label, cmp_v))
        )


def _bar_chart(values: Sequence[tuple[str, float]], width: int = 20) -> str:
    """Two-row unicode bar chart, both rows scaled against the larger
    value so the visual ratio matches the numeric one. Labels are
    padded so the bars line up.

    Takes an ORDERED SEQUENCE of pairs, not a mapping. Keyed by label, two
    sides carrying the same label collapsed into one row - and into the wrong
    one, because the second value overwrote the first while the first label
    survived. Comparing two contracts from one supplier did exactly that, and
    it became the common case once the picker started offering the user's own
    contract.

    Negative-billing cases (a large solar credit) are clamped to zero for the
    bar only; the EUR values still render so the sign stays visible.
    """
    if not values:
        return ""
    max_v = max(max((v for _, v in values), default=0.0), 1.0)
    label_w = max(len(k) for k, _ in values)
    rows: list[str] = []
    for label, v in values:
        bar_v = max(v, 0.0)  # negative annuals (huge solar credit) clamp to empty
        filled = round((bar_v / max_v) * width)
        filled = max(0, min(width, filled))
        bar = "█" * filled + "░" * (width - filled)
        rows.append(f"  {label.ljust(label_w)} {bar} {v:.0f} EUR")
    return "\n".join(rows)


def _row_label(supplier_label: str, contract_label: str) -> str:
    """One row's name, de-duplicated against its supplier.

    Some suppliers put their own name in the product ("Eneco Zon & Wind Vast")
    and some do not ("Fix"), so joining unconditionally reads as "Eneco Eneco
    Zon & Wind Vast" for one half of the table and correctly for the other.

    No truncation. The name used to be elided to a fixed width so columns
    lined up inside a code fence, which cost exactly the tails these names
    disambiguate on - Agilior Online GREEN against Agilior Online. The table
    is wrapping markdown now, so the full name fits however narrow the screen.
    """
    if contract_label.lower().startswith(supplier_label.lower()):
        return contract_label
    return f"{supplier_label} {contract_label}"


@dataclass(frozen=True)
class IndexGaps:
    """The index a side's card names that its quote could not resolve, by cause.

    ``load``: an energy index weighted by the Synergrid load profile, priced on
    the plain monthly mean because no load profile is held, or at the rate the
    card prints where its feed-in has to follow it. ``solar``: a
    feed-in index weighted by the solar profile, credited at the index the
    card was printed at because no solar profile is held. ``day_ahead``: a
    feed-in that settles on a month of the day-ahead price, credited the same
    way because the household has no day-ahead source, which no profile would
    change. The first two are only asked with a source.
    """

    load: bool = False
    solar: bool = False
    day_ahead: bool = False

    @property
    def profile(self) -> bool:
        """Whether a profile, of either kind, is what the side lacked."""
        return self.load or self.solar


# What a contract's year so far lacks where it is left out: a card of one of
# its months, the index one settles on, or, for every contract but the
# household's own, a meter history that covers the year. Or, for all of them
# and until it is asked again, an answer of the recorder.
YTD_METERS = "meters"
YTD_UNREAD = "unread"

_YTD_GAPS = {
    YTD_NO_CARD: (
        "the card of one of this year's months is in no archive your entry "
        "reads, could not be read just now, or has no price for your home"
    ),
    YTD_NO_INDEX: (
        "a month of it settles on day-ahead prices or a Synergrid profile that "
        "are not held here, or on a formula its card does not print (an ENTSO-E "
        "key or the keyless setting usually brings in the day-ahead of the last "
        "months only)"
    ),
    YTD_METERS: (
        "an earlier contract this year read other meter sensors or ran on "
        "another kind of meter (analog or digital)"
    ),
}
# The two that belong to a contract, tagged on its row. The meters are the
# household's, so the table says that once under the rows.
_YTD_TAGS = {YTD_NO_CARD: "`NO CARD`", YTD_NO_INDEX: "`NO INDEX`"}


# Said once, for the household's own year and the others alike.
_YTD_NOT_READ = (
    "no year to date is shown, as Home Assistant's recorder did not answer for "
    "your meters (it is busy, or not running)"
)


def _ytd_left_out(gap: str, label: str = "") -> str:
    """Why the year to date of ``label``, a contract quoted on its own, or of
    every other contract, is left out, for a page's note."""
    whose = f"{label}'s" if label else "the alternatives'"
    return f"{whose} year to date is left out, as {_YTD_GAPS[gap]}"


# The household's own is its sensor's figure, shown where a month of it stands
# on something else and left out where days of it are on no bill
# (``compare_year._YearMixin.own_year``). ``{sensor}`` says so, but for a solar
# regime picked on the page, which the sensor does not bill.
_OWN_YTD_STANDS_IN = {
    YTD_NO_CARD: (
        "your own year to date bills at least one month on another month's "
        "card{sensor}, since that month's own is in no archive your "
        "entry reads, or could not be read just now"
    ),
    YTD_NO_INDEX: (
        "your own year to date bills at least one month at another index than "
        "its own{sensor}, since that month settles on day-ahead "
        "prices or a Synergrid profile your entry does not hold, or on a "
        "formula its card does not print, or since your net on compensation is "
        "spread on that profile"
    ),
}
_OWN_YTD_LEFT_OUT = {
    YTD_NO_CARD: (
        "your own year to date is left out, as at least one month of it could "
        "not be billed: its card is missing, could not be read or has no price "
        "for your home"
    ),
    YTD_NO_INDEX: (
        "your own year to date is left out, as a day or more of it settles on "
        "day-ahead prices that your entry does not hold{sensor}, or as "
        "compensation picked on this page nets on a Synergrid profile that is "
        "not held here"
    ),
}


def _own_year_note(gap: str, *, shown: bool, billed: bool = True) -> str:
    """What the household's own year to date stands on for want of ``gap``, or
    why it is not ``shown``. ``billed`` is whether its sensor bills the regime
    the year is quoted on."""
    sensor = (
        ", as its sensor does"
        if shown
        else ", and its sensor's figure lacks it too (a key typed on this page "
        "prices the alternatives only)"
    )
    return (_OWN_YTD_STANDS_IN if shown else _OWN_YTD_LEFT_OUT)[gap].format(
        sensor=sensor if billed else ""
    )


@dataclass(frozen=True)
class RankedRow:
    """One line of the ranking, already priced or explicitly not.

    ``annual`` is None when the row could not be priced, and ``status`` says
    why in the household's own terms. A row that failed is not dropped: a
    missing row reads as "not competitive", which is the one thing it does not
    mean.
    """

    label: str
    annual: float | None
    ytd: float | None = None
    status: str = ""
    is_own: bool = False
    # Priced off the card archive's OCR reading, because this supplier
    # publishes its card as page images and no parser can read one. A price
    # rather than no price, but a reading, and the row says so: a figure you
    # might switch supplier over must not hide where it came from.
    read_by_ocr: bool = False
    # The card is indexed on the running month or quarter, which has not
    # settled yet (``compare_engine._provisional``), so its figure is priced
    # on a value the period may still move: the printed rate, computed on an
    # earlier month's index, or the running mean. Marked ``~``, as the gas
    # integration marks such a price.
    provisional: bool = False
    # The household sells its export and the figure holds no credit for it: the
    # card prints no feed-in price, or pays a per-slot spot-indexed one short
    # of a full year of day-ahead and of the household's export, as the
    # projection leaves it out. The figure is
    # high by a year of that credit, and the row says so rather than ranking
    # beside cards that are credited as though its feed-in paid nothing.
    feed_in_uncredited: bool = False
    # The card prices a direct-debit payer differently and the entry holds no
    # answer, because the household's own card never asks, so the row is
    # priced as not paying by direct debit. On Mega Smart Fixed in Wallonia,
    # whose ristourne went to a direct-debit payer alone up to September 2026,
    # that was about 429 EUR a year too dear, and the row says so rather than
    # ranking on a guess.
    direct_debit_assumed: bool = False
    # The card names an index weighted by a Synergrid profile that was not
    # held, so its energy was priced on the plain monthly mean, or its
    # SPP-indexed feed-in at the index it prints at (``IndexGaps.load`` or
    # ``.solar``). Only the nightly ranking downloads one, and only for a
    # household with a day-ahead source; a dialog reads what is held.
    profile_missing: bool = False
    # The card's feed-in settles on a month of the day-ahead price and the
    # household has no day-ahead source, so it was credited at the index the
    # card prints at (``IndexGaps.day_ahead``). No profile would change that. Not
    # a tag: the cause is the household's, so the table says it once under the
    # rows, and keeps the fact with a stored ranking to say it there too.
    day_ahead_missing: bool = False
    # The card bills each slot at the day-ahead price, so the row holds the
    # prices of the day it was ranked for a whole year.
    dynamic: bool = False
    # What the row's year to date lacks (``YTD_NO_CARD``, ``YTD_NO_INDEX``,
    # ``YTD_METERS`` or ``YTD_UNREAD``) where the pass left it out, "" where it
    # filled it or was not asked. Beside a figure, which is the household's own
    # row alone, what a month of it stands on something else for want of.
    ytd_gap: str = ""


@dataclass(frozen=True)
class DailyCompare:
    """The result of one scheduled ranking, as the sensor publishes it.

    Holds the rows rather than a rendered table: the sensor exposes numbers
    for automations to read and the dialog renders the same rows through
    ``_ranking_table``, and formatting it here would give the two different
    answers to the same question.

    ``own`` is None on a cold entry whose own card has not resolved yet. The
    ranking is still worth publishing then: the alternatives rank against
    each other, but there is no saving to state, so the sensor reads unknown
    rather than claiming zero.

    ``inputs`` is the digest of the entry's settings the sweep started under
    (``coordinator_persist.settings_digest``). A restart restores the ranking
    only under the same settings: a settlement, meter, regime or DSO mode
    edited since reloads the entry with the same supplier and contract, and
    re-prices both sides or moves the household to another group of
    candidates.

    ``basis`` is the volume the rows were priced on and where it came from
    (``_ranking_basis``): a home with no meter wired is ranked on the default
    3.500 kWh, which nothing else in the ranking says.
    """

    rows: tuple[RankedRow, ...]
    own: float | None
    priced: int
    total: int
    ran_at: datetime
    inputs: str = ""
    basis: str = ""

    @property
    def current_rows(self) -> tuple[RankedRow, ...]:
        """The rows, without the year-to-date figures of a year now over: they
        are shown as this year's so far, and on 1 January the night's are not."""
        if dt_util.as_local(self.ran_at).year == dt_util.now().year:
            return self.rows
        return tuple(replace(row, ytd=None, ytd_gap="") for row in self.rows)

    @property
    def cheapest(self) -> RankedRow | None:
        """The best-priced alternative, or None if nothing priced.

        Excludes the household's own row: "the cheapest contract available to
        you" is a question about the alternatives, and answering it with your
        own contract when yours happens to win would report a saving of zero
        against itself.
        """
        priced = [r for r in self.rows if r.annual is not None and not r.is_own]
        if not priced:
            return None
        return min(priced, key=lambda r: r.annual if r.annual is not None else 0.0)

    @property
    def saving(self) -> float | None:
        """Yearly euro the cheapest alternative would save, or None.

        Negative is a real answer and is left signed: it means nothing on the
        market beats what the household already has, which is what somebody
        checking a comparison sensor most wants to be told.
        """
        best = self.cheapest
        if best is None or best.annual is None or self.own is None:
            return None
        return self.own - best.annual


def _eur(value: float) -> str:
    """A euro amount in the Belgian convention, comma for the decimal."""
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


# The tag on a ranking row whose feed-in credit was left out, and the start
# of the line under the table that says what it means.
_NO_FEED_IN = "`NO FEED-IN`"
# A row priced on an index its month or quarter may still move.
_PROVISIONAL = "~"
# The same for a row priced as not paying by direct debit for want of an answer.
_NO_DIRECT_DEBIT = "`NO DIRECT DEBIT`"
# And for a row priced without the Synergrid profile its card's index names.
_NO_PROFILE = "`NO PROFILE`"


def _no_day_ahead(own: bool, others: bool, *, billed: bool = True) -> str:
    """What a household with no day-ahead source is told once, under the
    ranking and in a quote's note, rather than per row: every month-indexed
    feed-in is at the index the month's card was printed at, the own one on
    the formula it signed, which is a fact about the household and not about
    any one card.

    ``own`` is whether the household's own contract is one of them, which it
    is only when its own feed-in settles on a month: one fixed for the term
    is credited exactly as the card says, and naming it read as though its
    own figure were a stand-in too. ``others`` is whether any other contract
    is. The own side reads only the entry's own source, as its sensor does,
    so a key typed on the page resolves the others and leaves the own one at
    that index: said of every feed-in, the note was wrong, and left
    out, the page showed a contract costing more than itself unexplained.
    ``billed`` is whether the sensor bills the regime quoted: under one picked
    on the page the own side reads what the others do.
    """
    if not others:
        return (
            "your own contract's feed-in, indexed on a month, is credited at "
            "the index this month's card was printed at, "
            + ("as its sensor credits it " if billed else "")
            + "without a day-ahead source (an ENTSO-E key or the keyless setting)"
            + (" of its own" if billed else "")
        )
    note = (
        "without a day-ahead source (an ENTSO-E key or the keyless setting) "
        "every feed-in indexed on a month is credited at the index this month's "
        "card was printed at"
    )
    return f"{note}, your own contract's included" if own else note


def _signing_note(month: date) -> str:
    """What the own side of a quote or a ranking lacks while the card its
    contract was signed on cannot be read. Not what stands in for it, which is
    this month's card, the signing month's where only the day's was not read,
    or the prices typed off the contract."""
    return (
        f"the card of {month:%m/%Y}, on which your contract was signed, could "
        "not be read just now, so your own contract is priced without it: try "
        "again later"
    )


def _ranking_basis(
    household: Mapping[str, str], *, metered: bool, unread: date | None = None
) -> str:
    """The volume a ranking is priced on, as the one-off quote states it.

    ``household`` is the household half of the quote's placeholders,
    ``metered`` whether any consumption was read for this year and ``unread``
    the signing month whose card could not be (``signing_card_not_read``).
    """
    basis = (
        f"Priced on a year of {household['annual_kwh']} kWh consumed "
        f"({household['consumption_source']})."
    )
    if household["solar_note"]:
        note = household["solar_note"]
        basis += f" {note[0].upper()}{note[1:]}."
    if not metered:
        basis += (
            " No consumption is read for this year, so a YTD figure holds fees alone."
        )
    if unread is not None:
        note = _signing_note(unread)
        basis += f" {note[0].upper()}{note[1:]}."
    return basis


def _ranking_table(
    rows: Sequence[RankedRow],
    *,
    basis: str = "",
    deferred: int = 0,
    ran_at: datetime | None = None,
) -> str:
    """The ranking, as wrapping markdown rather than an aligned block.

    It was a fixed-width table inside a code fence, which a Home Assistant
    dialog renders monospace and never wraps: 68 columns meant scrolling
    sideways to read a row, which on a phone makes the page unusable. Markdown
    reflows to the dialog, so the same rows are readable at any width and the
    contract names no longer have to be elided to keep columns aligned.

    The price leads each line so it survives a wrap: a long name pushes to the
    next line, the figure being compared does not.

    No emphasis markers anywhere in a row. Bold and italics were reported
    rendering as literal asterisks around the amounts, and a price wearing
    stars reads worse than a plain one either way, so the row carries no
    markup a renderer can leak.

    Rows that priced are sorted and numbered; rows that did not follow
    underneath saying why, because dropping them reads as "not competitive"
    and losing them silently is how a sweep looks complete when it is not.
    """
    priced = sorted(
        (r for r in rows if r.annual is not None),
        key=lambda r: r.annual if r.annual is not None else 0.0,
    )
    unpriced = [r for r in rows if r.annual is None]
    if not priced and not unpriced:
        return ""

    # Every gap is measured against the household's OWN contract, not against
    # the cheapest row. "How much would I save by switching" is the question
    # being asked; "how far is this from the best offer" is a different one
    # the reader can already see from the order. The own row is in the list
    # for the same reason: a ranking that does not show you where you
    # currently sit cannot answer either question.
    own = next((r.annual for r in priced if r.is_own), None)
    out: list[str] = [basis, ""] if basis else []
    for n, row in enumerate(priced, 1):
        annual = row.annual if row.annual is not None else 0.0
        line = f"{n}. {_eur(annual)} EUR - {row.label}"
        if row.provisional:
            line += f" {_PROVISIONAL}"
        if row.is_own:
            # Inline code, which the dialog paints as a filled band: in a
            # list this long the row you are comparing everything against
            # has to be findable without reading. Two words and no more,
            # because inline code is monospace and does not wrap, which is
            # what made the old fenced table scroll sideways.
            line += " `YOUR CONTRACT`"
        elif own is not None:
            delta = annual - own
            # Signed, and the sign is the point: a minus is money saved.
            line += f" · {'+' if delta > 0 else ''}{_eur(delta)}"
        if row.ytd is not None:
            line += f" · YTD {_eur(row.ytd)}"
        elif row.ytd_gap in _YTD_TAGS:
            line += f" · YTD {_YTD_TAGS[row.ytd_gap]}"
        if row.read_by_ocr:
            line += " `OCR`"
        if row.feed_in_uncredited:
            line += f" {_NO_FEED_IN}"
        if row.direct_debit_assumed:
            line += f" {_NO_DIRECT_DEBIT}"
        if row.profile_missing:
            line += f" {_NO_PROFILE}"
        out.append(line)
    if any(row.provisional for row in priced):
        out.append("")
        out.append(
            f"{_PROVISIONAL} a provisional price: its card is indexed on the "
            "running month or quarter, which may still move it."
        )
    if any(row.dynamic for row in priced):
        mine = any(row.is_own and row.dynamic for row in priced)
        out.append("")
        out.append(
            "A contract billed at the day-ahead price of each hour"
            f"{', yours included,' if mine else ''} holds the prices known "
            "on the day of this ranking for the whole year, so its figure moves "
            "from one day to the next. The one-off quote prices it on the past "
            "year's day-ahead prices once those are held."
        )
    if any(row.feed_in_uncredited for row in priced):
        out.append("")
        out.append(
            f"{_NO_FEED_IN} feed-in not credited: the card prints no price for "
            "it, or one that follows the day-ahead price per slot while a year "
            "of day-ahead and of your export is not held yet. That figure is "
            "high by a year of what the contract pays for it."
        )
    if any(row.direct_debit_assumed for row in priced):
        out.append("")
        out.append(
            f"{_NO_DIRECT_DEBIT} priced as not paying by direct debit: this card "
            "rewards a direct-debit payer and your entry does not say how you "
            "pay. Quote it on its own to answer, since a whole ristourne can "
            "depend on it."
        )
    if any(row.profile_missing for row in priced):
        out.append("")
        out.append(
            f"{_NO_PROFILE} its card weights an index by a Synergrid profile "
            "this installation has not downloaded: an energy index is then "
            "priced on the plain monthly mean, a feed-in one credited at the index "
            "this month's card was printed at. The daily ranking downloads the "
            "profiles for an entry with an ENTSO-E key or the keyless setting. A "
            "Bolt variable card needs both profiles to credit your feed-in, and is "
            "priced whole at the quarter it prints without one of them, unless you "
            "are on such a card yourself: your sensors keep its energy on this "
            "month, and the others are priced the same way."
        )
    if any(row.day_ahead_missing for row in priced):
        note = _no_day_ahead(
            any(r.is_own and r.day_ahead_missing for r in priced),
            any(not r.is_own and r.day_ahead_missing for r in priced),
        )
        out.append("")
        out.append(f"{note[0].upper()}{note[1:]}.")
    left_out = {row.ytd_gap for row in priced if row.ytd is None}
    for gap, tag in _YTD_TAGS.items():
        if gap in left_out:
            out.append("")
            out.append(f"{tag} no year-to-date figure: {_YTD_GAPS[gap]}.")
    for gap, note in (
        (YTD_METERS, _ytd_left_out(YTD_METERS)),
        (YTD_UNREAD, _YTD_NOT_READ),
    ):
        if gap in left_out:
            out.append("")
            out.append(f"{note[0].upper()}{note[1:]}.")
    for row in priced:
        if row.is_own and row.ytd_gap in _YTD_TAGS:
            note = _own_year_note(row.ytd_gap, shown=row.ytd is not None)
            out.append("")
            out.append(f"{note[0].upper()}{note[1:]}.")

    if unpriced:
        out.append("")
        # A status can quote what a supplier's server answered, and the page
        # is markdown.
        for row in unpriced:
            out.append(f"- {row.label} - {escape_markdown(row.status)}")
    if deferred:
        out.append("")
        out.append(
            f"{deferred} more not priced yet. Tick the box to go on: the cards "
            "read so far are kept, and the slowest are left for last."
        )
    if ran_at is not None:
        # A stored ranking has to date itself. Tariff cards move about once a
        # month so a night-old table is almost always current, but a reader
        # who just watched a supplier republish needs to know this one did
        # not, and which of the two they are looking at.
        out.append("")
        out.append(
            "Ranked "
            + dt_util.as_local(ran_at).strftime("%d/%m at %H:%M")
            + ". Tick the box to price it again now."
        )
    return "\n".join(out)


_VOLUMES_CLAUSE = (
    " Yearly volumes entered by hand, so the year-to-date rows are left "
    "blank: they replay measured meter history, not the figures typed."
)


def _regime_label(regime: str) -> str:
    """Solar regime in the words the result page and the what-if step use.

    Deliberately not the selector's own translated option: these render
    inside a sentence, where "Compensation regime (Wallonia, certified
    before 2024-01-01, until 2030)" does not fit. Every call site prefixes
    a definite article, so each label has to read after "the".
    """
    if regime == SOLAR_REGIME_COMPENSATION:
        return "compensation regime"
    if regime == SOLAR_REGIME_INJECTION:
        return "injection tariff"
    return "no-solar regime"


def _whatif_note(
    base_note: str,
    *,
    stored_regime: str,
    regime: str,
    baseline_eur: float | None,
    whatif_eur: float | None,
    volumes_typed: bool,
    missing_kva: bool = False,
) -> str:
    """The solar note, prefixed and qualified when a what-if regime is in
    play.

    Returns ``base_note`` untouched when the quote runs on the entry's own
    regime, so an ordinary comparison reads exactly as before.

    The baseline clause exists because, with the regime moving both sides
    together, the printed supplier delta barely shifts, and the number the
    user actually came for: their own contract under the other regime,
    would otherwise appear nowhere. It predates the picker offering the
    user's own contract (e2a52af): picking yourself is now a second route to
    the same answer, and the clause still gives it without the detour.
    """
    if regime == stored_regime:
        # Typed volumes blank the year-to-date rows on their own, without
        # any regime change, so the sentence that explains the blank rows
        # cannot hang off the regime having moved.
        if not volumes_typed:
            return base_note
        return f"{base_note}.{_VOLUMES_CLAUSE}" if base_note else _VOLUMES_CLAUSE[1:]
    note = (
        f"what-if: both sides quoted on the {_regime_label(regime)} "
        f"(your entry is on the {_regime_label(stored_regime)})."
    )
    if base_note:
        note += f" {base_note}."
    if baseline_eur is not None and whatif_eur is not None:
        delta = whatif_eur - baseline_eur
        note += (
            f" On your own contract that is {baseline_eur:.2f} EUR/year as "
            f"configured versus {whatif_eur:.2f} EUR/year under the "
            f"{_regime_label(regime)} ({'+' if delta >= 0 else ''}{delta:.2f} "
            "EUR/year)."
        )
    if volumes_typed:
        note += _VOLUMES_CLAUSE
    if missing_kva and regime == SOLAR_REGIME_COMPENSATION:
        # The prosumer fee is billed per kVA of inverter, so an entry that
        # never set one quotes the compensation regime without it. Say so
        # rather than print a figure that is short by a few hundred euros.
        note += (
            " No inverter capacity is set on this entry, so no Walloon "
            "prosumer fee is included and the figure is that much too low."
        )
    return note + " Your entry is unchanged."


def _unpriced_reason(snapshot: Any, spot: float | None) -> str:
    """Why the alternative of a quote has no price: the day-ahead it is billed
    at was not held nor fetched, or its card did not add up to one."""
    from .providers._rates import DynamicRates, SpotMonthlyRates

    if spot is None and isinstance(snapshot.energy, (DynamicRates, SpotMonthlyRates)):
        return (
            "no day-ahead price was available for the alternative, which is "
            "billed at it: enter an ENTSO-E token, tick the box to go without "
            "one, or try again later"
        )
    return "the alternative could not be priced from its card"


def _vintage_note(
    current: Any, current_label: str, other: Any, other_label: str
) -> str:
    """Named when the two sides are priced off cards of different vintages.

    Every supplier transcribes the same regulated tariffs onto its own card,
    so the two sides of a quote share their DSO and federal overlays only for
    as long as both cards were published under the same rules. Measured
    across twelve Flemish cards, suppliers agree to four decimals on the DSO
    tables and to the last digit on the excise: until a regulatory change
    lands, and then a card published either side of it differs by about
    0,0036 EUR/kWh, four times the ordinary spread between suppliers and
    worth around 13 EUR a year at 3500 kWh.

    That gap belongs to the calendar, not to the offer, so it is disclosed
    rather than corrected: re-pricing one side onto the other's overlays
    would invent a card neither supplier published.

    ``valid_until`` is a real date and sorts. ``publication_label`` is free
    text off the card ('Avril 2026', 'augustus 2026', '04/2026') and does
    not, so it is only ever printed, never compared.
    """
    ours = getattr(current, "valid_until", None)
    theirs = getattr(other, "valid_until", None)
    if ours is None or theirs is None or ours == theirs:
        return ""
    if ours < theirs:
        older, older_snap, newer = current_label, current, other_label
    else:
        older, older_snap, newer = other_label, other, current_label
    printed = getattr(older_snap, "publication_label", "") or ""
    stamp = f" ({printed})" if printed else ""
    return (
        f"{older}'s card{stamp} is older than {newer}'s, so each side carries "
        "the regulated tariffs as they stood when it was published; a levy "
        "change between the two moves a side for a reason that is not its offer"
    )


def _day_ahead_note(snapshot: Any, label: str, *, year: bool = False) -> str:
    """What the yearly figure of a side priced off the day-ahead price holds,
    said on the one-off quote, or "" for a side that is not.

    Linear in the spot, a dynamic card's year bills the year's prices weighted
    by when the household draws, and a month-indexed one each month's index.
    ``year`` says the page priced a dynamic side on the past year held
    (``compare_inputs._draw_year_spot``). Short of a full year of day-ahead
    and of hourly consumption it holds today's prices, and tomorrow's once
    published, for twelve months: Engie Dynamic against a fixed card was 72
    EUR a year dearer on a day at November 2026's level and 521 cheaper on one
    at April's. A month-indexed side holds the month so far, the period its
    card bills. Its "price per kWh" figure is the one the year is priced at.
    """
    from .providers._rates import DynamicRates, SpotMonthlyRates

    energy = getattr(snapshot, "energy", None)
    if isinstance(energy, DynamicRates) and year:
        return (
            f"{label}'s yearly figure prices the whole year at the past year's "
            "day-ahead prices, each hour weighted by what you drew in it"
        )
    if isinstance(energy, DynamicRates):
        return (
            f"{label}'s yearly figure prices the whole year at the day-ahead "
            "prices of today and, once published, tomorrow, since a full year "
            "of day-ahead prices and of your hourly consumption is not held "
            "yet, so it moves from one day to the next"
        )
    if isinstance(energy, SpotMonthlyRates):
        period = "quarter" if getattr(energy, "quarter_indexed", False) else "month"
        return (
            f"{label}'s yearly figure prices the whole year at this {period}'s "
            f"day-ahead index so far, so it moves with the {period}"
        )
    return ""


def _card_caveats(
    snapshot: Any,
    label: str,
    *,
    read_by_ocr: bool = False,
    gaps: IndexGaps | None = None,
) -> list[str]:
    """What one side's card does not say, in the household's own terms.

    Separate from ``_uncredited_note``, which explains a missing injection
    credit. These are caveats about the card itself: a regulated charge it
    does not print, so the estimate beside it is short by a real amount the
    household still pays, or an index it names that a profile not held kept
    from being resolved (``gaps``, which the caller asks of the household). A
    household with no day-ahead source is told that once for the page
    (``_no_day_ahead``), not once per card.

    Returned per side and joined by the caller, so the page names which
    supplier each caveat belongs to rather than hedging the whole quote.
    """
    out: list[str] = []
    if read_by_ocr:
        out.append(
            f"{label} publishes its card as page images, so this quote is "
            "priced off the archive's OCR reading of it"
        )
    from .providers._rates import VariableRates

    energy = getattr(snapshot, "energy", None)
    gaps = gaps or IndexGaps()
    if gaps.load:
        stood_in = (
            "at the rate its card prints"
            if isinstance(energy, VariableRates)
            else "on the plain monthly mean"
        )
        out.append(
            f"{label}'s energy index is weighted by the Synergrid load profile, "
            "which this installation has not downloaded, so it is quoted "
            f"{stood_in}"
        )
    if gaps.solar:
        out.append(
            f"{label}'s feed-in index is weighted by the Synergrid solar profile, "
            "which this installation has not downloaded, so its feed-in is "
            "credited at the index this month's card was printed at"
        )
    # A card whose rate IS the delivery month's index prints one computed from
    # an EARLIER month's and says so, worth 8,1% under in May and 15,4% over
    # in February on the energy leg of the 2026 cards. Most print the previous
    # month's; Ecofix's Flexy prints one to three months back. The entry's own
    # side is resolved against the running month when it has a day-ahead
    # source (``_month_indexed_leg``), and any other when the page holds every
    # day of it so far (``compare_household._on_running_month``). The
    # refreshed leg comes back as SpotMonthlyRates and so carries no
    # month_indexed flag, which is what keeps this off a side that did get it.
    # Bolt's variable card is the same on the quarter, and its refreshed leg
    # keeps quarter_indexed, so that one is asked of the card's own kind. A
    # Bolt card rebuilt on the running month (``register_months``) carries
    # month_indexed, but its rates are that month's own so far, not a printed
    # earlier one, so it takes no caveat.
    if getattr(energy, "month_indexed", False) and not getattr(
        energy, "register_months", False
    ):
        out.append(
            f"{label}'s rate is the one printed on its card, computed on an "
            "earlier month's index"
        )
    elif isinstance(energy, VariableRates) and energy.quarter_indexed:
        out.append(
            f"{label}'s rate is the one printed on its card, computed on last "
            "quarter's index"
        )
    taxes = getattr(snapshot, "taxes", None)
    if taxes is not None and getattr(taxes, "region_connection_fee_unavailable", False):
        # The coordinator raises a repair issue for this on the user's own
        # entry, but that says nothing about a target they are being quoted.
        # Wallonia levies the fee and the supplier passes it through, so a
        # card that omits the row bills short and ranks cheaper for a reason
        # that is not its offer.
        out.append(
            f"{label}'s card prints no Walloon connection-fee row, so its "
            "estimate excludes a charge you would still pay"
        )
    return out


def _uncredited_note(snapshot: Any, label: str) -> str:
    """Why one side of the quote credits nothing for the injected kWh.

    ``_compare_injection_credit`` returns None for two different reasons:
    the card publishes no injection tariff at all, or a spot-indexed
    injection had not enough day-ahead to price against: none for a dynamic
    card, less than a full year of it and of the household's export for any
    other. The first is the true bill only where the supplier pays none, which
    the card may not say; the second understates the credit. Both
    fall through to the no-credit branch of ``_annual_bill``, so without a
    note on the page the two are indistinguishable from a supplier that
    genuinely pays nothing.

    The year is named only on a card whose energy is not dynamic, the one the
    rule applies to. A dynamic card's credit rides the window its energy is
    priced on, so it is left out only when there is none.
    """
    from .providers._rates import DynamicRates

    if getattr(snapshot, "injection", None) is None:
        return f"{label} publishes no injection tariff, so nothing is credited there"
    if isinstance(getattr(snapshot, "energy", None), DynamicRates):
        return (
            f"{label}'s injection is spot-indexed and no day-ahead price was "
            "available, so nothing is credited there"
        )
    return (
        f"{label}'s injection is spot-indexed and not enough day-ahead is held "
        "to price it (a year of it and of your export), so nothing is "
        "credited there"
    )


def _solar_note(
    regime: str, rolling_inj_kwh: float, uncredited: Sequence[str] = (), *, wired: bool
) -> str:
    """One-line description of how solar is folded into the comparison.

    Renders into the result form's description placeholder. Empty for
    the no-solar case so the page doesn't show a misleading label.
    ``uncredited`` carries one clause per side whose injection could not
    be priced, so the page never claims a credit it did not apply. ``wired``
    is whether the entry has an injection meter, which can have recorded
    nothing: one wired today, or a home without Home Assistant's recorder."""
    meter = (
        "no feed-in read from your injection sensor"
        if wired
        else "no injection sensor wired"
    )
    if regime == "compensation":
        if rolling_inj_kwh > 0:
            return f"compensation regime: meter netted (consumption -= {rolling_inj_kwh:.0f} kWh, surplus forfeited)"
        return f"compensation regime configured but {meter} - net = consumption"
    if regime == "injection":
        if rolling_inj_kwh > 0:
            note = f"injection regime: {rolling_inj_kwh:.0f} kWh credited at each supplier's injection price"
            for reason in uncredited:
                note += f" - {reason}"
            return note
        return f"injection regime configured but {meter} - no injection credit applied"
    return ""
