"""Run with uv run --with playwright tests/pr_position_browser.py --port 18798.

Uses the PR workflow's disposable workspace, TeX toolchain and real Chrome
profiles. Each restart opens a new process at a bare URL.
"""
import argparse
import tempfile

from playwright.sync_api import expect, sync_playwright

from pr_workflow_browser import UPDATED, fixture
from reading_position_browser import monitor, settle


PDFS = {"redline": (6, 185, 93), "preview": (3, 215, 147)}


def populate(api):
    def post(path, **data):
        response = api.post("/api/prs" + path, data=data, timeout=60000)
        assert response.ok, response.text()[:500]
        return response.json()

    files = {"sample.tex": UPDATED}
    for n in range(4):
        files[f"notes-{n}.md"] = "\n\n".join(
            f"Item {n}.{i} with " + r"$\frac{x_i^2}{y_i+1}$ and text that wraps on a phone."
            for i in range(40))
    route = post("", title="Example with math", files=files)["url"]
    for mode in PDFS:
        result = post(route.removeprefix("/prs") + "/preview", mode=mode, selected_files=list(files))
        assert result["pages"] == 8
    post("/pr-001/preview", mode="preview", selected_files=["sample.tex"])
    for n in range(20):
        post("", title=f"Batch {n}", files={"other.md": f"Example {n}\n"})
    return route


def click(page, action):
    page.locator(f"[data-do={action}]").first.click()


def selected(page, action):
    expect(page.locator(f"[data-do={action}]")).to_have_attribute("aria-pressed", "true")


def anchor(page, mode):
    if mode in PDFS:
        return page.locator(f'.sheet[data-index="{PDFS[mode][0]-1}"]')
    return page.locator("#file-2 .anchor").nth(17 if mode == "rendered" else 36)


def move_to(page, mode, layout):
    target = anchor(page, mode)
    if mode in PDFS:
        click(page, mode)
        page.locator(".sheet canvas[data-rendered]").first.wait_for()
        click(page, "column")
        if mode == "preview":
            click(page, "plus")
            click(page, "plus")
        target.evaluate("""(el, left) => {
            const r=el.getBoundingClientRect();
            scrollBy(0,r.top+r.height*.23);
            document.querySelector('#sheets').scrollLeft=left;
        }""", PDFS[mode][2])
        target.locator("canvas[data-rendered]").wait_for()
    else:
        if mode == "rendered":
            selected(page, "split" if layout == "inline" else "inline")
            click(page, layout)
            click(page, "fold")
        else:
            click(page, "source")
        settle(page)
        target.evaluate("""el => {
            const line=['.topbar','.tabs','.tools'].reduce((n,s)=>n+document.querySelector(s).offsetHeight,0);
            scrollBy(0,el.getBoundingClientRect().top-line+7);
        }""")
    settle(page)
    assert page.evaluate("scrollY") > 1500
    saved = page.evaluate("""() => JSON.parse(localStorage[Object.keys(localStorage)
        .find(k=>k.startsWith('prs_pr_pos:') && k.endsWith(location.pathname))])""")
    if mode in PDFS:
        pos = saved[mode]
        assert pos["page"] == PDFS[mode][0] and 0 < pos["ratio"] < 1, saved
        assert 0 < pos["leftRatio"] < 1
        if mode == "redline":
            assert pos["zoom"] == "col"
        else:
            assert abs(pos["zoom"] - 2.15) < .001
    else:
        assert saved["files"]["path"] == "notes-2.md" and saved["files"]["line"]
    return target.bounding_box()


def verify(page, mode, layout, before):
    target = anchor(page, mode)
    if mode in PDFS:
        selected(page, mode)
        number, zoom, left = PDFS[mode]
        target.locator("canvas[data-rendered]").wait_for()
        expect(page.locator("#page")).to_have_text(f"P{number} / 8 · {zoom}%")
        assert abs(page.locator("#sheets").evaluate("el=>el.scrollLeft") - left) < 2
    else:
        selected(page, "files")
        selected(page, mode)
        expect(page.locator("#file-0 .card-body")).to_be_hidden()
        if mode == "rendered":
            selected(page, layout)
            target.locator(".katex").first.wait_for()
        else:
            target.locator(".line.add").wait_for()
    settle(page)
    after = target.bounding_box()
    for axis in ("x", "y", "width"):
        assert abs(before[axis] - after[axis]) < 2, (mode, before, after)


