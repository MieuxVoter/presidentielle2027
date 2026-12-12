#!/usr/bin/env python3
"""
Détection des nouveaux sondages présidentiels dans le catalogue
sondages-commission-index, et création des issues GitHub correspondantes.

Sans option, le script tourne en dry-run et affiche le corps exact des issues
qui seraient créées. Avec --create-issues (mode CI), il les crée réellement et
ajoute les notices traitées à .seen_notices.

Stdlib uniquement : aucune dépendance à installer.
"""

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from string import Template
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

CATALOG_REPO = "MieuxVoter/sondages-commission-index"
CATALOG_URL = f"https://raw.githubusercontent.com/{CATALOG_REPO}/refs/heads/main/notices_catalog.csv"
CATALOG_REPO_URL = f"https://github.com/{CATALOG_REPO}"
BLOB_BASE = f"{CATALOG_REPO_URL}/blob/main/"
RAW_BASE = f"https://raw.githubusercontent.com/{CATALOG_REPO}/main/"

ROOT = Path(__file__).resolve().parent
LAST_COUNT_FILE = ROOT / ".last_poll_count"  # ancien compteur, lu une seule fois pour amorcer SEEN_FILE
# Noms des notices déjà traitées (issue créée, issue déjà ouverte ou notice écartée).
SEEN_FILE = ROOT / ".seen_notices"
# « Pdt. » ou « post-primaire » dans le nom donnent une catégorie vide ou Prim (#330) :
# on les regarde aussi, le filtre texte écarte celles sans intentions de vote.
CATEGORIES = {"Pres", "Prim", ""}
# Corps des issues, éditable sans toucher au code.
TEMPLATE_FILE = ROOT / "docs" / "issue_template_nouveau_sondage.md"

DEFAULT_LIMIT = 10
TIMEOUT = 15

# Marqueur invisible qui porte le nom de fichier : sert au dédoublonnage.
MARKER_RE = re.compile(r"<!-- poll-file: ([^>]+?) -->")
# Commentaire d'en-tête du template (mode d'emploi), retiré avant envoi.
TEMPLATE_HEADER_RE = re.compile(r"\A\s*<!--.*?-->\s*", re.DOTALL)
# Ancien format d'issue, encore présent dans les issues ouvertes avant ce changement.
LEGACY_MARKER_RE = re.compile(r"\*\*Fichier PDF à vérifier:\*\* `([^`]+)`")
# Filtre sur le texte de la notice (pas de LLM) : une notice d'intentions de vote
# présidentielles contient ces deux mentions. Testé sur les 462 notices présidentielles
# du catalogue (2016-2026) : un seul sondage du dépôt écarté (10228, question « souhaitez-vous
# voir gagner », pas une intention de vote).
_ORDINAL = r"(?:premier|1\s*(?:er|re|ère|ᵉʳ|ʳᵉ)|second|2\s*(?:nd|e|ème|nde|ᵉ)|deuxième)"
_PRESIDENTIAL_ELECTION = (
    r"(?:de\s+l.{0,3}\s*[ée]lection\s+(?:pr[ée]sidentielle|du\s+pr[ée]sident)"  # de l'élection présidentielle
    r"|du\s+scrutin\s+pr[ée]sidentiel"  # du scrutin présidentiel
    r"|de\s+la\s+(?:prochaine\s+)?pr[ée]sidentielle)"  # de la présidentielle
)
PRESIDENTIAL_ROUND_RE = re.compile(rf"{_ORDINAL}\s+tour\s+{_PRESIDENTIAL_ELECTION}", re.I)
# Certaines notices posent la question sans jamais écrire « intentions de vote »
# (YouGov 2022, Harris 2017) : « Si le premier tour … avait lieu dimanche prochain »,
# « Si demain avait lieu le premier tour … ».
VOTE_INTENTION_RE = re.compile(
    r"intentions?\s+de\s+vote"
    rf"|si\s+(?:demain\s+)?(?:le\s+)?{_ORDINAL}\s+tour\s.{{0,80}}?(?:avait\s+lieu|se\s+(?:tenait|d[ée]roulait))"
    rf"|si\s+(?:demain|dimanche\s+prochain)\s+avait\s+lieu\s+le\s+{_ORDINAL}\s+tour",
    re.I,
)


def get_last_poll_count():
    """Get the last recorded number of polls"""
    if LAST_COUNT_FILE.exists():
        return int(LAST_COUNT_FILE.read_text().strip())
    return 261  # Default starting count


