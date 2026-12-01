#!/usr/bin/env python3
"""
Example: Page actions (click / scroll before extraction)

Demonstrates the `actions` request field: interactions run on the rendered
page after `wait_until` / `wait_for_selector` and BEFORE extraction, so
the extracted data, markdown, screenshot and `meta.final_url` all describe
the post-action page.

Uses books.toscrape.com — a hard-required click on a book title navigates
to the product page, proving `final_url` follows an action's navigation.
"""

from client_helpers import scrape_page, console


def main():
    console.print("[bold]Example: Page actions[/bold]\n")
    console.print("Scrolling the catalogue, then clicking through to a book...\n")

    result = scrape_page(
        url="https://books.toscrape.com/",
        proxy_type="none",
        actions=[
            # Scroll lazy content into view (3 wheel steps by default).
            {"op": "scroll", "count": 3},
            # optional=false: extraction depends on this click, so a miss
            # must FAIL the scrape rather than return the un-clicked page.
            # Clicking a link navigates — the runner waits out the
            # navigation and meta.final_url reports where it landed.
            {
                "op": "click",
                "selector": "article.product_pod h3 a",
                "optional": False,
            },
        ],
        extract={
            "type": "css",
            "fields": {
                "title": {"selector": ".product_main h1", "attr": "text"},
                "price": {"selector": ".product_main .price_color", "attr": "text"},
            },
        },
        timeout_ms=30000,
    )

    meta = result.get("meta", {})
    console.print(f"  [green]✓[/green] Landed on: [cyan]{meta.get('final_url')}[/cyan]")

    data = result.get("data") or {}
    if data.get("title"):
        console.print(f"  Title: [cyan]{data['title']}[/cyan]")
        console.print(f"  Price: [cyan]{data.get('price')}[/cyan]")
    else:
        console.print("  [red]✗[/red] No product data extracted")
        for warning in result.get("warnings", []):
            console.print(f"  [yellow]warning:[/yellow] {warning}")

    # A soft action for contrast: a banner that may not exist is skipped
    # with a warning instead of failing the scrape.
    console.print("\nOptional action (banner that may not exist)...\n")
    result2 = scrape_page(
        url="https://books.toscrape.com/",
        proxy_type="none",
        actions=[
            {"op": "click", "selector": "#onetrust-accept-btn-handler"},
        ],
        extract={
            "type": "css",
            "fields": {"title": {"selector": "title", "attr": "text"}},
        },
        timeout_ms=30000,
    )
    for warning in result2.get("warnings", []):
        if warning.startswith("action_skipped"):
            console.print(
                f"  [yellow]skipped:[/yellow] {warning} "
                "(the banner is absent — scrape still succeeded)"
            )
    console.print(f"  [green]✓[/green] Title: [cyan]{(result2.get('data') or {}).get('title')}[/cyan]")


if __name__ == "__main__":
    main()
