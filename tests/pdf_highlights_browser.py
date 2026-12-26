"""Run with uv run --with playwright tests/pdf_highlights_browser.py. Synthetic TeX only."""
import json
import re

from playwright.sync_api import expect, sync_playwright

from i18n_browser import CHROME
from pdf_edit_browser import post, tree, word_box
from pdf_selection_browser import select_and_copy
from pr_workflow_browser import bounds, fixture
from reading_position_browser import monitor, settle


MAIN = r"""\documentclass{article}
\begin{document}
\input{sample}
\end{document}
"""
A = "Example phrase alpha"
B = "Example phrase beta"
INITIAL = r"""\section{Example}
\vspace*{90pt}

Example phrase alpha

\vspace{24pt}

Check only this example.

\clearpage
\vspace*{180pt}

The earlier sentence.

Example phrase beta

Follow this example.

"""
FILLER = "\\clearpage\n" + "A filler paragraph to move the sample forward.\n\n" * 6
REVISED = INITIAL.replace(A, "Revised phrase").replace("The earlier", "The neighboring").replace(
    "\\clearpage", FILLER + "\\clearpage")


def stage(page, n, pr=False):
    return page.locator(f'.sheet[data-index="{n-1}"]' if pr else f'.pdf-page-stage[data-page="{n}"]')


def run_for(sheet, phrase):
    sheet.scroll_into_view_if_needed()
    run = sheet.locator(".textLayer span").filter(has_text=phrase).first
    run.evaluate("el=>el.scrollIntoView({block:'center',inline:'center',behavior:'instant'})")
    return run


def check_label(page, lang, count):
    pill = page.locator("#hl-pill")
    # A cold PR tab compiles TeX before the highlight controls mount.
    expect(pill).to_be_enabled(timeout=30000)
    expect(pill).to_have_text(("Highlights " if lang == "en" else "标黄 ") + str(count))
    bounds(page, page.viewport_size["width"] == 390)
    if page.viewport_size["width"] == 390 and page.locator("#sheets").count():
        assert page.locator("#build-result .tools").evaluate(
            "bar=>bar.offsetHeight===52 && bar.scrollWidth===bar.clientWidth")
    chrome = page.evaluate(CHROME)
    assert not chrome["stale"], chrome["stale"]
    if lang == "en":
        assert not re.search(r"[\u4e00-\u9fff]", chrome["strings"])


def verify_rect(sheet, quote, key):
    run = run_for(sheet, quote)
    expect(sheet.locator(f'.hl-rect[data-hid="{key}"]')).to_have_count(1)
    assert run.evaluate(r"""(span,[key,quote])=>{
        const i=span.textContent.indexOf(quote), range=new Range();
        range.setStart(span.firstChild,i);
        range.setEnd(span.firstChild,i+quote.length);
        const rect=range.getBoundingClientRect();
        const mark=span.closest('.textLayer').parentElement.querySelector('[data-hid="'+key+'"]');
        const box=mark.getBoundingClientRect(), css=getComputedStyle(mark);
        return ['top','left','width','height'].every(k=>Math.abs(rect[k]-box[k])<.1) &&
          css.pointerEvents==='none' && /^rgba\(255, 22[14], (58|40), 0\.(44|5)\)$/.test(css.backgroundColor);
    }""", [key, quote]), quote
    return run


def press(page, locator):
    if page.viewport_size["width"] == 390:
        locator.tap()
    else:
        locator.click()


def add(page, sheet, phrase, lang, count):
    run = run_for(sheet, phrase)
    settle(page)
    run.evaluate("""(el,phrase)=>{
        const node=el.firstChild, i=node.data.indexOf(phrase);
        getSelection().setBaseAndExtent(node,i,node,i+phrase.length);
        el.dispatchEvent(new PointerEvent('pointerup',{bubbles:true}));
    }""", phrase)
    bubble = page.locator("#sel-bubble")
    action = bubble.locator(".hl-add")
    expect(action).to_be_visible()
    expect(action).to_have_text("Highlight" if lang == "en" else "标黄")
    assert bubble.evaluate("""el=>{
        const r=el.getBoundingClientRect();
        return r.left>=0 && r.right<=innerWidth && r.bottom<=innerHeight && el.scrollWidth<=el.clientWidth &&
          (innerWidth>720 || r.top>innerHeight*.75);
    }""")
    assert page.evaluate("getSelection().toString()") == phrase
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/highlights")) as saved:
        press(page, action)
    assert saved.value.ok, saved.value.text()
    record = saved.value.json()["highlights"][-1]
    assert record["quote"] == phrase, record
    expect(bubble).to_be_hidden()
    assert page.evaluate("getSelection().isCollapsed")
    check_label(page, lang, count)
    verify_rect(sheet, phrase, record["id"])
    return record


