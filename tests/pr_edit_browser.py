"""Run with uv run --with playwright tests/pr_edit_browser.py."""
from playwright.sync_api import expect, sync_playwright

from pr_workflow_browser import bounds, fixture
from reading_position_browser import monitor, settle


def center(body):
    body.evaluate("el=>el.scrollIntoView({block:'center',behavior:'instant'})")


def word_box(body, word):
    # Aim real mouse events at text, including words inside inline markup.
    center(body)
    return body.evaluate("""(el,word)=>{
        const walker=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
            const node=walker.currentNode, at=node.data.indexOf(word);
            if (at<0) continue;
            const r=new Range();
            r.setStart(node,at); r.setEnd(node,at+word.length);
            const rect=r.getBoundingClientRect();
            if (rect.width) return [rect.left,rect.top+rect.height/2,rect.width];
        }
        throw new Error('Missing visible word '+word);
    }""", word)


def double_click(page, body, word):
    x, y, width = word_box(body, word)
    page.mouse.dblclick(x + width / 2, y)


def check_drag(page, body, word):
    x, y, width = word_box(body, word)
    page.mouse.move(x + 1, y)
    page.mouse.down()
    page.mouse.move(x + width - 1, y, steps=8)
    page.mouse.up()
    expect(page.locator("#sel-bubble")).to_be_visible()
    expect(page.locator("#source-input")).to_have_count(0)
    if page.locator("#cards").count():
        page.locator("#sel-bubble").click()
        expect(page.locator("#body")).to_be_focused()
        page.locator("[data-do=cancel]").click()
    else:
        page.locator("#sel-bubble .sel-action").click()
        expect(page.locator("#modal-quote")).to_contain_text(word)
        page.keyboard.press("Escape")


def check_slot(page, body, word, base=None):
    field = page.locator("#source-input")
    center(body)
    before = body.bounding_box()
    double_click(page, body, word)
    expect(field).to_be_focused()
    expect(body).to_be_hidden()
    expect(page.locator("#sel-bubble")).to_be_hidden()
    expect(page.locator(".edit-inplace .edit-file")).to_contain_text("L")
    after = field.bounding_box()
    assert all(abs(before[k]-after[k]) < 2 for k in ("x", "y", "width")), (before, after)
    assert field.evaluate("el=>el.selectionStart") == field.input_value().index(word)
    if base is not None:
        expect(base).to_be_visible()
        left = base.bounding_box()
        assert left["x"] + left["width"] <= after["x"] and abs(left["y"]-after["y"]) < 2
    assert field.evaluate("""el=>getComputedStyle(el).resize==='none' &&
        el.scrollHeight<=el.clientHeight+1 && getComputedStyle(el).overflowY==='hidden'""")
    assert page.locator(".edit-foot").evaluate("""el=>el.scrollWidth<=el.clientWidth+1 &&
        [...el.querySelectorAll('button:not([hidden])')].every(b=>b.scrollWidth<=b.clientWidth+1)""")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    return field


def check_switch(page, body, other, word):
    field = check_slot(page, body, word)
    double_click(page, other, word)
    expect(body).to_be_visible()
    expect(other).to_be_hidden()
    expect(field).to_be_focused()
    draft = "Unsaved text.\n" * 25
    field.fill(draft)
    assert field.evaluate("el=>el.clientHeight>400 && el.scrollHeight<=el.clientHeight+1")
    double_click(page, body, word)
    expect(field).to_have_value(draft)
    expect(field).to_be_focused()
    expect(other).to_be_hidden()
    field.press("Escape")
    expect(other).to_be_visible()
    expect(field).to_have_count(0)


