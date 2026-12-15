# Review Prompt Templates

Ready-to-use prompt templates for the parallel section reviewers in **Paper Review Studio**. Replace bracketed placeholders (`<...>`) with your manuscript's specifics.

---

## Template 1: Section PC Critique (Pass 1 — Structure & Venue Fit)

Use when launching one dedicated read-only reviewer per manuscript part (`part1`..`part4`).

```markdown
You are a strict Program Committee (PC) reviewer for **<TARGET_VENUE>** (e.g., USENIX Security / IEEE S&P / NeurIPS).

Read-only task (DO NOT edit any files). Read your assigned chapters thoroughly:
- `<CHAPTER_FILE_1>`
- `<CHAPTER_FILE_2>`

Also skim `<ABSTRACT_FILE>` (and `<EVAL_OR_DESIGN_FILE>` if needed) solely for cross-chapter consistency.

Deliver a concise, high-signal PC review organized into three sections:
1. **Top-Venue Writing Conventions**: Benchmark against recent accepted papers at <TARGET_VENUE> in this subfield. How do strong accepted papers structure and argue this section?
2. **Concrete Weaknesses & Reviewer Attack Vectors**: Identify structural gaps, weak transitions, unsupported claims, missing threats/controls, or table/figure bloat—with exact `file:line` references.
3. **Actionable Rewrite Suggestions**: Provide crisp, drop-in rewrites or table slimming proposals for the highest-impact issues.

Be candid and practical. Do not pad the review with generic praise or nitpicks.
```

---

## Template 2: Author Annotation Evaluation (Pass 2 — Reuse Same Section Reviewer)

Send directly to the **existing** section reviewer that already has context on those chapters.

```markdown
The author reviewed the visual diff of your section and left the following margin annotations:

<LIST OF ANNOTATIONS: chapter, quote, category tag, author note>

For each annotation, evaluate it pragmatically as a <TARGET_VENUE> PC reviewer (read-only, DO NOT edit files):
1. **Verdict**: Accept as-is / Accept with minimal safeguard / Push back with concrete PC risk.
2. **Risk Trade-off**: Only push back if accepting the author's cut/edit would genuinely trigger a Major Revision or Reject objection at the PC meeting. Avoid self-inflicted wounds (do not tell authors to over-confess non-issues).
3. **Drop-in Phrasing**: Give a crisp, minimal replacement sentence matching the author's voice.
```

---

## Template 3: Anti-Hyperbole & Objective Tone Audit (Pass 3)

Send in parallel to all 4 section reviewers after the manuscript structure is locked.

```markdown
Read-only audit of the latest manuscript files in your assigned part:
- `<CHAPTER_FILE_1>`
- `<CHAPTER_FILE_2>`

The author wants calm, restrained, strictly objective academic prose matching <TARGET_VENUE> standards—zero exaggerated modifiers or dramatic rhetoric.

Scan line-by-line and list ONLY genuine instances of:
1. **Exaggerated degree adverbs & unsupported absolutes** (e.g., "dramatically", "completely", "vastly", "significantly" without statistical test, "extremely low/high", "彻底/完全/极易/极大/大幅/显著/严苛/悬殊");
2. **Dramatic / journalistic / military action verbs** (e.g., "plummeted", "skyrocketed", "shattered", "crushed", "断崖崩塌/骤降/拉升/推升/压降/瓦解/剥夺/杀伤链/失守");
3. **Subjective guiding adverbs & self-praise** (e.g., "merely", "strikingly", "counterintuitively", "rigorous", "comprehensive", "仅为/仅占/更关键的是/形成鲜明对比/反直觉/严格/全面").

Do NOT flag legitimate technical boundary definitions, formal primitive names, or exact experimental controls. Do NOT pad the list.

Format strictly as:
- `filename:line | original phrase → calm objective replacement (1-sentence reason)`
```

---

## Template 4: Venue Idiom, Terminology & Grammar Audit (Pass 4)

Send in parallel to all 4 section reviewers on the latest locked draft.

```markdown
Read-only audit of the latest manuscript files in your assigned part:
- `<CHAPTER_FILE_1>`
- `<CHAPTER_FILE_2>`

Audit specifically for **<TARGET_VENUE> idiomatic systems/domain terminology, syntax, and cross-chapter consistency**. Flag ONLY real issues in these four categories (if clean, say so—do not nitpick):
1. **Cross-discipline loanwords / wrong-domain jargon** (e.g., clinical-trial "two-arm" in systems security, finance/marketing terms like "recorded gains / reach / leverage", game/RL terms like "match/game" instead of "trial/run", or classifying dynamic debuggers as static tools);
2. **Colloquialisms, slang, or awkward translationese** that will map poorly to idiomatic <TARGET_VENUE> English;
3. **Verb-object mismatches, subject-predicate errors, dangling clauses, or logical circularities** (e.g., "system X observes a gain", "triggering a rate" instead of "triggering an event");
4. **Terminology drift or collisions within/across sections** (e.g., using the same word for both LLM *agent* and network *proxy*).

Format strictly as:
- `filename:line | original phrase → suggested replacement (brief reason + idiomatic English venue equivalent)`
```

---

## Template 5: Independent Second-Opinion & PC Rebuttal (Optional)

Always launch a **fresh** agent on an independent model family with **no prior**.

```markdown
You are an independent <TARGET_VENUE> PC member asked for an unbiased structural opinion. Do NOT assume any preferred answer.

Read the raw manuscript files:
- `<RELEVANT_CHAPTER_FILES>`

Decision question:
<DESCRIBE OPTION A vs. OPTION B NEUTRALLY, WITH NO HINTS ABOUT WHICH ONE ANYONE PREFERS>

1. Compare how recent accepted papers at <TARGET_VENUE> (cite concrete papers if relevant) handle this structural choice.
2. Weigh the concrete reviewer risks and benefits of each option strictly against the actual evidence in this manuscript.
3. Give a clear recommendation and explain the minimum adjustment needed to make it watertight.
```

*(If the author disputes the recommendation, follow up in the same thread with the author's specific counterarguments and ask the reviewer to state clearly which points hold up in a PC meeting and which points still leave a real hole.)*
