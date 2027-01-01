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

"""Catalog-discovery tests.

Each supplier's ``discover()`` is exercised against a frozen snippet
of the supplier's listing page (saved under ``fixtures/discover/``).
The tests assert the discovered set matches the registry exactly —
so a regex regression that drops a product, or a fixture refresh
that grows the catalogue, fails fast.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any, cast

import aiohttp
import pytest

from custom_components.be_electricity_prices.providers import belvus as belvus_mod
from custom_components.be_electricity_prices.providers import bolt as bolt_mod
from custom_components.be_electricity_prices.providers import cociter as cociter_mod
from custom_components.be_electricity_prices.providers import dots as dots_mod
from custom_components.be_electricity_prices.providers import ebem as ebem_mod
from custom_components.be_electricity_prices.providers import ecofix as ecofix_mod
from custom_components.be_electricity_prices.providers import ecopower as ecopower_mod
from custom_components.be_electricity_prices.providers import elegant as elegant_mod
from custom_components.be_electricity_prices.providers import eneco as eneco_mod
from custom_components.be_electricity_prices.providers import (
    energyknights as energyknights_mod,
)
from custom_components.be_electricity_prices.providers import (
    energyvision as energyvision_mod,
)
from custom_components.be_electricity_prices.providers import engie as engie_mod
from custom_components.be_electricity_prices.providers import frank as frank_mod
from custom_components.be_electricity_prices.providers import luminus as luminus_mod
from custom_components.be_electricity_prices.providers import mega as mega_mod
from custom_components.be_electricity_prices.providers import octaplus as octaplus_mod
from custom_components.be_electricity_prices.providers import (
    totalenergies as totalenergies_mod,
)
from tests import FIXTURES, FakeBody

FIX = FIXTURES / "discover"


class _FakeResponse:
    """Minimal aiohttp.ClientResponse stand-in for discover() tests."""

    def __init__(self, body: str, status: int = 200) -> None:
        self.status = status
        self.headers = {"content-type": "text/html"}
        self.history = ()
        self.content_length = None
        self.content = FakeBody(body.encode("utf-8"))

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeSessionImpl:
    """ClientSession stand-in: returns a fixed body regardless of URL.

    Provides ``get`` for listing-page-based discovery and ``head`` for
    HEAD-probe-based discovery (Ecofix).
    """

    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body
        self._status = status

    def get(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(self._body, self._status)

    def head(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(self._body, self._status)


def _FakeSession(body: str, status: int = 200) -> aiohttp.ClientSession:
    """Return a duck-typed ClientSession for discover() calls.

    The returned object only implements .get / .head / async-context
    semantics; cast lets every call site treat it as a real
    ClientSession without type errors at the discover() boundary.
    """
    return cast(aiohttp.ClientSession, _FakeSessionImpl(body, status))


class _UrlFakeSessionImpl:
    """ClientSession stand-in that serves a different body per URL.

    Maps a URL substring to a (body, status) pair; used by the suppliers
    whose discover() scrapes more than one page (Ecopower).
    """

    def __init__(self, by_fragment: dict[str, tuple[str, int]]) -> None:
        self._by_fragment = by_fragment

    def get(self, url: str, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        for frag, (body, status) in self._by_fragment.items():
            if frag in url:
                return _FakeResponse(body, status)
        return _FakeResponse("", 404)

    def head(self, url: str, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        return self.get(url)


def _UrlFakeSession(by_fragment: dict[str, tuple[str, int]]) -> aiohttp.ClientSession:
    return cast(aiohttp.ClientSession, _UrlFakeSessionImpl(by_fragment))


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ---- per-supplier discover() tests -------------------------------------------


def test_mega_discover_matches_registry() -> None:
    session = _FakeSession(_read("mega.html"))
    discovered = _run(mega_mod.discover(session))
    # discover() scrapes the listing, which advertises every residential
    # product plus the professional SME pair; the other B2B editions are
    # unlisted and addressed by built URL, so they are not part of the
    # baseline.
    expected = {c.product_name for c in mega_mod._CONTRACTS if c.advertised}
    assert discovered == expected


# EnergyVision's listing and the script it draws its cards with.
_EV_LISTING = {
    "tariefkaarten.min.js": (_read("energyvision_tariefkaarten.js"), 200),
    "energyvision.be/nl-be/tariefkaart": (_read("energyvision.html"), 200),
}
_BRUSOL_PAGES = {
    "goedkope-stroom-van-brusol": (_read("brusol_gs1800v.html"), 200),
    "groene-stroom-van-brusol": (_read("brusol_grs.html"), 200),
}


def test_energyvision_discover_matches_registry() -> None:
    session = _UrlFakeSession({**_BRUSOL_PAGES, **_EV_LISTING})
    discovered = _run(energyvision_mod.discover(session))
    # discover() returns every residential code advertised, off the listing's
    # script and across EVERY Brusol page and EVERY language token: a product
    # is published for one region in one language, and Brussels is not on the
    # EnergyVision site at all but on Brusol's, so reading one page or
    # matching one token would silently drop a whole region's catalogue from
    # the drift check. The registry baseline is DISCOVER_IDS (the full
    # catalogue, so only a genuinely new code flags).
    assert discovered == set(energyvision_mod.DISCOVER_IDS)


def test_energyvision_discover_reads_the_products_the_script_sells() -> None:
    """Since 30 October 2026 the listing links no card and its script holds
    the catalogue. A product with an end month, a business one and a group
    buy are not sold to a household, and a Walloon code drops its "-WAL"."""
    listed = _run(energyvision_mod._listed_codes(_UrlFakeSession(_EV_LISTING)))
    assert listed == set(energyvision_mod.DISCOVER_IDS) - {"GRS"}
    assert not listed & {"GS1000V", "ZEE", "GGS1800V-PRO", "GRSO", "GS1JV", "GS5JV-WAL"}


def test_energyvision_discover_reads_the_script_the_listing_names() -> None:
    """A listing that names no script gives no product, which the live check
    reports as a failed discovery, rather than a copy left at the old address
    being read."""
    session = _UrlFakeSession(
        {
            **_BRUSOL_PAGES,
            "tariefkaarten.min.js": (_read("energyvision_tariefkaarten.js"), 200),
            "energyvision.be/nl-be/tariefkaart": ("<h1>Tariefkaart</h1>", 200),
        }
    )
    assert _run(energyvision_mod.discover(session)) == set()


def test_energyvision_discover_reads_the_brusol_pages() -> None:
    """The Brussels catalogue is invisible from energyvision.be. Without the
    Brusol pages GRS is never seen, and a new Brussels SKU never flags."""
    one_product = 'products:[{code:"GS3JV",region:"vlaanderen"}]'
    session = _UrlFakeSession(
        {**_BRUSOL_PAGES, **_EV_LISTING, "tariefkaarten.min.js": (one_product, 200)}
    )
    # GSG is the Brussels gas card, catalogued and declined like its Flemish
    # twin; it is in DISCOVER_IDS so it does not flag.
    assert _run(energyvision_mod.discover(session)) == {
        "GS3JV",
        "GRS",
        "GS1800V",
        "GSG",
    }


@pytest.mark.parametrize("page", [*_EV_LISTING, *_BRUSOL_PAGES])
def test_energyvision_discover_finds_nothing_with_a_page_missing(page: str) -> None:
    """energyvision.be turned the live check away on 26 December 2026 while
    brusol.be answered, and the nine products of the page not read were filed
    as withdrawn (issue #230). Nothing found is a failed discovery."""
    pages = {**_BRUSOL_PAGES, **_EV_LISTING, page: ("", 503)}
    assert _run(energyvision_mod.discover(_UrlFakeSession(pages))) == set()


def test_energyknights_discover_matches_registry() -> None:
    session = _FakeSession(_read("energyknights.html"))
    discovered = _run(energyknights_mod.discover(session))
    # The listing of October 2026 carries the six products still sold and no
    # longer Optima, which is modelled as withdrawn. The baseline is
    # DISCOVER_IDS, the full catalogue, so a genuinely new product is the only
    # thing that flags.
    assert discovered == {
        c.slug for c in energyknights_mod._CONTRACTS if c.withdrawn is None
    }
    assert discovered <= energyknights_mod.DISCOVER_IDS


def test_energyknights_discover_reads_the_par_listing_only() -> None:
    """The site moved every card under ``par`` on 1 October 2026 and the old
    hrefs answer 404, so a card link without the segment is not a product."""
    html = _read("energyknights.html").replace("/par/", "/")
    assert _run(energyknights_mod.discover(_FakeSession(html))) == set()


def test_bolt_discover_matches_registry() -> None:
    session = _FakeSession(_read("bolt.html"))
    discovered = _run(bolt_mod.discover(session))
    expected = {c.slug for c in bolt_mod._CONTRACTS}
    assert discovered == expected


def test_ecofix_discover_matches_registry() -> None:
    """Ecofix's listing is the only surface that can answer the question.

    discover() used to HEAD-probe the registry's own URLs, so
    ``discovered - baseline`` was empty by construction and the catalogue
    check reported green for the whole time Flexy Online was on sale. The
    page links each electricity card beside its gas twin, so this also pins
    that the GAS_ cards stay out.
    """
    session = _FakeSession(_read("ecofix.html"))
    discovered = _run(ecofix_mod.discover(session))
    assert discovered == {c.contract_id for c in ecofix_mod._CONTRACTS if c.listed}
    assert not [cid for cid in discovered if "gas" in cid]
    # Comparing against the registry is vacuous on its own: the HEAD-probe
    # fallback returns exactly the registry too, so it passes either way.
    # Drop a card from the LISTING and the result has to follow it.
    without_motion = _read("ecofix.html").replace(
        "EL_Ecofix_Motion_NL.pdf", "EL_Ecofix_Retired_NL.pdf"
    )
    assert "ecofix_motion" not in _run(
        ecofix_mod.discover(_FakeSession(without_motion))
    )


def test_ecofix_discover_sees_a_product_named_for_its_term() -> None:
    """The stem class takes digits and hyphens.

    A letters-only stem cannot match a card like EL_Ecofix_Flexy_24_NL.pdf,
    and the failure mode is silence: the product simply never appears, which
    is exactly how the HEAD-probe version failed.
    """
    body = _read("ecofix.html").replace(
        "EL_Ecofix_Flexy_Online_NL.pdf", "EL_Ecofix_Flexy_24_NL.pdf"
    )
    discovered = _run(ecofix_mod.discover(_FakeSession(body)))
    assert "ecofix_flexy_24" in discovered - {
        c.contract_id for c in ecofix_mod._CONTRACTS
    }


@pytest.mark.parametrize("slug", ["Be_Motion+", "Be_Motion%2B"])
def test_ecofix_discover_knows_a_card_with_a_plus_in_its_name(slug: str) -> None:
    """Be Motion+ is not on the listing. The day it is, it is the registry's
    own product, not a new one, and no other is missed for the plus."""
    body = _read("ecofix.html").replace(
        "EL_Ecofix_Flexy_Online_NL.pdf", f"EL_Ecofix_{slug}_NL.pdf"
    )
    discovered = _run(ecofix_mod.discover(_FakeSession(body)))
    assert "ecofix_be_motion_plus" in discovered
    assert discovered <= {c.contract_id for c in ecofix_mod._CONTRACTS}


def test_eneco_discover_matches_registry() -> None:
    session = _FakeSession(_read("eneco.html"))
    discovered = _run(eneco_mod.discover(session))
    expected = set(eneco_mod._CONTRACT_SLUGS)
    assert discovered == expected


def test_eneco_discover_sees_an_underscored_product_slug() -> None:
    """The product token has to accept an underscore.

    Eneco's fourth residential card is ``POWER_FLEX_ONE``, and the old
    ``[A-Z]+`` token could not match it at all, so the card was invisible to
    the catalogue check for as long as it was sold while every run reported
    green. The registry comparison above cannot see that on its own: it
    passes whenever the fixture and the registry agree, whatever the
    character class allows. This asks the question the other way round, with
    a slug that is in neither.
    """
    body = _read("eneco.html") + "\nBC_032_012609_NL_ENECO_POWER_FLEX_TWO.pdf\n"
    session = _FakeSession(body)
    discovered = _run(eneco_mod.discover(session))
    assert "power_flex_two" in discovered - set(eneco_mod._CONTRACT_SLUGS)
    # The fixture also carries the three GAS cards Eneco lists on the same
    # page. A looser token must not start reporting those as new products.
    assert not [cid for cid in discovered if "gas" in cid]


def test_totalenergies_discover_matches_registry() -> None:
    # The residential listing and the professional one.
    session = _UrlFakeSession(
        {
            "professionnels": (_read("totalenergies_pro.html"), 200),
            "particuliers": (_read("totalenergies.html"), 200),
        }
    )
    discovered = _run(totalenergies_mod.discover(session))
    # Saved before the two Smart products were sold, in December 2026.
    expected = {
        c.slug for c in totalenergies_mod._CONTRACTS if c.kept_from < date(2026, 12, 1)
    }
    assert discovered == expected


def test_octaplus_discover_matches_registry() -> None:
    session = _FakeSession(_read("octaplus.html"))
    discovered = _run(octaplus_mod.discover(session))
    # The January 2027 listing, which links the Plus products and none of the
    # Eco ones, and Basic Online's card at a name of its own.
    expected = {c.slug for c in octaplus_mod._CONTRACTS if c.withdrawn is None}
    assert discovered == expected


def test_cociter_discover_returns_known_family_ids() -> None:
    session = _FakeSession(_read("cociter.html"))
    discovered = _run(cociter_mod.discover(session))
    # Cociter maps known family prefixes back to registry contract ids. The
    # trihoraire family is one letter from the variable one (RCVaI / RCVar),
    # so a fold that treated them as the same would show up right here.
    assert discovered == {
        "cociter_variable",
        "cociter_variable_impact",
        "cociter_dynamic",
    }


def test_ebem_discover_matches_registry() -> None:
    """EBEM discover() maps PDF kinds to contract ids: every 'elek' PDF
    surfaces both Variabel + B@sic+ (they share the card), and every
    'dynamic' PDF surfaces Dyn@mic. The fixture lists all three kinds,
    so the registry's full contract id set must be returned."""
    session = _FakeSession(_read("ebem.html"))
    discovered = _run(ebem_mod.discover(session))
    expected = {c.contract_id for c in ebem_mod._CONTRACTS}
    assert discovered == expected


def test_ebem_discover_surfaces_unknown_pdf_kind() -> None:
    """Ebem stopped offering fixed contracts ('Ebem biedt voorlopig
    geen vaste contracten meer aan'), so a future revival is a real
    new-product signal: a third PDF kind in the listing should surface
    verbatim so live_check files a tracking issue."""
    body = _read("ebem.html") + (
        '\n<a href="/media/abc12345/ebem_tariefkaart-fix-06-2026.pdf">x</a>\n'
    )
    session = _FakeSession(body)
    discovered = _run(ebem_mod.discover(session))
    known = {c.contract_id for c in ebem_mod._CONTRACTS}
    assert "fix" in discovered - known


@pytest.mark.parametrize(
    "link",
    [
        "/media/abc12345/ebem_tariefkaart-elek-variabel-01-2027.pdf",
        "/media/abc12345/ebem_tariefkaart_elek_variabel_01-2027.pdf",
        "/media/abc12345/ebem_tariefkaart-dynamic-hh-01-2027.pdf",
        "/media/abc12345/ebem_tariefkaart-elek-januari-2027.pdf",
        "https://www.ebem.be/media/abc12345/ebem_tariefkaart-elek-01-2027_v2.pdf",
    ],
)
def test_ebem_discover_reports_a_card_name_it_does_not_read(link: str) -> None:
    """These names are made up, as EBEM could have named January 2027's cards.
    The last card it can read stays the one billed, so a name passed over here
    is seen by nobody."""
    body = _read("ebem.html") + f'<a href="{link}">Januari 2027</a>'
    discovered = _run(ebem_mod.discover(_FakeSession(body)))
    known = {c.contract_id for c in ebem_mod._CONTRACTS}
    assert discovered - known == {link.rsplit("/", 1)[-1]}


def test_ebem_discover_reads_the_card_names_of_january_2027() -> None:
    """Each product has a card of its own, beside a feed-in one, a business's
    and the gas ones. The three products are found on those names alone, and a
    fourth is reported by its kind."""

    def listing(*kinds: str) -> str:
        return "".join(
            f'<a href="/media/abc/ebem_tariefkaart-{kind}-27_01-{customer}-2027-01.pdf">x</a>'
            for kind in kinds
            for customer in ("hh", "kz")
        )

    body = listing(
        "groen-variabel",
        "groen-basic",
        "groen-dynamic",
        "injectie",
        "injectie-dynamic",
        "aardgas-variabel",
        "gas",
    )
    known = {c.contract_id for c in ebem_mod._CONTRACTS}
    assert _run(ebem_mod.discover(_FakeSession(body))) == known
    body += listing("groen-vast")
    assert _run(ebem_mod.discover(_FakeSession(body))) == known | {"groen-vast"}


def test_ebem_discover_leaves_out_what_is_no_electricity_card() -> None:
    """The other documents its page linked on 28 December 2026, gas cards
    named every which way among them."""
    names = (
        "website-wat-verandert-er-vanaf-1-1-2027_clean.pdf",
        "ebem_parameters_indexen-12-2026.pdf",
        "ebem_algemene-voorwaarden_2026.pdf",
        "ebem_tariefkaart-gas-09-20244_web.pdf",
        "ebem_tariefkaart-gas-juni-2023_web.pdf",
        "ebem_tariefkaart-gas-jan-2023_web_v2.pdf",
    )
    body = _read("ebem.html") + "".join(
        f'<a href="/media/abc12345/{name}">x</a>' for name in names
    )
    discovered = _run(ebem_mod.discover(_FakeSession(body)))
    assert discovered == {c.contract_id for c in ebem_mod._CONTRACTS}


def test_engie_discover_returns_only_known_families_no_noise() -> None:
    # The fixture mixes legitimate product URLs (dynamic-tarief,
    # empower-vast, flow-contract, ...) with marketing slugs that share
    # the suffix pattern (uw-contract, vragen-faq, ...). Discovery
    # should map known URL tokens to family ids and drop the noise via
    # _NOISE_TOKENS; never surface "uw" or "vragen" as new products.
    session = _FakeSession(_read("engie.html"))
    discovered = _run(engie_mod.discover(session))
    known = {c.family for c in engie_mod._CONTRACTS}
    # Every discovered token must be a known family: no false positives.
    assert discovered <= known
    # And the fixture must surface the families whose product pages
    # actually appear under the discoverable URL patterns.
    assert {"DYNAMIC", "EASY", "EMPOWER", "FLOW"} <= discovered


def test_engie_discover_surfaces_unknown_family() -> None:
    body = _read("engie.html") + "\n/nl/newproduct-tarief\n"
    session = _FakeSession(body)
    discovered = _run(engie_mod.discover(session))
    known = {c.family for c in engie_mod._CONTRACTS}
    assert "newproduct" in discovered - known


def test_luminus_discover_drops_excluded_social_tariff() -> None:
    # The /tarifs-energie/ sitemap directory carries tarif-social/ for
    # the regulated CREG-set protected-customer rate, which is not user-
    # selectable and excluded from the registry. Discovery must skip it.
    session = _FakeSession(_read("luminus.html"))
    discovered = _run(luminus_mod.discover(session))
    assert "tarif-social" not in discovered
    assert "sociaal-tarief" not in discovered


def test_luminus_discover_matches_registry() -> None:
    # All Luminus residential market products on the sitemap are now
    # registered. Discovery must return the registry's slug set
    # exactly (minus the excluded social-tariff slug, which is not a
    # market product).
    session = _FakeSession(_read("luminus.html"))
    discovered = _run(luminus_mod.discover(session))
    known = {c.slug for c in luminus_mod._CONTRACTS}
    assert discovered == known


def test_luminus_discover_follows_a_sitemap_index() -> None:
    """Luminus re-sharded: `sitemap.xml` is now a 709-byte `<sitemapindex>`
    naming five children, and the product pages moved into
    `sitemap-products.xml`. The flat reader matched nothing and discovery
    returned an empty set, which the catalog check only warns about, so it went
    unnoticed - including by the three tests above, because the fixture beside
    them froze the old flat shape.

    Measured against the live site: 0 slugs before, 10 after, against 10
    registered contracts.
    """
    index = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<sitemap><loc>https://www.luminus.be/sitemap-products.xml</loc></sitemap>"
        "<sitemap><loc>https://www.luminus.be/sitemap-support.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    session = _UrlFakeSession(
        {
            "sitemap-products.xml": (_read("luminus.html"), 200),
            "sitemap-support.xml": ("<urlset><loc>/fr/faq/</loc></urlset>", 200),
            "sitemap.xml": (index, 200),
        }
    )
    discovered = _run(luminus_mod.discover(session))
    assert discovered == {c.slug for c in luminus_mod._CONTRACTS}

    # One unreadable child is not a reason to report no products at all.
    partial = _UrlFakeSession(
        {
            "sitemap-products.xml": (_read("luminus.html"), 200),
            "sitemap-support.xml": ("", 404),
            "sitemap.xml": (index, 200),
        }
    )
    assert _run(luminus_mod.discover(partial)) == {
        c.slug for c in luminus_mod._CONTRACTS
    }


