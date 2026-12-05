"""Scoring and admitting candidate department URLs: generic hosts and paths, third-party sites, needles."""

from __future__ import annotations

import re

from enrichment.names.text_utils import extract_domain
from enrichment.web.search_terms import clean_name2_phrase, derive_acronym, extract_dept_core

# Generic words that aren't unit-distinguishing (every department has
# them; matching on them produces false positives).
_DEPT_GENERIC_TOKENS = {
    "department",
    "dept",
    "school",
    "institute",
    "center",
    "centre",
    "division",
    "faculty",
    "office",
    "group",
    "lab",
    "laboratory",
    "of",
    "for",
    "the",
    "and",
    "in",
    "on",
    "at",
    "to",
    "a",
    "an",
    "&",
    "research",
    "studies",
    "programme",
    "program",
}


# Subdomains that are administrative/cross-cutting, never a department
# home — pre-empt the SERP probe from latching onto them.
_GENERIC_HOST_PREFIXES = {
    "professorships",
    "inside",
    "calendar",
    "news",
    "alumni",
    "admin",
    "hr",
    "store",
    "shop",
    "give",
    "donate",
    "support",
    "events",
    "directory",
    "library",
    "libraries",
    "career",
    "careers",
    "jobs",
    "search",
    "secure",
    "my",
    "mail",
    "email",
    "wiki",
    "intranet",
    "media",
    "press",
    # Newsroom / magazine / marketing hosts an institution publishes its
    # stories on. A story about a department is not that department's home.
    "newsroom",
    "blog",
    "blogs",
    "stories",
    "story",
    "magazine",
    "today",
    "video",
    "videos",
    "podcast",
    "photos",
    "gallery",
    "giving",
    "apply",
    "admissions",
    "visit",
    "map",
    "maps",
    "about",
    "portal",
    "login",
    "auth",
    "sso",
    "help",
    "status",
    "sitemap",
    "archive",
    "archives",
    # Cross-cutting *services* an institution runs for every one of its
    # units. Each publishes a page PER department — a repository collection,
    # a catalogue entry, a library subject guide, an award citation — so the
    # page verifies and the path carries the department name, while the host
    # names the service. §5i drops most of these on its own (the host labels
    # carry no unit needle); listing them stops the probe a stage earlier,
    # before a verification fetch is spent.
    "digitalcommons",
    "scholarworks",
    "scholarcommons",
    "scholarship",
    "repository",
    "repositories",
    "commons",
    "dspace",
    "eprints",
    "catalog",
    "catalogue",
    "bulletin",
    "courses",
    "coursecatalog",
    "libguides",
    "guides",
    "libanswers",
    "facultyhonors",
    "awards",
    "profiles",
    "experts",
    "research",
    "researchguides",
    "publications",
    "scholar",
    "canvas",
    "blackboard",
    "moodle",
    "elearning",
    "online",
    "registrar",
    "bursar",
    "procurement",
    "purchasing",
    "tickets",
    "bookstore",
    "dining",
    "webmail",
    "forms",
    "docs",
    "hub",
    "connect",
    # Deliberately NOT listed, though each is a service host at some
    # institutions: `finance`, `athletics`, `sports`, `housing`, `honors`,
    # `extension`, `foundation`. Every one of them also names a real unit
    # somewhere — a business school's Department of Finance, a city's
    # Department of Housing, an Honors College, a land-grant university's
    # Cooperative Extension — and this list is a hard veto, unlike §5i, which
    # asks whether the host matches THIS record's Name 2 and so refuses them
    # only for the records they do not name.
}


