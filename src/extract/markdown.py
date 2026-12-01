"""Convert rendered HTML into LLM-ready Markdown.

Mirrors the approach the market leaders take (Crawl4AI / Firecrawl): a tuned
html2text pass for the conversion plus optional noise filtering applied to the
*HTML* before conversion (never to the markdown string). Pure, synchronous
helpers — the worker calls them after render; the LLM-based filter lives in
src/presets/llm/markdown_filter.py because it needs an async client.
"""
from __future__ import annotations

import math
import re
from urllib.parse import urljoin

import html2text
from lxml import etree, html as lxml_html

# Markdown inline link: [text](url "optional title"). Captures text + url.
# The negative lookbehind skips image syntax ![alt](url) so a page's images
# don't turn into bogus citations.
_INLINE_LINK = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")

# Boilerplate selectors removed when only_main_content is requested. Ported
# from Firecrawl's excludeNonMainTags list, minus its hardcoded `.swoogo-*`
# carve-out (a single-customer special case). Default-off in our API because
# yozh-law-checker specifically audits footer/cookie/nav elements.
_EXCLUDE_NON_MAIN = [
    "header", "footer", "nav", "aside",
    ".header", ".top", ".navbar", "#header",
    ".footer", ".bottom", "#footer",
    ".sidebar", ".side", ".aside", "#sidebar",
    ".modal", ".popup", "#modal", ".overlay",
    ".ad", ".ads", ".advert", "#ad",
    ".lang-selector", ".language", "#language-selector",
    ".social", ".social-media", ".social-links", "#social",
    ".menu", ".navigation", "#nav",
    ".breadcrumbs", "#breadcrumbs",
    ".share", "#share", ".widget", "#widget",
    ".cookie", "#cookie",
]
# Selectors that name a position, not a kind of block: texinfo titles a manual
# h1.top (and older ones wrap it in div.top), Haddock wraps every declaration
# in div.top, while Apache's .top is a back-to-top link. They keep a match
# that holds prose (_holds_prose): what a back-to-top link, a bar of links or a
# control never is.
_POSITIONAL_SELECTORS = frozenset({".top", ".bottom"})
# A table or a definition list is not prose as a whole -- a footer table of links
# with one "Copyright" in it would be kept entire -- but a paragraph in a cell is.
_PROSE_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "p", "pre", "blockquote"})
# Two letters in a row: a separator, an arrow, a close "X", a year or a page
# number is not a word.
_WORD = re.compile(r"[^\W\d_]{2}")
# Controls, native or by ARIA role: a label ("Back to top", a language list) is
# not prose, whatever markup wraps it.
_CONTROL_TAGS = frozenset({"button", "select", "input", "textarea", "label"})
_CONTROL_ROLES = frozenset({
    "button", "link", "menu", "menubar", "menuitem", "tab", "tablist", "toolbar", "listbox",
    "option", "combobox", "searchbox", "textbox", "checkbox", "radio", "switch", "slider",
    "spinbutton",
})


def html_to_markdown(
    html: str,
    *,
    base_url: str = "",
    ignore_links: bool = False,
    ignore_images: bool = False,
    body_width: int = 0,
) -> str:
    """Render `html` to Markdown via a tuned html2text converter.

    body_width=0 disables hard line wrapping (long paragraphs stay on one
    line, which LLMs prefer). mark_code=True emits fenced code blocks.
    """
    converter = html2text.HTML2Text(baseurl=base_url)
    converter.body_width = body_width
    converter.ignore_links = ignore_links
    converter.ignore_images = ignore_images
    converter.mark_code = True
    markdown = converter.handle(html)
    return _fence_code_blocks(markdown).strip()


def _fence_code_blocks(markdown: str) -> str:
    """Turn html2text `[code]`/`[/code]` markers into ``` fenced blocks.

    With mark_code=True html2text wraps code in `[code]`/`[/code]` and indents
    the body four spaces. LLMs read fenced blocks better, so we swap the
    markers for ``` fences and drop the one level of indentation it added.
    """
    out: list[str] = []
    in_code = False
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped == "[code]":
            in_code = True
            out.append("```")
        elif stripped == "[/code]":
            in_code = False
            out.append("```")
        elif in_code and line.startswith("    "):
            out.append(line[4:])
        else:
            out.append(line)
    return "\n".join(out)


