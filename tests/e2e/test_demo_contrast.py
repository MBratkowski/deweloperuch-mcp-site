"""The demo chat window meets AA text contrast at every moment of its reveal, not only when it is done."""

from pathlib import Path

import pytest
from playwright.sync_api import Page

CONTRAST = """async () => {
  const result = await axe.run('#demo', { runOnly: { type: 'rule', values: ['color-contrast'] } });
  return result.violations.flatMap((rule) => rule.nodes.map((node) => node.target.join(' ')));
}"""


@pytest.mark.parametrize("width", [390, 721])
def test_demo_text_meets_contrast_before_and_while_it_plays(page: Page, site_url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(site_url)
    axe = (Path(__file__).resolve().parents[2] / "tools/factory/vendor/axe.min.js").read_text(encoding="utf-8")
    page.evaluate("() => {\n" + axe + "\n}")
    measured = page.evaluate(CONTRAST)
    page.locator("#demo").scroll_into_view_if_needed()
    page.wait_for_selector('#demo[data-demo="playing"]')
    for _ in range(12):
        measured += page.evaluate(CONTRAST)
        page.wait_for_timeout(250)
    assert measured == [], f"color-contrast violations in the demo window before or while it plays at {width}px: {sorted(set(measured))}"
