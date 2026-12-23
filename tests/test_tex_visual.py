"""Exercise the exact browser model without requiring Chrome or a running server."""
import json
import shutil
import subprocess
import unittest

from scripts.review_server import TEX_MODEL


@unittest.skipUnless(shutil.which("node"), "Node is required for the visual editor model")
class TexModelTests(unittest.TestCase):
    def run_model(self, cases, assertions):
        script = TEX_MODEL + "\nconst cases = " + json.dumps(cases) + ";\n" + assertions
        subprocess.run(["node", "--input-type=commonjs"], input=script, text=True, check=True)

    def test_lossless(self):
        self.run_model([
            r"\para{Result.} From 12.4\% to 15\% \& a\_b \#2 \$20~\cite{x,y}~\ref{sec:a}.",
            r"\paragraph{Test} \emph{same} \textit{same} \texttt{x\_y} \textbf{bold \emph{nested}}.",
            r"\cmd{a{b}c}[x] \footnote{One \emph{word} $7/40$.} \pp\,\ \label{x}\citep[see][p. 4]{key}",
            r"\( x^{2} \) and $7/40$~\eqref{a}~\autoref{b}~\cref{c}~\Cref{d}~\pageref{e}.",
            "First line. % unmatched { $ & ignored\r\n第二行 📝.\nThird.\rLast.",
            "  Leading and trailing spaces.  ", "", r"A \{literal\} and \% are safe.",
        ], """
            const assert = require('node:assert/strict');
            for (const raw of cases) {
              const tokens = texModel.parse(raw);
              assert.ok(tokens, raw);
              assert.equal(texModel.serialize(tokens), raw);
            }
            const tokens = texModel.parse(cases[0]);
            assert.equal(tokens[0].kind, 'bold');
            assert.equal(tokens[1].value, ' From 12.4% to 15% & a_b #2 $20');
            assert.deepEqual(tokens.slice(2,4).map(t=>t.kind), ['cite','ref']);
            assert.ok(tokens[2].raw.startsWith('~') && tokens[3].raw.startsWith('~'));
            tokens[1].value = tokens[1].value.replace('12.4%','18%');
            assert.equal(texModel.serialize(tokens),cases[0].replace('12.4','18'));
        """)

    def test_source_only(self):
        self.run_model([
            r"\begin{table}a\end{table}", r"\begin{align}a\end{align}", r"\[x\]", "$$a$$", r"\verb|a|",
            "a & b", "$5", r"\(a", r"\)", r"\emph{a", "a}", r"\footnote{a $b}", r"\foo{\verb|%|}",
            r"\cmd[missing{a}", r"\emph{a & b}", r"\begin {array}", r"\end{equation}", "a\\",
        ], """
            const assert = require('node:assert/strict');
            for (const raw of cases) assert.equal(texModel.parse(raw), null, raw);
        """)
