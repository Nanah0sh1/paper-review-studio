"""Run with uv run --with playwright tests/pdf_selection_browser.py.

Exercise native Chrome selection and clipboard commands on two-column TeX
output. Uses the PR workflow's temporary server, compiler and sandbox PDFs.
"""

from playwright.sync_api import expect, sync_playwright

from pr_workflow_browser import fixture


COLUMNS = r"""
\par\noindent
\begin{minipage}[t]{.47\linewidth}Blue room\end{minipage}\hfill
\begin{minipage}[t]{.47\linewidth}Green room\end{minipage}\par

"""


def check_alignment(run):
    # Check actual ink, not just agreement between two CSS boxes. The sample
    # runs are isolated, so a narrow strip around each should contain both ends.
    assert run.evaluate("""span => {
        const layer = span.closest('.textLayer'), canvas = layer.previousElementSibling;
        const r = span.getBoundingClientRect(), c = canvas.getBoundingClientRect();
        const l = layer.getBoundingClientRect(), style = getComputedStyle(span);
        const clear = 'rgba(0, 0, 0, 0)';
        if (style.color !== clear || getComputedStyle(span, '::selection').backgroundColor === clear ||
            !layer.lang || getComputedStyle(layer).colorScheme !== 'light' ||
            !['top','left','width','height'].every(k => Math.abs(c[k]-l[k]) < .5)) return false;
        const sx = canvas.width/c.width, sy = canvas.height/c.height;
        const x = Math.floor((r.left-c.left-r.height)*sx), y = Math.floor((r.top-c.top)*sy);
        const w = Math.ceil((r.width+2*r.height)*sx), h = Math.ceil(r.height*sy);
        const pixels = canvas.getContext('2d').getImageData(x,y,w,h).data;
        let first = w, last = -1;
        for (let i=0; i<w*h; ++i) {
            if (pixels[i*4] >= 210) continue;
            first = Math.min(first,i%w);
            last = Math.max(last,i%w);
        }
        const tolerance = Math.max(1.5, r.height*.15);
        return first <= last && Math.abs((x+first)/sx+c.left-r.left) < tolerance &&
            Math.abs((x+last+1)/sx+c.left-r.right) < tolerance;
    }"""), run.inner_text()


def select_and_copy(page, stage, phrase, *, method="drag", annotate=False):
    run = stage.locator(".textLayer span").filter(has_text=phrase).first
    run.evaluate("el => el.scrollIntoView({block:'center', inline:'center'})")
    check_alignment(run)
    box = run.bounding_box()
    y = box["y"] + box["height"] / 2
    if method == "touch":
        session = page.context.new_cdp_session(page)
        session.send("Input.synthesizeTapGesture", {
            "x": box["x"] + box["width"] * .24, "y": y,
            "duration": 1000, "gestureSourceType": "touch",
        })
        session.detach()
    elif method == "drag":
        # Aim inside the outer glyphs, avoiding rounding onto the adjacent whitespace.
        inset = max(1, box["height"] * .15)
        page.mouse.move(box["x"] + inset, y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] - inset, y, steps=8)
        page.mouse.up()
    else:
        assert method == "range"
        run.evaluate("""el => {
            const range = document.createRange();
            range.selectNodeContents(el);
            getSelection().removeAllRanges();
            getSelection().addRange(range);
        }""")
    bubble = page.locator("#sel-bubble .sel-action")
    if annotate:
        # A long drag can show a partial quote before the final selectionchange.
        expect(bubble).to_be_visible()
        expect(page.locator("#sel-bubble .sel-preview")).to_have_text(phrase)
    selected = page.evaluate("getSelection().toString()")
    assert selected == phrase, (phrase, selected)
    page.evaluate("""() => {
        window.copyEvent = null;
        document.addEventListener('copy', e => {
            if (e.isTrusted) window.copyEvent = getSelection().toString();
        }, {once:true});
        return navigator.clipboard.writeText('before copy');
    }""")
    page.keyboard.press("ControlOrMeta+c")
    assert page.evaluate("window.copyEvent") == phrase
    assert page.evaluate("navigator.clipboard.readText()") == phrase
    assert page.evaluate("getSelection().toString()") == phrase
    if annotate:
        if page.viewport_size["width"] == 390:
            bubble.tap()
        else:
            bubble.click()
        expect(page.locator("#modal-quote")).to_have_text(f"“{phrase}”")
        assert page.evaluate("getSelection().isCollapsed")
        field = page.locator("#note-input")
    else:
        page.evaluate("""() => {
            const paste = document.createElement('textarea');
            paste.style.cssText = 'position:fixed;left:0;top:0';
            document.body.append(paste);
        }""")
        field = page.locator("body > textarea")
    field.press("ControlOrMeta+v")
    expect(field).to_have_value(phrase)
    if annotate:
        page.keyboard.press("Escape")
    else:
        field.evaluate("el => el.remove()")


