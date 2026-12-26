"""Optional regression test: uv run --with playwright tests/reading_position_browser.py"""
import argparse
import json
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
        root = Path(workspace)
        draft = root / "draft"
        draft.mkdir()
        chapters = []
        for n in range(1, 4):
            name = f"ch{n}"
            chapters.append(dict(id=name, title=name, file=name + ".md"))
            text = "\n\n".join(
                f"Example {n}.{i} with $x_i^2$ and a few lines of ordinary text "
                "to wrap around at narrow screen widths." for i in range(20))
            (draft / f"{name}.md").write_text(text)
            (draft / f"{name}.tex").write_text("\\section{" + name + "}\n\n" + text)
        (draft / "main.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\n"
            "\\input{ch1}\n\\input{ch2}\n\\input{ch3}\n\\end{document}\n")
        (root / "review_config.json").write_text(json.dumps(dict(source_dir="draft", chapters=chapters)))
        source = browser.new_page()
        source.set_content("".join(f'<p style="break-after:page">Page {n}</p>' for n in range(1, 9)))
        source.pdf(path=draft / "main.pdf")
        source.close()
        cmd = [sys.executable, "-B", str(server), "--workspace", ".", "--paper-dir", "draft",
               "--port", str(port)]
        with subprocess.Popen(cmd, cwd=root, stdout=subprocess.PIPE, text=True) as proc:
            try:
                url = proc.stdout.readline().strip().split()[-1]
                assert url.startswith("http://127.0.0.1:")
                yield url.rstrip("/")
            finally:
                proc.terminate()


def check_pdf(page, url):
    page.goto(url + "/pdf")
    card = page.locator('.pdf-page-card[data-page="3"]')
    canvas = card.locator('[data-rendered="true"] canvas')
    page.wait_for_selector('.pdf-page-stage[data-page="1"][data-rendered]')
    page.evaluate("setZoom('1.85')")
    card.evaluate("""el => {
        const port = document.querySelector('#scrollport');
        const r = el.getBoundingClientRect();
        port.scrollLeft = 92;
        (innerWidth <= 720 ? window : port).scrollBy(0, r.top + r.height * .4);
    }""")
    page.wait_for_timeout(250)
    assert page.url.endswith("#p=3"), page.url
    saved = page.evaluate("JSON.parse(localStorage['prs_pdf_pos:clean:live'])")
    assert saved == page.evaluate("JSON.parse(localStorage['prs_pdf_pos:last:clean'])")
    assert saved["page"] == 3 and .3 < saved["ratio"] < .7 and 0 < saved["leftRatio"] < 1, saved
    before = card.bounding_box()
    page.reload()
    canvas.wait_for()
    page.wait_for_timeout(250)
    after = card.bounding_box()
    assert page.url.endswith("#p=3") and not page.locator(".page-error").count()
    for axis in ("x", "y"):
        assert abs(before[axis] - after[axis]) < 2, (before, after)

    page.goto(url + "/pdf#p=2")
    page.locator('.pdf-page-card[data-page="2"] [data-rendered] canvas').wait_for()
    line = page.locator(".topbar").evaluate("el => el.getBoundingClientRect().bottom + 24")
    assert abs(page.locator('.pdf-page-card[data-page="2"]').bounding_box()["y"] - line) < 2
    assert page.evaluate("scrollport.scrollLeft") == 0
    page.evaluate("location.hash = 'page=6'")
    page.wait_for_selector('.pdf-page-card[data-page="6"] [data-rendered] canvas')
    assert abs(page.locator('.pdf-page-card[data-page="6"]').bounding_box()["y"] - line) < 2
    # Exercise an immediate scroll save outside the previous page's debounce.
    settle(page)
    page.evaluate("setZoom('fit'); location.hash = 'p=999'")
    page.wait_for_selector('.pdf-page-card[data-page="8"] [data-rendered] canvas')
    page.wait_for_timeout(250)
    assert page.url.endswith("#p=8"), page.url
    assert abs(page.locator('.pdf-page-card[data-page="8"]').bounding_box()["y"] - line) < 2


def settle(page):
    page.evaluate("async () => { await document.fonts.ready; }")
    page.wait_for_timeout(250)