def test_luminus_discover_surfaces_new_slug() -> None:
    body = _read("luminus.html") + "\n/fr/particuliers/tarifs-energie/newproduct/\n"
    session = _FakeSession(body)
    discovered = _run(luminus_mod.discover(session))
    known = {c.slug for c in luminus_mod._CONTRACTS}
    assert "newproduct" in discovered - known


# ---- behaviour: surfacing new products ---------------------------------------


def test_mega_discover_surfaces_new_product() -> None:
    body = _read("mega.html") + '\ndata-product-element="Mega Future Plan"\n'
    session = _FakeSession(body)
    discovered = _run(mega_mod.discover(session))
    known = {c.product_name for c in mega_mod._CONTRACTS}
    assert "Mega Future Plan" in discovered - known


def test_cociter_discover_surfaces_new_family() -> None:
    body = _read("cociter.html") + "\nRCNew_FAM_Coop-2604-fr.pdf\n"
    session = _FakeSession(body)
    discovered = _run(cociter_mod.discover(session))
    known = {"cociter_variable", "cociter_dynamic"}
    # The unmapped family is surfaced verbatim.
    assert "RCNew_FAM" in discovered - known


_FRANK_SOLD = {
    "frank_dynamic",
    "frank_dynamic_hv",
    "frank_dynamic_jn",
    "frank_dynamic_slim",
    "frank_dynamic_plus",
    "frank_variable",
    "frank_variable_hv",
    "frank_variable_jn",
    "frank_variable_slim",
    "frank_variable_plus",
}


