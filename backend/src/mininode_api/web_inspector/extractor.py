"""Static extraction of bounded observations from untrusted HTML data."""

from __future__ import annotations

import re
from copy import deepcopy
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from .fetcher import normalize_url
from .models import (
    CheckboxEvidence, ContactEvidence, CookieEvidence, EvidenceContract, FieldEvidence,
    FormEvidence, InspectionEvidence, InspectionFetchResult, LinkEvidence, PageEvidence,
    TargetEvidence, TransportEvidence,
)

PRIVACY_SIGNALS = ("privacidad", "privacy", "protección de datos", "proteccion de datos", "datos personales")
PREFERENCE_SIGNALS = (
    "preferencias de cookies", "configuración de cookies", "configuracion de cookies",
    "gestionar cookies", "administrar cookies", "cookie settings", "manage cookies",
)
COOKIE_BANNER_SIGNALS = (
    "usamos cookies", "utilizamos cookies", "uso de cookies", "aceptar cookies",
    "aceptar todas las cookies", "cookie consent", "we use cookies",
)
TECHNICAL_INPUT_TYPES = {"hidden", "submit", "button", "reset", "image"}
EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])")
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{5,}\d(?!\w)")
CONTENT_TEXT_LIMIT = 12000
FORM_HEADING_LIMIT = 160
FORM_LEGEND_LIMIT = 160
FORM_INTRODUCTORY_TEXT_LIMIT = 300
FORM_SUBMIT_TEXT_LIMIT = 120
_FORM_LOCAL_SIBLING_LIMIT = 3
_FORM_CONTEXT_ANCESTOR_LIMIT = 4
_FORM_CONTEXT_SUBSTANTIVE_TEXT_LENGTH = 60
_FORM_HEADING_TAGS = tuple(f"h{level}" for level in range(1, 7))
_FORM_CONTEXT_CONTAINERS = {"div", "section", "article", "main"}
_FORM_CONTEXT_TEXT_TAGS = {"p", "small", "div", "section", "article"}
_FORM_CONTEXT_FORBIDDEN = (
    "form", "input", "select", "textarea", "button", "label", "legend",
)
_SUBSTANTIVE_TEXT_LENGTH = 40
_POLICY_HEADING_RE = re.compile(
    r"\b(?:pol[ií]tica de privacidad|privacy policy|aviso de privacidad|"
    r"pol[ií]tica de protecci[oó]n de datos)\b", re.I,
)
_POLICY_METADATA_START_RE = re.compile(
    r"^(?:versi[oó]n|revisi[oó]n|[uú]ltima actualizaci[oó]n|"
    r"fecha de (?:actualizaci[oó]n|publicaci[oó]n|vigencia)|"
    r"vigente desde|last updated|effective date|revision)\b", re.I,
)
_PLATFORM_VERSION_RE = re.compile(
    r"\b(?:plataforma|platform|software|sistema|system|aplicaci[oó]n|app|producto)\b",
    re.I,
)
_CONTENT_NOISE_ELEMENTS = ("script", "style", "template", "header", "nav", "footer", "aside", "form")
# Keep Cloudflare email protection as structural, in-memory evidence.
# Never insert a magic token into untrusted document text.
_CF_EMAIL_HEX = re.compile(r"(?:[a-fA-F0-9]{2}){4,128}$")
_CF_EMAIL_PATH = "/cdn-cgi/l/email-protection"
_RIGHTS_BLOCK_TAGS = (
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "address",
    "div", "section", "td", "th", "a", "span",
)
_RIGHTS_STRUCTURAL_TAGS = (
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "address",
    "div", "section", "td", "th",
)