# Registrable domains that are third-party platforms — never represent
# a department's web home. Used to filter no-site SERP results.
_THIRD_PARTY_DOMAINS = {
    "wikipedia.org",
    "linkedin.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "instagram.com",
    "reddit.com",
    "researchgate.net",
    "scholar.google.com",
    "google.com",
    "amazon.com",
    "indeed.com",
    "glassdoor.com",
    "pubmed.gov",
    "ncbi.nlm.nih.gov",
    "nih.gov",
    "doi.org",
    "academia.edu",
    "github.com",
    "github.io",
    "medium.com",
    "substack.com",
    # Blogging / site builders. A unit's account on one of these carries the
    # unit's name in the SUBDOMAIN, so §5i alone would accept
    # "nationwidechildrenshospital.tumblr.com" as a hospital department's web
    # home; the registrable domain is what disqualifies it.
    "tumblr.com",
    "wordpress.com",
    "blogspot.com",
    "weebly.com",
    "wixsite.com",
    "squarespace.com",
    "webflow.io",
    "notion.site",
    "pinterest.com",
    "flickr.com",
    "vimeo.com",
    "issuu.com",
    "eventbrite.com",
    "meetup.com",
    "tiktok.com",
    "threads.net",
    # Third-party directories that profile institutions. They rank well for
    # "<department> <institution>" and their pages genuinely describe the
    # unit — but the host belongs to the directory, not the institution.
    "collegeboard.org",
    "usnews.com",
    "niche.com",
    "petersons.com",
    "ratemyprofessors.com",
    "gradschools.com",
    "unigo.com",
    "crunchbase.com",
    "zoominfo.com",
    "dnb.com",
    "bloomberg.com",
    "yelp.com",
    "mapquest.com",
    "healthgrades.com",
    "vitals.com",
    "orcid.org",
    "semanticscholar.org",
    "jstor.org",
    "arxiv.org",
    "biorxiv.org",
    "sciencedirect.com",
    "springer.com",
    "wiley.com",
    "nature.com",
    "elsevier.com",
}


def _is_third_party_host(host: str) -> bool:
    """True if *host*'s registrable domain is a known third-party
    platform (Wikipedia, LinkedIn, etc.). Such hosts should never be
    accepted as a department_domain regardless of content match."""
    parts = host.split(".")
    if len(parts) >= 2:
        last_two = ".".join(parts[-2:])
        if last_two in _THIRD_PARTY_DOMAINS:
            return True
    return False


def _host_prefix_is_generic(host: str, base: str | None = None) -> bool:
    """True when *host* is an administrative / newsroom subdomain rather
    than a department home (``news.mit.edu``, ``events.stanford.edu``).

    :func:`_score_dept_candidate` already caps such hosts at 0, but the
    stage-0 GET probe, the stage-2b path-page scan and the cross-domain
    SERP fallback accept candidates without scoring them — a story URL
    like ``news.mit.edu/2026/chemistry-…`` would otherwise verify (the
    page does discuss the department) and, once the path is dropped by
    ``canonicalise_host``, ship as ``https://news.mit.edu``. This is the
    one guard all four acceptance paths share.

    Only a *subdomain* label is judged: with *base* known the base is
    stripped first, otherwise a host is treated as a subdomain only when
    it carries more than two labels, so a registrable domain that happens
    to be named ``press.org`` is left alone.
    """
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    base = (base or "").strip().lower().rstrip(".")
    if base and host.endswith("." + base):
        prefix = host[: -len("." + base)]
    elif host.count(".") >= 2:
        prefix = host.split(".", 1)[0]
    else:
        return False  # bare registrable domain — no prefix
    first_seg = prefix.split(".", 1)[0]
    return first_seg in _GENERIC_HOST_PREFIXES


# §5b: path segments that are non-department content (news, events, archived
# stories, calendars). A candidate whose path contains one of these is not a
# department landing page. Mirrors _GENERIC_HOST_PREFIXES but for the path.
_GENERIC_PATH_SEGMENTS = {
    "news",
    "news-events",
    "events",
    "event",
    "story",
    "stories",
    "article",
    "articles",
    "blog",
    "calendar",
    "archive",
    "colloquium",
    "seminar",
    "admin",
    "hr",
    "library",
    "libraries",
    "careers",
    "career",
    "directory",
    "media",
    "press",
}


# §5c: sub-pages of a department (penalised, not rejected — the landing page is
# preferred over "…/chemistry/undergrad/").
_SUBPAGE_PATH_SEGMENTS = {
    "undergrad",
    "undergraduate",
    "graduate",
    "grad",
    "people",
    "faculty",
    "staff",
    "contact",
    "admissions",
    "apply",
    "courses",
    "alumni",
    "giving",
}