def only_main_content(html: str) -> str:
    """Strip navigation/boilerplate, returning the cleaned HTML.

    Selector-based (like Firecrawl), not Readability — cheap and predictable.
    A match that holds most of the page's content is never dropped (see
    _main_content_chain), nor one of _POSITIONAL_SELECTORS that holds any.
    Returns the input unchanged when it is empty or unparseable so the caller
    can convert whatever it has rather than failing the scrape.
    """
    doc = _parse_or_none(html)
    if doc is None:
        return html
    keep = _main_content_chain(doc)
    for selector in _EXCLUDE_NON_MAIN:
        positional = selector in _POSITIONAL_SELECTORS
        for node in doc.cssselect(selector):
            if node not in keep and not (positional and _holds_prose(node)):
                node.drop_tree()
    return lxml_html.tostring(doc, encoding="unicode")


def _holds_prose(element) -> bool:
    """Whether `element` holds a heading, paragraph, code block or quote with a
    word in its content text, and sits inside no boilerplate or control: a
    role=dialog or a consent banner is removed by no selector, so what it wraps
    must not be kept for its words. Positive, because the negative forms kept
    leaking: any text let a "|" between footer links through, a word let a
    role=button's label through."""
    if any(_is_not_prose(ancestor) for ancestor in element.iterancestors()):
        return False
    return any(_holds_a_word(block) for block in _prose_blocks(element))


def _is_not_prose(element) -> bool:
    """Boilerplate (_is_not_content) or a control."""
    if _is_not_content(element):
        return True
    return element.tag in _CONTROL_TAGS or bool(
        _CONTROL_ROLES.intersection((element.get("role") or "").lower().split())
    )


def _prose_blocks(element):
    """The _PROSE_TAGS elements at or under `element`, outside boilerplate and
    controls."""
    if _is_not_prose(element):
        return
    if element.tag in _PROSE_TAGS:
        yield element
        return
    for child in element:
        yield from _prose_blocks(child)


def _holds_a_word(element) -> bool:
    """Whether `element` has a word outside links, landmarks, overlays, named
    chrome and controls (_is_not_prose)."""
    if _is_not_prose(element):
        return False
    return (any(_WORD.search(piece or "") for piece in [element.text, *(child.tail for child in element)])
            or any(_holds_a_word(child) for child in element))


def _word_pattern(affixes: frozenset[str], whole: frozenset[str] = frozenset()) -> re.Pattern[str]:
    """A class/id matcher that works per word -- class and id split on
    whitespace, '-' and '_' -- and never inside one: `affixes` match a word
    whole or at its start or end ('topnav', 'cookiebanner'), `whole` only
    whole. One pattern, since it runs on every element a cleaner looks at."""
    parts = []
    if affixes:
        alt = "|".join(sorted(affixes))
        parts += [rf"(?:^|[\s_-])(?:{alt})", rf"(?:{alt})(?:$|[\s_-])"]
    if whole:
        alt = "|".join(sorted(whole))
        parts.append(rf"(?:^|[\s_-])(?:{alt})(?:$|[\s_-])")
    return re.compile("|".join(parts), re.IGNORECASE)


def _classid(node) -> str:
    return " ".join(filter(None, (node.get("class"), node.get("id"))))


# class/id words that mark boilerplate, matched per word (_word_pattern): a
# substring 'ad' hit 'heading', 'padding', 'readme', 'download' and 'thead',
# and 'side' hit 'inside', each costing a content block its class score.
# 'ad', 'ads', 'side' and 'share' begin and end too many ordinary words
# ('address', 'uploads', 'sidenote', 'shared'), so they match only whole.
_BOILERPLATE_WORDS = frozenset({
    "nav", "navbar", "navigation", "sidenav", "menu", "footer", "header", "sidebar",
    "advert", "adsbygoogle", "social", "sharethis", "addtoany", "widget", "breadcrumb",
    "breadcrumbs", "cookie", "popup", "modal", "banner", "promo",
})
_BOILERPLATE_WHOLE_WORDS = frozenset({"ad", "ads", "side", "share"})
_BOILERPLATE_CLASSID = _word_pattern(_BOILERPLATE_WORDS, _BOILERPLATE_WHOLE_WORDS)


def _is_boilerplate_classid(classid: str) -> bool:
    return _BOILERPLATE_CLASSID.search(classid) is not None