def _has_verified_email_markup(element: Tag) -> bool:
    """Recognize real mailto/Cloudflare markup, never a token in page text.

    Cloudflare addresses remain encoded. A standalone <a> or <span> must be
    inspected itself, not only through its descendants.
    """
    anchors = ([element] if element.name == "a" else []) + element.find_all("a", href=True)
    for anchor in anchors:
        try:
            parsed = urlsplit(str(anchor.get("href") or ""))
        except ValueError:
            # Broken URL syntax in an unrelated anchor is not email evidence.
            continue
        if parsed.scheme == "mailto" and EMAIL_RE.fullmatch(parsed.path or ""):
            return True
        if parsed.path == _CF_EMAIL_PATH and _CF_EMAIL_HEX.fullmatch(parsed.fragment or ""):
            return True
    marked = ([element] if element.has_attr("data-cfemail") else []) + element.find_all(
        attrs={"data-cfemail": True}
    )
    return any(
        "__cf_email__" in node.get("class", [])
        and _CF_EMAIL_HEX.fullmatch(str(node.get("data-cfemail") or ""))
        for node in marked
    )


def _document_root(soup: BeautifulSoup) -> Tag:
    """Use the same substantive root for text and structural evidence."""
    mains = soup.find_all("main")
    candidate = mains[0] if len(mains) == 1 else None
    if not isinstance(candidate, Tag) or len(_text(candidate)) < _SUBSTANTIVE_TEXT_LENGTH:
        articles = [
            article for article in soup.find_all("article")
            if isinstance(article, Tag) and len(_text(article)) >= _SUBSTANTIVE_TEXT_LENGTH
        ]
        candidate = max(articles, key=lambda tag: len(_text(tag)), default=None)
    root = candidate if isinstance(candidate, Tag) else (soup.body or soup)
    # Preserve the legacy clean-content fallback when the selected main or
    # article consists only of navigation/header material.
    clean = deepcopy(root)
    for removable in clean.find_all(_CONTENT_NOISE_ELEMENTS):
        removable.decompose()
    if len(_text(clean)) < _SUBSTANTIVE_TEXT_LENGTH:
        return soup.body or soup
    return root


def _rights_channel_blocks(soup: BeautifulSoup) -> tuple[tuple[str, bool, int], ...]:
    """Document blocks with trusted email-presence flags and section boundaries.

    Strings remain untrusted document text; booleans come only from inspected
    mailto/Cloudflare HTML. Adjacent blocks may share rights context only inside
    their actual containing <section>, never across sibling sections.
    """
    clean_root = deepcopy(_document_root(soup))
    for removable in clean_root.find_all(_CONTENT_NOISE_ELEMENTS):
        removable.decompose()
    groups: dict[int, int] = {}
    result: list[tuple[str, bool, int]] = []
    total_chars = 0
    emitted: set[int] = set()
    for node in clean_root.find_all(_RIGHTS_BLOCK_TAGS):
        # Split structural descendants, but keep inline <a>/<span> together
        # with their containing paragraph, cell or wrapper when appropriate.
        if node.name in {"div", "section", "td", "th"} and node.find(
            _RIGHTS_STRUCTURAL_TAGS
        ):
            continue
        if any(id(parent) in emitted for parent in node.parents):
            continue
        # Only standalone spans carrying an actual channel are relevant.
        # Ordinary styling spans must not consume the extraction text budget.
        if node.name == "span" and not (
            EMAIL_RE.search(_text(node)) or _has_verified_email_markup(node)
        ):
            continue
        value = _text(node)
        if not value:
            continue
        remaining = CONTENT_TEXT_LIMIT - total_chars
        if remaining <= 0:
            break
        value = value[:remaining]
        total_chars += len(value)
        section = node if node.name == "section" else node.find_parent("section")
        identity = id(section) if section is not None else id(clean_root)
        if identity not in groups:
            groups[identity] = len(groups)
        result.append((value, _has_verified_email_markup(node), groups[identity]))
        emitted.add(id(node))
    if not result:
        value = _text(clean_root)[:CONTENT_TEXT_LIMIT]
        if value:
            result.append((value, _has_verified_email_markup(clean_root), 0))
    return tuple(result)

@dataclass
class PageExtraction:
    title: str | None
    visible_text: str = ""
    links: list[LinkEvidence] = field(default_factory=list)
    forms: list[FormEvidence] = field(default_factory=list)
    contacts: list[ContactEvidence] = field(default_factory=list)
    banner_detected: bool = False
    preferences_detected: bool = False
    mixed_content: bool = False
    content_text: str | None = None
    policy_header_reference: str | None = None
    rights_channel_blocks: tuple[tuple[str, bool, int], ...] | None = None


