"""The CV against an offer, cut into steps a small local model can do well.

One big request ("read both, compare, quote, plan") is too much for a 4-billion-parameter
model: with the CV in front of it, it credits the offer with the student's own skills, and it
copies quotes wrong. So the model gets short questions and the code does what code does better:

1. the model reads the offer ALONE, as numbered lines, and lists what it asks for, each with a
   line number: a quote is then a real line, never a copy;
2. code drops what the cited offer never says, merges duplicates, and looks each skill up in
   the CV: only a skill the CV names is "covered";
3. the model sees only the skills left over: is a CV line related, and what small project
   would teach the missing ones?
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from itertools import dropwhile
from typing import Annotated, Literal

from pydantic import BaseModel, Field, create_model

from .fit import Fit, MiniProject, Requirement
from .llm import ollama_parse

MAX_LINE = 240
MAX_OFFER = 8000  # characters: the model's context also has to hold its answer
MAX_SKILLS = 16

# The same thing under another name, where a word-for-word search would miss it.
ALIASES = [
    {"anglais", "english"},
    {"allemand", "german", "deutsch"},
    {"espagnol", "spanish"},
    {"francais", "french"},
    {"arabe", "arabic"},
    {"apprentissage automatique", "machine learning"},
    {"postgresql", "postgres"},
    {"js", "javascript"},
    {"powerbi", "power bi"},
    {"bac+4", "bac+5", "master"},
    {"genai", "ia generative", "generative ai"},
    {"llm", "llms", "modele de langage", "modeles de langage", "large language models"},
]
# An offer without any of these words has no optional skill, whatever the model says.
OPTIONAL = re.compile(
    r"\b(un|les|serai(en)?t un|des) plus\b|\bideal|\bappreci|\bsouhait|\batouts?\b|\bbonus\b"
    r"|\bfacultati|\boption|\bserait\b|\bnice to have\b|\bprefer|\ba plus\b|\bdesirable\b"
)
# A degree is no weekend project: when the CV does not name it, the student confirms or not.
DEGREE = re.compile(r"\b(bac\+\d|master|mastere|licence|bachelor|bts|dut|diplome|ecoles? d ing)")
# Words that name no skill by themselves: they never prove that two texts match.
EMPTY_WORDS = (
    "a au aux avec bonne bonnes bon connaissance connaissances competence competences d dans de "
    "des du en et experience formation l la langage langages le les logiciel logiciels maitrise "
    "niveau notions of ou outil outils pour pratique professionnel sur the un une and in"
)
EMPTY = set(EMPTY_WORDS.split())

ASK = """\
You read one job offer, given as numbered lines, and list what it asks the candidate to know.
- Only technical skills, tools, software, programming languages, spoken languages, methods and
  the degree. At most 16, the most important first, each one once.
- skill: its short name, with the words of the offer (one to four words). One skill per entry:
  "Python et SQL" makes two entries.
- line: the number of the line that names it.
- level: "nice_to_have" only when the line says "un plus", "idéalement", "apprécié" or the like.
Leave out personal qualities, the company's presentation, its benefits, and anything the offer
does not write. An offer that names few skills gives a short list."""

MATCH = """\
You help a student prepare an application. You receive their CV as numbered lines, a job title,
and skills the offer asks for that the CV does not name.
1. related: only the skills for which a CV line shows a close experience (the same kind of
   tool, or a project that needed it), with that line's number. Be strict: leave the other
   skills out, an empty list is a normal answer.
2. projects: for {count} skills without any close line, the first of the list when possible, one
   small project each, using that very tool or skill, doable in a weekend with free tools and
   public data, ending in something a recruiter can open (a GitHub repository, a notebook, a
   dashboard). 2 or 3 steps. No links.
