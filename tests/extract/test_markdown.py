from __future__ import annotations

import tracemalloc

import pytest

from src.extract.markdown import (
    _is_boilerplate_classid,
    _main_content_chain,
    _parse_or_none,
    convert_links_to_citations,
    html_to_markdown,
    only_main_content,
    prune_html,
)


class TestHtmlToMarkdown:
    def test_heading_and_paragraph(self):
        html = "<html><body><h1>Title</h1><p>Hello world</p></body></html>"
        md = html_to_markdown(html)
        assert "# Title" in md
        assert "Hello world" in md

    def test_unordered_list(self):
        html = "<ul><li>one</li><li>two</li></ul>"
        md = html_to_markdown(html)
        assert "  * one" in md or "* one" in md
        assert "two" in md

    def test_code_fence_not_indented(self):
        html = "<pre><code>print(1)</code></pre>"
        md = html_to_markdown(html)
        # The opening fence must start at column 0, not indented by html2text.
        assert "\n    ```" not in md
        assert "```" in md
        assert "print(1)" in md

    def test_ignore_links_keeps_anchor_text(self):
        html = '<p>See <a href="https://x.com">the site</a></p>'
        md = html_to_markdown(html, ignore_links=True)
        assert "the site" in md
        assert "https://x.com" not in md

    def test_ignore_images_drops_alt_markup(self):
        html = '<p><img src="https://x.com/a.png" alt="pic"></p>'
        md = html_to_markdown(html, ignore_images=True)
        assert "a.png" not in md

    def test_links_resolved_against_base_url(self):
        html = '<a href="/page">link</a>'
        md = html_to_markdown(html, base_url="https://x.com")
        assert "https://x.com/page" in md


class TestOnlyMainContent:
    SAMPLE = (
        "<html><body>"
        "<header>site header</header>"
        "<nav>menu links</nav>"
        "<main><h1>Article</h1><p>real content</p></main>"
        "<aside class='sidebar'>side stuff</aside>"
        '<div class="cookie">accept cookies</div>'
        "<footer>footer legal</footer>"
        "</body></html>"
    )

    def test_strips_boilerplate(self):
        cleaned = only_main_content(self.SAMPLE)
        assert "real content" in cleaned
        assert "site header" not in cleaned
        assert "menu links" not in cleaned
        assert "side stuff" not in cleaned
        assert "accept cookies" not in cleaned
        assert "footer legal" not in cleaned

    def test_unparseable_returns_input(self):
        # Must never raise; degrade gracefully.
        assert only_main_content("") == ""


class TestPruneHtml:
    ARTICLE = (
        "<p>This is a substantial paragraph of real article content that a "
        "reader actually cares about. It carries information, sentences, and "
        "meaning rather than a dense cluster of navigation links.</p>"
    )
    NAV = (
        "<nav>"
        '<a href="/a">Home</a><a href="/b">About</a><a href="/c">Shop</a>'
        '<a href="/d">Blog</a><a href="/e">Contact</a><a href="/f">Login</a>'
        "</nav>"
    )

    def test_keeps_content_drops_link_heavy_nav(self):
        html = f"<html><body><article>{self.ARTICLE}</article>{self.NAV}</body></html>"
        pruned = prune_html(html)
        assert "real article content" in pruned
        assert "About" not in pruned

    def test_unparseable_returns_input(self):
        assert prune_html("") == ""


class TestCitations:
    def test_replaces_inline_links_with_numbered_markers(self):
        md = "See [Home](https://x.com) and [About](https://x.com/about)."
        body, refs = convert_links_to_citations(md, base_url="https://x.com")
        assert "Home⟨1⟩" in body
        assert "About⟨2⟩" in body
        assert "(https://x.com)" not in body
        assert "⟨1⟩ https://x.com" in refs
        assert "⟨2⟩ https://x.com/about" in refs

    def test_same_url_shares_one_number(self):
        md = "[a](https://x.com) [b](https://x.com)"
        body, refs = convert_links_to_citations(md, base_url="https://x.com")
        assert "a⟨1⟩" in body and "b⟨1⟩" in body
        assert refs.count("https://x.com") == 1

    def test_relative_url_resolved_against_base(self):
        md = "[p](/page)"
        body, refs = convert_links_to_citations(md, base_url="https://x.com")
        assert "https://x.com/page" in refs

    def test_no_links_returns_empty_refs(self):
        body, refs = convert_links_to_citations("plain text", base_url="https://x.com")
        assert body == "plain text"
        assert refs == ""

    def test_images_are_not_turned_into_citations(self):
        md = "![pic](https://x.com/a.png) and [link](https://x.com)"
        body, refs = convert_links_to_citations(md, base_url="https://x.com")
        assert "![pic](https://x.com/a.png)" in body  # image untouched
        assert "link⟨1⟩" in body
        assert "a.png" not in refs


