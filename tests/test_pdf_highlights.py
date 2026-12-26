"""Synthetic loopback storage tests and direct checks of the shared JS matcher."""
import json
import subprocess
import unittest
from unittest.mock import patch

from scripts import review_server as server

if __package__:
    from . import test_pr_server
else:
    import test_pr_server


class HighlightTests(unittest.TestCase):
    call = test_pr_server.ServerTests.call
    create = test_pr_server.ServerTests.create

    def setUp(self):
        test_pr_server.ServerTests.setUp(self)
        self.create()
        self.paths = {
            "/api/pdf/highlights": self.ws / "pdf_highlights.json",
            self.key + "/highlights": self.ws / "prs/pr-001/highlights.json",
        }
        self.mark = dict(id="hl_example", quote="Example at 12.4%", page=1, prefix="", suffix=".",
                         section="Example", pdf_fingerprint="sample", created_at="2025-01-01T00:00:00.123Z")

    def test_storage_and_preconditions(self):
        comments = self.call(self.key + "/comments")
        for route, path in self.paths.items():
            with self.subTest(route=route):
                empty = self.call(route)
                self.assertFalse(path.exists())
                self.assertEqual(empty, dict(ok=True, etag=self.headers["ETag"], highlights=[]))
                marks = [self.mark]
                self.call(route, dict(highlights=marks), 428)
                self.call(route, dict(highlights=marks, expected_etag="other"), 400,
                          **{"If-Match": empty["etag"]})
                saved = self.call(route, dict(highlights=marks), **{"If-Match": empty["etag"]})
                self.assertEqual(saved["etag"], self.headers["ETag"])
                self.assertNotEqual(saved["etag"], empty["etag"])
                self.assertEqual(saved["highlights"], marks)
                self.assertEqual(json.loads(path.read_bytes()), marks)
                stale = self.call(route, dict(highlights=[], expected_etag=empty["etag"]), 412)
                self.assertEqual(stale["highlights"], marks)
                self.assertEqual(stale["etag"], self.headers["ETag"])
                self.assertEqual(self.call(route), saved)
                moved = [dict(self.mark, page=3, created_at="2025-01-01T00:00:00+00:00")]
                del moved[0]["section"]
                updated = self.call(route, dict(highlights=moved, expected_etag=saved["etag"]))
                self.assertEqual(updated["highlights"], moved)
                with patch.object(server, "atomic_save", side_effect=OSError("Example")):
                    self.call(route, dict(highlights=[], expected_etag=updated["etag"]), 500)
                self.assertEqual(self.call(route), updated)
                self.call(route, dict(highlights=[], expected_etag=updated["etag"]))
                self.assertEqual(json.loads(path.read_bytes()), [])
        self.assertFalse((self.ws / "pdf_annotations.json").exists())
        self.assertEqual(self.call(self.key + "/comments"), comments)
        self.call("/api/prs/pr-999/highlights", status=404)

    def test_validation_and_local_request(self):
        for route, path in self.paths.items():
            tag = self.call(route)["etag"]
            for headers in (dict(Origin="null"), dict(Host="invalid"), {"Sec-Fetch-Site": "cross-site"}):
                self.call(route, dict(highlights=[], expected_etag=tag), 403, **headers)
            self.call(route, status=403, Host="invalid")
            self.call(route, [], 400)
            self.call(route, {}, 415, **{"Content-Type": "text/plain"})
            for change in (dict(id="broken"), dict(id="hl_../"), dict(quote="  "), dict(quote=0),
                           dict(quote="\x00"), dict(quote="a"*16385), dict(page=True), dict(page=0),
                           dict(page=1.5), dict(prefix="x"*61), dict(suffix=None), dict(section={}),
                           dict(pdf_fingerprint=""), dict(created_at="2025-02-31T00:00:00Z"),
                           dict(created_at="2025-01-01"), dict(rects=[])):
                with self.subTest(route=route, field=list(change)):
                    self.call(route, dict(highlights=[dict(self.mark, **change)], expected_etag=tag), 400)
            for items in (None, {}, [self.mark, self.mark], [{}], ["bad"]):
                self.call(route, dict(highlights=items, expected_etag=tag), 400)
            self.assertFalse(path.exists())

    def test_revision_guard_and_isolation(self):
        live, proposal = self.paths
        server.PDF_PATH = self.draft / "main.pdf"
        server.PDF_PATH.write_bytes(b"Example")
        token = server.highlight_revision(server.PDF_PATH, "live")
        saved = self.call(live, dict(highlights=[self.mark], expected_etag=self.call(live)["etag"]))
        self.assertEqual(self.call(proposal)["highlights"], [])
        server.PDF_PATH.write_bytes(b"Changed example")
        self.call(live, dict(highlights=[], expected_pdf=token, expected_etag=saved["etag"]), 409)
        self.assertEqual(self.call(live), saved)
        other = self.call(proposal, dict(highlights=[self.mark], expected_etag=self.call(proposal)["etag"]))
        self.call(self.key + "/update", dict(files={"one.md": "Another revision\n"}))
        self.call(proposal, dict(highlights=[], expected_rev=1, expected_etag=other["etag"]), 409)
        self.assertEqual(self.call(proposal), other)