def _text(tag: Tag) -> str:
    return " ".join(tag.get_text(" ", strip=True).split())


def _clean_content_text(soup: BeautifulSoup) -> str | None:
    """Return a bounded main-content sample without mutating extraction DOM."""
    clean_root = deepcopy(_document_root(soup))
    for removable in clean_root.find_all(_CONTENT_NOISE_ELEMENTS):
        removable.decompose()
    content = _text(clean_root)
    return content[:CONTENT_TEXT_LIMIT] if len(content) >= _SUBSTANTIVE_TEXT_LENGTH else None


def _policy_header_reference(soup: BeautifulSoup) -> str | None:
    """Read explicit date/version metadata from a policy document's own header.

    Only a standalone metadata element beneath a policy heading inside the
    main document qualifies. Navigation text, platform versions, and headings
    that merely link to a policy do not.
    """
    mains = soup.find_all("main")
    if len(mains) != 1:
        return None
    for header in mains[0].find_all("header"):
        if not isinstance(header.parent, Tag) or header.parent.name not in {"main", "article"}:
            continue
        title = header.find(["h1", "h2"], recursive=False)
        if not isinstance(title, Tag) or not _POLICY_HEADING_RE.search(_text(title)):
            continue
        for metadata in header.find_all(["p", "small", "time"], recursive=False):
            reference = _text(metadata)
            if (
                _POLICY_METADATA_START_RE.search(reference)
                and not _PLATFORM_VERSION_RE.search(reference)
            ):
                return reference[:320]
    return None


def _label(control: Tag, soup: BeautifulSoup) -> str:
    identifier = control.get("id")
    if identifier:
        explicit = soup.find("label", attrs={"for": identifier})
        if isinstance(explicit, Tag):
            return _text(explicit)
    parent = control.find_parent("label")
    if isinstance(parent, Tag):
        return _text(parent)
    return str(control.get("aria-label") or control.get("placeholder") or "").strip()


def _bounded_text(tag: Tag, limit: int) -> str | None:
    value = _text(tag)
    return value[:limit] if value else None


def _context_block_values(
    tag: Tag, *, allow_nested_heading: bool = False
) -> tuple[str | None, str | None, bool]:
    """Extract bounded text from a passive block or signal that it is ambiguous."""

    if tag.name not in _FORM_CONTEXT_TEXT_TAGS and tag.name not in _FORM_HEADING_TAGS:
        return None, None, True
    if tag.find(_FORM_CONTEXT_FORBIDDEN):
        return None, None, True

    has_link = bool(tag.find("a", href=True))
    if tag.name in _FORM_HEADING_TAGS:
        if has_link:
            return None, None, True
        return _bounded_text(tag, FORM_HEADING_LIMIT), None, False

    headings = [
        heading for heading in tag.find_all(_FORM_HEADING_TAGS)
        if _bounded_text(heading, FORM_HEADING_LIMIT)
    ]
    if headings and not allow_nested_heading:
        return None, None, True
    if len(headings) > 1:
        return None, None, True
    if headings and headings[0].find("a", href=True):
        return None, None, True
    heading = _bounded_text(headings[0], FORM_HEADING_LIMIT) if headings else None
    if has_link and heading is None:
        return None, None, True

    introduction: str | None = None
    if tag.name in {"p", "small"}:
        if not has_link:
            introduction = _bounded_text(tag, FORM_INTRODUCTORY_TEXT_LIMIT)
    else:
        safe_values: list[str] = []
        for candidate in tag.find_all(["p", "small"]):
            if candidate.find(_FORM_CONTEXT_FORBIDDEN) or candidate.find("a", href=True):
                continue
            value = _bounded_text(candidate, FORM_INTRODUCTORY_TEXT_LIMIT)
            if value:
                safe_values.append(value)
        substantial = [
            value for value in safe_values
            if len(value) >= _FORM_CONTEXT_SUBSTANTIVE_TEXT_LENGTH
        ]
        if substantial:
            introduction = substantial[-1]
        elif safe_values:
            introduction = safe_values[-1]
        elif heading is None:
            introduction = _bounded_text(tag, FORM_INTRODUCTORY_TEXT_LIMIT)

    return heading, introduction, False