def test_frank_discover_matches_registry() -> None:
    # Frank's terms page links the card of each tier it sells, dynamic and
    # variable, and a withdrawn tier leaves it: on 5 November 2026 the five
    # of each sold, VT gone from both. On 31 December it linked the tier of
    # solar homes without a digital meter too.
    session = _FakeSession(_read("frank.html"))
    assert _run(frank_mod.discover(session)) == _FRANK_SOLD
    session = _FakeSession(_read("frank_2026-12.html"))
    discovered = _run(frank_mod.discover(session))
    assert discovered == _FRANK_SOLD | {"frank_variable_analoog_injectie"}
    assert discovered == {
        t[0]
        for t in (*frank_mod._TIERS, *frank_mod._VARIABLE_TIERS)
        if t[0] not in frank_mod._WITHDRAWN
    }


def test_frank_discover_reads_the_tiers_the_page_links() -> None:
    # On 29 September 2026 the page still linked VT's cards, and Plus had
    # none yet; the page writes Slim where the files say SL.
    session = _FakeSession(_read("frank_2026-09.html"))
    assert _run(frank_mod.discover(session)) == _FRANK_SOLD - {
        "frank_dynamic_plus",
        "frank_variable_plus",
    } | {"frank_dynamic_korting", "frank_variable_vt"}