def verify(page, url, scheme):
    mobile = page.viewport_size["width"] == 390
    page.goto(url + "/pdf")
    expect(page.locator("html")).to_have_attribute("data-tone-mode", scheme)
    stage = page.locator('.pdf-page-stage[data-page="1"][data-rendered]')
    stage.wait_for()
    select_and_copy(page, stage, "Blue room", annotate=True)
    if mobile:
        select_and_copy(page, stage, "Blue", method="touch", annotate=True)
    page.evaluate("setZoom('1.85')")
    stage.wait_for()
    select_and_copy(page, stage, "Green room", annotate=True)

    page.goto(url + "/prs/pr-001")
    expect(page.locator("html")).to_have_attribute("data-tone-mode", scheme)
    sheet = page.locator('.sheet[data-index="0"]')

    def action(key):
        page.locator(f"[data-do={key}]").first.click()

    for mode in ("preview", "redline"):
        action(mode)
        for zoom, percent in ((None, 100), ("column", 185), ("plus", 200), ("minus", 185)):
            if zoom:
                action(zoom)
            sheet.locator("canvas[data-rendered]").wait_for()
            expect(page.locator("#page")).to_contain_text(f"{percent}%")
            expect(sheet.locator(".textLayer")).to_have_count(1)
            select_and_copy(page, sheet, "Blue room")
            select_and_copy(page, sheet, "Green room", method="range")
            if mobile and zoom is None:
                select_and_copy(page, sheet, "Blue", method="touch")
        # Recycle the first page and interrupt painting with zoom and tab changes.
        page.locator(".sheet").last.scroll_into_view_if_needed()
        sheet.locator(".textLayer").wait_for(state="detached")
        sheet.scroll_into_view_if_needed()
        sheet.locator("canvas[data-rendered]").wait_for()
        # Interrupt the text job specifically, after dimensions were set but
        # before render() resolves. Fast clicks alone can cancel only bitmaps.
        sheet.evaluate("""el => {
            const click = key => document.querySelector('[data-do='+key+']').click();
            const observer = new MutationObserver(() => {
                observer.disconnect();
                click('files');
            });
            observer.observe(el, {subtree:true, attributeFilter:['data-main-rotation']});
            for (const key of ['plus','minus','fit']) click(key);
        }""")
        expect(page.locator("#sheets")).to_have_count(0)
        expect(page.locator("#cards")).to_be_visible()


def main():
    with fixture(0, pages=6, padding=COLUMNS) as (url, _), sync_playwright() as pw:
        api = pw.request.new_context(base_url=url)
        try:
            for mode in ("preview", "redline"):
                result = api.post("/api/prs/pr-001/preview", data={"mode": mode})
                assert result.ok, result.text()
        finally:
            api.dispose()
        browser = pw.chromium.launch(channel="chrome")
        for width, height in [(1440, 900), (390, 844)]:
            for scheme in ("light", "dark"):
                mobile = width == 390
                page = browser.new_page(locale="en-US", viewport=dict(width=width, height=height),
                                        is_mobile=mobile, has_touch=mobile, color_scheme=scheme,
                                        device_scale_factor=2, permissions=["clipboard-read", "clipboard-write"])
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
                page.set_default_timeout(8000)
                try:
                    verify(page, url, scheme)
                finally:
                    page.close()
                    assert not errors, errors
                print(f"Passed PDF, Preview and Redline selection and paste at {width}x{height} DPR 2 {scheme}", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