class TestExtractLinks:
    def test_absolutizes_and_dedups(self):
        from src.extract.markdown import extract_links

        html = (
            '<a href="/a">A</a><a href="https://y.com/b">B</a>'
            '<a href="/a">A dup</a><a>no href</a>'
        )
        links = extract_links(html, base_url="https://x.com")
        assert links == ["https://x.com/a", "https://y.com/b"]

    def test_empty_returns_empty_list(self):
        from src.extract.markdown import extract_links

        assert extract_links("", base_url="https://x.com") == []

    def test_drops_non_http_schemes(self):
        from src.extract.markdown import extract_links

        html = (
            '<a href="https://x.com/ok">ok</a>'
            '<a href="javascript:void(0)">js</a>'
            '<a href="mailto:a@b.com">mail</a>'
            '<a href="data:text/plain,hi">data</a>'
        )
        assert extract_links(html, base_url="https://x.com") == ["https://x.com/ok"]


# Found by research/markdown_excerpt_recall.py on exa-labs' WebCode pages: each
# cleaner deleted a wrapper that held (nearly) the whole page, and drop_tree
# took everything inside with it -- fit_markdown came back EMPTY on 19 of 435
# counted pages (research/markdown_excerpt_recall_2026_09_27_main.json), and
# only_main_content kept 961 of the GNU tar manual's 92,724 words.
# The fixtures reproduce the mechanism seen there: the WRAPPER scores under the
# threshold (an icon sprite and the links around the content leave it little
# text per byte of markup) while the content block inside it scores well above.
def _sprite(reps: int = 2500) -> str:
    return '<svg style="display:none"><symbol id="i"><path d="' + "M1 2L3 4" * reps + '"/></symbol></svg>'


def _page(body: str) -> str:
    """A real page's shape: <head> first and a skip link before the layout, so
    the main content is never simply the first child all the way down."""
    return (f'<html><head><title>Docs</title></head><body><a href="#main">Skip to content</a>'
            f"{body}</body></html>")


_SPRITE = _sprite()
_PARAGRAPHS = "".join(
    f"<p>Paragraph {i} of the documentation explains a real behaviour in full sentences, "
    f'as <a href="/ref/{i}">the reference for option {i}</a> and <a href="/guide/{i}">its guide</a> describe.</p>'
    for i in range(12)
)
_SIDE_NAV = (
    '<nav class="wy-nav-side"><ul>'
    + "".join(f'<li><a href="/p{i}">Section {i}</a></li>' for i in range(10))
    + "</ul></nav>"
)
_LINK_LIST = "".join(f'<li><a href="/r{i}">Reference page number {i}</a></li>' for i in range(40))
_BOTH_CLEANERS = pytest.mark.parametrize("clean", [only_main_content, prune_html])
_LANDMARKS = ["nav", "aside", "header", "footer"]
# One block of page chrome: each landmark element, ARIA role, overlay or
# consent-banner marker and chrome class or id alone.
_CHROME = [f"<{tag}>{{}}</{tag}>" for tag in _LANDMARKS] + [
    f'<div role="{role}">{{}}</div>'
    for role in ("navigation", "complementary", "banner", "contentinfo", "Navigation main",
                 "dialog", "alertdialog")
] + [
    "<dialog open>{}</dialog>",
    '<div aria-modal="true">{}</div>',
    '<div id="onetrust-banner-sdk" class="otFlat" role="region">{}</div>',
    # By id, where only the overlay words match inside compounds.
    '<div id="cookie-notice">{}</div>',
    '<div id="gdpr_notice">{}</div>',
    '<div class="site-consent">{}</div>',
    '<div id="signup-modal">{}</div>',
    '<div id="newsletter-popup">{}</div>',
    '<div class="page-overlay">{}</div>',
    '<div id="lightbox">{}</div>',
    '<div class="footer wide">{}</div>',
    '<div id="Footer">{}</div>',
    '<div class="Sidebar">{}</div>',
]


