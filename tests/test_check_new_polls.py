"""Garde-fous du déclenchement automatique de triage après création d'issue."""

import pytest

import check_new_polls


def test_trigger_llm_triage_declenche_le_workflow_avec_issue_et_mode(monkeypatch):
    called = {}

    def fake_request(url, token, method="GET", payload=None):
        called.update(url=url, token=token, method=method, payload=payload)
        return {}

    monkeypatch.setattr(check_new_polls, "_github_request", fake_request)

    check_new_polls.trigger_llm_triage("MieuxVoter/presidentielle2027", "token-test", 211, "main")

    assert called == {
        "url": "https://api.github.com/repos/MieuxVoter/presidentielle2027/actions/workflows/llm-mining.yml/dispatches",
        "token": "token-test",
        "method": "POST",
        "payload": {"ref": "main", "inputs": {"issue": "211", "mode": "triage"}},
    }


def test_run_create_issues_declenche_triage_pour_chaque_issue(monkeypatch):
    catalog = [{"filename": "old.pdf"}, {"filename": "new-1.pdf"}, {"filename": "new-2.pdf"}]
    new_polls = [{"filename": "new-1.pdf"}, {"filename": "new-2.pdf"}]

    monkeypatch.setattr(check_new_polls, "find_new_polls", lambda _limit: (catalog, {"old.pdf"}, new_polls, []))
    monkeypatch.setattr(check_new_polls, "get_existing_issues", lambda _repo, _token: set())
    monkeypatch.setattr(check_new_polls, "load_template", lambda: object())

    created = iter([101, 102])
    monkeypatch.setattr(
        check_new_polls,
        "create_issue",
        lambda _poll, _repo, _token, _template: {"number": next(created), "title": "issue"},
    )

    dispatched = []
    monkeypatch.setattr(
        check_new_polls, "trigger_llm_triage", lambda _repo, _token, number, ref: dispatched.append((number, ref))
    )

    saved = []
    monkeypatch.setattr(check_new_polls, "save_seen", lambda seen: saved.append(set(seen)))
    monkeypatch.setenv("GITHUB_REF_NAME", "main")

    assert check_new_polls.run_create_issues("MieuxVoter/presidentielle2027", "token-test", 10) == 0
    assert dispatched == [(101, "main"), (102, "main")]
    assert saved == [{"old.pdf", "new-1.pdf", "new-2.pdf"}]


class _FakeResponse:
    def __init__(self, text):
        self._data = text.encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _with_text(monkeypatch, text):
    monkeypatch.setattr(check_new_polls, "urlopen", lambda _url, timeout=None: _FakeResponse(text))


POLL = {"filename": "x.pdf", "pdf_path": "archives/2026/octobre/x.pdf"}
FILLER = " Méthodologie de l'enquête." * 20


def test_filtre_texte_garde_une_notice_d_intentions_de_vote(monkeypatch):
    _with_text(monkeypatch, "Intentions de vote au premier tour de l’élection présidentielle" + FILLER)
    assert check_new_polls.has_vote_intentions(POLL)


@pytest.mark.parametrize(
    "phrase",
    [
        "premier tour du scrutin présidentiel",
        "Premier tour de la présidentielle (2027)",
        "second tour de l'élection du Président de la République",
        "1 er tour de l’élection présidentielle",
        "1ᵉʳ tour de l'élection présidentielle",
        "1re tour de la présidentielle",
        "2nd tour de l' élection présidentielle",
        "2ème tour de l'élection présidentielle",
        "2e tour du scrutin présidentiel",
        "deuxième tour de l’élection présidentielle",
    ],
)
def test_filtre_texte_garde_les_formulations_voisines_du_tour_de_scrutin(monkeypatch, phrase):
    _with_text(monkeypatch, f"Intentions de vote au {phrase}" + FILLER)
    assert check_new_polls.has_vote_intentions(POLL)


@pytest.mark.parametrize(
    "question",
    [
        # YouGov / Datapraxis, avril 2022 (notice 9553)
        "Si demain avait lieu le premier tour de l’élection présidentielle, pour quel(le) candidat(e) "
        "y aurait-il le plus de chance que vous votiez ?",
        # Harris Interactive / Atlantico, 2017 (notice 8269)
        "Si le premier tour de l’élection présidentielle avait lieu dimanche prochain, parmi les candidats "
        "suivants, pour lequel y aurait-il le plus de chances que vous votiez ?",
    ],
)
def test_filtre_texte_garde_une_question_d_intention_de_vote_sans_l_expression(monkeypatch, question):
    _with_text(monkeypatch, question + FILLER)
    assert check_new_polls.has_vote_intentions(POLL)