def test_frank_discover_reads_each_product_under_its_own_word() -> None:
    # The page links the dynamic and the variable tiers under the same tier
    # words: Plus's variable card alone sells no dynamic Plus, and the other
    # way round.
    page = _read("frank.html")
    for product, other in (("Dynamisch", "Variabel"), ("Variabel", "Dynamisch")):
        without = page.replace(f"Actuele Tariefkaart Stroom {product} Plus", "")
        assert without != page
        assert f"Actuele Tariefkaart Stroom {other} Plus" in without
        gone = "frank_dynamic_plus" if product == "Dynamisch" else "frank_variable_plus"
        assert _run(frank_mod.discover(_FakeSession(without))) == _FRANK_SOLD - {gone}


def test_frank_discover_surfaces_new_tier() -> None:
    body = (
        _read("frank.html")
        + '<a href="x">Actuele Tariefkaart Stroom Dynamisch XL</a>'
        + '<a href="y">Actuele Tariefkaart Stroom Variabel XL</a>'
    )
    session = _FakeSession(body)
    discovered = _run(frank_mod.discover(session))
    known = {t[0] for t in (*frank_mod._TIERS, *frank_mod._VARIABLE_TIERS)}
    assert discovered - known == {"frank_dynamic_xl", "frank_variable_xl"}