# Text that does not count as a page's content: what is not rendered (the
# <head>'s title; a Next.js page ships its whole state as JSON in a script),
# link text (a menu is a pile of links, whatever element or class builds it),
# the landmarks that are boilerplate by definition, as elements or as ARIA
# roles, overlays however they are marked (dialogs, modals and popups styled
# by class alone, consent banners -- OneTrust's is a plain region known only by
# its id), and what only_main_content's selectors name exactly (div.footer,
# div#sidebar), so the chain never stops it removing them. Exactly, not by
# word: generated class names put chrome words on the wrappers that hold the
# content (GitHub's IssueBody-module__headerRow, Sphinx's wy-grid-for-nav).
# Leaving too much out is the safe side: an element that should have counted
# only costs protection, and without the chain the page is cleaned exactly as
# before.
_NOT_CONTENT = frozenset({
    "head", "script", "style", "noscript", "template", "a",
    "nav", "aside", "header", "footer", "dialog",
})
_NOT_CONTENT_ROLES = frozenset({
    "navigation", "complementary", "banner", "contentinfo", "dialog", "alertdialog",
})
_OVERLAY_CLASSID = _word_pattern(
    frozenset({"cookie", "consent", "gdpr", "onetrust"}),
    # Whole words: 'modal' also begins 'modality', which docs pages slug into ids.
    frozenset({"modal", "popup", "overlay", "lightbox"}),
)


# Every class and id only_main_content removes by name, except the positional
# ones and .widget: Blogger wraps a post in div.widget, which the chain must be
# able to keep. Unlike the positional names, a .widget holding text is still
# boilerplate everywhere else (every one off the chain on the WebCode set was a
# gadget: popular posts, "About", a tag cloud), so it gets no word test.
_CHROME_NAMES = frozenset(
    selector[1:].lower() for selector in _EXCLUDE_NON_MAIN if selector[0] in ".#"
) - {selector[1:] for selector in _POSITIONAL_SELECTORS} - {"widget"}


def _is_not_content(element) -> bool:
    tag = element.tag
    if not isinstance(tag, str) or tag in _NOT_CONTENT:  # comments and processing instructions too
        return True
    attrib = element.attrib
    if not attrib:  # most elements: nothing more to look at
        return False
    if ((attrib.get("aria-modal") or "").lower() == "true"
            or _NOT_CONTENT_ROLES.intersection((attrib.get("role") or "").lower().split())):
        return True
    if tag in ("html", "body"):  # not by class: page-state classes, like Bootstrap's body.modal-open
        return False
    if _OVERLAY_CLASSID.search(_classid(element)) is not None:
        return True
    return (attrib.get("id") or "").lower() in _CHROME_NAMES or not _CHROME_NAMES.isdisjoint(
        (attrib.get("class") or "").lower().split()
    )


def _main_content_chain(doc) -> set:
    """The root and every element holding more than half of the page's content.

    An element's content is the length of its text outside boilerplate
    (_is_not_content), so a sidebar, menu or cookie banner weighs nothing. At
    most one child of any element can hold more than half, so these form a
    single chain from the root down to the deepest block that still carries
    most of the content. The cleaners never drop an element on it: dropping one
    deletes most of the page, however its class or its markup scores.
    Everything off the chain is judged as before. A page with no content text
    at all -- nothing but links -- has no majority, and its cleaners work as
    they did before the chain.

    One walk, children before parents (_weigh), keeping for each element only
    its heaviest child's line of heaviest children: memory grows with the
    page's depth, not its size -- a count per element peaked at 79 MB on a
    21 MB page, this walk at 10 KB. The parser nests no deeper than 256 (lxml
    without huge_tree), which bounds the recursion here as in _prose_blocks.
    An element holding more than half of the page is its parent's heaviest
    child, so the chain is the root's line for as long as each holds more than
    half.
    """
    if _is_not_content(doc):
        return {doc}
    _, total, line = _weigh(doc)
    chain = {doc}  # the root cannot be dropped, content or not
    while line is not None and line[1] * 2 > total:
        chain.add(line[0])
        line = line[2]
    return chain


def _weigh(element) -> tuple:
    """(element, its content, its heaviest child's _weigh): the line of
    heaviest children below it."""
    content = len((element.text or "").strip())
    heaviest, weight = None, -1
    for child in element:
        content += len((child.tail or "").strip())
        if not _is_not_content(child):
            line = _weigh(child)
            content += line[1]
            if line[1] > weight:
                heaviest, weight = line, line[1]
    return element, content, heaviest