def _filename(poll):
    return (poll.get("filename") or "").strip()


def load_seen(catalog_polls):
    """Notices déjà traitées. Premier passage : amorcé depuis l'ancien compteur."""
    if SEEN_FILE.exists():
        return set(SEEN_FILE.read_text(encoding="utf-8").split("\n")) - {""}
    # L'ancien compteur comptait les lignes Pres : les dernières au-delà sont encore à traiter.
    pres = [poll for poll in catalog_polls if (poll.get("categorie") or "").strip() == "Pres"]
    pending = pres[get_last_poll_count() :]
    return {_filename(poll) for poll in catalog_polls} - {_filename(poll) for poll in pending}


def save_seen(seen):
    SEEN_FILE.write_text("\n".join(sorted(seen - {""})) + "\n", encoding="utf-8")
    print(f"📝 {SEEN_FILE.name}: {len(seen)} notice(s) déjà traitée(s)")


def get_catalog_polls():
    """Fetch presidential polls from the catalog"""
    print(f"📥 Fetching catalog from: {CATALOG_URL}")

    try:
        with urlopen(CATALOG_URL, timeout=TIMEOUT) as response:
            content = response.read().decode("utf-8")
    except (HTTPError, URLError, TimeoutError) as e:
        print(f"❌ Error fetching catalog: {e}")
        return []

    reader = csv.DictReader(content.splitlines())
    return [row for row in reader if (row.get("categorie") or "").strip() in CATEGORIES]


def url_exists(url):
    """Return True if the URL answers to a HEAD request"""
    try:
        with urlopen(Request(url, method="HEAD"), timeout=TIMEOUT) as response:
            return 200 <= response.status < 300
    except (HTTPError, URLError, TimeoutError, OSError):
        return False


def _mirror_url(base, path):
    """Build a URL on the catalog mirror, keeping the path separators intact"""
    return base + quote(path.strip())


def notice_links(poll_data):
    """Return (txt_url, pdf_url, source_url) for a catalog row.

    Le TXT est préféré au PDF, mais la colonne txt_path du catalogue annonce des
    fichiers qui n'existent pas toujours en amont : on ne renvoie le lien que
    si le fichier répond réellement.
    """
    pdf_path = (poll_data.get("pdf_path") or "").strip()
    txt_path = (poll_data.get("txt_path") or "").strip()
    source_url = (poll_data.get("url") or "").strip()

    if not txt_path and pdf_path.startswith("archives/"):
        txt_path = "archives_txt/" + pdf_path[len("archives/") :]
        txt_path = txt_path[: -len(".pdf")] + ".txt" if txt_path.endswith(".pdf") else ""

    txt_url = None
    if txt_path and url_exists(_mirror_url(RAW_BASE, txt_path)):
        txt_url = _mirror_url(BLOB_BASE, txt_path)

    pdf_url = _mirror_url(BLOB_BASE, pdf_path) if pdf_path else source_url

    return txt_url, pdf_url, source_url


def has_vote_intentions(poll_data):
    """False seulement si le texte de la notice est lisible et sans intentions de vote.

    Texte absent (pas encore extrait, notice scannée) : on garde la notice, comme avant.
    """
    pdf_path = (poll_data.get("pdf_path") or "").strip()
    if not pdf_path.startswith("archives/") or not pdf_path.endswith(".pdf"):
        return True
    txt_path = "archives_txt/" + pdf_path[len("archives/") : -len(".pdf")] + ".txt"
    try:
        with urlopen(_mirror_url(RAW_BASE, txt_path), timeout=TIMEOUT) as response:
            text = re.sub(r"\s+", " ", response.read().decode("utf-8", errors="ignore"))
    except (HTTPError, URLError, TimeoutError, OSError):
        return True
    if len(text) < 200:
        return True
    return bool(VOTE_INTENTION_RE.search(text) and PRESIDENTIAL_ROUND_RE.search(text))


def load_template():
    """Load the issue body template, minus its leading how-to comment"""
    body = TEMPLATE_HEADER_RE.sub("", TEMPLATE_FILE.read_text(encoding="utf-8"))
    if "-->" in body:
        # Le commentaire d'en-tête contient la séquence qui le referme : il se termine
        # trop tôt et son mode d'emploi fuirait dans les issues.
        print(f"⚠️  {TEMPLATE_FILE.name}: commentaire d'en-tête mal fermé, vérifier le rendu")
    return Template(body)


