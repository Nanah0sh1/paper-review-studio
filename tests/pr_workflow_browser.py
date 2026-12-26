"""Run with uv run --with playwright tests/pr_workflow_browser.py --port 18798.

Requires Google Chrome, Node, pdflatex, pdfinfo and latexdiff. Exercises the
real CLI, server and compiler against disposable, synthetic inputs only.
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

from pdf_panning_browser import gesture

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TEXT = "\\section{Examples}\nFirst value $x=1$.\n\nLast paragraph.\n"
UPDATED = TEXT.replace("First value $x=1$", "New value $x=2$")
SUMMARY = "# Small changes\n- **Check** this \x60value\x60\n- <img src=x onerror=alert(1)>\n\x60\x60\x60\n<code>\n\x60\x60\x60"


@contextmanager
def fixture(port, pages=2, padding=""):
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="pr-browser-") as tmp:
        ws = Path(tmp).resolve()
        draft = ws / "draft"
        draft.mkdir()
        (draft / "main.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\n\\input{sample}\n"
            + "".join(f"\\newpage\nPage {i}.\n" for i in range(2, pages+1))
            + "\\end{document}\n")
        (draft / "sample.tex").write_text(padding + TEXT + padding)
        (draft / "first.md").write_text("# Example\n\nHere is $x=1$.\n")
        (draft / "refs.bib").write_text("% old\n")
        (draft / "other.md").write_text("Before\n")
        (ws / "review_config.json").write_text(json.dumps(dict(
            title="Example", chapters=[dict(id="first", title="First", file="first.md")],
            source_dir="draft", paper_dir="draft", page_limit=1)))
        subprocess.run(["pdflatex", "-halt-on-error", "-no-shell-escape", "main.tex"],
                       cwd=draft, check=True, stdout=subprocess.PIPE)
        subprocess.run([sys.executable, "-B", SCRIPTS / "latex_diff.py", "snapshot", "--workspace", "."],
                       cwd=ws, check=True, stdout=subprocess.PIPE)
        cli = [sys.executable, "-B", SCRIPTS / "submit_pr.py", "--workspace", ".", "--stdin-json", "--json"]
        payload = dict(title="Review formulas", author="Writer", summary=SUMMARY, session="session-1",
                       files={"sample.tex": padding + UPDATED + padding, "first.md": "# Example\n\nCheck $x=2$.\n",
                              "refs.bib": "% revised\n"})
        result = subprocess.run(cli, cwd=ws, input=json.dumps(payload), text=True, check=True, capture_output=True)
        assert json.loads(result.stdout)["pr"]["id"] == "pr-001"
        args = [sys.executable, "-B", SCRIPTS / "review_server.py", "--workspace", ".", "--port", str(port)]
        with subprocess.Popen(args, cwd=ws, stdout=subprocess.PIPE, text=True) as proc:
            try:
                url = proc.stdout.readline().split()[-1].rstrip("/")
                assert url.startswith("http://127.0.0.1:")
                yield url, draft
            finally:
                proc.terminate()
                proc.wait(timeout=10)


def check_scripts(url):
    total = 0
    for route in ("/", "/en", "/pdf", "/prs", "/prs/pr-001"):
        with urlopen(url + route) as response:
            html = response.read().decode()
        scripts = re.findall(r"<script([^>]*)>(.*?)</script>", html, re.S)
        assert scripts, route
        for attrs, js in scripts:
            src = re.search(r'src="([^"]+)"', attrs)
            if src:
                assert src[1].startswith("/assets/")
                with urlopen(url + src[1]) as response:
                    js = response.read().decode()
            kind = "module" if 'type="module"' in attrs else "commonjs"
            subprocess.run(["node", "--check", "--input-type=" + kind], text=True, input=js, check=True)
            total += 1
    for worker in ("edit-worker", "pr-worker"):
        with urlopen(url + "/assets/" + worker + ".js") as response:
            subprocess.run(["node", "--check"], input=response.read(), check=True)
    print(f"Node checked {total} scripts across all five pages and two workers", flush=True)


def bounds(page, mobile):
    result = page.evaluate("""() => {
      const bar=document.querySelector('header.topbar');
      return [document.documentElement.scrollWidth-innerWidth,bar.scrollWidth-bar.clientWidth,bar.offsetHeight];
    }""")
    assert result[:2] == [0, 0] and (not mobile or result[2] == 52), (page.url, result)


def check_pdf_download(page, mode, lang, mobile):
    bar = page.locator("#build-result .tools")
    inline = bar.locator('a[target="_blank"]')
    download = bar.locator("a[download]")
    expect(inline).to_have_text("PDF ↗")
    expect(download).to_have_text("下载 PDF" if lang == "zh" else "Download PDF")
    expect(download).to_have_attribute("href", inline.get_attribute("href") + "&download=1")
    bounds(page, mobile)
    assert bar.evaluate("""bar => {
      const [open, save] = [...bar.querySelectorAll('a')].map(a => a.getBoundingClientRect());
      return open.right <= save.left && Math.abs(open.top + open.height/2 - save.top - save.height/2) < 1
        && [bar, ...bar.querySelectorAll('div, a, button, #page')].every(el => el.scrollWidth <= el.clientWidth);
    }"""), (mode, lang, mobile)
    with page.expect_download() as event:
        if mobile:
            download.tap()
        else:
            download.click()
    saved = event.value
    assert saved.suggested_filename == f"Example_pr-001_rev1_{mode}.pdf", saved.suggested_filename
    assert saved.path().read_bytes().startswith(b"%PDF-")


def verify(page, url, draft, mobile, scheme):
    loc = page.locator

    def action(key):
        loc(f'[data-do="{key}"]').first.click()

    def api(path, data):
        response = page.request.post(url + "/api/prs" + path, data=data)
        assert response.ok, response.text()
        return response.json()

    def visit(route, count):
        page.goto(url + route)
        expect(loc("html")).to_have_attribute("data-tone-mode", scheme)
        expect(loc(".studio-switch a")).to_have_count(4)
        expect(loc(".pr-count")).to_have_text(str(count) if count else "")
        if route == "/pdf":
            loc(".pdf-page-stage[data-rendered] canvas").first.wait_for()
        elif route in ("/", "/en"):
            loc("#content-well .katex:visible").first.wait_for()
        if mobile and route in ("/", "/en", "/pdf"):
            loc(".mobile-nav").tap()
            expect(loc('.studio-switch a[href="/prs"]')).to_be_visible()
            loc(".nav-close").tap()
        bounds(page, mobile)

    for route in ("/", "/en", "/pdf"):
        visit(route, 1)
    visit("/prs", 1)
    loc("#theme").click()
    expect(loc("html")).to_have_attribute("data-tone-mode", "dark" if scheme == "light" else "light")
    loc("#theme").click()
    for word in ("writer", "sample.tex", "Formulas", "absent"):
        loc("#search").fill(word)
        expect(loc("#rows article")).to_have_count(0 if word == "absent" else 1)
    loc("#search").fill("")
    for key in ("merged", "closed", "all", "active"):
        loc(f'[data-filter="{key}"]').click()
        expect(loc("#rows article")).to_have_count(int(key in ("all", "active")))
    loc('#rows a[href="/prs/pr-001"]').click()
    expect(loc(".summary li")).to_have_count(2)
    expect(loc(".summary img")).to_have_count(0)
    expect(loc(".summary strong")).to_have_text("Check")
    expect(loc(".summary pre")).to_contain_text("<code>")
    expect(loc("#file-1 .line.add")).to_have_count(1)
    loc("#file-2 .prose .katex").first.wait_for()
    expect(loc('[data-do=inline]')).to_have_attribute("aria-pressed", str(mobile).lower())
    bounds(page, mobile)
    if mobile:
        loc("#drawer").tap()
        loc('.file-link[data-index="2"]').tap()
        expect(loc(".tree")).not_to_be_visible()
    action("collapse")
    expect(loc(".card-body").first).not_to_be_visible()
    action("expand")
    page.keyboard.press("]")
    expect(loc(".current")).to_have_count(1)
    page.keyboard.press("[")
    action("inline")
    loc("#file-2 .block").filter(has_text="New value").locator("button").first.click()
    loc("#body").fill("Review the equation")
    action("save")
    expect(loc("#file-2 .thread")).to_contain_text("Review the equation")
    action("edit")
    loc("#body").fill("Check the equation")
    action("save")
    expect(loc(".thread")).to_contain_text("Check the equation")
    for expected in ("resolve", "reopen", "resolve"):
        expect(loc(f'[data-do="resolve"] [data-i18n="pr.{expected}"]')).to_be_visible()
        action("resolve")
    expect(loc(".thread")).to_have_class(re.compile("resolved"))
    action("source")
    loc("#file-2 .line.add ins").first.wait_for()
    loc("#file-2 .line.add button").first.click()
    loc("#body").fill("Please clarify")
    # An independent reviewer writes between the first read and our save.
    other = page.request.get(url + "/api/prs/pr-001/comments").json()
    extra = dict(file="first.md", side="right", line=1, body="Parallel comment")
    api("/pr-001/comments", dict(expected_etag=other["etag"], comments=other["comments"] + [extra]))
    with page.expect_response(lambda r: r.url.endswith("/comments")) as stale:
        action("save")
    assert stale.value.status == 412
    expect(loc('.composer [data-i18n="pr.staleNotes"]')).to_be_visible()
    expect(loc("#body")).to_have_value("Please clarify")
    expect(loc("#file-0 .thread")).to_contain_text("Parallel comment")
    action("save")
    expect(loc("#file-2 .thread")).to_have_count(2)
    page.once("dialog", lambda d: d.accept())
    loc('#file-0 [data-do="delete"]').click()
    expect(loc("#file-0 .thread")).to_have_count(0)
    bounds(page, mobile)
    action("changes")
    loc("#note").fill("Revise this section")
    action("send")
    expect(loc("[data-do=copy]")).to_be_enabled()
    value = loc("#feedback").input_value()
    assert all(s in value for s in ("Please clarify", "Revise this section", "submit_pr.py --pr pr-001"))
    assert "Check the equation" not in value
    action("copy")
    expect(loc("[data-do=copy]")).to_have_attribute("data-i18n", "pr.copied")
    assert page.evaluate("navigator.clipboard.readText()") == value
    action("dismiss")
    expect(loc(".changes_requested")).to_be_visible()
    expect(loc(".pr-count")).to_have_text("1")
    original = (draft / "main.pdf").read_bytes()
    builds = []
    page.on("request", lambda r: builds.append(r.post_data_json) if r.method == "POST" and r.url.endswith("/preview") else None)
    for mode in ("redline", "preview"):
        action(mode)
        try:
            loc("#sheets canvas[data-rendered]").first.wait_for(timeout=30000)
        except Exception:
            print(loc("#review").inner_text(), flush=True)
            raise
        assert loc("#sheets canvas").first.evaluate("c=>c.width >= c.clientWidth*1.95")
        check_pdf_download(page, mode, "en", mobile)
        expect(loc("#telemetry")).to_contain_text("Original 2 pages" if mode == "redline" else "2p → 2p (Δ0)")
        if mode == "preview":
            expect(loc("#telemetry .bad")).to_contain_text("Limit 1p")
            expect(loc("#telemetry")).to_contain_text("Undefined refs/cites")
            loc("#build-result summary").click()
            expect(loc("#build-result pre")).to_contain_text("Output written on")
        action("column")
        page.wait_for_function("document.querySelector('#sheets').scrollWidth>innerWidth")
        bounds(page, mobile)
        if mobile:
            session = page.context.new_cdp_session(page)
            loc("#sheets").evaluate("el=>window.scrollBy(0,el.getBoundingClientRect().top-150)")
            gesture(session, (310, 340, -180, 0))
            page.wait_for_function("document.querySelector('#sheets').scrollLeft>80")
            gesture(session, (130, 340, -70, 0), (240, 340, 70, 0))
            page.wait_for_function("visualViewport.scale>1")
            # Let Chrome finish applying the pinch before resetting the viewport.
            page.evaluate("() => new Promise(done => requestAnimationFrame(()=>requestAnimationFrame(done)))")
            session.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})
            page.wait_for_function("visualViewport.scale===1")
            session.detach()
        action("fit")
        loc(".sheet").last.scroll_into_view_if_needed()
        loc(".sheet").last.locator("canvas[data-rendered]").wait_for()
        bounds(page, mobile)
    assert [r["mode"] for r in builds] == ["redline", "preview"]
    assert all(not r["force"] for r in builds)
    assert (draft / "main.pdf").read_bytes() == original
    assert (draft / "sample.tex").read_text() == TEXT
    page.reload()
    expect(loc("[data-do=preview]")).to_have_attribute("aria-pressed", "true")
    expect(loc("#telemetry")).to_contain_text("Cached")
    loc("#sheets canvas[data-rendered]").first.wait_for()
    assert len(builds) == 2
    check_pdf_download(page, "preview", "en", mobile)
    # An explicit rebuild still bypasses a valid cache.
    with page.expect_response(lambda r: r.url.endswith("/preview")) as rebuilt:
        action("build")
    assert not rebuilt.value.json()["cached"] and builds[-1]["force"]
    expect(loc("[data-do=build]")).to_be_enabled()
    loc("#sheets canvas[data-rendered]").first.wait_for()
    action("merge")
    expect(loc("dialog")).to_contain_text("Fast-Forward")
    action("confirm")
    expect(loc("#decision")).to_contain_text("Merged", timeout=30000)
    expect(loc(".pr-count")).to_have_text("")
    expect(loc("#decision a")).to_have_count(2)
    assert (draft / "main.pdf").read_bytes() != original
    assert (draft / "sample.tex").read_text() == UPDATED
    assert (draft.parent / "en_versions/en-v1/main.pdf").read_bytes() == (draft / "main.pdf").read_bytes()
    expect(loc("#file-2 input")).to_be_disabled()
    expect(loc(".file-edit,.edit-trigger,.resolve-edit")).to_have_count(0)
    action("redline")
    expect(loc("[data-do=build]")).to_be_disabled()
    action("files")
    assert len(builds) == 3
    expect(loc("[data-do=source]")).to_have_attribute("aria-pressed", "true")
    action("rendered")
    expect(loc("#file-2 .prose ins").first).to_be_visible()
    action("source")
    loc("#file-2 .line.add").first.wait_for()
    bounds(page, mobile)

    second = api("", dict(title="Partial", files={"other.md": "Change", "new.md": "Added"}))
    visit(second["url"], 1)
    action("merge")
    (draft / "other.md").write_text("External")
    with page.expect_response(lambda r: r.url.endswith("/merge")) as conflict:
        action("confirm")
    assert conflict.value.status == 409
    expect(loc("#alert")).to_contain_text("other.md")
    expect(loc('#file-1 .bad [data-i18n="pr.conflict"]')).to_be_visible()
    expect(loc("#file-1 input")).not_to_be_checked()
    expect(loc("#file-0 input")).to_be_checked()
    loc("#file-1 input").check()
    action("preview")
    expect(loc("[data-do=build]")).to_be_disabled()
    action("files")
    action("merge")
    expect(loc("[data-do=confirm]")).to_be_disabled()
    action("dismiss")
    loc("#file-1 input").uncheck()
    loc("#file-0 input").uncheck()
    action("redline")
    expect(loc("[data-do=build]")).to_be_disabled()
    action("files")
    loc("#file-0 input").check()
    assert len(builds) == 3
    action("merge")
    expect(loc('dialog [data-i18n="pr.selected"]')).to_contain_text("1 / 2")
    loc("#new-version").check()
    loc("#label").fill("Selected changes")
    action("confirm")
    expect(loc("#decision")).to_contain_text("Skipped · other.md", timeout=30000)
    assert (draft / "other.md").read_text() == "External"
    assert (draft / "new.md").read_text() == "Added"
    assert (draft.parent / "en_versions/en-v2/main.pdf").exists()

    third = api("", dict(title="Broken", files={"sample.tex": "\\BrokenCommand\n"}))
    visit(third["url"], 1)
    action("close")
    expect(loc(".pr-count")).to_have_text("")
    expect(loc(".file-edit,.edit-trigger,.resolve-edit")).to_have_count(0)
    action("preview")
    expect(loc("[data-do=build]")).to_be_disabled()
    action("files")
    assert len(builds) == 3
    action("reopen")
    expect(loc(".pr-count")).to_have_text("1")
    before = (draft / "main.pdf").read_bytes()
    action("merge")
    with page.expect_response(lambda r: r.url.endswith("/merge")) as response:
        action("confirm")
    assert response.value.status == 422
    expect(loc('#alert [data-i18n="pr.rollback"]')).to_be_visible()
    loc("#alert summary").click()
    expect(loc("#alert pre")).to_contain_text("Undefined control sequence")
    bounds(page, mobile)
    assert (draft / "sample.tex").read_text() == UPDATED
    assert (draft / "main.pdf").read_bytes() == before
    visit("/prs", 1)
    loc('[data-filter="merged"]').click()
    expect(loc("#rows article")).to_have_count(2)
    for route in ("/", "/en", "/pdf"):
        visit(route, 1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for width, height in [(390, 844), (1440, 900)]:
            for scheme in ("light", "dark"):
                with fixture(args.port) as (url, draft):
                    if width == 390 and scheme == "light":
                        check_scripts(url)
                    errors = []
                    mobile = width == 390
                    page = browser.new_page(locale="en-US", viewport=dict(width=width, height=height), is_mobile=mobile,
                                            has_touch=mobile, color_scheme=scheme, device_scale_factor=2,
                                            permissions=["clipboard-read", "clipboard-write"])
                    page.on("pageerror", lambda err: errors.append(str(err)))
                    page.on("console", lambda msg: errors.append((msg.text, msg.location)) if msg.type == "error" else None)
                    page.on("request", lambda req: errors.append(req.url) if not req.url.startswith((url+"/", "blob:", "data:")) else None)
                    page.set_default_timeout(8000)
                    try:
                        verify(page, url, draft, mobile, scheme)
                    finally:
                        if errors:
                            print(errors, flush=True)
                        page.close()
                    assert not errors, errors
                    print(f"Passed {width}x{height} DPR 2 {scheme}", flush=True)
        browser.close()


if __name__ == "__main__":
    main()