def remove_by_click(page, sheet, record):
    run = verify_rect(sheet, record["quote"], record["id"])
    settle(page)
    x, y = word_box(run, record["quote"])
    tap = page.touchscreen.tap if page.viewport_size["width"] == 390 else page.mouse.click
    menu = page.locator(".hl-mini")
    tap(x, y)
    expect(menu.locator(".hl-edit")).to_be_visible()
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    page.wait_for_timeout(600)  # A second independent tap, outside the native double-tap interval.
    tap(x, y)
    press(page, menu.locator(".hl-remove"))
    expect(menu).to_be_hidden()
    expect(sheet.locator(f'[data-hid="{record["id"]}"]')).to_have_count(0)


def check_edit(page, sheet, phrase):
    run = run_for(sheet, phrase)
    settle(page)
    page.mouse.dblclick(*word_box(run, phrase))
    editor = page.locator("dialog.pdf-editor")
    expect(editor.locator(".tex-visual")).to_contain_text(phrase)
    expect(page.locator(".hl-mini")).to_be_hidden()
    page.keyboard.press("Escape")
    expect(editor).to_have_count(0)


def check_copy(page, records, lang):
    page.locator("#hl-pill").click()
    check_label(page, lang, len(records))
    menu = page.locator(".hl-menu")
    expect(menu.locator(".hl-jump")).to_have_count(len(records))
    assert menu.evaluate("el=>el.scrollWidth<=el.clientWidth && el.getBoundingClientRect().right<=innerWidth")
    page.evaluate("navigator.clipboard.writeText('')")
    press(page, menu.locator(".hl-copy"))
    expected = []
    for h in sorted(records, key=lambda h: h["page"]):
        n = h["page"]
        label = f"Page {n}" if lang == "en" else f"第 {n} 页"
        if h["section"]:
            label += " (" + ("Section " if lang == "en" else "章节 ") + h["section"] + ")"
        expected.append(f'- {label}: "{h["quote"]}"')
    assert page.evaluate("navigator.clipboard.readText()") == "\n".join(expected)
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()


def live(page, url, draft, lang):
    (draft / "main.tex").write_text(MAIN)
    (draft / "sample.tex").write_text(INITIAL)
    post(page, url + "/api/pdf/rebuild", {})
    post(page, url + "/api/en/snapshot", {})
    page.goto(url + "/pdf?lang=" + lang)
    path = draft.parent / "pdf_highlights.json"
    check_label(page, lang, 0)
    first, second = stage(page, 1), stage(page, 2)
    a = add(page, first, A, lang, 1)
    short = add(page, first, "only", lang, 2)
    b = add(page, second, B, lang, 3)
    check_edit(page, second, B)
    select_and_copy(page, second, B, annotate=True)
    assert json.loads(path.read_bytes()) == [a, short, b]
    (draft / "sample.tex").write_text(REVISED)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/highlights")) as saved:
        page.locator("#btn-rebuild").evaluate("b=>b.click()")
    assert saved.value.ok
    expect(page.locator('#toast [data-i18n="hl.cleared"]')).to_have_count(1)
    check_label(page, lang, 2)
    records = json.loads(path.read_bytes())
    assert [h["id"] for h in records] == [short["id"], b["id"]], records
    assert records[-1]["page"] == 3 and records[-1]["pdf_fingerprint"] != b["pdf_fingerprint"]
    assert "neighboring" in records[-1]["prefix"]
    expect(page.locator(f'[data-hid="{a["id"]}"]')).to_have_count(0)
    verify_rect(first, "only", short["id"])
    check_copy(page, records, lang)
    page.locator("#hl-pill").click()
    page.locator(".hl-prev").click()
    third = stage(page, 3)
    pulse = third.locator(".hl-pulse")
    expect(pulse).to_be_in_viewport()
    page.wait_for_timeout(800)
    verify_rect(third, B, b["id"])
    page.evaluate("setZoom('1.85')")
    verify_rect(third, B, b["id"])
    page.locator("#hl-pill").click()
    page.locator(".hl-next").click()
    expect(first.locator(".hl-pulse")).to_be_in_viewport()
    page.locator("#hl-pill").click()
    page.locator(".hl-jump").filter(has_text=B).click()
    expect(third.locator(".hl-pulse")).to_be_in_viewport()
    page.wait_for_timeout(800)
    remove_by_click(page, third, b)
    check_label(page, lang, 1)
    assert json.loads(path.read_bytes()) == records[:1]
    before = path.read_bytes()
    page.goto(url + "/pdf?ver=en-v1&lang=" + lang)
    check_label(page, lang, 1)
    page.locator("#hl-pill").click()
    expect(page.locator(".hl-clear")).to_be_hidden()
    assert path.read_bytes() == before
    page.goto(url + "/pdf?lang=" + lang)
    check_label(page, lang, 1)
    page.locator("#hl-pill").click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator(".hl-clear").click()
    check_label(page, lang, 0)
    assert json.loads(path.read_bytes()) == []


