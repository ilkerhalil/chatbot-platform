"""Turkish retrieval benchmark: measure, don't assume.

Four configurations on the *same* engine and the same corpus, differing only in tokenization and
scoring. The point is not to crown a winner; it is to find out whether the difference is larger
than the noise on 40 queries — which is the question every "we improved retrieval by 12%" claim
skips.

    python bench/run.py --verify      # check the labels against the corpus first
    python bench/run.py               # run the configs, report recall/MRR + bootstrap CI

Metrics are document-level: chunks are ranked, then collapsed to distinct doc ids, because that is
what a citation points at. `refusal` is the share of out-of-scope queries that retrieve nothing
above the relevance floor — the same floor the assistant uses to decide to abstain.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from chatbot_platform.knowledge import store as store_mod  # noqa: E402
from chatbot_platform.knowledge.embeddings import HashingEmbedder  # noqa: E402
from chatbot_platform.knowledge.store import ChunkStore  # noqa: E402
from chatbot_platform.knowledge.text import char_ngrams, tokenize  # noqa: E402
from chatbot_platform.models import Document, Principal  # noqa: E402

MIN_SCORE = 0.18
K = 10
PRINCIPAL = Principal(user_id="bench", tenant="bench", roles=("admin",), groups=(), clearance="restricted")

_SUFFIXES = (
    "larında", "lerinde", "larından", "lerinden", "ndaki", "ndeki",
    "ları", "leri", "lar", "ler", "nın", "nin", "nun", "nün", "ndan", "nden",
    "ında", "inde", "ında", "da", "de", "ta", "te", "dan", "den", "tan", "ten",
    "dır", "dir", "dur", "dür", "mış", "miş", "muş", "müş", "acak", "ecek",
    "sı", "si", "su", "sü", "ın", "in", "un", "ün", "ı", "i", "u", "ü",
    "la", "le", "ki", "ya", "ye", "yi", "yı",
)


def stem_token(token: str) -> str:
    """Crude Turkish stemmer: strip one or two known suffixes, keep a 4-char stem.

    Deliberately naive. A real stemming library (Zemberek) is a 200 MB JVM dependency, and the
    point of the ablation is to find out whether stemming is worth that at all.
    """
    for _ in range(2):
        for suffix in _SUFFIXES:
            if token.endswith(suffix) and len(token) - len(suffix) >= 4:
                token = token[: -len(suffix)]
                break
        else:
            break
    return token


def tokenize_stem(text: str) -> list[str]:
    return [stem_token(t) for t in tokenize(text)]


def tokenize_ngram(text: str) -> list[str]:
    """Word tokens plus character 4-grams: a cheap typo/diacritic tolerance."""
    out: list[str] = []
    for token in tokenize(text):
        out.append(token)
        out.extend(char_ngrams(token, 4))
    return out


@dataclass
class Config:
    name: str
    vector_weight: float
    tokenizer: object
    use_embedder: bool = False


CONFIGS = [
    Config("bm25", 0.0, tokenize),
    Config("hybrid", 0.5, tokenize),
    Config("hybrid+hash", 0.5, tokenize, use_embedder=True),
    Config("bm25+stem", 0.0, tokenize_stem),
    Config("bm25+ngram", 0.0, tokenize_ngram),
]


def load_corpus() -> list[dict]:
    path = ROOT / "bench" / "corpus.json"
    if not path.is_file():
        raise SystemExit("bench/corpus.json missing — run bench/fetch_corpus.py first")
    return json.loads(path.read_text(encoding="utf-8"))


def load_gold() -> list[dict]:
    import yaml

    data = yaml.safe_load((ROOT / "bench" / "gold.yaml").read_text(encoding="utf-8"))
    return data["queries"]


def chunk_text(text: str, size: int = 900) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n{1,}", text) if p.strip()]
    chunks, current = [], ""
    for paragraph in paragraphs:
        if len(current) + len(paragraph) + 1 > size and current:
            chunks.append(current.strip())
            current = paragraph
        else:
            current = f"{current}\n{paragraph}".strip()
    if current:
        chunks.append(current.strip())
    return chunks or [text]


def build_store(config: Config, corpus: list[dict], db_path: Path) -> ChunkStore:
    store_mod.tokenize = config.tokenizer          # the only thing that differs between configs
    store = ChunkStore(db_path, vector_weight=config.vector_weight)
    embedder = HashingEmbedder() if config.use_embedder else None
    for item in corpus:
        chunks = chunk_text(item["text"])
        vectors = embedder.embed(chunks) if embedder else [() for _ in chunks]
        store.upsert_document(
            Document(
                doc_id=item["id"],
                source_uri=f"wikipedia://{item['id']}",
                text=item["text"],
                title=item["title"],
                data_class="public",
                source="wikipedia",
            ),
            chunks,
            vectors,
        )
    return store


def rank(store: ChunkStore, config: Config, query: str, embedder=None,
         min_score: float = MIN_SCORE) -> list[str]:
    embedding = embedder.embed_one(query) if embedder else None
    hits = store.search(query, PRINCIPAL, embedding=embedding, k=K, min_score=min_score)
    order: list[str] = []
    for chunk in hits:
        if chunk.doc_id not in order:
            order.append(chunk.doc_id)
    return order


def evaluate(config: Config, corpus: list[dict], gold: list[dict], min_score: float = MIN_SCORE,
             ) -> dict[str, list[float]]:
    with tempfile.TemporaryDirectory() as tmp:
        store = build_store(config, corpus, Path(tmp) / "bench.db")
        embedder = HashingEmbedder() if config.use_embedder else None
        rows: dict[str, list[float]] = {"r1": [], "r5": [], "mrr": [], "refusal": []}
        types: list[str] = []
        try:
            for case in gold:
                ranking = rank(store, config, case["query"], embedder, min_score=min_score)
                types.append(case["type"])
                if case["type"] == "out_of_scope":
                    rows["refusal"].append(1.0 if not ranking else 0.0)
                    continue
                gold_doc = case["gold"]
                rows["r1"].append(1.0 if ranking[:1] == [gold_doc] else 0.0)
                rows["r5"].append(1.0 if gold_doc in ranking[:5] else 0.0)
                rows["mrr"].append(1.0 / (ranking.index(gold_doc) + 1) if gold_doc in ranking else 0.0)
        finally:
            store.close()
    rows["types"] = types  # type: ignore[assignment]
    return rows


def bootstrap_ci(deltas: list[float], iterations: int = 4000) -> tuple[float, float]:
    rng = random.Random(7)
    means = []
    for _ in range(iterations):
        sample = [deltas[rng.randrange(len(deltas))] for _ in deltas]
        means.append(statistics.fmean(sample))
    means.sort()
    return means[int(0.025 * iterations)], means[int(0.975 * iterations)]


def verify(gold: list[dict], corpus: list[dict]) -> int:
    by_title = {item["title"]: item["text"] for item in corpus}
    bad = 0
    for case in gold:
        if case["type"] == "out_of_scope":
            continue
        text = by_title.get(case["gold"])
        if text is None:
            print(f"  MISSING DOC  {case['id']}: {case['gold']!r} not in corpus")
            bad += 1
        elif case["answer"] not in text:
            print(f"  BAD LABEL    {case['id']}: {case['answer']!r} not in {case['gold']!r}")
            bad += 1
    print(f"verify: {len(gold) - bad}/{len(gold)} labels check out, {bad} problem(s)")
    return 1 if bad else 0


def sweep(corpus: list[dict], gold: list[dict]) -> int:
    """Move the relevance floor and watch both sides move.

    If recall collapses before refusal reaches 1.0, no threshold separates the two populations and
    the problem is the score, not the cut-off. That is a finding about the design; a threshold
    table that looks like this is the cheapest way to say so.
    """
    floors = (0.18, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80)
    print("relevance floor sweep (bm25, {} in-scope / {} out-of-scope)\n".format(
        sum(1 for c in gold if c["type"] != "out_of_scope"),
        sum(1 for c in gold if c["type"] == "out_of_scope"),
    ))
    print(f"{'min_score':>10} {'R@1':>6} {'R@5':>6} {'refusal':>8}")
    print("-" * 34)
    for floor in floors:
        rows = evaluate(CONFIGS[0], corpus, gold, min_score=floor)
        print(
            f"{floor:>10.2f} {statistics.fmean(rows['r1']):>6.2f} {statistics.fmean(rows['r5']):>6.2f} "
            f"{statistics.fmean(rows['refusal']):>8.2f}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true", help="check labels, do not run")
    parser.add_argument("--sweep", action="store_true",
                        help="recall vs refusal as the relevance floor moves")
    parser.add_argument("--iterations", type=int, default=4000)
    args = parser.parse_args()

    corpus = load_corpus()
    gold = load_gold()
    if args.verify:
        return verify(gold, corpus)
    if args.sweep:
        return sweep(corpus, gold)

    scored = {config.name: evaluate(config, corpus, gold) for config in CONFIGS}
    in_scope = [i for i, case in enumerate(gold) if case["type"] != "out_of_scope"]
    oos = [i for i, case in enumerate(gold) if case["type"] == "out_of_scope"]

    print(f"corpus {len(corpus)} docs, {len(gold)} queries ({len(in_scope)} in scope, {len(oos)} out)\n")
    print(f"{'config':14} {'R@1':>6} {'R@5':>6} {'MRR':>6} {'refusal':>8}")
    print("-" * 46)
    for name, rows in scored.items():
        print(
            f"{name:14} {statistics.fmean(rows['r1']):>6.2f} {statistics.fmean(rows['r5']):>6.2f} "
            f"{statistics.fmean(rows['mrr']):>6.2f} {statistics.fmean(rows['refusal']):>8.2f}"
        )

    baseline = scored["bm25"]
    print(f"\npaired bootstrap vs bm25 (95% CI, {args.iterations} resamples)")
    print(f"{'config':14} {'ΔR@5':>18} {'ΔMRR':>18}  verdict")
    print("-" * 72)
    for name, rows in scored.items():
        if name == "bm25":
            continue
        d5 = [rows["r5"][i] - baseline["r5"][i] for i in range(len(in_scope))]
        dm = [rows["mrr"][i] - baseline["mrr"][i] for i in range(len(in_scope))]
        lo5, hi5 = bootstrap_ci(d5, args.iterations)
        lom, him = bootstrap_ci(dm, args.iterations)
        sig5 = lo5 > 0 or hi5 < 0
        sigm = lom > 0 or him < 0
        if sig5 and sigm:
            verdict = "signal (R@5 + MRR)"
        elif sigm:
            verdict = "signal (MRR only)"
        elif sig5:
            verdict = "signal (R@5 only)"
        else:
            verdict = "noise"
        print(
            f"{name:14} {statistics.fmean(d5):+6.2f} [{lo5:+.2f},{hi5:+.2f}] "
            f"{statistics.fmean(dm):+6.2f} [{lom:+.2f},{him:+.2f}]  {verdict}"
        )

    print("\nper-type R@5 (bm25 / hybrid)")
    types: list[str] = baseline["types"]  # type: ignore[assignment]
    for kind in ("paraphrase", "ambiguous", "typo", "ascii"):
        idx = [i for i, t in enumerate(types) if t == kind]
        if not idx:
            continue
        b = statistics.fmean(baseline["r5"][i] for i in idx)
        h = statistics.fmean(scored["hybrid"]["r5"][i] for i in idx)
        print(f"  {kind:12} {b:.2f} / {h:.2f}   (n={len(idx)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