Every text is one complete sentence of at most 15 words.
{language}"""

LANGUAGE = {
    "fr": 'Write the projects in French, addressing the student as "tu".',
    "en": 'Write the projects in British English, addressing the student as "you".',
}


RULES = "2"  # raise it when the matching rules below change: older answers are then set aside
VERSION = hashlib.sha256((ASK + MATCH + RULES).encode()).hexdigest()[:8]


class Asked(BaseModel):
    skill: str = Field(max_length=60)
    line: str
    level: Literal["required", "nice_to_have"]


def numbered(text: str, prefix: str) -> dict[str, str]:
    """The text as short numbered lines; each one is an exact piece of the text."""
    parts = re.split(r"\n+|(?<=[.;!?])\s+(?=[^\W\d_a-zà-ÿ])|\s[•*]\s", text)
    lines = []
    for part in parts:
        part = part.strip(" \t-•*#")
        while len(part) > MAX_LINE:
            cut = part.rfind(" ", 0, MAX_LINE)
            cut = cut if cut > 0 else MAX_LINE
            lines.append(part[:cut])
            part = part[cut:].strip()
        if len(part) > 2:
            lines.append(part)
    return {f"{prefix}{i}": line for i, line in enumerate(lines, 1)}


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"\bbac\s*\+\s*(\d)", r"bac+\1", text)
    text = re.sub(r"\btableaux? de bord\b", "dashboard", text)  # not Tableau, the software
    # "+" and "#" stay: C, C++ and C# are three skills, and "bac+5" is a degree
    return " ".join(re.findall(r"[a-z0-9]+(?:[+#]+[0-9]*)?", text))


def _names(skill: str) -> set[str]:
    plain = _plain(skill)
    # "maîtrise de SQL" is SQL, but a "modèle de langage" is no "modèle": only the start goes
    bare = " ".join(dropwhile(EMPTY.__contains__, plain.split()))
    names = {plain, bare} - {""}
    # "master 1 ou 2", "bac+4/5 en data"; "master 2" alone is not shown by a master 1
    if degree := re.search(r"\b(master(?! 2)|bac\+[45])", plain):
        names.add(degree[1])
    return names.union(*(group for group in ALIASES if names & group))


def _words(text: str) -> set[str]:
    return {w.rstrip("s") for w in _plain(text).split() if w not in EMPTY}


def says(line: str, skill: str) -> bool:
    """Does this line write the skill (or its other name) as whole words?"""
    text = f" {_plain(line)} "
    return any(name and f" {name} " in text for name in _names(skill))


def supported(line: str, skill: str) -> bool:
    """Weaker, for the offer: the line has most of the skill's meaningful words."""
    words = _words(skill)
    return says(line, skill) or bool(words) and len(words & _words(line)) * 3 >= len(words) * 2


def find(lines: dict[str, str], skill: str, test=says) -> str | None:
    return next((key for key, line in lines.items() if test(line, skill)), None)


def keep(asked: list[Asked], offer: dict[str, str]) -> list[Asked]:
    """What the offer really writes, once each, with the line that writes it."""
    kept: list[Asked] = []
    seen: set[str] = set()
    optional = OPTIONAL.search(_plain(" ".join(offer.values())))
    for item in asked:
        if not optional:
            item = item.model_copy(update={"level": "required"})
        names = _names(item.skill)
        if not _words(item.skill) or names & seen:
            continue
        if not supported(offer.get(item.line, ""), item.skill):
            line = find(offer, item.skill) or find(offer, item.skill, supported)
            if line is None:
                continue  # the offer never says it
            item = item.model_copy(update={"line": line})
        seen |= names
        kept.append(item)
    return kept[:MAX_SKILLS]


def summary(requirements: list[Requirement], lang: str) -> str:
    """Counted, not generated: these two sentences cannot be wrong about the list below."""
    total = len(requirements)
    covered = sum(r.status == "covered" for r in requirements)
    missing = sorted(
        (r for r in requirements if r.status == "missing"), key=lambda r: r.level != "required"
    )
    if lang == "en":
        if not total:
            return "This offer names no specific skill. Ask what the job involves before applying."
        first = f"Your CV names {covered} of the {total} skills this offer asks for."
        return first + (f" Work on this first: {missing[0].skill}." if missing else "")
    if not total:
        return "Cette offre ne nomme aucune compétence précise. Demande le détail des missions."
    first = f"Ton CV nomme {covered} des {total} compétences demandées."
    return first + (f" À travailler en premier : {missing[0].skill}." if missing else "")