def proposal(page, url, draft, lang):
    before = tree(draft)
    key = post(page, url + "/api/prs", dict(title="Example", files={"sample.tex": INITIAL}))["pr"]["id"]
    api = url + "/api/prs/" + key
    path = draft.parent / "prs" / key / "highlights.json"
    builds = []
    page.on("request", lambda r: builds.append(r.post_data_json) if r.method == "POST" and r.url == api + "/preview" else None)
    page.goto(url + "/prs/" + key + "?lang=" + lang)
    page.locator("[data-do=preview]").click()
    first, second = stage(page, 1, True), stage(page, 2, True)
    check_label(page, lang, 0)
    a = add(page, first, A, lang, 1)
    b = add(page, second, B, lang, 2)
    check_edit(page, second, B)
    select_and_copy(page, second, B)
    assert json.loads(path.read_bytes()) == [a, b]
    assert len(builds) == 1 and builds.pop()["mode"] == "preview"
    page.locator("[data-do=column]").click()
    second.evaluate("""el=>{
        scrollBy(0,el.getBoundingClientRect().top+45);
        document.querySelector('#sheets').scrollLeft=74;
    }""")
    second.locator("canvas[data-rendered]").wait_for()
    settle(page)
    position = second.bounding_box()
    saved = page.evaluate("""JSON.parse(localStorage[Object.keys(localStorage)
        .find(k=>k.startsWith('prs_pr_pos:') && k.endsWith(location.pathname))]).preview""")
    assert saved["page"] == 2 and saved["zoom"] == "col" and saved["ratio"] > 0 and saved["leftRatio"] > 0
    # Force lifecycle events in the interval before PDF.js has a scroll surface.
    page.add_init_script("""
        const observer = new MutationObserver(()=>{
            const status=document.querySelector('#build-result [data-i18n="pr.buildingSandbox"]');
            if (!status) return;
            observer.disconnect();
            const button=document.querySelector('[data-do=build]');
            dispatchEvent(new Event('beforeunload'));
            dispatchEvent(new Event('pagehide'));
            const key=Object.keys(localStorage).find(k=>k.startsWith('prs_pr_pos:') && k.endsWith(location.pathname));
            window.duringBuild={disabled:button.disabled, label:button.textContent, status:status.textContent,
                sheets:!!document.querySelector('#sheets'), position:JSON.parse(localStorage[key]).preview};
        });
        observer.observe(document,{childList:true,subtree:true});
    """)
    rev = post(page, api + "/update", dict(expected_rev=1, files={
        "sample.tex": INITIAL.replace(A, "Another example phrase").replace("The earlier", "The newer")}))
    assert rev["pr"]["current_rev"] == 2
    page.reload()
    check_label(page, lang, 1)
    state = page.evaluate("window.duringBuild")
    assert state["disabled"] and not state["sheets"] and state["position"] == saved, state
    assert state["label"] == ("Building…" if lang == "en" else "编译中…")
    assert ("Compiling" if lang == "en" else "正在") in state["status"]
    expect(second.locator(".textLayer")).to_contain_text("The newer")
    expect(page.locator("#page")).to_have_attribute("data-position", "2/2\n185%")
    settle(page)
    after = second.bounding_box()
    assert all(abs(position[k] - after[k]) <= 2 for k in position), (position, after)
    assert abs(page.locator("#sheets").evaluate("el=>el.scrollLeft") - 74) <= 2
    assert builds == [dict(mode="preview", expected_rev=2, selected_files=["sample.tex"], force=False)], builds
    builds.clear()
    records = json.loads(path.read_bytes())
    assert len(records) == 1 and records[0]["id"] == b["id"]
    assert records[0]["pdf_fingerprint"] != b["pdf_fingerprint"]
    verify_rect(second, B, b["id"])
    check_copy(page, records, lang)
    page.reload()
    check_label(page, lang, 1)
    expect(page.locator('#telemetry [data-i18n="pr.cached"]')).to_be_visible()
    verify_rect(second, B, b["id"])
    assert not builds
    # A mark absent from redline must remain on disk and in the list.
    current = page.request.get(api + "/highlights").json()
    missing = dict(a, quote="A phrase absent from this view")
    post(page, api + "/highlights", dict(expected_etag=current["etag"], highlights=records+[missing]))
    original = path.read_bytes()
    page.locator("[data-do=redline]").click()
    check_label(page, lang, 2)
    assert len(builds) == 1 and builds.pop()["mode"] == "redline"
    verify_rect(second, B, b["id"])
    assert path.read_bytes() == original
    page.locator("[data-do=column]").click()
    verify_rect(second, B, b["id"])
    extra = add(page, first, "only", lang, 3)
    remove_by_click(page, first, extra)
    check_label(page, lang, 2)
    assert path.read_bytes() == original
    page.locator("#hl-pill").click()
    page.locator(".hl-list .hl-remove").first.click()
    check_label(page, lang, 1)
    assert json.loads(path.read_bytes()) == records
    # A new revision on Files Changed is inert until the reader opens a PDF.
    for rev, content in ((3, INITIAL.replace(A, "Updated again")), (4, r"\BrokenCommand")):
        page.locator("[data-do=files]").click()
        post(page, api + "/update", dict(expected_rev=rev-1, files={"sample.tex": content}))
        page.reload()
        expect(page.locator(".history li")).to_have_count(rev)
        expect(page.locator("[data-do=files]")).to_have_attribute("aria-pressed", "true")
        assert not builds
        page.locator("[data-do=preview]").click()
        if rev == 3:
            check_label(page, lang, 1)
            second.locator("canvas[data-rendered]").wait_for()
        else:
            failure = page.locator('#build-result [data-i18n="pr.buildFailed"]')
            expect(failure).to_be_visible(timeout=30000)
            page.locator("#build-result summary").click()
            expect(page.locator("#build-result pre")).to_contain_text("Undefined control sequence")
            page.locator("[data-do=files]").click()
            page.locator("[data-do=preview]").click()
            settle(page)
            expect(failure).to_be_visible()
            expect(page.locator("[data-do=build]")).to_be_enabled()
        assert len(builds) == 1 and builds.pop()["expected_rev"] == rev
    page.locator("[data-do=build]").click()
    expect(failure).to_be_visible(timeout=30000)
    assert len(builds) == 1 and builds[0]["expected_rev"] == 4
    assert tree(draft) == before


