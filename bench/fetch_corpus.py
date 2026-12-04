"""Fetch a Turkish retrieval benchmark corpus from Wikipedia.

Why Wikipedia: it is real Turkish prose, freely licensed, and large enough that retrieval is not
trivial. Why seeded search instead of a category dump: four articles per seed puts near-duplicates
side by side, so a query has to discriminate between similar documents rather than pick the only
plausible one.

Usage: python bench/fetch_corpus.py [--seeds N] [--per-seed 4] [--out bench/corpus.json]
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://tr.wikipedia.org/w/api.php"
UA = "chatbot-platform-bench/0.1 (retrieval evaluation; contact: repo owner)"

SEEDS = [
    "enflasyon", "merkez bankası", "vergi", "iş hukuku", "sosyal güvenlik",
    "anayasa", "idari yargı", "tüketici hakları", "kooperatif", "sigorta",
    "yenilenebilir enerji", "nükleer enerji", "iklim değişikliği", "su kirliliği", "geri dönüşüm",
    "makine öğrenimi", "kriptografi", "veri tabanı", "bilgisayar ağı", "işletim sistemi",
    "fotosentez", "antibiyotik", "aşı", "deprem", "vulkan",
    "Osmanlı İmparatorluğu", "Türkiye ekonomisi", "göç", "tarım", "bankacılık",
]


def _get(params: dict, attempts: int = 4) -> dict:
    params = {**params, "format": "json", "formatversion": "2"}
    url = f"{API}?{urllib.parse.urlencode(params)}"
    delay = 4.0
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == attempts - 1:
                raise
            wait = float(exc.headers.get("Retry-After") or delay)
            print(f"  429, waiting {wait:.0f}s")
            time.sleep(wait)
            delay *= 2
    raise RuntimeError("unreachable")


def search_titles(seed: str, limit: int) -> list[str]:
    data = _get({"action": "query", "list": "search", "srsearch": seed, "srlimit": limit})
    return [hit["title"] for hit in data.get("query", {}).get("search", [])]


def fetch_extracts(titles: list[str]) -> dict[str, str]:
    """Article intros, batched.

    Full text cannot be batched: TextExtracts allows `exlimit > 1` only together with `exintro`.
    Intros are also the right unit here — 500-1500 characters, self-contained, one topic each,
    which is what a retrieval benchmark wants. Batching full text one title at a time trips the
    API's rate limit within twenty requests.
    """
    out: dict[str, str] = {}
    for start in range(0, len(titles), 20):
        batch = titles[start : start + 20]
        data = _get({
            "action": "query",
            "prop": "extracts",
            "explaintext": "1",
            "exintro": "1",
            "exlimit": "max",
            "exsectionformat": "plain",
            "redirects": "1",
            "titles": "|".join(batch),
        })
        for page in data.get("query", {}).get("pages", []):
            if "extract" in page and page.get("ns") == 0:
                out[page["title"]] = page["extract"]
        time.sleep(1.5)
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=len(SEEDS))
    parser.add_argument("--per-seed", type=int, default=4)
    parser.add_argument("--out", default="bench/corpus.json")
    parser.add_argument("--max-chars", type=int, default=6000)
    args = parser.parse_args()

    wanted: list[str] = []
    for seed in SEEDS[: args.seeds]:
        for title in search_titles(seed, args.per_seed):
            if title not in wanted:
                wanted.append(title)
        time.sleep(1.0)

    print(f"titles: {len(wanted)}")
    texts = fetch_extracts(wanted)

    docs = []
    for title in wanted:
        text = (texts.get(title) or "").strip()
        if len(text) < 400:
            continue
        docs.append({"id": title, "title": title, "text": text[: args.max_chars]})

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(docs, ensure_ascii=False, indent=1), encoding="utf-8")
    total = sum(len(d["text"]) for d in docs)
    print(f"wrote {out}: {len(docs)} documents, {total/1000:.0f}k chars")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