_YEAR_SEG_RE = re.compile(r"^\d{4}$")


def _path_is_generic(path: str) -> bool:
    """True when any path segment is non-department content (§5b)."""
    return any(seg.lower() in _GENERIC_PATH_SEGMENTS for seg in (path or "").split("/") if seg)


def _path_canonicality_penalty(path: str) -> int:
    """§5c: a penalty (≥0) for deep / dated / sub-page paths, so a department
    landing page outranks an archived or sub-section page at the same host."""
    segs = [s for s in (path or "").split("/") if s]
    penalty = max(0, len(segs) - 1)  # prefer shallower
    if any(_YEAR_SEG_RE.match(s) for s in segs):  # dated / archive content
        penalty += 5
    if any(s.lower() in _SUBPAGE_PATH_SEGMENTS for s in segs):
        penalty += 3
    return penalty


_TOKEN_RE = re.compile(r"[A-Za-z]{3,}")


def _significant_dept_tokens(text: str) -> set[str]:
    """Pull unit-distinguishing tokens from *text* (cleaned name2).

    Lowercased alpha words ≥3 chars, minus generic descriptors. The
    result is what we expect to see in a real department URL.
    """
    return {
        t.lower() for t in _TOKEN_RE.findall(text or "") if t.lower() not in _DEPT_GENERIC_TOKENS
    }


def _seg_matches_needle(seg: str, needle: str) -> bool:
    """Match a host segment against a dept token/acronym, allowing the
    common abbreviation case where the subdomain is a prefix of the token
    ("chem" ← "chemistry", "phys" ← "physics") or vice versa.
    """
    seg = (seg or "").lower()
    needle = (needle or "").lower()
    if not seg or not needle:
        return False
    if needle in seg:  # substring (e.g. "cs" in "csail")
        return True
    # Shared leading prefix of ≥3 chars — abbreviation either direction.
    return min(len(seg), len(needle)) >= 3 and (needle.startswith(seg) or seg.startswith(needle))


def _score_dept_candidate(
    host: str,
    base: str,
    path: str,
    title: str,
    tokens: set[str],
    acronym: str | None,
) -> int:
    """Score a candidate URL host/path/title against the dept tokens
    and acronym.

    Strict rule: the host prefix MUST contain a significant token or
    the acronym (substring match) for any positive score. Path / title
    matches alone aren't enough — that's how parent hosts like
    ``fas.harvard.edu`` (FAS) or ``krieger.jhu.edu`` (umbrella school)
    were sneaking in.

    +3 host_prefix substring-contains a token/acronym
    +1 path substring-contains a token/acronym
    +1 title substring-contains a token/acronym
    0  generic admin host (blocklist) — capped regardless of signals
    0  host prefix doesn't contain anything → not a department host
    """
    needles: set[str] = set(tokens)
    if acronym and len(acronym) >= 2:
        needles.add(acronym.lower())
    if not needles:
        return 0

    host_prefix = host
    if host.endswith("." + base):
        host_prefix = host[: -len("." + base)]
    first_seg = host_prefix.split(".", 1)[0]
    if first_seg in _GENERIC_HOST_PREFIXES:
        return 0

    # The first host segment must match a token/acronym — allowing the
    # abbreviation case ("chem" ← "chemistry") so departments that use a
    # shortened subdomain are not rejected.
    if not any(_seg_matches_needle(first_seg, n) for n in needles):
        return 0

    score = 3
    path_lower = (path or "").lower()
    title_lower = (title or "").lower()
    # §5b/§5c: only reward a path match on a real department path — a generic
    # (news/events) path earns no bonus and a deep/dated path is penalised.
    if any(n in path_lower for n in needles) and not _path_is_generic(path):
        score += 1
        score -= min(2, _path_canonicality_penalty(path))
    if any(n in title_lower for n in needles):
        score += 1
    return score


def _label_matches_needle(label: str, needle: str) -> bool:
    """`_seg_matches_needle`, tightened for a *host label*.

    A 2–3 character needle is an acronym, and `_seg_matches_needle` accepts it
    anywhere inside the label — which is right for an acronym-shaped label
    (`cs` in `csail`, `sm` in `csm`) and wrong for a long one: "gh" (Global
    Health) is inside "brigham" and "ear" (Eye and Ear) is inside "research".
    Against a label longer than an acronym, a short needle has to lead it.
    """
    if len(needle) < 4 and len(label) > 6:
        return label.startswith(needle)
    return _seg_matches_needle(label, needle)


