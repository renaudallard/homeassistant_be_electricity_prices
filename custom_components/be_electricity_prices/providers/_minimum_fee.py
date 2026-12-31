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

"""What a card's small print has a customer who leaves early pay of its
standing charge: six months of it, its first year, or every contract year
begun, counted from the contract or from the day it became a customer. Most of
the products that say so are read here, each supplier in its own words; Eneco's
name no term, which ``eneco.py`` settles.
"""

from __future__ import annotations

import re

from .base import MinimumFee

_CLAUSES: tuple[tuple[MinimumFee, re.Pattern[str]], ...] = (
    (
        # Mega's fixed and professional contracts, "La redevance fixe est
        # payee par annee de contrat entamee, quelle que soit la duree de la
        # livraison en energie", and OCTA+'s fixed ones, "si vous changez de
        # tarif" too.
        MinimumFee(months=12, each_year=True, on_change=True),
        re.compile(
            r"redevance[^.]{0,120}? par ann[ée]e (?:de contrat )?entam[ée]e", re.I
        ),
    ),
    (
        # Elegant, "eveneens verschuldigd indien de Klant een nieuwe
        # overeenkomst aangaat bij Elegant"
        MinimumFee(months=12, on_change=True),
        re.compile(r"stopzet binnen de twaalf maanden", re.I),
    ),
    (
        MinimumFee(months=12, new_customer=True),
        re.compile(
            # Luminus, and Bolt's cards from January 2027 with "au cours de"
            r"pr[ée]matur[ée]ment \(= (?:dans le courant|au cours) de la "
            r"premi[èe]re ann[ée]e"
            # Bolt before, whose column beside it breaks the sentence up
            r"|ann[ée]e enti[èe]re doivent [êe]tre pay[ée]s"
            # TotalEnergies
            r"|pendant la premi[èe]re ann[ée]e o[ùu] vous [êe]tes client"
            # energie.be, and TotalEnergies in Dutch
            r"|tijdens het eerste jaar dat men klant is",
            re.I,
        ),
    ),
    (
        MinimumFee(months=6),
        re.compile(
            # Mega since March 2025, "durant les 6 premiers mois a compter du
            # debut de la fourniture en vertu du contrat"
            r"r[ée]sili[ée] durant les 6 premiers mois [^.]{0,60}? en vertu du contrat"
            # OCTA+
            r"|prend fin end[ée]ans les 6 premiers mois"
            # Elegant
            r"|stopzet binnen de zes maanden"
            # Belvus since November 2026, Dynamisch since September
            r"|be[ëe]indiging van het contract binnen de eerste zes maanden"
            # Dots
            r"|eerste 6 maanden van de energieleveringsovereenkomst"
            # Energy Knights
            r"|verbroken in de eerste 6 maanden",
            re.I,
        ),
    ),
    (
        MinimumFee(months=6, new_customer=True),
        re.compile(
            # Luminus, whose Dynamic card says "par Luminus" where its Dutch
            # edition says "bij Luminus"
            r"pr[ée]matur[ée]ment (?:par Luminus )?"
            r"\(= dans le (?:courant du )?premier semestre"
            # Mega's older cards, by the day "apres une eventuelle nouvelle
            # proposition de contrat"
            r"|r[ée]sili[ée] durant les 6 premiers mois"
            # TotalEnergies
            r"|au cours des six premiers mois apr[èe]s le d[ée]but de la fourniture"
            r"|anticip[ée]e par le Client six mois apr[èe]s le d[ée]but"
            r"|be[ëe]indiging door de Klant (?:6|zes) maanden na de (?:aanvang|start)"
            r"|opzegt binnen de eerste 6 maanden na de aanvang van de levering"
            # Belvus's older cards and energie.be
            r"|tijdens de eerste (?:zes|6) maanden dat men klant is"
            # Frank Energie, "te rekenen vanaf de start van de levering"
            r"|opgezegd wordt tijdens de eerste 6 maanden",
            re.I,
        ),
    ),
)


def minimum_fee(text: str) -> MinimumFee | None:
    """The clause ``text`` states, None on a card that bills its standing
    charge by the day or says nothing of it."""
    flat = " ".join(text.split())
    return next((fee for fee, clause in _CLAUSES if clause.search(flat)), None)