# ---- error handling ---------------------------------------------------------


def test_ecopower_discover_skips_inschatting_preview() -> None:
    """The next-month *_gbs_inschatting_tariefkaart_ecopower.pdf preview
    is not a separate product - the parser deliberately ignores it
    and the discover handler must too. Otherwise live-check files a
    spurious 'new product' issue every time the preview is published."""
    session = _FakeSession(_read("ecopower.html"))
    discovered = _run(ecopower_mod.discover(session))
    assert discovered == {ecopower_mod._CONTRACT_ID}


def test_ecopower_discover_sees_a_family_named_with_a_full_date() -> None:
    """Ecopower moved the dynamic card to a YYYYMMDD filename. Pinned at
    six digits, discover() cannot see a NEW family published under that
    naming either, so the one check meant to notice a new Ecopower product
    would stay silent on it."""
    page = (
        '<a href="https://cdn.nimbu.io/20260801_dbs_tariefkaart.pdf">dbs</a>'
        '<a href="https://cdn.nimbu.io/20260901_groenestroom_tariefkaart.pdf">new</a>'
    )
    discovered = _run(ecopower_mod.discover(_FakeSession(page)))
    assert ecopower_mod._DBS_DISCOVER_ID in discovered
    assert "ecopower_groenestroom" in discovered