class MatcherTests(unittest.TestCase):
    def run_js(self, test):
        subprocess.run(["node"], check=True, input=server.PDF_ANCHOR_CLIENT + r"""
const assert=require('node:assert/strict');
const {norm,index,reconcile}=pdfAnchors;
const documentOf=(...pages)=>index(pages.map(p=>({items:p.split('\n').map(str=>({str,hasEOL:true}))})));
const mark={id:'hl_1',page:2,quote:'Example phrase',prefix:'The previous example. ',suffix:' Next sentence.'};
const match=(doc,h=mark)=>reconcile(doc,[h],'new').active[0];
""" + test, text=True)

    def test_scan_barrier_and_concurrent_change(self):
        # Run the production controller with deferred page extraction and an
        # in-memory transport so an intentional 412 never reaches Chrome's console.
        subprocess.run(["node", "--input-type=module"], check=True, text=True,
                       input=server.PDF_HIGHLIGHT_CLIENT + r"""
import assert from 'node:assert/strict';
const element=()=>({append(){},addEventListener(){},replaceChildren(){},querySelectorAll(){return []},
  removeAttribute(){},setAttribute(){},classList:{remove(){},toggle(){}}});
globalThis.document={...element(),createElement:element,body:element(),getElementById:element,querySelector:()=>null};
globalThis.window=element();
globalThis.UI={set(){},attr(){},text(){}};
const messages=[], writes=[];
const controller=pdfHighlights({root:element(),api:'example',notify:(...args)=>messages.push(args)});
const h={page:1,id:'hl_old',quote:'Deleted passage',prefix:'',suffix:'',pdf_fingerprint:'old'};
const peer={...h,id:'hl_peer',quote:'Peer added this after the scan'};
let data={etag:'first',highlights:[h]};
globalThis.fetch=async (url,options)=>{
  if (!options) return {ok:true,json:async()=>data};
  const request=JSON.parse(options.body);
  writes.push(request);
  if (writes.length===1) {
    data={etag:'second',highlights:[h,peer]};
    return {status:412};
  }
  assert.equal(options.headers['If-Match'],'second');
  assert.equal(request.expected_rev,2);
  data={etag:'third',highlights:request.highlights};
  return {ok:true,json:async()=>data};
};
const page={getTextContent:async()=>({items:[{str:'Example text'}]})};
const failed={getTextContent:async()=>{throw Error('failed');}};
const guard={expected_rev:2};
const flush=()=>new Promise(resolve=>setImmediate(resolve));
await controller.load([page,failed],'new',guard,true);
await flush();
assert.equal(writes.length,0);
assert.equal(messages.pop()[0],'hl.loadError');
let release;
const pending={getTextContent:()=>new Promise(resolve=>release=resolve)};
const loading=controller.load([page,pending],'new',guard,true);
await flush();
assert.equal(writes.length,0);
controller.stop();
release({items:[]});
await loading;
await controller.load([page],'redline',null,true);
await controller.load([page],'snapshot',null,false);
await flush();
assert.equal(writes.length,0);
await controller.load([page],'new',guard,true);
await flush();
assert.equal(writes.length,2);
assert.deepEqual(data.highlights,[peer]);
assert.deepEqual(messages,[['hl.cleared',{removed:1,count:1}]]);
""")

    def test_normalization_and_index_map(self):
        self.run_js(r"""
assert.equal(norm(' ﬀ ﬁ ﬂ ﬃ ﬄ  “text” — ‘test’ '), 'ff fi fl ffi ffl "text" - \'test\'');
const doc=documentOf('An eﬃcient reim-\nplementation awaits.');
const h={...mark,quote:'efficient reimplementation'};
const {start,end}=reconcile(doc,[h],'new').matches.get(h.id);
assert.equal(doc.raw.slice(start,end),'eﬃcient reim-\nplementation');
assert.equal(match(documentOf('efficient reimplementation'),{...h,quote:'eﬃcient reim-\nplementation'}).page,1);
assert.equal(doc.pages[0].runs[1].start,doc.raw.indexOf('plementation'));
""")

    def test_reflow_and_deletions(self):
        self.run_js(r"""
assert.equal(match(documentOf('Other','The previous example. Example phrase Next sentence.')).page,2);
const moved=match(documentOf('Page','Other','Different. Example\nphrase Next sentence.'));
assert.equal(moved.page,3);
assert.equal(moved.pdf_fingerprint,'new');
assert.equal(moved.prefix,'Different. ');
assert.equal(match(documentOf('Some Example','phrase here')).page,1);
assert.equal(match(documentOf('reim-','plementation.'),{...mark,quote:'reimplementation'}).page,1);
assert.equal(match(documentOf('Example revised phrase')),undefined);
assert.equal(match(documentOf('Deleted')),undefined);
const folios=index(['Some Example','phrase here'].map((str,i)=>({items:[
  {str,hasEOL:true},{str:String(i+1),transform:[1,0,0,1,50,20]}]})));
const split=reconcile(folios,[mark],'new').matches.get(mark.id);
assert.equal(split.page,1);
assert.ok(split.end>folios.pages[1].start);
assert.equal(folios.pages[0].runs.at(-1).start,folios.pages[0].runs.at(-1).end);
assert.equal(match(documentOf('Example phrase Next sentence.','Another Example phrase.')).page,1);
assert.equal(match(documentOf('Example phrase.','Another Example phrase.')),undefined);
""")

    def test_short_words_and_duplicate_assignment(self):
        self.run_js(r"""
const h={...mark,quote:'only'};
const far=documentOf(...Array(9).fill('nothing'),'Use only examples.');
assert.equal(match(far,h),undefined);
assert.equal(match(documentOf('every Next sentence.'),{...h,quote:'very'}),undefined);
assert.equal(match(documentOf('Use only examples.','Changed only Next sentence.'),h).page,2);
assert.equal(match(documentOf('Old','A only B'),{...h,prefix:'A ',suffix:' B'}).page,2);
const doc=documentOf('First Example phrase Next sentence.','Second Example phrase Next sentence.');
const second={...mark,id:'hl_2',prefix:'Second ',page:1};
const first={...mark,prefix:'First '};
const result=reconcile(doc,[second,first],'new');
assert.equal(result.matches.get(first.id).page,1);
assert.equal(result.matches.get(second.id).page,2);
assert.equal(reconcile(documentOf('Second Example phrase Next sentence.'),[first,second],'new').active[0].id,second.id);
assert.equal(reconcile(documentOf('Second Example phrase Next sentence.'),[first,second],'new').active.length,1);
""")


if __name__ == "__main__":
    unittest.main()