def check_list(page):
    expect(page.locator('[data-filter="all"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#search")).to_have_value("Batch")
    expect(page.locator("#rows article")).to_have_count(20)
    assert abs(page.evaluate("scrollY") - 651) < 2


def check_links(page, url):
    for link, number in (("p", 4), ("page", 8)):
        if number == 8:
            click(page, "fit")
        page.goto(url + f"#{link}={number}")
        if number == 8:
            page.reload()
            expect(page.locator("#page")).to_have_text("P8 / 8 · 100%")
        sheet = page.locator(f'.sheet[data-index="{number-1}"]')
        sheet.locator("canvas[data-rendered]").wait_for()
        settle(page)
        bar = page.locator(".tools").bounding_box()
        assert abs(sheet.bounding_box()["y"] - bar["y"] - bar["height"]) < 2
        assert page.locator("#sheets").evaluate("el=>el.scrollLeft") == 0


def check_subset(page):
    for index in (0, 1):
        with page.expect_response(lambda r: "selected_files=" in r.url):
            page.locator(f"#file-{index} input").uncheck()
    click(page, "preview")
    page.locator(".sheet canvas[data-rendered]").first.wait_for()
    page.reload()
    selected(page, "preview")
    page.locator(".sheet canvas[data-rendered]").first.wait_for()
    expect(page.locator("#selected")).to_contain_text("1 / 3")
    click(page, "files")
    expect(page.locator("#file-0 input")).not_to_be_checked()
    expect(page.locator("#file-2 input")).to_be_checked()


def check_storage_denied(page, url):
    page.add_init_script("""
        Storage.prototype.getItem = () => { throw new DOMException('Denied', 'SecurityError') };
        Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError') };
    """)
    page.goto(url)
    click(page, "source")
    settle(page)
    target = anchor(page, "source")
    target.evaluate("el=>el.scrollIntoView({block:'center'})")
    before = target.bounding_box()
    click(page, "preview")
    page.locator(".sheet canvas[data-rendered]").first.wait_for()
    click(page, "files")
    selected(page, "source")
    settle(page)
    assert abs(target.bounding_box()["y"] - before["y"]) < 2


def run(pw, base, route, width, height, scheme):
    mobile = width == 390
    layout = "split" if mobile else "inline"
    errors, positions = [], {}
    previous = None
    with tempfile.TemporaryDirectory() as profile:
        for mode in ("rendered", "source", "redline", "preview", None):
            context = pw.chromium.launch_persistent_context(
                profile, channel="chrome", locale="en-US", viewport=dict(width=width, height=height),
                is_mobile=mobile, has_touch=mobile, color_scheme=scheme, device_scale_factor=2)
            try:
                page = context.pages[0]
                monitor(page, errors)
                # Watch the very first page label, before the canvases finish.
                page.add_init_script("""
                    const watch = new MutationObserver(() => {
                        const text=document.querySelector('#page')?.textContent;
                        if (text) { window.firstPage=text; watch.disconnect(); }
                    });
                    watch.observe(document, {childList:true,subtree:true});
                """)
                if previous in ("rendered", "source"):
                    # Change preceding content so absolute scrollY alone fails.
                    page.add_init_script("""
                        document.addEventListener('DOMContentLoaded', () => {
                            const style=document.createElement('style');
                            style.textContent='#file-1 .card-head { padding-bottom:173px }';
                            document.head.append(style);
                        });
                    """)
                if not previous:
                    page.goto(base + "/prs")
                    page.locator("[data-filter=all]").click()
                    page.locator("#search").fill("Batch")
                    page.evaluate("scrollTo(0,651)")
                    page.reload()
                    check_list(page)
                page.goto(base + route)
                expect(page.locator("html")).to_have_attribute("data-tone-mode", scheme)
                if previous:
                    verify(page, previous, layout, positions[previous])
                    if previous in PDFS:
                        assert page.evaluate("firstPage").startswith(f"P{PDFS[previous][0]} /")
                if mode:
                    positions[mode] = move_to(page, mode, layout)
                    if mode in PDFS:
                        # A lifecycle flush during the next PDF mount cannot erase the saved sheet.
                        page.add_init_script("""
                            const early = new MutationObserver(() => {
                                if (document.querySelector('#sheets:not(:has(.sheet))')) {
                                    early.disconnect();
                                    dispatchEvent(new Event('beforeunload'));
                                    dispatchEvent(new Event('pagehide'));
                                }
                            });
                            early.observe(document,{childList:true,subtree:true});
                        """)
                    page.reload()
                    verify(page, mode, layout, positions[mode])
                    if mode in PDFS:
                        assert page.evaluate("firstPage").startswith(f"P{PDFS[mode][0]} /")
                    previous = mode
                else:
                    for view in ("source", "redline", "source", "preview"):
                        click(page, view if view in PDFS else "files")
                        verify(page, view, layout, positions[view])
                    check_links(page, base + route)
                    page.goto(base + "/prs/pr-001")
                    selected(page, "rendered")
                    expect(page.locator("#file-0 .card-body")).to_be_visible()
                    check_subset(page)
                    page.goto(base + "/prs")
                    check_list(page)
                    check_storage_denied(page, base + route)
            finally:
                context.close()
                assert not errors, errors
    print(f"Passed PR reload, restart, tab switches, links and list at {width}x{height} DPR 2 {scheme}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with sync_playwright() as pw, fixture(args.port, pages=8) as (base, _):
        api = pw.request.new_context(base_url=base)
        try:
            route = populate(api)
        finally:
            api.dispose()
        for width, height in [(1440, 900), (390, 844)]:
            for scheme in ("light", "dark"):
                run(pw, base, route, width, height, scheme)


if __name__ == "__main__":
    main()