def build_issue(poll_data, repo, template=None):
    """Build the (title, body) of the issue for a catalog row"""
    filename = (poll_data.get("filename") or "Unknown").strip()
    name = (poll_data.get("name") or "").strip()
    creation_date = (poll_data.get("pdf creation-date") or "").strip()

    txt_url, pdf_url, source_url = notice_links(poll_data)

    # Les deux liens sont toujours présents ; seul le TXT peut manquer en amont,
    # auquel cas sa place est tenue par une mention explicite.
    if txt_url:
        txt_link = f"📝 **[Notice en texte]({txt_url})**"
    else:
        txt_link = "📝 _texte extrait pas encore disponible en amont_"
    pdf_link = f"📄 **[PDF]({pdf_url})**"

    template = template or load_template()
    body = template.safe_substitute(
        name=name,
        filename=filename,
        year=(poll_data.get("year") or "").strip(),
        creation_date=creation_date,
        links=f"{txt_link} · {pdf_link}",
        txt_link=txt_link,
        pdf_link=pdf_link,
        txt_url=txt_url or "",
        pdf_url=pdf_url,
        source_url=source_url,
        repo=repo,
    )

    # Ajouté hors template : le dédoublonnage en dépend.
    body = f"{body.rstrip()}\n\n<!-- poll-file: {filename} -->\n"

    return f"📊 Nouveau sondage: {name}", body


def _github_request(url, token, method="GET", payload=None):
    """Call the GitHub API and return the decoded JSON response"""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
            "User-Agent": "presidentielle2027-check-new-polls",
        },
    )
    with urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def get_existing_issues(repo, token):
    """Get filenames already covered by an open issue, to avoid duplicates"""
    existing_filenames = set()
    page = 1

    while True:
        query = f"state=open&labels=new-poll&per_page=100&page={page}"
        url = f"https://api.github.com/repos/{repo}/issues?{query}"
        issues = _github_request(url, token)
        if not issues:
            break

        for issue in issues:
            body = issue.get("body") or ""
            match = MARKER_RE.search(body) or LEGACY_MARKER_RE.search(body)
            if match:
                existing_filenames.add(match.group(1).strip())

        page += 1

    return existing_filenames


def create_issue(poll_data, repo, token, template=None):
    """Create a GitHub issue for a new poll"""
    title, body = build_issue(poll_data, repo, template)
    payload = {"title": title, "body": body, "labels": ["new-poll", "automated"]}
    return _github_request(f"https://api.github.com/repos/{repo}/issues", token, "POST", payload)


def trigger_llm_triage(repo, token, issue_number, ref):
    """Dispatch llm-mining.yml in triage mode for a newly created issue"""
    payload = {"ref": ref, "inputs": {"issue": str(issue_number), "mode": "triage"}}
    _github_request(
        f"https://api.github.com/repos/{repo}/actions/workflows/llm-mining.yml/dispatches",
        token,
        "POST",
        payload,
    )


