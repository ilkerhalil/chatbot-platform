# Turkish retrieval benchmark

The question this answers is not "is retrieval good" but **"is the change I just made larger than
the noise on 40 queries"** — which is the question most "we improved RAG by 12%" claims skip.

```
python bench/fetch_corpus.py      # one-off: 71 documents from tr.wikipedia (needs network)
python bench/run.py --verify      # check every label against the corpus
python bench/run.py               # configs + paired bootstrap CI
python bench/run.py --sweep       # recall vs refusal as the relevance floor moves
```

## Corpus

71 Turkish Wikipedia article **intros**, 20 seeds × 5 results. Intros because they are 500–1500
characters, self-contained, one topic each — the unit a retrieval benchmark wants. Seeded search
deliberately puts near-duplicates side by side (`Enflasyon`, `Enflasyon (kozmoloji)`,
`Türkiye'de enflasyon`; five `Kriptografi` variants), so a query has to discriminate instead of
picking the only plausible document.

Licence: the text is CC BY-SA, fetched from the Wikipedia API. It is a benchmark fixture, not part
of the platform.

## Gold set (40 queries)

Rules, because a retrieval benchmark is only as good as its labels:

1. A query is written **by looking at** the gold document, never copied from it.
2. `answer` must occur in the gold document; `--verify` asserts it. A label the corpus cannot
   support fails loudly instead of quietly inflating recall. **First run: 39/40 — `q32` claimed a
   phrase that lived in a different article. That is the check earning its place.**
3. Types are labelled: `paraphrase` (15), `ambiguous` (15), `typo` (2), `ascii` (3),
   `out_of_scope` (5).

`ascii` means typed without Turkish characters (`is hukuku calisma kosullari`) — not an edge case in
a Turkish institution, the default state of many keyboards and most muscle memory.

## Metrics

Document-level, because that is what a citation points at: chunks are ranked, then collapsed to
distinct doc ids. `R@1`, `R@5`, `MRR@10`, and `refusal` = share of out-of-scope queries that
retrieve nothing above the relevance floor — the same floor the assistant uses to decide to abstain.

## Result — first run (71 docs, 35 in-scope, 5 out-of-scope)

```
config            R@1    R@5    MRR  refusal
bm25             0.71   0.91   0.80     0.00
hybrid           0.71   0.91   0.81     0.00
hybrid+hash      0.77   0.91   0.83     0.00
bm25+stem        0.77   0.94   0.85     0.00
bm25+ngram       0.86   1.00   0.91     0.00

paired bootstrap vs bm25 (95% CI)
hybrid          ΔR@5 +0.00 [+0.00,+0.00]   ΔMRR +0.00   noise
hybrid+hash     ΔR@5 +0.00 [+0.00,+0.00]   ΔMRR +0.03   noise
bm25+stem       ΔR@5 +0.03 [+0.00,+0.09]   ΔMRR +0.04   noise
bm25+ngram      ΔR@5 +0.09 [+0.00,+0.20]   ΔMRR +0.11 [+0.04,+0.18]   signal (MRR only)
```

**Only one difference survives the confidence interval.** Character 4-grams (typo and diacritic
tolerance) move MRR by +0.11 with a CI that excludes zero — and they are the only config that
retrieves the typo queries at all (R@5 0.00 → 1.00 for that pair). Stemming, the obvious first
idea, is noise. The hashing "hybrid" is noise. That is the honest reading of 35 queries.

## Findings — three defects the demo corpus could not show

**F1. Out-of-scope queries retrieve confidently. `refusal = 0.00` at the shipped floor of 0.18.**

```
q36  şirket aracı kullanım politikası   top=0.707  → Hugging Face
q37  yıllık izin kaç gün                top=0.647  → Geri Dönüş Kanunu
q40  kan grubu uyumu nasıl belirlenir   top=0.707  → Türkiye'de iklim değişikliği
```

On the 4-document demo any retrieval was the answer, so 0.18 looked fine. On 71 documents a single
shared rare word saturates the BM25 transform (`lex/(lex+2.5)` → 1.0) and the hybrid term adds the
rest.

**F2. No threshold fixes F1 — the score is the problem.**

```
min_score    R@1    R@5  refusal
     0.18   0.71   0.91     0.00
     0.60   0.71   0.91     0.00     ← the floor does nothing at all
     0.70   0.71   0.86     0.60
     0.80   0.60   0.69     1.00     ← refusal costs 22pp of recall
```

The two populations overlap: moving the cut-off trades abstention failures for recall failures one
for one. A coverage term (how many *distinct* query terms matched, IDF-weighted) is the missing
signal, not a better constant.

**F3. Typo queries score 0.000, and ASCII typing loses the document.**

`enflasyonn` finds nothing — the word tokenizer has no fallback — and `is hukuku` cannot match
`iş hukuku`, because `fold()` maps `I→ı` but leaves an ASCII `i` as `i`, so the stem is lost and
ranking falls to the generic `Hukuk alanlarının listesi`.

## Threats to validity — read before quoting the numbers

- **n = 35.** The 95% CI on R@5 spans roughly ±0.15. Treat any difference below ~8pp as unmeasured,
  not as "no effect" — 35 queries cannot see a 3pp improvement.
- **One corpus, one domain.** Wikipedia intros are cleaner than the PDFs and wiki pages a real
  deployment ingests; no tables, no headers, no OCR noise.
- **Labels are mine.** They were written from the documents rather than from a user's real question,
  and machine-verified only in the weak sense that the answer phrase exists. A sample should be
  reviewed by a human who did not write them.
- **Document-level recall flatters chunking.** A chunk-level metric would expose chunk-boundary
  losses that this cannot see.

## Extending it

Add a query with the same three rules, run `--verify`, then `run.py`. A new configuration is one
entry in `CONFIGS`; the tokenizer is the only thing that varies, because that is what the platform
actually lets you change.