def _external_form_context(form: Tag) -> tuple[str | None, str | None]:
    """Return local preceding context, including bounded wrapper levels."""

    anchor: Tag = form
    for _depth in range(_FORM_CONTEXT_ANCESTOR_LIMIT + 1):
        parent = anchor.parent
        if not isinstance(parent, Tag) or parent.name in {"body", "html", "header", "nav", "footer"}:
            break

        heading: str | None = None
        introduction: str | None = None
        inspected = 0
        for sibling in anchor.previous_siblings:
            if not isinstance(sibling, Tag):
                continue
            inspected += 1
            if inspected > _FORM_LOCAL_SIBLING_LIMIT:
                break

            # A previous form (or wrapper containing one) is a hard boundary:
            # text between forms must never be attributed to the later form.
            if sibling.name == "form" or sibling.find("form"):
                return None, None

            sibling_heading, sibling_intro, ambiguous = _context_block_values(
                sibling, allow_nested_heading=_depth > 0
            )
            if ambiguous:
                break
            if introduction is None and sibling_intro:
                introduction = sibling_intro
            if heading is None and sibling_heading:
                heading = sibling_heading
                return heading, introduction
            if heading and introduction:
                return heading, introduction

        if heading or introduction:
            return heading, introduction
        if parent.name not in _FORM_CONTEXT_CONTAINERS:
            break
        anchor = parent

    return None, None


def _form_heading(form: Tag) -> str | None:
    internal = form.find(_FORM_HEADING_TAGS)
    if isinstance(internal, Tag):
        value = _bounded_text(internal, FORM_HEADING_LIMIT)
        if value:
            return value
    return _external_form_context(form)[0]


def _form_introductory_text(form: Tag) -> str | None:
    for candidate in form.find_all(True):
        if candidate.name in {"input", "select", "textarea", "button"}:
            break
        if candidate.name not in {"p", "small", "div"}:
            continue
        if candidate.find(["form", "input", "select", "textarea", "button", "label", "legend"]):
            continue
        if candidate.find(_FORM_HEADING_TAGS):
            continue
        if candidate.find("a", href=True):
            continue
        value = _bounded_text(candidate, FORM_INTRODUCTORY_TEXT_LIMIT)
        if value:
            return value
    return _external_form_context(form)[1]


def _form_submit_text(form: Tag) -> str | None:
    values: list[str] = []
    for control in form.find_all(["button", "input"]):
        kind = str(control.get("type") or ("submit" if control.name == "button" else "text")).lower()
        if kind != "submit":
            continue
        value = _text(control) if control.name == "button" else str(control.get("value") or "").strip()
        value = " ".join(value.split())
        if value and value not in values:
            values.append(value)
    combined = " | ".join(values)
    return combined[:FORM_SUBMIT_TEXT_LIMIT] or None


def _links(soup: BeautifulSoup, source_url: str) -> list[LinkEvidence]:
    result: list[LinkEvidence] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        try:
            if urlsplit(href).scheme.lower() in {"javascript", "data", "mailto", "tel"}:
                continue
            url = urljoin(source_url, href)
            normalize_url(url)  # Validate syntax/port without altering link identity.
        except (TypeError, ValueError):
            # Untrusted HTML can contain malformed IPv6, ports or URL syntax.
            # Keep scanning other anchors instead of failing the diagnosis.
            continue
        if url not in seen:
            seen.add(url)
            result.append(LinkEvidence(url, _text(anchor), source_url))
    return result


