"""Run with uv run --with playwright tests/i18n_browser.py. Uses disposable inputs only."""
import argparse
import json
import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from pr_workflow_browser import bounds, check_pdf_download, fixture


# Include controls moved to the mobile sheet, even when it is closed.
VIEWS = {
    "/": ("#btn-sbs", "Side-by-Side", "并排对照"),
    "/en": ("#en-raw", "Raw LaTeX", "LaTeX 源码"),
    "/pdf": ("#tool-text", "Highlight", "划词批注"),
    "/prs": ("h1", "Pull requests", "修改提案"),
    "/prs/pr-001": ("[data-do=files] [data-i18n='pr.filesTab']", "Files Changed", "文件变更"),
}
LOCALES = {"en": "en-US", "zh": "zh-CN"}
CJK = re.compile(r"[\u4e00-\u9fff]")
FIRST_FRAME = """
  function sample() {
    const button=document.querySelector('#lang-toggle');
    if (!button || getComputedStyle(document.documentElement).visibility==='hidden') {
      requestAnimationFrame(sample);
      return;
    }
    window.firstUI = [document.documentElement.lang, button.getAttribute('aria-label'), document.title];
  }
  requestAnimationFrame(sample);
"""
CHROME = r"""() => {
  const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  const strings=[document.title], stale=[];
  while (walker.nextNode()) {
    const node=walker.currentNode, el=node.parentElement;
    if (!el.closest('script,style,template') && el.getClientRects().length &&
        getComputedStyle(el).visibility==='visible') strings.push(node.data);
  }
  for (const attr of ['', 'placeholder', 'aria-label', 'title']) {
    const key='data-i18n'+(attr?'-'+attr:'');
    for (const el of document.querySelectorAll('['+key+']')) {
      const args=JSON.parse(el.getAttribute(key+'-args') || el.getAttribute('data-i18n-args') || '{}');
      const value=attr?el.getAttribute(attr):el.textContent;
      if (value!==UI.t(el.getAttribute(key),args)) stale.push([key,el.getAttribute(key),value]);
      strings.push(value);
    }
    if (attr) for (const el of document.querySelectorAll('['+attr+']')) strings.push(el.getAttribute(attr));
  }
  return {strings:strings.join('\n'),stale};
}"""


def check(page, path, lang, mobile, scheme, first=False):
    selector, english, chinese = VIEWS[path]
    html_lang = "en" if lang == "en" else "zh-CN"
    expect(page.locator("html")).to_have_attribute("lang", html_lang)
    expect(page.locator("html")).to_have_attribute("data-tone-mode", scheme)
    expect(page.locator(selector)).to_have_text(chinese if lang == "zh" else english)
    if path == "/pdf":
        page.locator(".pdf-page-stage[data-rendered] canvas").first.wait_for()
    if path == "/prs":
        page.locator("#rows article").first.wait_for()
    suffix = "论文审阅" if lang == "zh" else "Paper Review"
    tip = "切换到英文" if lang == "zh" else "Switch to Simplified Chinese"
    if first:
        page.wait_for_function("!!window.firstUI")
        locale, label, title = page.evaluate("firstUI")
        assert (locale, label) == (html_lang, tip) and title.endswith(suffix), (path, locale, label, title)
    assert page.title().endswith(suffix)
    expect(page.locator("#lang-toggle")).to_have_attribute("aria-label", tip)
    bounds(page, mobile)
    result = page.evaluate(CHROME)
    assert not result["stale"], (path, lang, result["stale"][:5])
    if lang == "en":
        leaks = [s for s in result["strings"].splitlines() if CJK.search(s)]
        assert not leaks, (path, leaks[:10])


def flip(page, mobile, selector="#lang-toggle"):
    page.evaluate("window.sameDocument = true")
    if selector == "#lang-toggle" and mobile and page.locator(".mobile-more").count():
        page.locator(".mobile-more").click()
        sheet = page.locator("#mobile-tools")
        assert sheet.evaluate("el=>el.scrollWidth<=el.clientWidth"), page.url
    page.locator(selector).click()
    assert page.evaluate("window.sameDocument && localStorage.prs_ui_lang === UI.lang")