def test_ecopower_discover_finds_dynamic_card() -> None:
    """The dynamic "Dynamische burgerstroom" card lives on its own page,
    not the gbs price page, so discover() must scrape that page too.
    Otherwise the dbs family is invisible to the catalog drift detector -
    the reason Ecopower's dynamic tariff was never flagged as new."""
    body = (
        _read("ecopower.html")
        + '\n<a href="https://cdn.nimbu.io/202601_dbs_tariefkaart.pdf">x</a>\n'
    )
    session = _FakeSession(body)
    discovered = _run(ecopower_mod.discover(session))
    assert discovered == {ecopower_mod._CONTRACT_ID, ecopower_mod._DBS_DISCOVER_ID}


def test_ecopower_discover_surfaces_new_family_on_dbs_page() -> None:
    """A new family linked only from the dynamic page (not the gbs price
    page) must still be surfaced: discover() matches every detector over
    both page bodies, not just the gbs page."""
    session = _UrlFakeSession(
        {
            ecopower_mod._PRICE_PAGE: (
                '<a href="https://cdn.nimbu.io/202601_gbs_tariefkaart.pdf">x</a>',
                200,
            ),
            ecopower_mod._DBS_PAGE: (
                '<a href="https://cdn.nimbu.io/202601_dbs_tariefkaart.pdf">x</a>'
                '<a href="https://cdn.nimbu.io/202605_zakelijk_stroom_tariefkaart.pdf">y</a>',
                200,
            ),
        }
    )
    discovered = _run(ecopower_mod.discover(session))
    assert discovered == {
        ecopower_mod._CONTRACT_ID,
        ecopower_mod._DBS_DISCOVER_ID,
        "ecopower_zakelijk_stroom",
    }


@pytest.mark.parametrize("page", [ecopower_mod._PRICE_PAGE, ecopower_mod._DBS_PAGE])
def test_ecopower_discover_finds_nothing_with_a_page_missing(
    page: str, caplog: pytest.LogCaptureFixture
) -> None:
    """With one page read and the other not, the family of the one not read
    was reported as withdrawn. Nothing found is a failed discovery, and the
    log names the page."""
    pages = {
        ecopower_mod._PRICE_PAGE: (
            '<a href="https://cdn.nimbu.io/202601_gbs_tariefkaart.pdf">x</a>',
            200,
        ),
        ecopower_mod._DBS_PAGE: (
            '<a href="https://cdn.nimbu.io/202601_dbs_tariefkaart.pdf">x</a>',
            200,
        ),
    }
    session = _UrlFakeSession(pages)
    assert _run(ecopower_mod.discover(session)) == set(ecopower_mod.DISCOVER_IDS)
    session = _UrlFakeSession({**pages, page: ("", 503)})
    with caplog.at_level(logging.WARNING):
        assert _run(ecopower_mod.discover(session)) == set()
    assert page in caplog.text


def test_ecopower_discover_surfaces_genuinely_new_family() -> None:
    body = (
        _read("ecopower.html")
        + '\n<a href="https://cdn.nimbu.io/202605_zakelijk_stroom_tariefkaart.pdf">x</a>\n'
    )
    session = _FakeSession(body)
    discovered = _run(ecopower_mod.discover(session))
    assert "ecopower_zakelijk_stroom" in discovered - {ecopower_mod._CONTRACT_ID}