def _form_action_url(source_url: str, action: str | None) -> str:
    """Resolve an inert form action, without inventing a valid endpoint.

    An omitted/empty action submits to the containing page per HTML rules.
    An explicitly malformed URL is unknown; never replace it with the
    containing page (which would falsely imply secure form transport).
    """
    if not action:
        return source_url
    try:
        resolved = urljoin(source_url, action)
        normalize_url(resolved)  # Detect malformed IPv6 and invalid/out-of-range ports.
        return resolved
    except (TypeError, ValueError):
        return ""


def _forms(soup: BeautifulSoup, source_url: str) -> list[FormEvidence]:
    results: list[FormEvidence] = []
    for form in soup.find_all("form"):
        fields: list[FieldEvidence] = []
        checkboxes: list[CheckboxEvidence] = []
        for control in form.find_all(["input", "select", "textarea"]):
            kind = str(control.get("type") or ("select" if control.name == "select" else "textarea" if control.name == "textarea" else "text")).lower()
            if kind in TECHNICAL_INPUT_TYPES:
                continue
            name = str(control.get("name") or "")
            label = _label(control, soup)
            if kind == "checkbox":
                checkboxes.append(CheckboxEvidence(name, label))
            else:
                fields.append(FieldEvidence(name, kind, label, control.has_attr("required")))
        context = form.find_parent(["div", "section", "article"])
        context = context if isinstance(context, Tag) else form
        nearby = _text(context)[:500]
        privacy_links: list[LinkEvidence] = []
        seen_privacy_links: set[str] = set()
        for anchor in context.find_all("a", href=True):
            signal = f"{_text(anchor)} {anchor['href']}".lower()
            if any(term in signal for term in PRIVACY_SIGNALS):
                try:
                    url = urljoin(source_url, str(anchor["href"]))
                    normalize_url(url)
                except (TypeError, ValueError):
                    continue
                if url not in seen_privacy_links:
                    seen_privacy_links.add(url)
                    privacy_links.append(LinkEvidence(url, _text(anchor), source_url))
        results.append(FormEvidence(
            source_url=source_url,
            action=_form_action_url(source_url, str(form.get("action") or "").strip()),
            method=str(form.get("method") or "get").lower(),
            fields=fields,
            checkboxes=checkboxes,
            nearby_text=nearby,
            privacy_links=privacy_links,
            heading=_form_heading(form),
            legend=next((
                value for item in form.find_all("legend")
                if (value := _bounded_text(item, FORM_LEGEND_LIMIT))
            ), None),
            introductory_text=_form_introductory_text(form),
            submit_text=_form_submit_text(form),
        ))
    return results


def _contacts(soup: BeautifulSoup, source_url: str) -> list[ContactEvidence]:
    emails: set[str] = set()
    phones: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"])
        if href.lower().startswith("mailto:"):
            value = href[7:].split("?", 1)[0].strip()
            if EMAIL_RE.fullmatch(value):
                emails.add(value)
        elif href.lower().startswith("tel:"):
            value = href[4:].strip()
            if sum(character.isdigit() for character in value) >= 7:
                phones.add(value)
    visible = _text(soup)
    emails.update(EMAIL_RE.findall(visible))
    for match in PHONE_RE.findall(visible):
        value = match.strip()
        if sum(character.isdigit() for character in value) >= 7:
            phones.add(value)
    return [ContactEvidence(source_url, email=value) for value in sorted(emails)] + [ContactEvidence(source_url, phone=value) for value in sorted(phones)]


def extract_page(html: str, source_url: str) -> PageExtraction:
    """Parse HTML as inert data; this function performs no I/O or execution."""

    soup = BeautifulSoup(html, "lxml")
    title_tag = soup.find("title")
    title = _text(title_tag) if isinstance(title_tag, Tag) else None
    mixed = urlsplit(source_url).scheme == "https" and any(
        str(tag.get(attribute, "")).lower().startswith("http://")
        for tag_name, attribute in (("img", "src"), ("script", "src"), ("link", "href"), ("iframe", "src"), ("source", "src"))
        for tag in soup.find_all(tag_name)
    )
    for removable in soup.find_all(["script", "style", "template"]):
        removable.decompose()
    visible_text = _text(soup)
    content_text = _clean_content_text(soup)
    policy_header_reference = _policy_header_reference(soup)
    visible = visible_text.lower()
    return PageExtraction(
        title=title,
        # Bounded document text lets domain packs retain deterministic signals
        # without retaining the complete untrusted document.
        visible_text=visible_text[:4000],
        content_text=content_text,
        policy_header_reference=policy_header_reference,
        rights_channel_blocks=_rights_channel_blocks(soup),
        links=_links(soup, source_url),
        forms=_forms(soup, source_url),
        contacts=_contacts(soup, source_url),
        banner_detected=any(signal in visible for signal in COOKIE_BANNER_SIGNALS),
        preferences_detected=any(signal in visible for signal in PREFERENCE_SIGNALS),
        mixed_content=mixed,
    )