def matrix(browser, url, width, height, scheme, lang):
    mobile = width == 390
    context = browser.new_context(locale=LOCALES[lang], color_scheme=scheme, device_scale_factor=2,
                                  is_mobile=mobile, has_touch=mobile, viewport=dict(width=width, height=height))
    errors = []
    context.on("weberror", lambda e: errors.append(str(e.error)))
    context.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    context.add_init_script(FIRST_FRAME)
    try:
        page = context.new_page()
        page.set_default_timeout(7500)
        # Every initial visit uses actual browser negotiation, with no saved language.
        for path in VIEWS:
            res = page.goto(url + path)
            assert res.ok and page.evaluate("localStorage.getItem('prs_ui_lang') === null")
            if lang == "en":
                assert not CJK.search(res.text()), path
            check(page, path, lang, mobile, scheme, first=True)

        other = "zh" if lang == "en" else "en"
        for mode in ("preview", "redline"):
            page.locator(f"[data-do={mode}]").click()
            if not page.locator("#sheets").count():
                page.locator("[data-do=build]").click()
            page.locator("#sheets canvas[data-rendered]").first.wait_for(timeout=30000)
            check(page, "/prs/pr-001", lang, mobile, scheme)
            check_pdf_download(page, mode, lang, mobile)
            flip(page, mobile)
            check(page, "/prs/pr-001", other, mobile, scheme)
            flip(page, mobile)
        page.locator("[data-do=files]").click()

        peer = context.new_page()
        peer.goto(url + "/prs")
        check(peer, "/prs", lang, mobile, scheme)
        for i, path in enumerate(VIEWS):
            page.goto(url + path)
            check(page, path, other if i else lang, mobile, scheme, first=True)
            if i:
                flip(page, mobile)
                check(page, path, lang, mobile, scheme)
            flip(page, mobile)
            check(page, path, other, mobile, scheme)
            check(peer, "/prs", other, mobile, scheme)
            page.reload()
            check(page, path, other, mobile, scheme, first=True)

        # URL overrides are temporary and a manual change preserves other parameters.
        page.goto(url + "/pdf?lang=" + lang + "&ver=live&test=a%26b#p=1")
        check(page, "/pdf", lang, mobile, scheme, first=True)
        assert page.evaluate("localStorage.prs_ui_lang") == other
        flip(page, mobile)
        address = urlsplit(page.url)
        params = parse_qs(address.query)
        assert "lang" not in params and params["test"] == ["a&b"] and params["ver"] == ["live"]
        assert address.fragment == "p=1"
        if lang == "en" and scheme == "light":
            drafts(page, url, mobile)
        assert not errors, errors
        print(f"Passed {LOCALES[lang]} {width}x{height} DPR 2 {scheme}", flush=True)
    finally:
        context.close()


def drafts(page, url, mobile):
    """Switch with partially written text and open overlays, without a save."""
    draft = "Edit 原文 & <sample> {title}"
    for path in ("/", "/en"):
        page.goto(url + path)
        page.locator(".chap .file-edit").first.click()
        field = page.locator("#source-input")
        field.fill(draft)
        flip(page, mobile, "dialog.edit-panel .lang-toggle")
        expect(field).to_have_value(draft)
        expect(page.locator("#edit-save")).to_contain_text("Save" if path == "/" else "保存")
        page.locator("#edit-cancel").click()

    page.goto(url + "/pdf")
    canvas = page.locator(".pdf-page-stage[data-rendered] canvas").first
    canvas.wait_for()
    page.evaluate("window.originalPage = document.querySelector('.pdf-page-stage canvas')")
    page.locator('[onclick^="openPageNote"]').first.click()
    field = page.locator("#note-input")
    field.fill(draft)
    flip(page, mobile, ".modal-hdr .lang-toggle")
    expect(field).to_have_value(draft)
    assert canvas.evaluate("el=>el===window.originalPage")
    page.keyboard.press("Escape")

    page.goto(url + "/prs/pr-001")
    page.locator("[data-do=changes]").click()
    page.locator("#note").fill(draft)
    flip(page, mobile, "#panel .lang-toggle")
    expect(page.locator("#note")).to_have_value(draft)
    page.locator("#panel [data-do=dismiss]").first.click()
    page.locator("[data-do=merge]").click()
    page.locator("#new-version").check()
    page.locator("#label").fill(draft)
    flip(page, mobile, "#panel .lang-toggle")
    expect(page.locator("#new-version")).to_be_checked()
    expect(page.locator("#label")).to_have_value(draft)
    page.locator("#panel [data-do=dismiss]").first.click()
    page.locator("[data-do=edit-file]").first.click()
    page.locator("#source-input").fill(draft)
    flip(page, mobile)
    expect(page.locator("#source-input")).to_have_value(draft)
    page.locator("#edit-cancel").click()