def test_notices_ecartees_listees_dans_le_resume_du_run(monkeypatch, tmp_path, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    check_new_polls.report_skipped([{"filename": "x.pdf", "pdf_path": "archives/2026/octobre/x.pdf"}])

    assert "x.pdf" in capsys.readouterr().out
    content = summary.read_text(encoding="utf-8")
    assert "1 notice(s) écartée(s)" in content
    assert f"[x.pdf]({check_new_polls.BLOB_BASE}archives/2026/octobre/x.pdf)" in content


def test_filtre_texte_ecarte_un_tour_d_une_autre_election(monkeypatch):
    _with_text(monkeypatch, "Intentions de vote au premier tour de l'élection municipale" + FILLER)
    assert not check_new_polls.has_vote_intentions(POLL)


def test_filtre_texte_ecarte_une_notice_sans_intentions_de_vote(monkeypatch):
    _with_text(
        monkeypatch, "Le pouvoir d'achat des Français. Vote au 1er tour de l'élection présidentielle 2022" + FILLER
    )
    assert not check_new_polls.has_vote_intentions(POLL)


def test_filtre_texte_garde_la_notice_si_le_texte_manque(monkeypatch):
    def missing(_url, timeout=None):
        raise check_new_polls.URLError("404")

    monkeypatch.setattr(check_new_polls, "urlopen", missing)
    assert check_new_polls.has_vote_intentions(POLL)
    _with_text(monkeypatch, "scan")  # notice scannée : texte vide
    assert check_new_polls.has_vote_intentions(POLL)


def _catalog(monkeypatch, tmp_path, rows, seen=None, last_count=None):
    monkeypatch.setattr(check_new_polls, "get_catalog_polls", lambda: rows)
    monkeypatch.setattr(check_new_polls, "has_vote_intentions", lambda poll: "skip" not in poll["filename"])
    monkeypatch.setattr(check_new_polls, "SEEN_FILE", tmp_path / ".seen_notices")
    monkeypatch.setattr(check_new_polls, "LAST_COUNT_FILE", tmp_path / ".last_poll_count")
    if seen is not None:
        (tmp_path / ".seen_notices").write_text("\n".join(seen) + "\n", encoding="utf-8")
    if last_count is not None:
        (tmp_path / ".last_poll_count").write_text(str(last_count))


def _names(polls):
    return [poll["filename"] for poll in polls]


def test_notices_ecartees_marquees_comme_traitees(monkeypatch, tmp_path):
    rows = [{"filename": "old.pdf"}, {"filename": "skip.pdf"}]
    _catalog(monkeypatch, tmp_path, rows, seen=["old.pdf"])

    assert check_new_polls.run_create_issues("MieuxVoter/presidentielle2027", "token-test", 10) == 0
    assert (tmp_path / ".seen_notices").read_text(encoding="utf-8").split() == ["old.pdf", "skip.pdf"]


def test_doublon_ou_notice_reclassee_ne_masque_pas_une_nouvelle_notice(monkeypatch, tmp_path):
    # Même nombre de lignes qu'avant, mais une nouvelle notice : l'ancien compteur la ratait.
    rows = [{"filename": "a.pdf", "categorie": "Pres"}, {"filename": "a.pdf", "categorie": ""}, {"filename": "b.pdf"}]
    _catalog(monkeypatch, tmp_path, rows, seen=["a.pdf", "x.pdf"])

    _catalog_polls, _seen, new_polls, _skipped = check_new_polls.find_new_polls(10)
    assert _names(new_polls) == ["b.pdf"]


def test_amorcage_depuis_l_ancien_compteur(monkeypatch, tmp_path):
    rows = [
        {"filename": "pres-1.pdf", "categorie": "Pres"},
        {"filename": "prim-ancienne.pdf", "categorie": "Prim"},
        {"filename": "pres-2.pdf", "categorie": "Pres"},
        {"filename": "pres-3-nouvelle.pdf", "categorie": "Pres"},
    ]
    _catalog(monkeypatch, tmp_path, rows, last_count=2)

    _catalog_polls, _seen, new_polls, _skipped = check_new_polls.find_new_polls(10)
    assert _names(new_polls) == ["pres-3-nouvelle.pdf"]


def test_au_dela_de_la_limite_les_notices_attendent_le_prochain_run(monkeypatch, tmp_path):
    rows = [{"filename": f"n{i}.pdf"} for i in range(3)]
    _catalog(monkeypatch, tmp_path, rows, seen=["autre.pdf"])
    monkeypatch.setattr(check_new_polls, "get_existing_issues", lambda _repo, _token: set())
    monkeypatch.setattr(check_new_polls, "load_template", lambda: object())
    monkeypatch.setattr(
        check_new_polls, "create_issue", lambda poll, _repo, _token, _t: {"number": 1, "title": poll["filename"]}
    )
    monkeypatch.setattr(check_new_polls, "trigger_llm_triage", lambda *_args: None)

    assert check_new_polls.run_create_issues("MieuxVoter/presidentielle2027", "token-test", 2) == 0
    _catalog_polls, _seen, new_polls, _skipped = check_new_polls.find_new_polls(10)
    assert _names(new_polls) == ["n2.pdf"]


def test_categories_pdt_et_post_primaire_regardees(monkeypatch):
    csv_text = "filename,categorie\npres.pdf,Pres\npdt.pdf,\nprim.pdf,Prim\nmun.pdf,Mun\nleg.pdf,Leg\n"
    monkeypatch.setattr(check_new_polls, "urlopen", lambda _url, timeout=None: _FakeResponse(csv_text))
    assert _names(check_new_polls.get_catalog_polls()) == ["pres.pdf", "pdt.pdf", "prim.pdf"]