def build_evidence(
    fetch_result: InspectionFetchResult,
    additional_links: Iterable[LinkEvidence] | None = None,
) -> EvidenceContract:
    """Build Evidence Contract v0.2 from an existing bounded fetch result."""

    pages: list[PageEvidence] = []
    links: list[LinkEvidence] = []
    forms: list[FormEvidence] = []
    contacts: list[ContactEvidence] = []
    cookie_names: list[str] = []
    banner = preferences = False
    https_mixed: list[bool] = []
    successful = [page for page in fetch_result.pages if page.error is None and page.html is not None and page.final_url]
    for page in successful:
        assert page.final_url is not None and page.html is not None
        extracted = extract_page(page.html, page.final_url)
        pages.append(PageEvidence(
            url=page.final_url,
            status_code=page.status_code,
            title=extracted.title,
            content_type=page.content_type,
            requested_url=page.requested_url,
            visible_text=extracted.visible_text,
            content_text=extracted.content_text,
            policy_header_reference=extracted.policy_header_reference,
            rights_channel_blocks=extracted.rights_channel_blocks,
        ))
        links.extend(extracted.links)
        forms.extend(extracted.forms)
        contacts.extend(extracted.contacts)
        banner |= extracted.banner_detected
        preferences |= extracted.preferences_detected
        for name in page.set_cookie_names:
            if name not in cookie_names:
                cookie_names.append(name)
        if urlsplit(page.final_url).scheme == "https":
            https_mixed.append(extracted.mixed_content)

    links.extend(additional_links or [])
    deduplicated_links: list[LinkEvidence] = []
    seen_links: set[tuple[str, str, str]] = set()
    for link in links:
        identity = (link.url, link.text, link.source_url)
        if identity not in seen_links:
            seen_links.add(identity)
            deduplicated_links.append(link)

    try:
        normalized_target = normalize_url(fetch_result.target_url)
    except ValueError:
        normalized_target = fetch_result.target_url
    target_page = next(
        (
            page
            for page in fetch_result.pages
            if _normalized_or_original(page.requested_url) == normalized_target
        ),
        None,
    )
    final_url = target_page.final_url if target_page is not None else None
    requested_scheme = urlsplit(fetch_result.target_url).scheme.lower()
    final_scheme = urlsplit(final_url).scheme.lower() if final_url else ""
    redirects_to_https = (final_scheme == "https") if requested_scheme == "http" and final_url else None
    errors = [{"code": error.code, "message": error.message, "url": error.url} for error in fetch_result.errors]
    return EvidenceContract(
        target=TargetEvidence(fetch_result.target_url, final_url, urlsplit(final_url or fetch_result.target_url).hostname),
        inspection=InspectionEvidence(fetch_result.pages_requested, len(successful), fetch_result.limited, errors),
        pages=pages,
        transport=TransportEvidence(
            https=(final_scheme == "https") if final_url else None,
            tls_valid=target_page.tls_valid if target_page is not None else None,
            http_redirects_to_https=redirects_to_https,
            mixed_content=any(https_mixed) if https_mixed else None,
        ),
        links=deduplicated_links,
        forms=forms,
        cookies=CookieEvidence(bool(cookie_names), cookie_names, banner, preferences),
        contacts=contacts,
    )


def _normalized_or_original(url: str) -> str:
    try:
        return normalize_url(url)
    except ValueError:
        return url
