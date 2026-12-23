"""Optional Chrome regression test: uv run --with playwright tests/pdf_panning_browser.py"""
import argparse
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright


@contextmanager
def fixture(browser, port):
    server = Path(__file__).resolve().parents[1] / "scripts" / "review_server.py"
    with tempfile.TemporaryDirectory() as workspace:
        source = browser.new_page()
        source.set_content(
            "<style>@page {size:letter; margin:0} body {margin:0} "
            "section {break-after:page; padding:65pt; font:16pt Arial}</style>"
            + "".join(f"<section>Sample text on page {n}</section>" for n in range(1, 11))
        )
        source.pdf(path=Path(workspace) / "fixture.pdf", prefer_css_page_size=True)
        source.close()
        cmd = [sys.executable, "-B", str(server), "--workspace", ".", "--pdf", "fixture.pdf",
               "--port", str(port)]
        with subprocess.Popen(cmd, cwd=workspace, stdout=subprocess.PIPE, text=True) as proc:
            try:
                url = proc.stdout.readline().strip().split()[-1]
                assert url.startswith("http://127.0.0.1:")
                yield url + "pdf"
            finally:
                proc.terminate()


def gesture(session, *fingers):
    """Move one or two touch points through Chrome's native gesture handling."""
    for step in range(9):
        points = [{"id": i, "x": x + dx * step / 8, "y": y + dy * step / 8}
                  for i, (x, y, dx, dy) in enumerate(fingers)]
        session.send("Input.dispatchTouchEvent",
                     {"type": "touchMove" if step else "touchStart", "touchPoints": points})
    session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def check_mobile(page):
    assert page.evaluate("""() => document.documentElement.scrollWidth === 390 &&
        document.querySelector('header.topbar').offsetHeight === 52 &&
        getComputedStyle(document.querySelector('.shell')).overflow === 'visible' &&
        getComputedStyle(scrollport).overscrollBehaviorX !== 'contain' &&
        scrollport.scrollHeight === scrollport.clientHeight""")
    session = page.context.new_cdp_session(page)
    gesture(session, (145, 300, -90, 0), (245, 300, 90, 0))
    page.wait_for_function("visualViewport.scale > 1")
    left = page.evaluate("visualViewport.offsetLeft")
    gesture(session, (255, 300, -140, 0))
    page.wait_for_function("left => visualViewport.offsetLeft > left", arg=left)
    session.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})
    page.wait_for_function("visualViewport.scale === 1")
    stage = page.locator('.pdf-page-stage[data-page="7"]')
    assert not stage.get_attribute("data-rendered")
    stage.evaluate("el => window.scrollTo(0, el.getBoundingClientRect().top + scrollY - 120)")
    page.wait_for_selector('.pdf-page-stage[data-page="7"][data-rendered]')
    page.wait_for_selector('.page-chip.active[data-page="7"]', state="attached")
    assert page.locator(".page-chip.active").get_attribute("data-page") == "7"

    page.locator(".mobile-more").tap()
    page.locator("#zoom-select").select_option("1.85")
    assert page.evaluate("scrollport.scrollWidth > 390 && scrollport.scrollTop === 0")
    gesture(session, (300, 300, -190, 0))
    page.wait_for_function("scrollport.scrollLeft > 100")
    page.evaluate("setZoom('fit'); jumpToPage(7)")
    before = stage.bounding_box()
    page.touchscreen.tap(275, 300)
    page.touchscreen.tap(275, 300)
    page.wait_for_function("scrollport.scrollLeft > 200")
    after = stage.bounding_box()
    for axis, size, tap, expected in [("x", "width", 275, 195), ("y", "height", 300, 300)]:
        fraction = (tap - before[axis]) / before[size]
        assert abs(after[axis] + fraction * after[size] - expected) < 2
    assert page.locator("header.topbar").bounding_box() == dict(x=0, y=0, width=390, height=52)

    page.locator(".mobile-more").tap()
    page.locator("#tool-box").tap()
    gesture(session, (130, 300, 120, 100))
    page.locator("#note-input").fill("Mobile box")
    page.locator("#save-note").tap()
    box = stage.locator(".pdf-box-rect")
    box.wait_for()
    assert box.bounding_box() == dict(x=130, y=300, width=120, height=100)
    page.evaluate("jumpToPage(1); toggleDrawer(true)")
    page.locator(".drawer-card").tap()
    page.wait_for_function("""() => {
        const r = document.querySelector('.pdf-box-rect').getBoundingClientRect();
        return r.left > 0 && r.right <= 391 && Math.abs(r.top + r.height/2 - 448) < 2;
    }""")
    for width, scrolled in [(940, "scrollport.scrollTop"), (390, "window.scrollY")]:
        page.set_viewport_size(dict(width=width, height=844))
        page.wait_for_function(f"{scrolled} > 0 && document.querySelector('.page-chip.active')?.dataset.page === '7'")
        page.wait_for_selector('.pdf-page-stage[data-page="7"][data-rendered]')