class TestCleanersKeepTheMainContent:
    def test_prune_keeps_a_wrapper_whose_class_reads_as_navigation(self):
        """Sphinx's Read-the-Docs theme wraps the whole page in
        div.wy-grid-for-nav: 'nav' in the class cost the wrapper its class
        score and the page went with it (pulumi's reference, 27k words -> 0)."""
        # A lighter sprite than the other cases: this wrapper falls under the
        # threshold only because of 'nav' in its class (bare, it scores 0.537).
        html = _page(f'<div class="wy-grid-for-nav">{_sprite(500)}{_SIDE_NAV}'
                     f'<div class="wy-nav-content"><div role="main">{_PARAGRAPHS}</div></div></div>')
        pruned = prune_html(html)
        assert "Paragraph 11 of the documentation" in pruned
        assert "Section 3" not in pruned, "the side navigation is still pruned"

    def test_prune_keeps_a_low_scoring_wrapper_with_no_class_at_all(self):
        """A bare wrapper scores under the threshold on text density and link
        density alone (stevekinney.com: 0.479 against 0.48)."""
        html = _page(f'<div>{_SPRITE}<div class="content">{_PARAGRAPHS}</div></div>')
        assert "Paragraph 11 of the documentation" in prune_html(html)

    @pytest.mark.parametrize("tag", ["script", "style", "noscript", "template"])
    def test_unrendered_text_does_not_count_as_the_pages_content(self, tag):
        """A Next.js page carries its data as JSON in a script; counted as text
        it made the real wrapper look like a minor block (codecentric.de)."""
        data = f"<{tag}>" + "x" * 50_000 + f"</{tag}>"
        html = _page(f'<div id="__next">{_SPRITE}<div class="content">{_PARAGRAPHS}</div></div>{data}')
        assert "Paragraph 11 of the documentation" in prune_html(html)

    def test_indentation_does_not_count_as_text(self):
        indent = "\n" + " " * 2000
        html = _page(f'<div class="widget">{_PARAGRAPHS}</div>'
                     f'<div class="widget">{indent}<span>x</span>{indent}</div>')
        assert "Paragraph 11 of the documentation" in only_main_content(html)

    def test_comment_text_does_not_count_as_the_pages_content(self):
        html = _page(f'<div class="widget">{_PARAGRAPHS}</div>'
                     f'<div class="widget"><!-- {"licence header " * 400} --></div>')
        assert "Paragraph 11 of the documentation" in only_main_content(html)

    def test_only_main_content_keeps_a_matched_container_holding_the_page(self):
        """texinfo wraps a whole manual in <div class="top" id="Top">, and
        '.top' is on the boilerplate list ported from Firecrawl. .top now keeps
        text anyway (TestPositionalSelectors), so this uses Blogger's
        div.widget, which only the chain keeps."""
        html = _page(f'<div class="widget" id="Blog1"><h1>GNU tar</h1>{_PARAGRAPHS}'
                     "<nav>menu links</nav></div><footer>footer legal</footer>")
        cleaned = only_main_content(html)
        assert "Paragraph 11 of the documentation" in cleaned
        assert "menu links" not in cleaned, "boilerplate inside it is still stripped"
        assert "footer legal" not in cleaned

    @_BOTH_CLEANERS
    @pytest.mark.parametrize("landmark", _LANDMARKS)
    def test_a_landmark_of_links_holding_most_of_the_page_is_still_removed(self, clean, landmark):
        """On a docs site whose sidebar or mega-footer outweighs the article,
        a chain that ran into the landmark made both cleaners keep it
        (docs.coveo.com: only_main_content 6,215 -> 22,316 tokens of 23,186)."""
        html = _page(f"<{landmark} class='side'><ul>{_LINK_LIST}</ul></{landmark}>"
                     "<main><article><p>one paragraph of the article</p></article></main>")
        cleaned = clean(html)
        assert "Reference page number 7" not in cleaned
        assert "one paragraph of the article" in cleaned

    def test_a_list_of_links_holding_most_of_the_page_is_still_pruned(self):
        """Link text is not content, so a mega-menu outweighs nothing whatever
        element or class it is built from."""
        html = _page(f'<div class="related-reading"><ul>{_LINK_LIST}</ul></div>'
                     "<main><article><p>one paragraph of the article</p></article></main>")
        cleaned = prune_html(html)
        assert "Reference page number 7" not in cleaned
        assert "one paragraph of the article" in cleaned

    @pytest.mark.parametrize("landmark", _LANDMARKS)
    def test_only_main_content_removes_a_landmark_of_text_holding_most_of_the_page(self, landmark):
        html = _page(f"<{landmark}>{'site chrome text ' * 60}</{landmark}>"
                     "<main><article><p>one paragraph of the article</p></article></main>")
        cleaned = only_main_content(html)
        assert "site chrome text" not in cleaned
        assert "one paragraph of the article" in cleaned

    @pytest.mark.parametrize("chrome", _CHROME)
    def test_prune_keeps_an_article_outweighed_by_the_page_chrome(self, chrome):
        """A GitHub README page: header, sidebar and footer outweigh the README,
        and the README went with its low-scoring wrapper (krig/gleam-presenterm).
        Each landmark and role alone outweighs it here, so each is pinned."""
        html = _page(f'<div>{_SPRITE}<article class="markdown-body">{_PARAGRAPHS}</article></div>'
                     + chrome.format("text about this repository " * 60))
        assert "Paragraph 11 of the documentation" in prune_html(html)

    def test_only_main_content_removes_a_cookie_dialog_longer_than_the_article(self):
        """Codex on this PR: a consent dialog with more text than a short
        article became the majority, and the chain kept what '.cookie' removes."""
        html = _page(f'<div class="cookie" role="dialog">{"We use cookies to improve your visit. " * 7}</div>'
                     "<main><p>A short product description.</p></main>")
        cleaned = only_main_content(html)
        assert "We use cookies" not in cleaned
        assert "A short product description." in cleaned

    def test_only_main_content_removes_a_css_modal_longer_than_the_article(self):
        """Codex on this PR: a newsletter modal styled by class alone, no
        dialog role, outweighed a short article the same way."""
        html = _page(f'<div class="modal">{"Subscribe to our newsletter for weekly deals. " * 6}</div>'
                     "<main><p>A short product description.</p></main>")
        cleaned = only_main_content(html)
        assert "Subscribe to our newsletter" not in cleaned
        assert "A short product description." in cleaned

    @pytest.mark.parametrize("chrome", [
        '<div class="footer">{}</div>', '<div id="footer">{}</div>', '<div class="sidebar">{}</div>',
        '<div id="sidebar">{}</div>', '<div class="menu">{}</div>', '<div class="social">{}</div>',
    ])
    def test_only_main_content_removes_chrome_named_by_class_longer_than_the_article(self, chrome):
        """Codex on this PR: a text-heavy div.footer or div.sidebar beside a
        short article counted as content, unlike <footer> or <aside>."""
        html = _page(chrome.format("Company address, opening hours and legal notes. " * 6)
                     + "<main><p>A short product description.</p></main>")
        cleaned = only_main_content(html)
        assert "Company address" not in cleaned
        assert "A short product description." in cleaned

    @pytest.mark.parametrize("wrapper", [
        "IssueBody-module__headerRow__sH4dg", "VPContent has-sidebar", "wy-grid-for-nav",
        "top", "bottom", "widget Blog",
    ])
    def test_prune_keeps_a_wrapper_whose_class_only_contains_a_chrome_name(self, wrapper):
        """Chrome counts by the exact names only_main_content removes: generated
        and theme class names put chrome words on the wrappers that hold the
        content (GitHub's issue body, VitePress, Sphinx), and the generic .top,
        .bottom and .widget hold real content (texinfo's whole manual,
        Haddock, a Blogger post)."""
        html = _page(f'<div class="{wrapper}">{_SPRITE}{_PARAGRAPHS}</div>'
                     f'<div class="notes">{"closing notes " * 30}</div>')
        assert "Paragraph 11 of the documentation" in prune_html(html)

    def test_a_section_slugged_from_a_heading_is_not_an_overlay(self):
        """Docs pages slug headings into ids: 'input-modalities' only begins
        with 'modal', and the section is the article."""
        html = _page(f'<div>{_SPRITE}<section id="input-modalities">{_PARAGRAPHS}</section></div>'
                     f'<div class="bottom">{"footer words " * 30}</div>')
        assert "Paragraph 11 of the documentation" in prune_html(html)

    def test_a_page_state_class_on_body_is_not_an_overlay(self):
        """Bootstrap marks <body class="modal-open"> while a modal shows; the
        page is still the page."""
        html = (f'<html><body class="modal-open"><div>{_SPRITE}<div class="content">{_PARAGRAPHS}</div></div>'
                '<div class="modal">A short dialog.</div></body></html>')
        assert "Paragraph 11 of the documentation" in prune_html(html)

    def test_a_link_index_is_not_outweighed_by_its_title(self):
        """An index page's only content text is its heading; the <head>'s
        title is not rendered and must not outweigh it."""
        html = (f'<html><head><title>{"Index of the project documentation " * 3}</title></head><body>'
                f"<div>{_SPRITE}<h1>Alphabetical listing</h1><ul>{_LINK_LIST}</ul></div></body></html>")
        assert "Alphabetical listing" in prune_html(html)

    def test_nested_matches_are_dropped_without_a_crash(self):
        html = _page('<div class="menu">outer menu<div class="menu">inner menu</div></div>'
                     "<main><p>one paragraph of the article</p></main>")
        cleaned = only_main_content(html)
        assert "menu" not in cleaned and "one paragraph of the article" in cleaned

    def test_exactly_half_protects_neither_half(self):
        half = "word " * 40
        html = f'<html><body><div class="widget">{half}</div><div class="widget">{half}</div></body></html>'
        assert "word" not in only_main_content(html)

    def test_the_chain_follows_the_heaviest_child_not_the_first(self):
        """/simplify on the one-pass walk: no test had a lighter block before
        the one holding the page, so following the first child passed."""
        html = _page('<div class="widget">a short note before the article</div>'
                     f'<div class="widget">{_PARAGRAPHS}</div>')
        cleaned = only_main_content(html)
        assert "Paragraph 11 of the documentation" in cleaned and "a short note" not in cleaned

    @pytest.mark.parametrize("inline", ['<b>Note</b>', '<a href="/note">Note</a>'], ids=["bold", "link"])
    def test_text_after_an_inline_child_counts_toward_its_container(self, inline):
        """Even after a link, whose own text is not content."""
        html = _page(f'<div class="widget">{inline}: ' + "long tail sentence of the content " * 5
                     + '</div><div class="widget">' + "bottom text " * 5 + "</div>")
        cleaned = only_main_content(html)
        assert "long tail sentence of the content" in cleaned and "bottom text" not in cleaned

    def test_a_root_that_is_itself_boilerplate_protects_nothing_below_it(self):
        """With no content at all, more than half of it is not "any": the
        first child holding a word must not be kept for being first."""
        html = '<nav><div class="widget">first choice</div><div class="widget">second choice</div></nav>'
        cleaned = only_main_content(html)
        assert "first choice" not in cleaned and "second choice" not in cleaned

    def test_finding_the_chain_takes_memory_by_depth_not_by_size(self):
        """Review on #141: a count per element grew with the page -- 79 MB on the
        WebCode set's 21 MB page -- and was built once per format."""
        rows = "".join(f"<li><span>item {i}</span> text of the row number {i}</li>" for i in range(20_000))
        doc = _parse_or_none(f"<html><body><main><ul>{rows}</ul></main></body></html>")
        tracemalloc.start()
        try:
            chain = _main_content_chain(doc)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert {e.tag for e in chain} == {"html", "body", "main", "ul"}
        assert peak < 512 * 1024, f"{peak} bytes for 40k elements"

    def test_a_root_matching_a_selector_does_not_crash_the_cleaner(self):
        html = '<html class="top"><body><img src="x"></body></html>'
        assert "img" in only_main_content(html)