def report_skipped(skipped):
    """Lister les notices écartées par le filtre texte, dans les logs et le résumé du run.

    Une notice écartée ne sera jamais revue (elle passe dans .seen_notices) : on la rend visible pour
    qu'un faux négatif se repère dans le résumé de l'action GitHub.
    """
    if not skipped:
        return
    lines = []
    for poll in skipped:
        filename = (poll.get("filename") or "").strip()
        pdf_path = (poll.get("pdf_path") or "").strip()
        print(f"⏭️  Sans intentions de vote dans le texte, pas d'issue: {filename}")
        link = _mirror_url(BLOB_BASE, pdf_path) if pdf_path else (poll.get("url") or "").strip()
        lines.append(f"- [{filename}]({link})" if link else f"- {filename}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        header = f"### ⏭️ {len(skipped)} notice(s) écartée(s) par le filtre texte (pas d'issue)\n\n"
        footer = "\n\nSi l'une d'elles contient des intentions de vote présidentielles, créer l'issue à la main.\n"
        with open(summary_file, "a", encoding="utf-8") as handle:
            handle.write(header + "\n".join(lines) + footer)


def find_new_polls(limit):
    """Return (catalog_polls, seen, new_polls, skipped)"""
    catalog_polls = get_catalog_polls()
    if not catalog_polls:
        return [], set(), [], []
    seen = load_seen(catalog_polls)
    print(f"📊 {len(catalog_polls)} notice(s) Pres/Prim/sans catégorie, {len(seen)} déjà traitée(s)")

    # Par nom de fichier et non par nombre de lignes : un doublon ou une notice
    # reclassée dans le catalogue ne masque plus une nouvelle notice.
    new_polls, names = [], set()
    for poll in catalog_polls:
        name = _filename(poll)
        if name and name not in seen and name not in names:
            names.add(name)
            new_polls.append(poll)
    if not new_polls:
        print("✅ No new polls detected")
        return catalog_polls, seen, [], []

    print(f"✨ Detected {len(new_polls)} new poll(s)")
    skipped = [poll for poll in new_polls if not has_vote_intentions(poll)]
    report_skipped(skipped)
    new_polls = [poll for poll in new_polls if poll not in skipped]
    if len(new_polls) > limit:
        print(f"⚠️  Limiting to {limit} poll(s), the others wait for the next run")

    return catalog_polls, seen, new_polls, skipped


def run_dry_run(repo, limit):
    """Preview the issues that would be created"""
    catalog_polls, _seen, new_polls, _skipped = find_new_polls(limit)
    if not catalog_polls:
        print("❌ Failed to fetch catalog or no presidential polls found.")
        return 1

    if not new_polls:
        return 0

    print(f"\n{'=' * 70}")
    print(f"📝 The following {min(len(new_polls), limit)} issue(s) would be created:")
    print(f"{'=' * 70}")

    template = load_template()
    for poll in new_polls[:limit]:
        title, body = build_issue(poll, repo, template)
        print(f"\n{'-' * 70}\n{title}\n{'-' * 70}\n{body}")

    print(f"{'=' * 70}")
    print("💡 To create them: workflow quotidien, ou Actions → Check for New Presidential Polls")
    print(f"{'=' * 70}\n")

    return 0


def run_create_issues(repo, token, limit):
    """Create the issues for real (CI mode)"""
    catalog_polls, seen, new_polls, skipped = find_new_polls(limit)
    if not catalog_polls:
        return 1

    # Écartées par le filtre texte : listées dans le résumé du run, pas revues ensuite.
    seen |= {_filename(poll) for poll in skipped}
    if not new_polls:
        save_seen(seen)
        return 0

    existing_issue_filenames = get_existing_issues(repo, token)
    print(f"🎫 Found {len(existing_issue_filenames)} open issue(s) already")

    seen |= {_filename(poll) for poll in new_polls} & existing_issue_filenames
    polls_to_create = [poll for poll in new_polls if _filename(poll) not in existing_issue_filenames]
    print(f"📝 Will create {len(polls_to_create[:limit])} new issue(s)")

    template = load_template()
    ref = os.environ.get("GITHUB_REF_NAME", "main")
    created_count = 0
    for poll in polls_to_create[:limit]:
        try:
            issue = create_issue(poll, repo, token, template)
            print(f"✅ Created issue #{issue['number']}: {issue['title']}")
            created_count += 1
            seen.add(_filename(poll))
        except Exception as e:  # noqa: BLE001 - on veut continuer sur les autres sondages
            print(f"❌ Failed to create issue for {poll.get('filename')}: {e}")
            continue
        try:
            trigger_llm_triage(repo, token, issue["number"], ref)
            print(f"🤖 Triggered triage workflow for issue #{issue['number']}")
        except Exception as e:  # noqa: BLE001 - l'issue existe déjà, on ne revient pas en arrière
            print(f"⚠️  Issue #{issue['number']} créée, mais triage non déclenché: {e}")

    # Une création ratée ou au-delà de --limit n'est pas marquée : elle repasse au prochain run.
    save_seen(seen)

    print(f"\n📊 Summary:")
    print(f"  - Current count: {len(catalog_polls)}")
    print(f"  - New polls: {len(new_polls)}")
    print(f"  - Issues created: {created_count}")

    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--create-issues",
        action="store_true",
        help="créer réellement les issues GitHub (mode CI, nécessite GITHUB_TOKEN)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"nombre maximum d'issues par exécution (défaut: {DEFAULT_LIMIT})",
    )
    args = parser.parse_args(argv)

    print("=" * 70)
    print("🔍 Checking for New Presidential Polls")
    print("=" * 70)

    repo = os.environ.get("GITHUB_REPOSITORY", "MieuxVoter/presidentielle2027")

    if not args.create_issues:
        return run_dry_run(repo, args.limit)

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print("❌ GITHUB_TOKEN is required with --create-issues")
        return 1

    return run_create_issues(repo, token, args.limit)


if __name__ == "__main__":
    sys.exit(main())