def column_and_page_breaks(page, url, draft):
    """Follow one word over two columns, then over a numbered page boundary."""
    (draft / "main.tex").write_text(MAIN.replace("{article}", "[twocolumn]{article}"))
    quote = "A reimplementation example"
    content = "First example.\n\n" + quote + "\n\nLast line.\n\n\\clearpage\nOther example.\n"
    sample = draft / "sample.tex"
    sample.write_text(content)
    post(page, url + "/api/pdf/rebuild", {})
    page.goto(url + "/pdf?lang=en")
    check_label(page, "en", 0)
    mark = add(page, stage(page, 1), quote, "en", 1)
    for command, end_page in ((r"\newpage", 1), (r"\clearpage", 2)):
        split = "A reim-\n\n" + command + "\nplementation example"
        sample.write_text(content.replace(quote, split))
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/highlights")) as saved:
            page.locator("#btn-rebuild").evaluate("b=>b.click()")
        assert [h["id"] for h in saved.value.json()["highlights"]] == [mark["id"]]
        for number, text in ((1, "A reim-"), (end_page, "plementation example")):
            run = run_for(stage(page, number), text)
            assert run.evaluate("""span=>{
                const range=new Range();
                range.selectNodeContents(span);
                const rect=range.getBoundingClientRect();
                return [...span.closest('.pdf-page-stage').querySelectorAll('.hl-rect')].some(mark=>{
                    const box=mark.getBoundingClientRect();
                    return ['top','left','width','height'].every(k=>Math.abs(rect[k]-box[k])<.1);
                });
            }""")
        expect(page.locator(".hl-rect")).to_have_count(2)


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for width, height in ((1440, 900), (390, 844)):
            mobile = width == 390
            for scheme in ("light", "dark"):
                for lang in ("en", "zh"):
                    with fixture(0) as (url, draft):
                        page = browser.new_page(locale="zh-CN" if lang == "zh" else "en-US",
                            color_scheme=scheme, viewport=dict(width=width, height=height),
                            device_scale_factor=2, is_mobile=mobile, has_touch=mobile,
                            permissions=["clipboard-read", "clipboard-write"])
                        errors = []
                        monitor(page, errors)
                        page.set_default_timeout(15000)
                        try:
                            live(page, url, draft, lang)
                            expect(page.locator("html")).to_have_attribute("data-tone-mode", scheme)
                            proposal(page, url, draft, lang)
                            if mobile and scheme == "light" and lang == "en":
                                column_and_page_breaks(page, url, draft)
                        finally:
                            page.close()
                            assert not errors, errors
                        print(f"Passed highlights {width}x{height} DPR 2 {scheme} {lang}", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
