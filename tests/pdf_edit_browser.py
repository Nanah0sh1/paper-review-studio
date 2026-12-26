"""Run with uv run --with playwright tests/pdf_edit_browser.py. Disposable TeX only."""
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from i18n_browser import CHROME
from pdf_selection_browser import select_and_copy
from pr_workflow_browser import fixture
from reading_position_browser import monitor, settle


MAIN = r"""\documentclass[twocolumn]{article}
\begin{document}
\section{Example}\label{example}
Blue room

\clearpage
\vspace*{240pt}

\input{sample}

\newpage
\vspace*{240pt}

\input{other}

\clearpage
Final page.
\end{document}
"""
SAMPLE = r"""Example at 12.4\% with $x=1$ and \ref{example}.

"""
OTHER = r"""Another example at 7/40 with $y=2$.

"""


def tree(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def post(page, url, data):
    response = page.request.post(url, data=data)
    assert response.ok, response.text()
    result = response.json()
    assert result["ok"], result
    return result


def word_box(run, word):
    return run.evaluate("""(el,word)=>{
        const i=el.textContent.indexOf(word);
        const r=new Range();
        r.setStart(el.firstChild,i);
        r.setEnd(el.firstChild,i+word.length);
        const b=r.getBoundingClientRect();
        return [b.left+b.width/2,b.top+b.height/2];
    }""", word)


def replace(page, word, new):
    page.locator(".pdf-editor .tex-visual").evaluate("""(el,word)=>{
        const walker=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);
        while(walker.nextNode()){
            const node=walker.currentNode, i=node.data.indexOf(word);
            if(i<0) continue;
            getSelection().setBaseAndExtent(node,i,node,i+word.length);
            return;
        }
        throw new Error('Missing text');
    }""", word)
    page.keyboard.insert_text(new)


def edit(page, mode, old, new, filename, lang, revision=None, selection=False):
    live = revision is None
    stage = page.locator('.pdf-page-stage[data-page="2"]' if live else '.sheet[data-index="1"]')
    stage.scroll_into_view_if_needed()
    run = stage.locator(".textLayer span").filter(has_text=old).first
    run.wait_for()
    run.evaluate("el=>el.scrollIntoView({block:'center',inline:'center',behavior:'instant'})")
    # Exercise recovery of a nonzero horizontal offset as well as the page.
    port = page.locator("#scrollport" if live else "#sheets")
    port.evaluate("el=>el.scrollLeft=Math.max(el.scrollLeft,40)")
    settle(page)
    left = port.evaluate("el=>el.scrollLeft")
    assert left > 0
    x, y = word_box(run, old)
    before = stage.bounding_box()
    route = urlsplit(page.url).path
    with page.expect_response(lambda r: r.url.endswith("/locate")) as located:
        if selection:
            run.evaluate("""el=>{
                const r=new Range();
                r.selectNodeContents(el);
                getSelection().removeAllRanges();
                getSelection().addRange(r);
            }""")
            page.locator("#sel-bubble .pdf-edit-selection" if live else "#sel-bubble").tap()
        else:
            page.mouse.dblclick(x, y)
    src = located.value.json()
    method = "text_match" if mode == "redline" else "synctex"
    assert src["ok"] and src["file"] == filename and src["method"] == method, src
    sheet = page.locator("dialog.pdf-editor")
    expect(sheet).to_be_visible()
    expect(sheet.locator(".edit-method")).to_have_attribute("data-i18n", "pdfEdit." + method)
    expect(page.locator("#sel-bubble")).to_be_hidden()
    expect(sheet.locator(".tex-visual")).to_contain_text(old)
    expect(sheet.locator(".edit-mirror")).to_be_hidden()
    expect(sheet.locator(".tex-math[contenteditable=false] .katex")).to_be_visible()
    if filename == "sample.tex":
        expect(sheet.locator(".tex-ref[contenteditable=false]")).to_be_visible()
    assert sheet.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert urlsplit(page.url).path == route
    check = page.evaluate(CHROME)
    assert not check["stale"], check["stale"]
    if lang == "en":
        assert not re.search(r"[\u4e00-\u9fff]", check["strings"])
    if not live:
        sheet.locator(".edit-note").fill("Example revision")
    replace(page, old, new)
    with page.expect_response(lambda r: r.url.endswith("/edit")) as saved:
        page.keyboard.press("Meta+Enter" if live else "Control+Enter")
    result = saved.value.json()
    assert result["ok"] and result["build" if live else "preview"]["ok"], result
    # The live redline may still be compiling after the edit response.
    expect(sheet).to_have_count(0, timeout=30000)
    if not live:
        assert result["pr"]["current_rev"] == revision
        expect(page.locator(".history li")).to_have_count(revision)
        expect(page.locator(".history li").last).to_contain_text("Example revision")
    expect(stage.locator(".textLayer")).to_contain_text(new, timeout=15000)
    settle(page)
    after = stage.bounding_box()
    assert abs(port.evaluate("el=>el.scrollLeft") - left) <= 2
    assert all(abs(before[k]-after[k]) <= 2 for k in before), (mode, before, after)
    assert urlsplit(page.url).path == route
    if live:
        assert page.url.endswith("#p=2"), page.url
    else:
        expect(page.locator("#page")).to_contain_text("185%")
    return result


def verify(page, url, draft, lang, scheme, mobile):
    (draft / "main.tex").write_text(MAIN)
    (draft / "sample.tex").write_text(SAMPLE)
    (draft / "other.tex").write_text(OTHER)
    post(page, url + "/api/pdf/rebuild", {})
    post(page, url + "/api/en/snapshot", {})
    post(page, url + "/api/en/snapshot", {})
    page.goto(url + "/pdf?lang=" + lang)
    expect(page.locator("html")).to_have_attribute("data-tone-mode", scheme)
    first = page.locator('.pdf-page-stage[data-page="1"][data-rendered]')
    first.wait_for()
    select_and_copy(page, first, "Blue room", annotate=True)
    page.evaluate("setZoom('1.85')")
    edit(page, "clean", "12.4%", "19%", "sample.tex", lang)
    sample = (draft / "sample.tex").read_text()
    assert sample == SAMPLE.replace("12.4", "19"), sample
    latest = draft.parent / "en_versions/en-v3"
    for name in ("sample.tex", "main.pdf"):
        assert (draft / name).read_bytes() == (latest / name).read_bytes()
    if mobile:
        edit(page, "clean", "19%", "21%", "sample.tex", lang, selection=True)
    page.goto(url + "/pdf?mode=redline&base=en-v2&target=en-v3&lang=" + lang)
    edit(page, "redline", "21%" if mobile else "19%", "22%", "sample.tex", lang)
    assert (latest / "sample.tex").read_text() == SAMPLE.replace("12.4", "22")
    before = tree(draft)
    result = post(page, url + "/api/prs", dict(title="Example", files={"sample.tex": SAMPLE}))
    key = result["pr"]["id"]
    api = url + "/api/prs/" + key
    post(page, api + "/preview", dict(mode="preview"))
    page.goto(url + "/prs/" + key + "?lang=" + lang)
    page.locator("[data-do=preview]").click()
    page.locator(".sheet canvas[data-rendered]").first.wait_for()
    page.locator("[data-do=column]").click()
    edit(page, "preview", "12.4%", "23%", "sample.tex", lang, 2)
    assert tree(draft) == before
    result = edit(page, "preview", "7/40", "8/40", "other.tex", lang, 3, selection=mobile)
    assert set(result["pr"]["files"]) == {"sample.tex", "other.tex"}
    assert (draft.parent / "prs" / key / "base/other.tex").read_text() == OTHER
    assert tree(draft) == before
    page.locator("[data-do=redline]").click()
    page.locator(".sheet canvas[data-rendered]").first.wait_for(timeout=30000)
    page.locator("[data-do=column]").click()
    edit(page, "redline", "23%", "27%", "sample.tex", lang, 4)
    assert tree(draft) == before
    page.locator("[data-do=files]").click()
    expect(page.locator(".file-link")).to_have_count(2)


def recovery(page, url, draft):
    """Keep unsaved drafts on stale writes. Repair actual compiler errors in the sheet."""
    (draft / "main.tex").write_text(MAIN)
    (draft / "sample.tex").write_text(SAMPLE)
    (draft / "other.tex").write_text(OTHER)
    post(page, url + "/api/pdf/rebuild", {})
    good = (draft / "main.pdf").read_bytes()
    sheet = page.locator("dialog.pdf-editor")
    field = sheet.locator("#source-input")

    def open_sheet(stage, word):
        stage.scroll_into_view_if_needed()
        run = stage.locator(".textLayer span").filter(has_text=word).first
        run.evaluate("el=>el.scrollIntoView({block:'center'})")
        page.mouse.dblclick(*word_box(run, word))
        expect(sheet).to_be_visible()

    def submit(status=200):
        with page.expect_response(lambda r: r.url.endswith("/edit")) as saved:
            page.keyboard.press("Control+Enter")
        assert saved.value.status == status
        return saved.value.json()

    def broken(proposal):
        field.fill(r"\MissingExampleCommand" + " " + SAMPLE.strip())
        saved = submit()
        assert saved["ok"] and not saved["preview" if proposal else "build"]["ok"]
        expect(sheet.locator(".edit-error")).to_be_visible()
        expect(sheet.locator("details[open] pre")).to_contain_text("Undefined control sequence")
        expect(field).to_have_value(r"\MissingExampleCommand" + " " + SAMPLE.strip())
        if proposal:
            assert saved["pr"]["current_rev"] == 2
        assert (draft / "main.pdf").read_bytes() == good
        field.fill(SAMPLE.strip().replace("12.4", "25" if proposal else "19"))
        fixed = submit()
        assert fixed["preview" if proposal else "build"]["ok"]
        expect(sheet).to_have_count(0)

    page.goto(url + "/pdf?lang=en")
    stage = page.locator('.pdf-page-stage[data-page="2"]')
    open_sheet(stage, "12.4%")
    sheet.locator(".tex-math").dblclick()
    expect(field).to_be_visible()
    expect(sheet.locator(".edit-mirror")).to_be_visible()
    assert field.evaluate("e=>e.value.slice(e.selectionStart,e.selectionEnd)") == "$x=1$"
    field.fill("Unsaved example")
    (draft / "sample.tex").write_text(SAMPLE + "External change.\n")
    submit(412)
    expect(field).to_have_value("Unsaved example")
    expect(sheet.locator("details[open] pre")).to_contain_text("External change.")
    page.keyboard.press("Escape")
    expect(sheet).to_have_count(0)
    open_sheet(stage, "12.4%")
    expect(field).to_be_visible()
    broken(False)
    expect(stage.locator(".textLayer")).to_contain_text("19%")
    good = (draft / "main.pdf").read_bytes()
    before = tree(draft)
    key = post(page, url + "/api/prs", dict(title="Example", files={"sample.tex": SAMPLE}))["pr"]["id"]
    api = url + "/api/prs/" + key
    post(page, api + "/preview", dict(mode="preview"))
    page.goto(url + "/prs/" + key + "?lang=en")
    page.locator("[data-do=preview]").click()
    stage = page.locator('.sheet[data-index="1"]')
    open_sheet(stage, "12.4%")
    broken(True)
    expect(stage.locator(".textLayer")).to_contain_text("25%")
    open_sheet(stage, "25%")
    field.fill("Unsaved PR example")
    post(page, api+"/update", dict(files={"sample.tex": SAMPLE.replace("12.4", "28")}))
    submit(412)
    expect(field).to_have_value("Unsaved PR example")
    expect(sheet.locator("details[open] pre")).to_contain_text("28")
    page.keyboard.press("Escape")
    assert tree(draft) == before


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
                            verify(page, url, draft, lang, scheme, mobile)
                        finally:
                            page.close()
                            assert not errors, errors
                        print(f"Passed PDF editing {width}x{height} DPR 2 {scheme} {lang}", flush=True)
        with fixture(0) as (url, draft):
            page = browser.new_page(viewport=dict(width=1440, height=900))
            errors = []
            monitor(page, errors)
            try:
                recovery(page, url, draft)
            finally:
                page.close()
                assert not errors, errors
            print("Passed stale draft and compiler error recovery", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