def test_dots_discover_matches_registry() -> None:
    session = _FakeSession(_read("dots.html"))
    discovered = _run(dots_mod.discover(session))
    assert discovered == {c.id for c in dots_mod.EXTRACTOR.contracts}


def test_belvus_discover_matches_registry() -> None:
    session = _FakeSession(_read("belvus.html"))
    discovered = _run(belvus_mod.discover(session))
    assert discovered == {c.id for c in belvus_mod.EXTRACTOR.contracts}


def test_discover_returns_empty_on_http_error() -> None:
    session = _FakeSession("", status=503)
    assert _run(mega_mod.discover(session)) == set()
    assert _run(bolt_mod.discover(session)) == set()
    assert _run(eneco_mod.discover(session)) == set()
    assert _run(totalenergies_mod.discover(session)) == set()
    assert _run(octaplus_mod.discover(session)) == set()
    assert _run(cociter_mod.discover(session)) == set()
    assert _run(engie_mod.discover(session)) == set()
    assert _run(luminus_mod.discover(session)) == set()
    assert _run(ecopower_mod.discover(session)) == set()
    # Ecofix uses HEAD-probe discovery; a 5xx on every URL means every
    # contract is dropped.
    assert _run(ecofix_mod.discover(session)) == set()
    # EBEM scrapes the listing page; an HTTP error must yield set().
    assert _run(ebem_mod.discover(session)) == set()
    # Frank reads its terms page; a 5xx raises ExtractorError -> set().
    assert _run(frank_mod.discover(session)) == set()
    # Energy Knights, EnergyVision and Elegant scrape a listing page.
    assert _run(energyknights_mod.discover(session)) == set()
    assert _run(energyvision_mod.discover(session)) == set()
    assert _run(elegant_mod.discover(session)) == set()
    # Dots reads its home page, Belvus its current cards page.
    assert _run(dots_mod.discover(session)) == set()
    assert _run(belvus_mod.discover(session)) == set()


def test_readme_counts_the_spot_indexed_injection_contracts_correctly() -> None:
    """The README's index-linked feed-in figure must match the registry.

    Same class of failure as the discover tests above, and it has bitten:
    the number went from 61 to 60 in the commit that ADDED a contract
    carrying the flag, so it was wrong by two the moment it was written and
    nothing noticed. Derived here rather than trusted, since the sentence is
    what tells a reader whether an ENTSO-E key buys them anything.
    """
    import re
    from pathlib import Path

    from custom_components.be_electricity_prices.providers import all_extractors

    suppliers = {
        extractor.label: ids
        for extractor in all_extractors()
        if (ids := [c.id for c in extractor.contracts if c.spot_indexed_injection])
    }
    contracts = sum(len(ids) for ids in suppliers.values())

    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    found = re.search(r"(\d+) contracts across (\d+) suppliers", readme)
    assert found is not None, "the README sentence naming the counts is gone"
    assert (int(found[1]), int(found[2])) == (contracts, len(suppliers)), (
        f"README says {found[0]}; the registry has {contracts} contracts "
        f"across {len(suppliers)} suppliers: {sorted(suppliers)}"
    )


def _issue_form_options(field_id: str) -> list[str]:
    """The options a dropdown offers on the bug report form."""
    # PyYAML ships no stubs and homeassistant pulls it in anyway, so the
    # CI type pass needs the marker rather than another pinned dependency.
    from pathlib import Path

    import yaml  # type: ignore[import-untyped]

    form = yaml.safe_load(
        (
            Path(__file__).parent.parent
            / ".github"
            / "ISSUE_TEMPLATE"
            / "bug_report.yml"
        ).read_text(encoding="utf-8")
    )
    for field in form["body"]:
        if field.get("id") == field_id:
            return list(field["attributes"]["options"])
    raise AssertionError(f"the bug report form has no {field_id!r} field any more")


def test_readme_documents_every_repairs_issue() -> None:
    """The README's Repairs list must name every card the code can raise.

    Same drift as the supplier lists above, and it has bitten: the card that
    discloses a missing Walloon prosumer tariff shipped with the provider and
    coordinator docs updated and the README left one short, so its two counts
    disagreed with the code and with each other. Nothing catches that by
    reading, because the list looks complete either way.

    The three ``supplier_deprecated`` variants share one issue id and differ
    only in translation key, so only the base name is a card a user can see,
    ``register_pair_covered`` is the second wording of
    ``register_pair_incomplete``, ``federal_levies_unread`` that of
    ``excise_law_unread``, ``contract_withdrawn_no_spots`` that of
    ``contract_withdrawn``, and ``feed_in_not_printed`` that of
    ``feed_in_uncredited``.
    """
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    strings = json.loads(
        (root / "custom_components/be_electricity_prices/strings.json").read_text(
            encoding="utf-8"
        )
    )
    variants = {
        "supplier_deprecated_no_successor",
        "supplier_deprecated_ended",
        "supplier_deprecated_ended_no_successor",
        "register_pair_covered",
        "brussels_power_term_indicative",
        "federal_levies_unread",
        "contract_withdrawn_no_spots",
        "feed_in_not_printed",
    }
    raised = {key for key in strings["issues"] if key not in variants}

    readme = (root / "README.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^- \*\*`([a-z_]+)_<entry>`\*\*", readme, re.M))
    assert documented == raised, (
        f"undocumented in the README: {sorted(raised - documented)}; "
        f"documented but never raised: {sorted(documented - raised)}"
    )

    # The heading counts them, so it has to move with the list. Spelled out,
    # which is why this maps the word rather than matching a digit.
    words = {
        9: "Nine",
        10: "Ten",
        11: "Eleven",
        12: "Twelve",
        13: "Thirteen",
        14: "Fourteen",
        15: "Fifteen",
        16: "Sixteen",
        17: "Seventeen",
        18: "Eighteen",
        19: "Nineteen",
        20: "Twenty",
        21: "Twenty-one",
        22: "Twenty-two",
        23: "Twenty-three",
    }
    stated = re.search(r"([\w-]+) repair issues surface", readme)
    assert stated is not None, "the README sentence counting the issues is gone"
    assert stated.group(1) == words[len(raised)], (
        f"README says {stated.group(1)} repair issues; there are {len(raised)}"
    )


