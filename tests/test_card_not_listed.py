"""A product its supplier's listing no longer links: a card missing while the
listing links the supplier's other cards, a listing not read where it links
none."""

from __future__ import annotations

import importlib
import json
from unittest.mock import AsyncMock

import pytest

from custom_components.be_electricity_prices.const import (
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_electricity_prices.providers import EXTRACTORS
from custom_components.be_electricity_prices.providers._pdf import (
    is_missing_card_error,
    is_transient_fetch_error,
)
from custom_components.be_electricity_prices.providers.base import ExtractorError

_ENERGIE_BE = "https://energie.blob.core.windows.net/cms/assets/dyn.pdf"
_PRODUCTS = {"tariffType": "Dynamic", "contractTypeElRes": None}


def _link(url: str) -> str:
    return f'<a href="{url}">kaart</a>'


# Each supplier's listing linking another of its products, in the form the
# page has or had, and that listing linking none.
_LISTINGS = [
    pytest.param(
        "belvus",
        "belvus_smart_plus",
        REGION_FLANDERS,
        _link("/public/tariefkaarten/2026-12/Tariefkaart_Dynamisch_EL.pdf?v=1"),
        _link("/diensten"),
        id="belvus",
    ),
    pytest.param(
        "bolt",
        "bolt_fix",
        REGION_FLANDERS,
        _link(
            "https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists/2026/"
            "online_res_el_fr_vlg_20261201.pdf"
        ),
        _link("/fr/contact"),
        id="bolt",
    ),
    pytest.param(
        "bolt",
        "bolt_variable",
        REGION_FLANDERS,
        _link(
            "https://files.boltenergie.be/pricelists/var/online_res_el_fr_14.pdf",
        ),
        _link("/fr/contact"),
        id="bolt-old-host",
    ),
    pytest.param(
        "cociter",
        "cociter_dynamic",
        REGION_WALLONIA,
        _link(
            "https://www.cociter.be/wp-content/uploads/RCVar_YMR_Coop-2612-fr.pdf",
        ),
        _link("https://www.cociter.be/wp-content/uploads/statuts.pdf"),
        id="cociter",
    ),
    pytest.param(
        "ebem",
        "ebem_dynamic",
        REGION_FLANDERS,
        _link("/media/abc/ebem_tariefkaart-elek-12-2026.pdf"),
        _link("/media/abc/voorwaarden.pdf"),
        id="ebem",
    ),
    pytest.param(
        "eneco",
        "power_fix_one",
        REGION_FLANDERS,
        "BC_032_012612_NL_ENECO_POWER_DYNAMIC.pdf",
        "BC_032_012612_NL_ENECO_GAS_FIX.pdf",
        id="eneco",
    ),
    pytest.param(
        "energiebe",
        "energiebe_variable",
        REGION_FLANDERS,
        json.dumps(
            {
                "contracts": [
                    {
                        "tariffType": "Dynamic",
                        "contractTypeElRes": {
                            "elecAndInjectionCombinedDocument": _ENERGIE_BE
                        },
                    }
                ]
            }
        ),
        json.dumps({"contracts": [_PRODUCTS]}),
        id="energie.be",
    ),
    pytest.param(
        "frank",
        "frank_dynamic_jn",
        REGION_FLANDERS,
        json.dumps(
            {
                "result": [
                    {
                        "originalFilename": "Frank Energie Tariefkaart "
                        "Dynamisch HV December 2026.pdf",
                        "url": "https://cdn.sanity.io/files/hv.pdf",
                        "_createdAt": "2026-11-30T12:47:18Z",
                    }
                ]
            }
        ),
        json.dumps({"result": []}),
        id="frank",
    ),
    pytest.param(
        "mega",
        "mega_smart_flex",
        REGION_WALLONIA,
        '<a data-product-element="Cosy Flex" href="https://my.mega.be/resources/'
        'tarif/Mega-FR-EL-B2C-WL-122026-CosyFlex0112-Var.pdf">',
        '<a data-product-element="Cosy Flex" href="/fr/energie">',
        id="mega",
    ),
    pytest.param(
        "trevion",
        "lifepowr",
        REGION_FLANDERS,
        _link("/x/Tariefkaart-VAST-Particulier-202704.pdf"),
        "<p>in onderhoud</p>",
        id="trevion",
    ),
]


@pytest.mark.parametrize(("supplier", "contract", "region", "other", "none"), _LISTINGS)
async def test_a_product_off_its_listing_is_a_card_missing(
    monkeypatch: pytest.MonkeyPatch,
    supplier: str,
    contract: str,
    region: str,
    other: str,
    none: str,
) -> None:
    """The entry was told that the layout had changed and to report it, for a
    product its supplier had withdrawn, renamed or not listed yet. A listing
    that links nothing is one this version does not read, and still says so."""
    module = importlib.import_module(
        f"custom_components.be_electricity_prices.providers.{supplier}"
    )
    monkeypatch.setattr(
        module, "fetch_pdf_text", AsyncMock(side_effect=AssertionError), raising=False
    )
    for page, missing in ((other, True), (none, False)):
        monkeypatch.setattr(module, "fetch_text", AsyncMock(return_value=page))
        with pytest.raises(ExtractorError) as caught:
            await EXTRACTORS[supplier].fetch(None, contract, region)  # type: ignore[arg-type]
        message = str(caught.value)
        assert is_missing_card_error(message) is missing, message
        assert not is_transient_fetch_error(message), message