def check_document(page, url, route):
    page.goto(url + route)
    settle(page)
    block = page.locator("section.chap").nth(2).locator("[data-kind]:visible").nth(5)
    assert block.locator(".katex").count()
    block.evaluate("el => scrollBy(0, el.getBoundingClientRect().top - document.querySelector('.topbar').offsetHeight)")
    page.wait_for_timeout(250)
    before = block.bounding_box()["y"]
    saved = page.evaluate("key => JSON.parse(localStorage[key])", "prs_doc_pos:" + route)
    assert saved["pid"] == block.get_attribute("data-pid") and saved["scrollY"] > 900, saved
    page.reload()
    settle(page)
    assert abs(block.bounding_box()["y"] - before) < 2, (before, block.bounding_box())

    block.evaluate("el => scrollBy(0, el.getBoundingClientRect().top - 200)")
    block.locator(".edit-trigger").click()
    if route == "/en":
        page.locator(".tex-mode button").last.click()
    field = page.locator("div.edit-panel #source-input")
    field.fill(field.input_value() + " Revised.")
    with page.expect_navigation():
        page.locator("#edit-save").click()
    settle(page)
    state = page.evaluate("window.editReturn")
    assert state["pid"] == block.get_attribute("data-pid") and "Revised." in block.inner_text()
    assert abs(block.bounding_box()["y"] - state["top"]) < 2, state
    assert page.evaluate("!Object.keys(sessionStorage).some(k => k.startsWith('prs_edit_return_'))")

    page.goto(url + route + "#ch2")
    settle(page)
    chapter = page.locator("section.chap").nth(1)
    line = page.locator(".topbar").evaluate("el => el.getBoundingClientRect().bottom + 14")
    assert abs(chapter.bounding_box()["y"] - line) < 2, (chapter.bounding_box(), line)
    page.evaluate("location.hash = 'ch3'")
    settle(page)
    assert abs(page.locator("section.chap").nth(2).bounding_box()["y"] - line) < 2


def monitor(page, errors):
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)


def check_restart(pw, url):
    # Two separate browser processes, no URL fragments or shared session storage.
    with tempfile.TemporaryDirectory() as profile:
        errors, positions = [], {}
        for restart in (False, True):
            context = pw.chromium.launch_persistent_context(profile, channel="chrome")
            try:
                page = context.pages[0]
                monitor(page, errors)
                for route in ("/", "/en", "/pdf"):
                    page.goto(url + route)
                    if route == "/pdf":
                        anchor = page.locator('.pdf-page-card[data-page="6"]')
                        anchor.wait_for()
                        if not restart:
                            page.evaluate("jumpToPage(6); scrollport.scrollBy(0, 120)")
                        anchor.locator("[data-rendered] canvas").wait_for()
                    else:
                        settle(page)
                        anchor = page.locator("section.chap").nth(1)
                        if not restart:
                            page.evaluate("setMode('clean')")
                            if route == "/en":
                                page.locator("#en-raw").click()
                            anchor.evaluate("el => scrollBy(0, el.getBoundingClientRect().top + 120)")
                    settle(page)
                    y = anchor.bounding_box()["y"]
                    if restart:
                        assert abs(y - positions[route]) < 2, (route, y, positions[route])
                    else:
                        assert y < 0
                        positions[route] = y
            finally:
                context.close()
        assert not errors, errors
        print("Passed browser restart on all views")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        with fixture(browser, args.port) as url:
            for width, height in [(1440, 900), (390, 844)]:
                for scheme in ("light", "dark"):
                    errors = []
                    page = browser.new_page(locale="en-US", viewport=dict(width=width, height=height), is_mobile=width == 390,
                                            has_touch=width == 390, color_scheme=scheme, device_scale_factor=2)
                    monitor(page, errors)
                    check_pdf(page, url)
                    # Force a conflicting persistent position on actual edit returns.
                    page.add_init_script("""(() => {
                        const key = location.pathname === '/en' ? 'section' : 'chapter';
                        window.editReturn = JSON.parse(sessionStorage.getItem('prs_edit_return_' + key));
                        if (window.editReturn) localStorage['prs_doc_pos:' + location.pathname] = '{"scrollY":10}';
                    })()""")
                    for route in ("/", "/en"):
                        check_document(page, url, route)
                    assert page.locator("html").get_attribute("data-tone-mode") == scheme
                    page.close()
                    assert not errors, errors
                    print(f"Passed all views at {width}×{height} in {scheme} mode", flush=True)
            check_restart(pw, url)
        browser.close()


if __name__ == "__main__":
    main()