def test_issue_form_offers_every_registered_supplier() -> None:
    """The form's supplier list must hold every label the flow offers.

    The field is required and has no "other", so a supplier missing here
    does not merely annoy: it forces the reporter to name a supplier they
    are not on, and the report then reads as a bug in that supplier's
    extractor. Issue #85 arrived that way, filed against Eneco by an Energy
    Knights customer, because the list had gone four suppliers stale.
    """
    from custom_components.be_electricity_prices.providers import all_extractors

    offered = set(_issue_form_options("supplier"))
    registered = {extractor.label for extractor in all_extractors()}
    assert offered == registered, (
        f"missing from the form: {sorted(registered - offered)}; "
        f"offered but not a supplier: {sorted(offered - registered)}"
    )


def test_issue_form_offers_every_dso() -> None:
    """Same for the DSO list, down to the spelling.

    The reporter picks the name they were shown in the options flow, so a
    label that only nearly matches sends them hunting for their own DSO.
    """
    from custom_components.be_electricity_prices.const import DSO_CHOICES

    offered = set(_issue_form_options("dso"))
    known = {label for region in DSO_CHOICES.values() for _, label in region}
    assert offered == known, (
        f"missing from the form: {sorted(known - offered)}; "
        f"offered but not a DSO: {sorted(offered - known)}"
    )


def test_readme_archive_lists_name_every_supplier_that_keeps_one() -> None:
    """The README names the archive suppliers, and that list drifts:
    EnergyVision gained an archive and the README did not say so, while it had
    been missing DATS 24 since before that. Pin it to the registry so a
    supplier that gains or loses ``fetch_for_month`` cannot leave it stale.

    There used to be three copies of the list, which is how they came to
    disagree with each other as well as with the registry. There is one now,
    under ``current_year_cost``; everything else points at it."""
    import re
    from pathlib import Path

    from custom_components.be_electricity_prices.providers import all_extractors

    labels = {
        "aspiravi": "Aspiravi",
        "belvus": "Belvus",
        "bolt": "Bolt fix",
        "cociter": "Cociter",
        "dats24": "DATS 24",
        "ebem": "EBEM",
        "ecopower": "Ecopower",
        "elegant": "Elegant",
        "eneco": "Eneco",
        "energiebe": "energie.be",
        "engie": "Engie",
        "energyknights": "Energy Knights",
        "energyvision": "EnergyVision",
        "frank": "Frank",
        "luminus": "Luminus",
        "mega": "Mega",
        "octaplus": "OCTA+",
        "social": "social tariff",
        "totalenergies": "TotalEnergies",
        "trevion": "Trevion",
        "wasewind": "Wase Wind",
    }
    archived = sorted(
        labels[e.id] for e in all_extractors() if e.fetch_for_month is not None
    )
    missing = [
        e.id for e in all_extractors() if e.fetch_for_month and e.id not in labels
    ]
    assert not missing, f"new archive supplier {missing}: add its README label here"

    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    found = re.findall(
        r"(?:archive past cards|archives historical cards) \(([^)]*)\)", readme
    )
    assert len(found) == 1, f"expected one archive list, found {len(found)}"
    for listed in found:
        assert sorted(x.strip() for x in listed.split("/")) == archived, listed


def test_the_readme_lists_every_withdrawn_product() -> None:
    """The withdrawn-product Repairs card's README entry named OCTA+ and
    Trevion's products while the registry held eleven more. The list is the
    registry's, by supplier and then product, each with its date."""
    from pathlib import Path

    from custom_components.be_electricity_prices.providers import EXTRACTORS

    rows = sorted(
        (ex.label.casefold(), c.label.casefold(), c.label, c.withdrawn)
        for ex in EXTRACTORS.values()
        for c in ex.contracts
        if c.withdrawn is not None
    )
    block = "\n".join(
        f"  - {label}, since {withdrawn.isoformat()}" for *_, label, withdrawn in rows
    )
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    entry = readme.split("- **`contract_withdrawn_<entry>`**", 1)[1]
    assert f"\n\n{block}\n\n" in entry.split("\n- **", 1)[0]