def _latin(text: str) -> bool:
    """Small Qwen models sometimes slip a Chinese word into a French sentence."""
    return not re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", text)


def _show(lines: dict[str, str]) -> str:
    return "\n".join(f"{key} {line}" for key, line in lines.items())


def analyse(
    offer: str,
    profile: str,
    model: str,
    lang: str = "fr",
    parse=ollama_parse,
    on_partial: Callable[[Fit], None] | None = None,
) -> Fit:
    """`on_partial` receives what the offer asks for as soon as it is known, before step 3."""
    offer_lines = numbered(offer[:MAX_OFFER], "O")
    cv = numbered(profile, "P")

    # The allowed line numbers are part of the answer's schema: the model cannot cite another.
    line = (Literal[tuple(offer_lines)], ...)
    one = create_model("AskedHere", __base__=Asked, line=line)
    answer = create_model("AskedList", requirements=(list[one], Field(max_length=MAX_SKILLS)))
    found = parse(model, answer, ASK, f"<offer>\n{_show(offer_lines)}\n</offer>", None, more=True)

    requirements, left = [], []
    for item in keep(found.requirements, offer_lines):
        where = find(cv, item.skill)
        requirement = Requirement(
            skill=item.skill,
            level=item.level,
            evidence=offer_lines[item.line],
            status="covered" if where else "missing",
            profile_evidence=cv[where] if where else None,
            suggestion=None,
        )
        requirements.append(requirement)
        if not where and DEGREE.search(_plain(item.skill)):
            requirement.status = "to_confirm"
        elif not where:
            left.append(requirement)

    if on_partial and requirements:
        rows = [r.model_copy() for r in requirements]
        on_partial(Fit(summary=summary(rows, lang), requirements=rows, projects=[]))

    projects: list[MiniProject] = []
    if left:
        skills = Literal[tuple(r.skill for r in left)]
        close = create_model(
            "Close",
            skill=(skills, ...),
            cv=(Literal[tuple(cv)], ...),
        )
        short = (str, Field(max_length=200))  # a guard; the prompt asks for 15 words
        project = create_model(
            "Project",
            # the offer's first skills: a project on the last ones would help less
            skill=(Literal[tuple(r.skill for r in left[:4])], ...),
            title=(str, Field(max_length=70)),
            goal=short,
            steps=(list[Annotated[str, Field(max_length=200)]], Field(min_length=2, max_length=3)),
            duration=(str, Field(max_length=30)),
            shows=short,
        )
        count = min(2, len(left))
        plan = create_model(
            "Plan",
            related=(list[close], Field(max_length=len(left))),
            projects=(list[project], Field(max_length=count)),
        )
        content = (
            f"<cv>\n{_show(cv)}\n</cv>\n\n<job>{offer.splitlines()[0]}</job>\n\n<skills>\n"
            + "\n".join(f"{r.skill} ({r.level})" for r in left)
            + "\n</skills>"
        )
        system = MATCH.format(count=count, language=LANGUAGE[lang])
        second = parse(model, plan, system, content, None)
        by_skill = {r.skill: r for r in left}
        for item in second.related:
            requirement = by_skill[item.skill]
            requirement.status = "to_confirm"  # never "covered" on the model's word
            requirement.profile_evidence = cv[item.cv]
            # No CV line is suggested: the small model proposed to claim the missing skill itself.
        for p in second.projects:
            known = {done.skill for done in projects}
            missing = by_skill[p.skill].status == "missing"
            if missing and p.skill not in known and _latin(p.model_dump_json()):
                projects.append(MiniProject(**p.model_dump()))
    return Fit(summary=summary(requirements, lang), requirements=requirements, projects=projects)
