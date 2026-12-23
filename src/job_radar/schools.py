"""Offers posted by a school to fill its own programme.

Half of the apprenticeships on the market in computing are posted by a school "for a partner
company": to take one, a student has to enrol in that school. For someone already enrolled at a
university they are not an answer, but they are written like perfect ones, so no relevance
model can tell them apart. What gives them away is how the poster speaks of itself.

Rules rather than a model: they cost nothing, they can be read, and each one says why.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable

# The poster is a training organisation (names seen in the French apprenticeship feeds). An
# engineering school or a university hiring for its own IT department is a real employer, so
# the words "école", "campus" or "CFA" alone are not enough.
_NAMES = re.compile(
    r"\b(iscod|redsup|walter learning|etlb|business school|groupe alternance|studi|openclassrooms"
    r"|ecole entreprises|sup de vinci|aurlom|digital school|nexa|ynov|epsi|esgi|supinfo|igensia"
    r"|iseah|afpa|agepac|pigier|ariane formation|scholia|formazot)\b"
)
# It speaks as one: "for our partner company", "prepare your MBA with us".
_PHRASES = re.compile(
    r"pour (son|notre|nos|ses|l.? ?une? de (ses|nos)|le compte de (son|notre|ses|nos)) "
    r"(entreprises?|employeurs?|clients?) partenaires?"
    r"|une? de (ses|nos) (entreprises|employeurs) partenaires"
    r"|\b(cfa|business school|organisme de formation|centre de formation)\b[^.]{0,40}"
    r"\b(recherche|recrute)\b[^.]{0,30}\bpour\b"
    r"|prepare[rz]? (ton|ta|votre|l.une? de nos|une? de nos) (mba|mastere|bachelor|bts|formation)"
    r"|nos formations (diplomantes|en alternance)|admissible a la formation"
    r"|propose des formations certifiantes"
    r"|(integre[rz]?|rejoin(s|dre|ez)) (notre|nos) (ecole|cfa|bachelor|mastere)"
)

# Marks carry the version of the rules: change a rule and every offer is read again.
RULES = hashlib.sha256((_NAMES.pattern + _PHRASES.pattern).encode()).hexdigest()[:8]


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c)).replace("’", "'")
    return re.sub(r"\s+", " ", text)


def school_clue(company: str, description: str) -> str | None:
    """The words showing that a school posted this offer for its own programme, or None."""
    found = _NAMES.search(_plain(company)) or _PHRASES.search(_plain(description))
    return found.group(0) if found else None


def title_key(title: str) -> str:
    """The title without what a job board adds or drops: "(H/F)", punctuation, accents, case."""
    text = re.sub(r"\(?\b[hf] ?/ ?[hf]\b\)?", " ", _plain(title))
    return " ".join(re.findall(r"[a-z0-9+#]+", text))


def copies(anonymous: dict[int, str], school_titles: Iterable[str]) -> dict[int, str]:
    """Anonymous offers whose title is that of a school's offer: a job board republishes them
    without the poster's name and cuts the sentence that gave it away. Titles of three words or
    fewer are too common to prove anything."""
    known = {k for k in map(title_key, school_titles) if len(k.split()) > 3}
    return {i: "même annonce, signée par une école" for i, t in anonymous.items()
            if title_key(t) in known}  # fmt: skip