def check_live(page, url, draft, mobile, scheme, latex):
    route, kind, path = ("/en", "en", draft / "sample.tex") if latex else ("/", "md", draft / "first.md")
    versions = "en_versions/en-v2" if latex else "versions/v1"
    marked = r"\emph{ordinary}" if latex else "**ordinary**"
    lines = [f"Example {i} with {marked} text." for i in range(46)]
    path.write_text("\n\n".join(lines) + "\n")
    snapshot = page.request.post(f"{url}/api/{kind}/snapshot", data={})
    assert snapshot.ok, snapshot.text()
    path.write_text(path.read_text().replace("Example 23", "Updated 23").replace(lines[5], ""))
    page.goto(url + route)
    settle(page)
    loc = page.locator
    expect(loc("html")).to_have_attribute("data-tone-mode", scheme)
    expect(loc("#sel-target")).to_have_value("live")
    for mode in ("inline", "clean", "sbs"):
        page.evaluate("mode=>setMode(mode)", mode)
        settle(page)
        row = loc(f".view-{mode} [data-kind]").filter(has_text="Updated 23")
        split = mode == "sbs"
        selector = ".sbs-cell .sbs-text:visible" if split else ".para-body:visible"
        body = row.locator(selector)
        left = row.locator("td:first-child .sbs-text:visible") if split else None
        if split:
            double_click(page, left, "ordinary")
            expect(loc("#source-input")).to_have_count(0)
        elif mode == "inline":
            deleted = loc(".view-inline [data-kind=del]").first
            double_click(page, deleted, "ordinary")
            expect(deleted.locator(".edit-trigger")).to_have_count(0)
            expect(loc("#source-input")).to_have_count(0)
            check_drag(page, body, "ordinary")
        field = check_slot(page, body, "ordinary", left)
        bounds(page, mobile)
        field.press("Escape")
        expect(body).to_be_visible()
        if mode == "clean":
            check_switch(page, body, loc(".view-clean [data-kind]").filter(has_text="Example 24 ").locator(selector),
                         "ordinary")
            button = row.locator(".edit-trigger")
            center(button)
            button.tap() if mobile else button.click()
            expect(field).to_be_focused()
            expect(body).to_be_hidden()
            field.press("Escape")
    center(body)
    top = body.bounding_box()["y"]
    assert page.evaluate("scrollY") > 400
    field = check_slot(page, body, "ordinary", left)
    field.press("Control+End")
    field.press_sequentially(" Revised.")
    with page.expect_navigation():
        field.press("Meta+Enter" if latex else "Control+Enter")
    settle(page)
    expect(body).to_contain_text("Revised.")
    assert abs(body.bounding_box()["y"] - top) < 2
    assert "Revised." in path.read_text()
    latest = draft.parent / versions / path.name
    assert latest.read_bytes() == path.read_bytes()
    if latex:
        double_click(page, body, "ordinary")
        field.fill(field.input_value() + " Compiled.")
        loc(".tex-mode button").first.click()
        with page.expect_navigation(timeout=30000):
            loc(".tex-visual").press("Shift+Control+Enter")
        settle(page)
        expect(body).to_contain_text("Compiled.")
        assert latest.read_bytes() == path.read_bytes()
        assert (latest.parent / "main.pdf").read_bytes() == (draft / "main.pdf").read_bytes()
    double_click(page, body, "ordinary")
    if latex:
        loc(".tex-mode button").last.click()
    field.fill("Local draft.")
    path.write_text(path.read_text().replace("Revised.", "Concurrent."))
    with page.expect_response(lambda r: r.url.endswith("/edit")) as stale:
        field.press("Control+Enter")
    assert stale.value.status == 412
    expect(loc(".edit-inplace pre")).to_contain_text("Concurrent.")
    expect(field).to_have_value("Local draft.")
    field.press("Escape")
    expect(body).to_be_visible()
    double_click(page, body, "ordinary")
    expect(loc('dialog.edit-panel .edit-hint [data-i18n="edit.ambiguous"]')).to_be_visible()
    field.press("Escape")
    loc("section.chap .file-edit").first.click()
    expect(loc("dialog.edit-panel")).to_be_visible()
    field.press("Escape")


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
        if loc(".full.edit-panel").count():
            expect(loc(".edit-mirror div").first).to_be_attached()
        bounds(page, mobile)
        assert loc(".edit-panel").evaluate("""box => {
            const items=[box, ...box.querySelectorAll('input,textarea,button:not([hidden]),.edit-foot,.edit-error')];
            return items.filter(el=>el.offsetWidth).every(el=>el.scrollWidth<=el.clientWidth+1 &&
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
    action("inline")
    other = loc("#file-2 .block").filter(has_text="Example paragraph 11.").first
    # Exercise the original source workflow after explicitly opting into it.
    other.locator(".edit-trigger").click()
    expect(loc(".tex-visual")).to_be_focused()
    loc(".tex-mode button").last.click()
    field.press("Escape")
    check_drag(page, other.locator(".prose"), "paragraph")
    check_switch(page, other.locator(".prose"),
                 loc("#file-2 .block").filter(has_text="Example paragraph 12.").first.locator(".prose"), "paragraph")
    action("split")
    left = block.locator(".prose").first
    right = block.locator(".prose").last
    double_click(page, left, "value")
    expect(field).to_have_count(0)
    center(block)
    settle(page)
    assert page.evaluate("scrollY") > 1000
    check_slot(page, right, "value", left)
    editor()
    expect(field).to_have_value("New value $x=2$.")
    top = block.bounding_box()["y"]
    y = page.evaluate("scrollY")
    field.fill("Manual value $x=7$.")
    loc(".tex-mode button").first.click()
    with page.expect_response(lambda r: r.url.endswith("/edit"), timeout=30000) as response:
        loc(".tex-visual").press("Shift+Meta+Enter")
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
    source = loc("#file-2 .line.add").filter(has_text="Manual value")
    double_click(page, loc("#file-2 .line.del").first, "value")
    expect(field).to_have_count(0)
    double_click(page, source, "value")
    editor()
    expect(field).to_be_focused()
    assert field.evaluate("el=>el.selectionStart===el.value.indexOf('Manual value') && el.scrollTop>0")
    line = int(source.locator("span.quiet").last.inner_text())
    assert loc(f'.edit-mirror [data-line="{line}"]').evaluate("""row=>{
        const box=document.querySelector('#source-input').getBoundingClientRect();
        const r=row.getBoundingClientRect();
        return r.top>=box.top && r.bottom<=box.bottom && r.bottom<innerHeight;
    }""")
    field.press("Escape")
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
    with page.expect_response(lambda r: r.url.endswith("/preview")) as built:
        action("redline")
    assert built.value.json()["rev"] == 3
    loc("#sheets canvas[data-rendered]").first.wait_for()
    expect(loc("[data-do=redline].outdated")).to_have_count(0)
    action("files")
    action("rendered")
    trigger = loc("#file-0 .block").last.locator(".edit-trigger")
    trigger.tap() if mobile else trigger.click()
    editor()
    field.fill("Draft ⭐ " + "text"*80)
    unsaved = field.input_value()
    post("update", expected_rev=3, files={"first.md": "# Example\n\nParallel edit.\n"})
    with page.expect_response(lambda r: r.url.endswith("/edit")) as stale:
        field.press("Control+Enter")
    assert stale.value.status == 412
    expect(loc('.edit-error [data-i18n="pr.stale"]')).to_be_visible()
    expect(loc(".edit-inplace pre")).to_contain_text("Parallel edit.")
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
    expect(card.locator('.chip.bad [data-i18n="pr.conflict"]')).to_be_visible()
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
    expect(section.locator('.chip.info [data-i18n="pr.auto_mergeable"]')).to_be_visible()
    repeated = section.locator(".block").filter(has_text="Example paragraph 3.")
    expect(repeated).to_have_count(2)
    double_click(page, repeated.last.locator(".prose").last, "paragraph")
    editor()
    expect(loc('.edit-hint [data-i18n="pr.blockMissing"]')).to_be_visible()
    assert "External paragraph." not in field.input_value()
    assert "Manual value" in field.input_value()
    field.press("Escape")
    manual = section.locator(".block").filter(has_text="Manual value")
    double_click(page, manual.locator(".prose").last, "value")
    loc(".tex-mode button").last.click()
    expect(field).to_have_value("Manual value $x=7$.")
    top = manual.bounding_box()["y"]
    field.fill("Manual value $x=8$.")
    loc(".edit-note").fill("Correct value")
    field.press("Control+Enter")
    revision(7)
    settle(page)
    expect(loc(".history li").last).to_contain_text("Correct value")
    expect(manual.locator(".katex").filter(has_text="x=8").first).to_be_visible()
    assert abs(manual.bounding_box()["y"] - top) < 2
    assert live() == before
    manual.locator(".edit-trigger").click()
    expect(field).to_have_value("Manual value $x=8$.")
    field.fill(r"Manual value \UndefinedExampleCommand.")
    loc("#edit-build").click()
    revision(8)
    expect(loc('#alert [data-i18n="pr.saved"]')).to_contain_text("8")
    expect(loc('#alert [data-i18n="pr.notUpdated"]')).to_be_visible()
    expect(loc("[data-do=files]")).to_have_attribute("aria-pressed", "true")
    assert live() == before

    changed = section.locator(".block").filter(has_text="UndefinedExampleCommand").locator(".prose").last
    double_click(page, changed, "Manual")
    field.fill("Another revision.")
    post("close")
    with page.expect_response(lambda r: r.url.endswith("/edit")) as stale:
        field.press("Meta+Enter")
    assert stale.value.status == 409
    expect(loc('.edit-error [data-i18n="pr.stale"]')).to_be_visible()
    expect(loc(".edit-inplace pre")).to_contain_text("UndefinedExampleCommand")
    expect(field).to_have_value("Another revision.")
    field.press("Escape")
    page.reload()
    expect(loc(".chip.closed")).to_be_visible()
    double_click(page, changed, "Manual")
    expect(field).to_have_count(0)
    assert live() == before


def select_text(visual, text):
    visual.evaluate("""(el, text) => {
        const walker=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
            const node=walker.currentNode, i=node.data.indexOf(text);
            if (i<0 || node.parentElement.closest('.tex-chip')) continue;
            const range=document.createRange();
            range.setStart(node,i);
            range.setEnd(node,i+text.length);
            el.focus();
            getSelection().removeAllRanges();
            getSelection().addRange(range);
            return;
        }
        throw new Error("Missing visual text: "+text);
    }""", text)


def check_visual(page, url, draft, mobile, proposal):
    path = draft / "sample.tex"
    raw = (r"\para{Results.} Rate 12.4\% with \emph{ordinary} \textbf{words} and \texttt{code}."
           "\n" r"See~\cite{alpha} and~\ref{eq:a}: $7/40$~\cite{alpha}."
           "\n" r"More \& x\_y \#1 \$2 \pp\,\ \custom{a{b}}. \label{example}")
    pad = "".join(f"Sample text {i}.\n\n" for i in range(25))
    text = pad + raw + "\n\n" + r"\begin{equation}x=2\label{eq:a}\end{equation}" + "\n\n" + pad
    live = text.replace("12.4", "11.2") if proposal else text
    path.write_bytes(live.encode())
    page.evaluate("localStorage.removeItem('prs_tex_edit_mode')")
    loc = page.locator
    if proposal:
        result = page.request.post(url + "/api/prs", data=dict(title="Sample edits", files={"sample.tex": text}))
        assert result.ok, result.text()
        route = result.json()["url"]
        api = url + "/api" + route
        page.goto(url + route)
        loc("[data-do=split]").click()
        row = loc(".block").filter(has_text="Rate")
        body = row.locator(".prose").last
        equation = loc(".block").filter(has_text="equation").last
    else:
        page.goto(url + "/en")
        page.evaluate("setMode('sbs')")
        row = loc(".view-sbs .sbs-row").filter(has_text="Rate")
        body = row.locator(".sbs-cell .sbs-text:visible")
        equation = loc(".view-sbs .role-equation").last
    settle(page)
    visual = loc(".tex-visual")
    field = loc("#source-input")
    rich = loc(".tex-mode button").first
    source = loc(".tex-mode button").last
    center(equation)
    equation.locator(".edit-trigger").click()
    expect(loc(".source-mode")).to_have_attribute("data-i18n", "edit.complex")
    expect(field).to_be_focused()
    expect(visual).to_have_count(0)
    field.press("Escape")

    double_click(page, body, "Rate")
    expect(visual).to_be_focused()
    expect(body).to_be_hidden()
    expect(field).to_be_hidden()
    expect(visual).to_contain_text("12.4%")
    expect(visual).not_to_contain_text(r"12.4\%")
    expect(visual.locator(".tex-bold")).to_have_count(2)
    expect(visual.locator(".tex-italic")).to_have_text("ordinary")
    expect(visual.locator(".tex-mono")).to_have_text("code")
    chips = visual.locator(".tex-chip")
    assert chips.evaluate_all("els=>els.every(el=>el.contentEditable==='false' && el.title.includes(el.dataset.raw))")
    assert visual.locator(".tex-cite").first.get_attribute("data-raw") == r"~\cite{alpha}"
    assert visual.locator(".tex-ref").get_attribute("data-raw") == r"~\ref{eq:a}"
    expect(visual.locator(".tex-math .katex")).to_be_visible()
    expect(visual.locator(".tex-label")).to_have_text("#example")
    bounds(page, mobile)
    assert visual.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    source.click()
    expect(field).to_have_value(raw)
    rich.click()
    select_text(visual, "12.4%")
    page.keyboard.insert_text("15%")
    edited = raw.replace("12.4", "15")
    expect(field).to_have_value(edited)
    select_text(visual, "ordinary")
    page.keyboard.insert_text("A&B_#%$")
    expect(field).to_have_value(edited.replace("ordinary", r"A\&B\_\#\%\$"))
    select_text(visual, "A&B_#%$")
    visual.evaluate("""el=>{
        const data=new DataTransfer();
        data.setData("text/html","<b>unwanted</b>");
        data.setData("text/plain","ordinary");
        el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,cancelable:true,bubbles:true}));
    }""")
    expect(field).to_have_value(edited)
    expect(visual.locator("b")).to_have_count(0)
    visual.locator(".tex-cite").last.dblclick()
    expect(field).to_be_focused()
    assert field.evaluate("el=>el.selectionStart") == edited.rindex(r"~\cite{alpha}")
    assert field.evaluate("el=>el.value.slice(el.selectionStart,el.selectionEnd)") == r"~\cite{alpha}"
    field.fill(edited + " $")
    rich.click()
    expect(field).to_have_value(edited + " $")
    expect(loc(".edit-hint:visible")).to_have_attribute("data-i18n", "edit.complexWarning")
    field.fill(edited)
    rich.click()
    expect(visual).to_contain_text("15%")
    expect(loc("#sel-bubble")).to_be_hidden()
    # A second open should focus this draft, not discard it.
    neighbor = (loc(".block").filter(has_text="Sample text 24.").first.locator(".prose").last if proposal
                else loc(".view-sbs .sbs-cell .latex-rendered").filter(has_text="Sample text 24.").first)
    double_click(page, neighbor, "Sample")
    expect(visual).to_be_focused()
    expect(field).to_have_value(edited)
    if proposal:
        visual.press("Control+Enter")
        expect(loc(".history summary")).to_contain_text("rev 2")
        assert path.read_bytes() == live.encode()
        saved = page.request.get(api + "/source?file=sample.tex").json()["content"].encode()
    else:
        with page.expect_navigation():
            visual.press("Meta+Enter")
        saved = path.read_bytes()
        assert saved == (draft.parent / "en_versions/en-v2/sample.tex").read_bytes()
    assert saved == text.replace("12.4", "15").encode()
    settle(page)
    expect(body).to_contain_text("15%")
    assert page.evaluate("scrollY") > 200
    double_click(page, body, "Rate")
    expect(visual).to_be_focused()
    select_text(visual, "15%")
    page.keyboard.insert_text("22%")
    if proposal:
        assert page.request.post(api + "/close", data={}).ok
    else:
        path.write_text(text.replace("12.4", "17"))
    with page.expect_response(lambda r: r.url.endswith("/edit")) as stale:
        visual.press("Control+Enter")
    assert stale.value.status == (409 if proposal else 412)
    expect(loc(".edit-inplace details pre")).to_contain_text(r"15\%" if proposal else r"17\%")
    expect(visual).to_contain_text("22%")
    expect(field).to_have_value(edited.replace("15", "22"))
    visual.press("Escape")
    expect(body).to_be_visible()
    expect(visual).to_have_count(0)


def main():
    padding = "\n\n" + "".join(f"Example paragraph {i}.\n\n" for i in range(22))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for width, height in ((390, 844), (1440, 900)):
            mobile = width == 390
            for scheme in ("light", "dark"):
                with fixture(0, padding=padding) as (url, draft):
                    page = browser.new_page(locale="en-US", viewport=dict(width=width, height=height), is_mobile=mobile,
                                            has_touch=mobile, color_scheme=scheme, device_scale_factor=2)
                    errors = []
                    monitor(page, errors)
                    try:
                        verify(page, url, draft, mobile, scheme)
                        for latex in (False, True):
                            check_live(page, url, draft, mobile, scheme, latex)
                        for proposal in (False, True):
                            check_visual(page, url, draft, mobile, proposal)
                    finally:
                        page.close()
                        assert not errors, errors
                    print(f"Passed PR, Markdown and LaTeX editing at {width}x{height} DPR 2 {scheme}", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
