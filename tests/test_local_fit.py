"""The local analysis in steps: what the code guarantees whatever the small model answers."""

from job_radar import local_fit
from job_radar.fit import check
from job_radar.local_fit import says

OFFER = (
    "Titre : Alternance data\nEntreprise : X\n\nVous maîtrisez Python et SQL.\n"
    "Anglais courant demandé. Une connaissance de Docker est un plus.\nTickets restaurant."
)
CV = "Projets\nPython, C++, PostgreSQL\nEnglish: fluent\nDéploiement sur un serveur Linux"


def number(lines, text):
    return next(key for key, line in lines.items() if text in line)


def fake(asked, related=(), offer=OFFER):
    """Answers like the model would, through the schema built for this offer."""
    calls = []

    def parse(model, output, system, content, client, more=False):
        calls.append(content)
        if len(calls) == 1:
            lines = local_fit.numbered(offer, "O")
            rows = [
                {"skill": s, "line": number(lines, where), "level": level}
                for s, where, level in asked
            ]
            return output.model_validate({"requirements": rows})
        return output.model_validate({"related": list(related), "projects": []})

    return parse, calls


def test_lines_are_exact_pieces_of_the_text():
    long = "mot " * 200
    for line in local_fit.numbered(OFFER + "\n" + long, "O").values():
        assert line in OFFER + "\n" + long and len(line) <= local_fit.MAX_LINE


def test_a_skill_matches_whole_words_and_other_names_only():
    assert local_fit.says("Python, C++, SQL", "maîtrise de SQL")
    assert local_fit.says("English: fluent", "Anglais")
    assert local_fit.says("Master's Degree in Computer Science", "Bac +4/5")
    assert local_fit.says("Master's Degree in Computer Science", "master 1 ou 2")
    assert not local_fit.says("Python, C++, JavaScript", "C")
    assert not local_fit.says("Python, C++, JavaScript", "Java")
    assert not local_fit.supported("Vous maîtrisez Python", "maîtrise des outils")


def test_look_alikes_are_not_the_skill():
    # each one was counted as acquired on the demo's CV
    assert not says("Un tableau de bord Power BI de cinq pages", "Tableau")
    assert says("Data : SQL, Tableau", "Tableau")
    assert says("Création de dashboards", "dashboards") and says("dashboard", "tableaux de bord")
    assert not says("Erreur mesurée par le modèle", "expérience avec un modèle de langage")
    assert says("Assistant bâti sur un LLM", "modèle de langage")
    assert not says("Master 1 Informatique, en cours", "Master 2")
    assert says("Master 1 Informatique, en cours", "Master 1 ou 2")
    assert says("Langages : SQL", "maîtrise de SQL")


def test_a_skill_is_optional_only_when_the_offer_says_so():
    asked = [local_fit.Asked(skill="SQL", line="O1", level="nice_to_have")]
    level = lambda offer: local_fit.keep(asked, {"O1": offer})[0].level  # noqa: E731
    assert level("Outils : SQL et Power BI.") == "required"
    assert level("SQL serait un plus.") == "nice_to_have"


def test_the_offer_is_read_without_the_cv_and_inventions_are_dropped():
    parse, calls = fake(
        [
            ("Python", "Python", "required"),
            ("python", "Python", "required"),  # twice
            ("SQL", "Tickets", "required"),  # wrong line: found where it is written
            ("Machine Learning", "Python", "required"),  # the offer never says it
            ("Anglais", "Anglais", "required"),
            ("Docker", "Docker", "nice_to_have"),
        ],
        [{"skill": "Docker", "cv": "P4"}],
    )
    fit = check(local_fit.analyse(OFFER, CV, "ollama:x", parse=parse), OFFER, CV)
    assert "English" not in calls[0]
    assert [(r.skill, r.status) for r in fit.requirements] == [
        ("Python", "covered"),
        ("SQL", "missing"),
        ("Anglais", "covered"),
        ("Docker", "to_confirm"),
    ]
    assert all(r.evidence_found and r.profile_evidence_found for r in fit.requirements)
    assert "SQL" in fit.requirements[1].evidence
    assert (
        fit.summary == "Ton CV nomme 2 des 4 compétences demandées. À travailler en premier : SQL."
    )


def test_a_degree_the_cv_does_not_name_is_no_weekend_project():
    offer = "Data\n\nProfil : Master 2."
    parse, calls = fake([("Master 2", "Master 2", "required")], offer=offer)
    fit = local_fit.analyse(offer, "Licence 3", "ollama:x", parse=parse)
    assert [r.status for r in fit.requirements] == ["to_confirm"]
    assert len(calls) == 1 and fit.projects == []


def test_nothing_left_to_ask_means_one_call():
    parse, calls = fake([("Python", "Python", "required")])
    fit = local_fit.analyse(OFFER, CV, "ollama:x", lang="en", parse=parse)
    assert len(calls) == 1 and fit.projects == []
    assert fit.summary == "Your CV names 1 of the 1 skills this offer asks for."


def test_the_first_step_is_shown_before_the_second():
    parse, calls = fake(
        [("Docker", "Docker", "required")],
        [{"skill": "Docker", "cv": "P4"}],
    )
    seen = []
    fit = local_fit.analyse(
        OFFER, CV, "ollama:x", parse=parse, on_partial=lambda f: seen.append((len(calls), f))
    )
    assert [(n, f.requirements[0].status) for n, f in seen] == [(1, "missing")]
    assert fit.requirements[0].status == "to_confirm"


def test_the_generation_score_counts_gaps_inventions_and_false_skills():
    from job_radar.evaluate import FitScore, score_fit
    from job_radar.fit import Requirement

    def req(skill, status):
        return Requirement(
            skill=skill,
            level="required",
            evidence="",
            status=status,
            profile_evidence=None,
            suggestion=None,
        )

    given = [req("Power BI", "covered"), req("Python", "covered"), req("python", "missing")]
    assert score_fit(given, ["power ?bi", "docker"], ["kpi"]) == FitScore(1, 2, 1, 3, 1, 1, 2)


def test_only_clean_projects_on_missing_skills_are_kept():
    def project(skill, goal):
        texts = {"title": "T", "duration": "un week-end", "shows": "S", "steps": ["a", "b"]}
        return {"skill": skill, "goal": goal, **texts}

    def run(projects, related=()):
        parse, _ = fake([("Docker", "Docker", "required"), ("SQL", "SQL", "required")], related)

        def with_projects(*args, **kwargs):
            answer = parse(*args, **kwargs)
            if hasattr(answer, "projects"):
                plan = {"related": list(related), "projects": projects}
                answer = args[1].model_validate(plan)
            return answer

        fit = local_fit.analyse(OFFER, CV, "ollama:x", parse=with_projects)
        assert all(r.suggestion is None for r in fit.requirements)
        return [(p.skill, p.goal) for p in fit.projects]

    assert run([project("SQL", "un"), project("SQL", "deux")]) == [("SQL", "un")]
    assert run([project("SQL", "détecter les 异常")]) == []
    assert run([project("Docker", "un")], [{"skill": "Docker", "cv": "P4"}]) == []