def check_desktop(page):
    page.locator("#zoom-select").select_option("1.8")
    page.wait_for_selector('.pdf-page-stage[data-page="1"][data-rendered]')
    for button in ("left", "middle"):
        page.evaluate("scrollport.scrollTo(0, 0)")
        page.locator("#tool-box" if button == "left" else "#tool-text").click()
        page.mouse.move(800, 450)
        if button == "left":
            page.keyboard.down("Space")
            assert page.evaluate("getComputedStyle(document.elementFromPoint(800,450)).cursor") == "grab"
        page.mouse.down(button=button)
        page.mouse.move(720, 330, steps=8)
        assert page.evaluate("getComputedStyle(scrollport).cursor") == "grabbing"
        page.mouse.up(button=button)
        if button == "left":
            page.keyboard.up("Space")
        assert page.evaluate("""scrollport.scrollLeft === 80 && scrollport.scrollTop === 120 &&
            getSelection().isCollapsed && !document.querySelector('.draw-preview, .modal-scrim.open') &&
            !scrollport.matches('.panning, .pan-ready')""")

    page.evaluate("scrollport.scrollTo(0, 0)")
    run = page.locator(".textLayer span").first.bounding_box()
    x, y = run["x"], run["y"] + run["height"] / 2
    page.mouse.move(x + 1, y)
    page.mouse.down()
    page.mouse.move(x + run["width"] - 1, y, steps=6)
    page.mouse.up()
    page.locator("#sel-bubble .sel-action").click()
    assert "Sample text" in page.locator("#modal-quote").inner_text()
    page.locator("#note-input").press_sequentially("Desktop note")
    assert page.locator("#note-input").input_value() == "Desktop note"
    page.locator("#save-note").click()
    page.locator("#modal-bg.open").wait_for(state="detached")
    page.wait_for_selector(".pdf-hl-rect")
    # Key-up can precede mouse-up. Don't turn a drag into a highlight click.
    page.mouse.move(x + 90, y)
    page.keyboard.down("Space")
    page.mouse.down()
    page.mouse.move(x + 50, y - 40, steps=4)
    page.keyboard.up("Space")
    page.mouse.up()
    assert not page.locator(".pulse").count()
    initial = page.locator("html").get_attribute("data-tone-mode")
    for mode in ("dark" if initial == "light" else "light", initial):
        page.locator("#theme-btn").click()
        assert page.locator("html").get_attribute("data-tone-mode") == mode
        assert page.evaluate("""document.querySelector('.margin-card').offsetWidth > 0 &&
            document.querySelector('#margin-rail').getBoundingClientRect().left >
            document.querySelector('.pdf-page-stage').getBoundingClientRect().right""")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for scheme in ("light", "dark"):
            with fixture(browser, args.port) as url:
                check_sizes(browser, url, scheme)
        browser.close()


def check_sizes(browser, url, scheme):
    for width, height in [(390, 844), (1440, 900), (1600, 1000)]:
        errors = []
        mobile = width == 390
        page = browser.new_page(locale="en-US", viewport=dict(width=width, height=height), is_mobile=mobile,
                                has_touch=mobile, color_scheme=scheme, device_scale_factor=2)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.set_default_timeout(8000)
        page.goto(url)
        page.wait_for_selector('.pdf-page-stage[data-page="1"][data-rendered]')
        assert page.locator("html").get_attribute("data-tone-mode") == scheme
        if mobile:
            check_mobile(page)
        else:
            check_desktop(page)
        assert not page.locator(".page-error").count()
        page.close()
        assert not errors, errors
        print(f"Passed at {width}×{height} DPR 2 {scheme}", flush=True)


if __name__ == "__main__":
    main()