def _dept_needles(name2: str | None) -> set[str]:
    """The unit-naming needles for *name2* — significant tokens plus the
    acronym, the same derivation the probe stages run on their own input.

    Factored out so :func:`_host_names_the_unit` judges a host against exactly
    what the probe was looking for, from `finalise` as well as from inside the
    probe. The acronym is added in both its raw and its letters-only form:
    `derive_acronym` keeps an ampersand ("Science & Mathematics" → "S&M"), and
    a host spells the same acronym without it (`csm.rowan.edu`).
    """
    name2 = (name2 or "").strip()
    if not name2:
        return set()
    core = extract_dept_core(name2) or name2
    cleaned = clean_name2_phrase(core) or core
    needles = _significant_dept_tokens(cleaned)
    acronym = derive_acronym(cleaned)
    if acronym and len(acronym) >= 2:
        needles.add(acronym.lower())
        letters = re.sub(r"[^a-z]", "", acronym.lower())
        if len(letters) >= 2:
            needles.add(letters)
    return needles


def _host_names_the_unit(
    host: str,
    org_domain: str | None,
    needles: set[str],
) -> bool:
    """§5i — True when *host* itself names the unit.

    ``department_domain`` ships as a bare host: `canonicalise_host` drops the
    path, so the host is the whole of what the column says. A host earns the
    column only by carrying a unit needle in a label of its own —

    * a label below the registrable domain (`chem.ufl.edu`,
      `heb.fas.harvard.edu`, `chemistry.gc.cuny.edu`); or
    * the registrable label itself, but only when that registrable domain is
      NOT the organisation's — a unit with its own domain names itself there
      (`hbs.edu`), while a parent brand's homepage does not
      (`massgeneralbrigham.org` for a Brigham and Women's department).

    This is the host test `_score_dept_candidate` already applies for the
    scored stages (1 and 2), stated at the emit point so the stages that
    accept a candidate *without* scoring it (2b, 3) cannot ship a host the
    scored stages would have refused. Those stages accept on evidence that
    does not survive into the column — the department in a URL *path*, or on
    the page body — which is how a repository (`digitalcommons.usf.edu`), a
    course catalogue (`catalog.smu.edu`), a library guide
    (`libguides.csun.edu`), an awards page (`facultyhonors.umich.edu`) and a
    third-party directory (`bigfuture.collegeboard.org`) all came to be
    shipped as department domains: each hosts a real page about the unit,
    and none of them is the unit.
    """
    host = (host or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or not needles:
        return False
    registrable = (extract_domain(f"https://{host}") or "").strip().lower()
    if registrable and (host == registrable or host.endswith("." + registrable)):
        prefix = host[: -len(registrable)].rstrip(".")
    else:  # unparseable suffix — judge every label
        registrable, prefix = "", host
    labels = [seg for seg in prefix.split(".") if seg]
    if registrable and registrable != (org_domain or "").strip().lower():
        labels.append(registrable.split(".")[0])
    # A compound label is matched whole and by its parts: "rad-onc" names
    # Radiation Oncology through "rad", "science-math" names Science and
    # Mathematics through either half. `_seg_matches_needle` compares whole
    # strings, so the parts have to be offered to it separately.
    for label in list(labels):
        labels.extend(part for part in re.split(r"[-_]+", label) if part)
    return any(_label_matches_needle(label, n) for label in labels for n in needles)


def _dept_host_is_admissible(
    host: str,
    org_domain: str | None,
    base: str | None,
    needles: set[str],
) -> bool:
    """The one admissibility test every probe stage and the emit point share:
    not a third-party platform (§5g), not a cross-cutting service or newsroom
    host (§5g), and naming the unit itself (§5i)."""
    if not host:
        return False
    if _is_third_party_host(host):
        return False
    if _host_prefix_is_generic(host, base):
        return False
    return _host_names_the_unit(host, org_domain, needles)