def preferences(browser, url, config_path):
    original = config_path.read_text()
    page = browser.new_page(locale="en-US")
    try:
        cfg = json.loads(original)
        config_path.write_text(json.dumps({**cfg, "language": "zh"}))
        page.goto(url + "/")
        expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
        flip(page, False)
        page.goto(url + "/en")
        expect(page.locator("html")).to_have_attribute("lang", "en")
        page.goto(url + "/prs?lang=zh")
        expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
        page.goto(url + "/prs")
        expect(page.locator("html")).to_have_attribute("lang", "en")
    finally:
        config_path.write_text(original)
        page.close()


def extras(browser, url, draft):
    # Omit the HTTP preference to exercise navigator fallback before first paint.
    page = browser.new_page(locale="zh-CN", color_scheme="light", viewport=dict(width=1280, height=900))
    page.add_init_script(FIRST_FRAME)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    try:
        page.route(url + "/pdf", lambda route: route.continue_(
            headers={**route.request.headers, "accept-language": ""}))
        response = page.goto(url + "/pdf")
        assert '<html lang="en"' in response.text()
        check(page, "/pdf", "zh", False, "light", first=True)
        flip(page, False)
        check(page, "/pdf", "en", False, "light")
        for path in ["/", "/en", "/pdf"]:
            page.goto(url + path)
            trigger = '[onclick^="openPageNote"]' if path == "/pdf" else ".note-trigger:visible"
            page.locator(trigger).first.click()
            entry = page.locator("#note-input")
            text = "Original 文本 <sample> {title}"
            entry.fill(text)
            flip(page, False, ".modal-hdr .lang-toggle")
            expect(entry).to_have_value(text)
            page.locator("#modal-bg [data-variant=primary]").click()
            expect(entry).to_be_hidden()
            page.locator(".topbar button:has(#total-cnt)").click()
            flip(page, False, ".drawer-hdr .lang-toggle")
            expect(page.locator("#drawer .annot-text")).to_have_text(text)
            expect(page.locator("#drawer [data-action=resolve]")).to_have_text("Resolve")
            page.locator("#drawer [data-action=resolve]").click()
            expect(page.locator("#drawer [data-action=resolve]")).to_have_text("Reopen")
            page.keyboard.press("Escape")

        page.goto(url + "/prs/pr-001")
        page.locator("[data-do=changes]").click()
        page.locator("#note").fill("Please revise")
        page.locator("[data-do=send]").click()
        feedback = page.locator("#feedback")
        expect(feedback).to_have_value(re.compile("Reviewer note"))
        flip(page, False, "#panel .lang-toggle")
        expect(feedback).to_have_value(re.compile("审阅意见"))
        assert "Please revise" in feedback.input_value()
        flip(page, False, "#panel .lang-toggle")
        expect(feedback).to_have_value(re.compile("Reviewer note"))
        # Long prose exercises the reading anchor and a live, dirty in-place editor.
        (draft / "first.md").write_text("\n\n".join(f"Sample paragraph {n}." for n in range(100)))
        page.goto(url + "/")
        paragraph = page.locator("[data-kind]:visible").filter(has_text="Sample paragraph 50.").first
        paragraph.evaluate("el=>el.scrollIntoView({block:'center', behavior:'instant'})")
        y = paragraph.bounding_box()["y"]
        flip(page, False)
        assert abs(paragraph.bounding_box()["y"] - y) < 2
        paragraph.locator(".edit-trigger").first.click()
        field = page.locator("#source-input")
        field.fill("Draft 原文")
        flip(page, False)
        expect(field).to_have_value("Draft 原文")
        expect(page.locator("#edit-save")).to_contain_text("Save")
        page.locator("#edit-cancel").click()
        assert not errors, errors
        print("Passed navigator fallback, annotations, feedback, reading position and editing", flush=True)
    finally:
        page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=0, type=int)
    args = parser.parse_args()
    with fixture(args.port) as (url, draft), sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        try:
            preferences(browser, url, draft.parent / "review_config.json")
            for width, height in [(1440, 900), (390, 844)]:
                for scheme in ("light", "dark"):
                    for lang in LOCALES:
                        matrix(browser, url, width, height, scheme, lang)
            extras(browser, url, draft)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