class TestPositionalSelectors:
    """.top and .bottom name a position, not a kind of block: measured on the
    WebCode set, they held a back-to-top link on Apache's docs, texinfo's
    title and every Haddock declaration. A match goes unless it holds prose."""

    @pytest.mark.parametrize("block", [
        '<div class="top"><a href="#page-header"><img alt="top" src="../images/up.gif"></a></div>',
        '<div class="bottom"><a href="/about">About us</a> | <a href="/terms">Terms of use</a></div>',
        '<div class="bottom"><a href="/about">About us</a> &middot; <a href="/terms">Terms of use</a></div>',
        '<div class="top">&uarr; <a href="#top">Top of page</a></div>',
        '<div class="top"><button>Back to top</button></div>',
        '<div class="bottom"><p class="close">X</p></div>',
        '<div class="top"><select><option>English</option><option>Deutsch</option></select></div>',
        '<div class="top"><svg><title>Arrow pointing up</title></svg></div>',
        '<div class="top"><div id="onetrust-banner-sdk"><p>We use cookies here</p></div></div>',
        '<div class="top"><div role="navigation"><p>Main menu entries</p></div></div>',
        '<div role="dialog"><div class="top"><p>Subscribe now to our list</p></div></div>',
        '<div id="onetrust-banner-sdk"><div class="bottom"><p>We use cookies here</p></div></div>',
        '<div class="top" role="button">Back to top</div>',
        '<div class="bottom">Copyright 2026 Example Inc.</div>',
        '<div class="top"><p><a href="/about">About us</a> | <a href="/terms">Terms of use</a></p></div>',
        '<div class="top"><p><button>Back to top</button></p></div>',
        '<div class="top"><p><select><option>English</option><option>Deutsch</option></select></p></div>',
        '<p class="top" role="button">Back to top</p>',
        '<div role="toolbar"><div class="top"><p>Back to top</p></div></div>',
        # Review of #143: a table or list is not prose as a whole, and digits
        # are not words. A copyright line with words is prose by its markup:
        # it goes with the footer it sits in.
        '<div class="bottom"><table><tr><td>Imprint</td><td><a href="/terms">Terms of use</a></td></tr></table></div>',
        '<div class="bottom"><dl><dt>Imprint</dt><dd><a href="/terms">Terms of use</a></dd></dl></div>',
        '<div class="bottom"><p>\u00a9 2026</p></div>',
        '<div class="footer"><div class="bottom"><p>\u00a9 2026 Acme Corp. All rights reserved.</p></div></div>',
        '<div role="contentinfo"><div class="bottom"><p>Copyright 2026 Example Inc.</p></div></div>',
        '<div class="bottom"><p>1 2 3 4 5 ... 10</p></div>',
    ], ids=["image-link", "pipe-bar", "middot-bar", "arrow", "button", "close-x", "select", "svg",
            "consent-banner", "navigation-role", "inside-a-dialog", "inside-a-consent-banner",
            "aria-button", "copyright-line", "paragraph-of-links", "button-in-a-paragraph",
            "select-in-a-paragraph", "paragraph-with-a-button-role", "inside-a-toolbar",
            "footer-table", "footer-definition-list", "copyright-year", "copyright-in-a-footer-class",
            "copyright-in-a-contentinfo-role", "page-numbers"])
    def test_a_block_without_prose_is_still_removed(self, block):
        """Apache puts the image link after every section; the others are the
        shapes a position block without prose takes: no heading or paragraph at
        all (a control, native or ARIA, a bare line), or one whose only text is
        links, separators or a close "X", or text inside a landmark or an
        overlay or in a control, native or ARIA, whatever markup wraps it -- or a
        block inside one (Codex on this PR, twice)."""
        cleaned = only_main_content(_page(f'<div class="content">{_PARAGRAPHS}{block}</div>'))
        assert "Paragraph 11 of the documentation" in cleaned
        for gone in ("up.gif", "Terms of use", "Top of page", "Back to top", ">X<", "Deutsch",
                     "Arrow pointing", "We use cookies", "Main menu entries", "Subscribe now", "Copyright",
                     "Acme Corp", "Example Inc", "Imprint", "4 5", "\u00a9", "\u2191", "|", "\u00b7"):
            assert gone not in cleaned, gone

    @pytest.mark.parametrize("block", [
        '<div class="top"><p>Release notes for version 2.</p></div>',
        '<div class="bottom"><p>Release notes for version 2.</p></div>',
        '<div class="top"><p><img src="icon.png"> Release notes for version 2.</p></div>',
        '<div class="top"><p><strong>Release notes for version 2.</strong></p></div>',
        '<div class="top"><pre>Release notes for version 2.</pre></div>',
        '<div class="top"><blockquote>Release notes for version 2.</blockquote></div>',
        '<div class="top"><table><tr><td><p>Release notes for version 2.</p></td></tr></table></div>',
        '<div class="top"><h3>Release notes for version 2.</h3></div>',
        # Prose by markup, whatever words open it: a phrase list for copyright
        # lines also dropped "(c) the Licensee shall not..." and "Copyright law
        # in Germany" (review of the #143 follow-up).
        '<div class="bottom"><p>(c) Release notes for version 2.</p></div>',
    ], ids=["top", "bottom", "text-after-a-child", "text-in-a-child", "code-block", "quote",
            "paragraph-in-a-table-cell", "heading", "opens-like-a-copyright-line"])
    def test_a_block_holding_prose_is_kept_whatever_its_position(self, block):
        html = _page(f"<main>{_PARAGRAPHS}</main>{block}")
        assert "Release notes for version 2." in only_main_content(html)

    def test_other_names_remove_blocks_holding_prose_as_before(self):
        """Only the position names get the rule: a Blogger gadget is a
        div.widget with a paragraph, and it is boilerplate."""
        gadget = '<div class="widget"><p>Popular posts from this blog</p></div>'
        assert "Popular posts" not in only_main_content(_page(f"<main>{_PARAGRAPHS}</main>{gadget}"))

    def test_texinfo_titles_a_manual_with_h1_top(self):
        html = _page(f'<div class="content"><h1 class="top">GNU tar: an archiver tool</h1>{_PARAGRAPHS}</div>')
        assert "GNU tar: an archiver tool" in only_main_content(html)

    def test_haddock_wraps_every_declaration_in_div_top(self):
        """None of them is the majority, so the chain does not keep them: a
        Prelude page lost 99.5% of its text (rag_136)."""
        declarations = "".join(
            f'<div class="top"><p class="src"><a href="#v:fn{i}">fn{i}</a> :: Int -&gt; Int</p>'
            f'<div class="doc"><p>Doubles argument number {i}.</p></div></div>'
            for i in range(8)
        )
        cleaned = only_main_content(_page(f'<div id="interface">{declarations}</div>'))
        assert all(f"Doubles argument number {i}." in cleaned for i in range(8))


