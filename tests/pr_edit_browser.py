"""Run with uv run --with playwright tests/pr_edit_browser.py."""
from playwright.sync_api import expect, sync_playwright

from pr_workflow_browser import bounds, fixture
from reading_position_browser import monitor, settle


def verify(page, url, draft, mobile, scheme):
    loc = page.locator
    field = loc("#source-input")
    api = url + "/api/prs/pr-001"

    def post(action, **data):
        response = page.request.post(api + "/" + action, data=data, timeout=60000)
        assert response.ok, response.text()[:500]
        return response.json()

    def action(key):
        loc(f"[data-do={key}]").first.click()

    def editor():
        expect(field).to_be_visible()
        expect(loc(".edit-mirror div").first).to_be_attached()
        bounds(page, mobile)
        assert loc(".edit-panel").evaluate("""box => {
            const items=[box, ...box.querySelectorAll('input,textarea,button:not([hidden]),.edit-foot,.edit-error')];
            return items.every(el=>el.scrollWidth<=el.clientWidth+1 &&
                el.getBoundingClientRect().left>=0 && el.getBoundingClientRect().right<=innerWidth &&
                (innerWidth>720 || !el.matches('button') || el.offsetHeight>=44));
        }""")

    def revision(n):
        expect(loc(".history summary")).to_contain_text(f"rev {n}", timeout=30000)
        expect(loc(".history li")).to_have_count(n)
        expect(field).to_have_count(0)
        bounds(page, mobile)

    def live():
        return {p.name: p.read_bytes() for p in draft.iterdir() if p.is_file()}

    before = live()
    old = post("preview", mode="redline")
    post("preview", mode="preview")
    page.goto(url + "/prs/pr-001")
    expect(loc("html")).to_have_attribute("data-tone-mode", scheme)
    expect(loc(".file-edit")).to_have_count(3)
    expect(loc("#file-2 .edit-trigger")).to_have_count(loc("#file-2 .block").count())
    action("redline")
    loc("canvas[data-rendered]").first.wait_for()
    action("files")
    settle(page)
    block = loc("#file-2 .block").filter(has_text="New value")
    block.evaluate("el=>el.scrollIntoView({block:'center'})")
    settle(page)
    top = block.bounding_box()["y"]
    y = page.evaluate("scrollY")
    assert y > 1000
    block.locator(".edit-trigger").click()
    editor()
    expect(field).to_have_value("New value $x=2$.")
    expect(loc(".edit-file")).to_contain_text("sample.tex · L")
    assert loc(".edit-mirror div").first.get_attribute("data-line") != "1"
    field.fill("Manual value $x=7$.")
    with page.expect_response(lambda r: r.url.endswith("/edit"), timeout=30000) as response:
        field.press("Shift+Meta+Enter")
    assert response.value.ok, response.value.text()[:500]
    result = response.value.json()
    assert result["preview"]["ok"] and result["preview"]["pdf_url"] != old["pdf_url"]
    assert page.request.get(url + old["pdf_url"]).status == 404
    revision(2)
    expect(loc("[data-do=redline]")).to_have_attribute("aria-pressed", "true")
    expect(loc("[data-do=preview].outdated")).to_have_count(1)
    loc("canvas[data-rendered]").first.wait_for()
    action("files")
    settle(page)
    revised = loc("#file-2 .block").filter(has_text="Manual value")
    expect(revised.locator(".katex").filter(has_text="x=7").first).to_be_visible()
    expect(revised.locator("ins").first).to_be_visible()
    assert abs(revised.bounding_box()["y"]-top) < 2, (top, revised.bounding_box())
    assert abs(page.evaluate("scrollY")-y) < 2
    assert live() == before

    action("source")
    loc("#file-1 .file-edit").click()
    editor()
    expect(field).to_have_value("% revised\n")
    field.fill("% edited\n% additional line\n")
    loc(".edit-note").fill("Review bibliography")
    loc("#edit-save").click()
    revision(3)
    expect(loc(".history li").last).to_contain_text("Review bibliography")
    expect(loc("#file-1 .line.add")).to_have_count(2)
    expect(loc(".file-link").nth(1).locator(".stat .good")).to_have_text("+2")
    expect(loc("[data-do=redline].outdated")).to_have_count(1)
    action("redline")
    expect(loc("#sheets")).to_have_count(0)
    action("files")
    action("rendered")
    loc("#file-0 .block").last.locator(".edit-trigger").click()
    editor()
    field.fill("Draft ⭐ " + "text"*80)
    unsaved = field.input_value()
    post("update", expected_rev=3, files={"first.md": "# Example\n\nParallel edit.\n"})
    with page.expect_response(lambda r: r.url.endswith("/edit")) as stale:
        field.press("Control+Enter")
    assert stale.value.status == 412
    expect(loc(".edit-error")).to_contain_text("草稿已保留")
    expect(field).to_have_value(unsaved)
    editor()
    loc("#edit-merge").click()
    expect(field).to_have_value("# Example\n\nParallel edit.\n")
    expect(loc(".edit-panel pre")).to_have_text(unsaved)
    editor()
    field.press("Escape")
    expect(field).to_have_count(0)
    assert live() == before

    (draft / "first.md").write_text("# Example\n\nExternal edit.\n")
    before = live()
    page.reload()
    card = loc("#file-0")
    expect(card.locator(".chip.bad")).to_contain_text("存在冲突")
    expect(card.locator("[data-select]")).not_to_be_checked()
    card.locator(".resolve-edit").click()
    editor()
    assert all(t in field.input_value() for t in ("<<<<<<<", "External edit", "Parallel edit", ">>>>>>>"))
    field.fill("# Example\n\nResolved $x=9$.\n")
    field.press("Meta+Enter")
    revision(5)
    expect(card.locator(".chip.good")).to_have_text("Clean")
    expect(card.locator("[data-select]")).to_be_checked()
    expect(loc(".resolve-edit")).to_have_count(0)
    expect(loc("#selected")).to_contain_text("3 / 3")
    action("merge")
    expect(loc("[data-do=confirm]")).to_be_enabled()
    expect(loc("dialog")).to_contain_text("Fast-Forward")
    action("dismiss")
    assert live() == before

    # Restoring the rebased text withdraws only this card and updates both counts.
    card.locator(".file-edit").click()
    field.fill((draft / "first.md").read_text())
    field.press("Control+Enter")
    revision(6)
    expect(loc(".card")).to_have_count(2)
    expect(loc(".file-link")).to_have_count(2)
    expect(loc("#selected")).to_contain_text("2 / 2")
    assert live() == before

    # The comparison now includes a live-only change and repeated paragraphs.
    sample = draft / "sample.tex"
    sample.write_text(sample.read_text().replace("Example paragraph 0.", "External paragraph.", 1))
    before = live()
    page.reload()
    section = loc("#file-1")
    expect(section.locator(".chip.info")).to_contain_text("可三方合并")
    repeated = section.locator(".block").filter(has_text="Example paragraph 3.")
    expect(repeated).to_have_count(2)
    repeated.last.locator(".edit-trigger").click()
    editor()
    expect(loc(".edit-hint")).to_contain_text("无法唯一定位")
    assert "External paragraph." not in field.input_value()
    assert "Manual value" in field.input_value()
    field.press("Escape")
    section.locator(".block").filter(has_text="Manual value").locator(".edit-trigger").click()
    expect(field).to_have_value("Manual value $x=7$.")
    field.fill(r"Manual value \UndefinedExampleCommand.")
    loc("#edit-build").click()
    revision(7)
    expect(loc("#alert")).to_contain_text("已保存 rev 7")
    expect(loc("#alert")).to_contain_text("PDF 未刷新")
    expect(loc("[data-do=files]")).to_have_attribute("aria-pressed", "true")
    assert live() == before


def main():
    padding = "\n\n" + "".join(f"Example paragraph {i}.\n\n" for i in range(22))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for width, height in ((390, 844), (1440, 900)):
            mobile = width == 390
            for scheme in ("light", "dark"):
                with fixture(0, padding=padding) as (url, draft):
                    page = browser.new_page(viewport=dict(width=width, height=height), is_mobile=mobile,
                                            has_touch=mobile, color_scheme=scheme, device_scale_factor=2)
                    errors = []
                    monitor(page, errors)
                    try:
                        verify(page, url, draft, mobile, scheme)
                    finally:
                        page.close()
                        assert not errors, errors
                    print(f"Passed candidate editing at {width}x{height} DPR 2 {scheme}", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