# Per-tag structural weight (component of the prune score). Content-bearing
# tags score high; generic containers low. Ported from Crawl4AI's
# PruningContentFilter tag weights.
_TAG_WEIGHTS = {
    "article": 1.5, "main": 1.4, "section": 1.0, "p": 1.0,
    "h1": 1.2, "h2": 1.1, "h3": 1.0, "h4": 0.9, "h5": 0.8, "h6": 0.7,
    "ul": 0.8, "ol": 0.8, "table": 0.8, "blockquote": 0.9,
    "div": 0.5, "span": 0.4,
    "nav": 0.2, "aside": 0.3, "header": 0.3, "footer": 0.2, "form": 0.3,
}
# Tags evaluated for pruning. Leaf inline/content tags are left to their
# container's verdict so we never strip the words out of a kept block.
_PRUNE_TAGS = (
    "div", "section", "article", "main", "aside", "nav",
    "header", "footer", "form", "ul", "ol", "table",
)
def _node_score(node) -> float:
    """Composite relevance score in roughly [0, 1.5]; higher = more content."""
    inner_html = lxml_html.tostring(node, encoding="unicode")
    text = node.text_content()
    text_len = len(text.strip())
    link_text_len = sum(len((a.text_content() or "").strip()) for a in node.iter("a"))

    text_density = text_len / max(len(inner_html), 1)
    link_density = link_text_len / max(text_len, 1)
    link_score = 1.0 - min(link_density, 1.0)
    tag_weight = _TAG_WEIGHTS.get(node.tag, 0.5)
    classid_score = 0.0 if _is_boilerplate_classid(_classid(node)) else 1.0
    length_score = min(math.log(text_len + 1) / math.log(1000), 1.0)

    return (
        0.4 * text_density
        + 0.2 * link_score
        + 0.2 * tag_weight
        + 0.1 * classid_score
        + 0.1 * length_score
    )


def prune_html(html: str, *, threshold: float = 0.48) -> str:
    """Drop low-relevance blocks (nav/boilerplate) by heuristic scoring.

    Cheap, LLM-free way to produce a "fit" HTML fragment that then converts to
    fit_markdown. A block holding most of the page's content is never dropped,
    whatever it scores (see _main_content_chain). Returns the input unchanged
    when empty or unparseable.
    """
    doc = _parse_or_none(html)
    if doc is None:
        return html
    keep = _main_content_chain(doc)
    doomed = [
        node for node in doc.iter(*_PRUNE_TAGS)
        if node not in keep and _node_score(node) < threshold
    ]
    for node in doomed:
        # The root is kept, so every node has a parent: one inside a subtree
        # already dropped still hangs off that detached subtree.
        node.drop_tree()
    return lxml_html.tostring(doc, encoding="unicode")


def _parse_or_none(html: str):
    """Parse `html`, or return None when it is empty or unparseable.

    Centralises the parse-or-degrade guard shared by the HTML-mutating helpers
    so each caller picks its own fallback value instead of repeating the
    try/except.
    """
    if not html.strip():
        return None
    try:
        return lxml_html.fromstring(html)
    except (etree.ParserError, ValueError):  # pylint: disable=c-extension-no-member
        return None


def extract_links(html: str, base_url: str = "") -> list[str]:
    """Return absolute hyperlinks in document order, de-duplicated.

    Empty or unparseable input yields an empty list.
    """
    doc = _parse_or_none(html)
    if doc is None:
        return []
    seen: dict[str, None] = {}
    for anchor in doc.iter("a"):
        href = anchor.get("href")
        if not href:
            continue
        url = urljoin(base_url, href) if base_url else href
        # Only surface crawlable web links; drop javascript:/mailto:/data: etc.
        if not url.lower().startswith(("http://", "https://")):
            continue
        seen.setdefault(url, None)
    return list(seen)


def convert_links_to_citations(markdown: str, base_url: str = "") -> tuple[str, str]:
    """Replace inline links with numbered ⟨n⟩ markers + a references list.

    Returns (body_with_markers, references_block). Repeated URLs share a
    number; relative URLs are resolved against base_url. References use the
    Unicode angle brackets ⟨ ⟩ (matching Crawl4AI) so the markers never
    collide with literal `<`/`>` in the text.
    """
    numbers: dict[str, int] = {}

    def _replace(match: re.Match) -> str:
        text, href = match.group(1), match.group(2)
        url = urljoin(base_url, href) if base_url else href
        number = numbers.get(url)
        if number is None:
            number = len(numbers) + 1
            numbers[url] = number
        return f"{text}⟨{number}⟩"

    body = _INLINE_LINK.sub(_replace, markdown)
    references = "\n".join(
        f"⟨{number}⟩ {url}" for url, number in numbers.items()
    )
    return body, references