class TestBoilerplateClassWords:
    """The class/id test was a substring search, so 'ad' marked
    'vp-adaptive-theme', a Tailwind 'leading-[1.7]' and texinfo's 'pthread'
    as boilerplate: content blocks fit_markdown lost on the WebCode set."""

    @pytest.mark.parametrize("classid", [
        "language-nix vp-adaptive-theme line-numbers-mode", "[&_p]:leading-[1.7]",
        "section-level-extent Functions-in-_003cpthread_002eh_003e", "readme markdown-body",
        "heading padding", "download thead", "inside-content", "shadow-lg gradient",
        "sidenote", "shared-state", "uploads",
    ])
    def test_a_word_merely_containing_a_boilerplate_word_is_content(self, classid):
        assert not _is_boilerplate_classid(classid)

    @pytest.mark.parametrize("classid", [
        "sidebar", "nav-menu", "topnav", "mainmenu", "site-footer", "ad-slot", "ads",
        "share buttons", "cookie_banner", "BreadCrumbs", "wy-grid-for-nav", "adsbygoogle",
        "sideNavList", "addtoany_list", "side", "ad_slot", "side_panel", "main_menu_list",
    ])
    def test_boilerplate_words_and_their_compounds_still_count(self, classid):
        assert _is_boilerplate_classid(classid)

    def test_prune_keeps_a_highlighted_listing_whose_class_merely_contains_ad(self):
        """VitePress marks every code block vp-adaptive-theme: under the old
        substring test the class alone sank a highlighted listing, whose markup
        leaves it little text per byte, below the threshold."""
        code = "".join(f'<span class="token keyword">k{i:02d}</span>' for i in range(60))
        html = _page(f'<div class="content">{_PARAGRAPHS}</div>'
                     f'<div class="language-nix vp-adaptive-theme"><pre><code>{code}</code></pre></div>')
        assert "k59" in prune_html(html)
