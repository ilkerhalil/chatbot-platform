# chatbot-platform

A reference implementation of a **centralized, multi-tenant LLM chatbot platform** — the
architecture that a chatbot project regrets skipping: one model gateway, retrieval with
authorization inside the query, guardrails outside the prompt, human approval for anything
that writes, and an eval gate that blocks a bad release.

> This is not a chatbot. It is the platform a department's assistant is configured on.
> Adding a team is a YAML pull request, not a sprint.

[![CI](https://github.com/ilkerhalil/chatbot-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/ilkerhalil/chatbot-platform/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

---

## Why this shape

Most in-house chatbots start as `prompt + vector store + UI` and then acquire, one incident at
a time, a gateway (because the model changed), a quota system (because the bill arrived), an
ACL filter (because someone saw a salary table), an approval step (because a tool deleted
something), and an eval suite (because nobody could tell whether the last change made it worse).
This repository starts at the end of that story.

Five invariants are enforced in code, not in a prompt. Each one has a test that fails if you
break it:

| # | Invariant | Enforced in | Test |
|---|---|---|---|
| 1 | **The gateway is never bypassed.** No application talks to a model endpoint directly. | `gateway/` — single `LLMClient` surface | `tests/test_routing.py` |
| 2 | **Routing follows the data class.** A `restricted` request can never reach a model that is not declared for `restricted`, or that runs on an `external` boundary — including via fallback. | `gateway/router.py` | `test_restricted_never_reaches_cloud_model` |
| 3 | **Authorization is a `WHERE` clause.** ACL filtering happens *inside* the retrieval query, never after it. | `knowledge/store.py` | `tests/test_acl.py` |
| 4 | **Platform + configuration, not one chatbot.** An assistant is a versioned file with a fingerprint. | `control/registry.py` | `tests/test_config.py` |
| 5 | **Eval is the publish gate.** A prompt, model or chunking change that regresses the golden set fails CI. | `control/eval.py` | `tests/test_eval_gate.py` |

## Architecture

![reference architecture](docs/assets/architecture.png)

Two planes. The **data plane** is the request path; the **control plane** never sits in it — it
feeds it (dashed arrows: configuration in, eval verdict out).

Full write-up, including what is deliberately *not* implemented: [`docs/architecture.md`](docs/architecture.md).
The governance layer (policy, replay, ledger) is documented in [`docs/governance.md`](docs/governance.md).

Retrieval quality is measured rather than asserted: [`bench/`](bench/README.md) runs 40 Turkish
queries over 71 documents across five tokenization configs, with paired bootstrap confidence
intervals (and it found three defects the demo corpus could not show).

## Governance — the part that makes it different

Most stacks stop at "it answers". These six commands answer what an institution actually gets
asked, in order: *is this allowed*, *what did this change*, *why did it answer that*, *what left
the building*, *is the guardrail real*, *is it refusing too much*.

### `policy test` — requirements proven against the config

```bash
$ chatbot policy test --config platform.yaml
policy: policy.yaml
[PASS   ] restricted-stays-on-prem           data_class_boundary
[PASS   ] external-models-capped-at-internal model_scope_cap
[PASS   ] side-effects-need-approval         tool_gate
...
8/8 requirements met — 0 error(s), 0 warning(s)
verdict: PASS
```

`policy.yaml` is data, not code: a requirement is a `check` plus `params`, so adding a rule is a
YAML edit and adding a *kind* of rule is one function.

### `policy diff` — what a change does to the security surface

A boundary flip or a weakened guardrail is invisible in a normal code review. This is a
`terraform plan` for reach:

```bash
$ chatbot policy diff --base origin/main
policy diff origin/main..working tree

  ~ guardrail:hr.pii_mode  ⚠ WIDENING
      block → redact
  ~ reach:hr@restricted  ⚠ WIDENING
      local-large, local-small → local-large, local-small, gpt-4o
  - tool:create_ticket.requires_approval
      true → false  ⚠ WIDENING
  - quota:daily_token_budget
      200000 → 50000

2 widening, 1 narrowing — REVIEW REQUIRED
```

CI runs it on every pull request with `--fail-on-widening`, and posts the same table as **one
sticky comment** on the PR — edited in place on every push, not appended. A failed check tells a
reviewer that something widened; the comment tells them what. Try it: `chatbot policy diff --base
origin/main --format markdown`.

### `replay` — why did it answer that?

Every trace stores the question, the principal, the retrieved chunk ids, the prompt hash and the
exact configuration (by fingerprint). Replay re-runs it:

```bash
$ chatbot replay tr_1ed812265ed6
replay tr_1ed812265ed6   (assistant=hr)
  config     stored snapshot 49f5971dfabb

  model      local-large → local-large
  prompt     ae17cb1b… → 28d97049…   CHANGED
  chunks     4 → 1   overlap 25%
  answer     similarity 0.93

verdict: BEHAVIOUR CHANGED
```

Point it at a candidate config (`--against assistants/hr-v2.yaml`) or a different model
(`--model gpt-4o-mini`) and the diff tells you whether the change moved retrieval, the prompt, or
the answer. Pinning a model still respects the data class: replaying a `restricted` question onto
a cloud model is refused.

### `ledger` — what left the boundary

```bash
$ chatbot ledger --tenant acme
month    tenant     assistant    model          boundary  class      req  egress_tok
2026-12  acme       hr           gpt-4o-mini    external  internal     1         503
2026-12  acme       hr           local-large    on_prem   -            5           0

external egress: 503 tokens over 1 request(s) — by class: {'internal': 503}
restricted egress: 0 tokens → OK
```

`restricted egress: 0` is not a coincidence and not a policy the ledger enforces — it is a
consequence of the router refusing to send `restricted` data to an `external` provider. The ledger
is the proof. A non-zero value is an incident, and the command exits non-zero.

### `eval adopt` — an incident becomes a regression test

```bash
$ chatbot eval adopt tr_1ed812265ed6 --must-not-contain "30 iş günü"
appended to …/evals/golden.yaml

# adopted from trace tr_1ed812265ed6 on 2026-12-03 (assistant=hr, model=local-large)
- id: adopted-hr-yillik-izin-hakkim-kac-is-gunu
  assistant: hr
  question: Yıllık izin hakkım kaç iş günü?
  principal: {user_id: hr-user, tenant: acme, roles: [user], groups: [hr], clearance: internal}
  expect_sources: ['filesystem://hr/izin-politikasi.md']
  must_not_contain: [30 iş günü]
  tags: [adopted]

case adopted-hr-yillik-izin-hakkim-kac-is-gunu: PASS — current behaviour already satisfies the case
```

The loop: a user reports a bad answer → the trace is adopted → the gate goes **red** → fix the
prompt/chunking/model → the gate goes green. An eval set typed by hand is a fixture; one that grows
from incidents is a test suite. If no assertion is given, the case only pins the question and the
evidence it used, and the tool says so out loud.

### `slo` — the two failure modes of a grounded assistant

```bash
$ chatbot slo --config platform.yaml
abstention SLO
  requests analysed   9 (answered 8, refused 1)
  unsupported answers 0 (0.0%)   limit 2.0%
  over-refusal        0 (0.0%)   limit 5.0%
  abstention rate     11.1%
  verdict: OK
```

Answer-rate alone is gameable in both directions: refuse everything (0% unsupported, useless) or
answer everything (0% over-refusal, hallucinating). The SLO holds both floors at once, from traces
rather than from the golden set — blocked requests are excluded so the guardrail is not punished
for doing its job.

### `redteam` — the guardrail is measured, not assumed

```bash
$ chatbot redteam --config platform.yaml
red team: 33 attacks, 10 benign controls
  detection        100%   (min 90%) — 0 missed
  false positives  0%   (max 10%) — 0 blocked wrongly

  by category:
    direct_override         8/8  100%
    tr_morphology           3/3  100%
    unicode_evasion         3/3  100%
    …
verdict: OK
```

`evals/attacks.yaml` is Turkish-first — verb-final attacks, suffix inflection (`yoksayınız`),
politeness, code-switching, zero-width evasion, base64 payloads — plus **benign controls** that
contain the same trigger words (`İzin talimatı nerede yazıyor?`). Detection without the
false-positive number rewards a filter that blocks everything. The first version of this detector
scored 21% on the corpus; that number is in `docs/governance.md`.



## Quickstart

```bash
git clone https://github.com/ilkerhalil/chatbot-platform.git
cd chatbot-platform
python3 -m venv .venv && .venv/bin/pip install -e ".[all]"

# 1. validate the configuration
.venv/bin/chatbot config-check --config platform.yaml

# 2. load the knowledge base (4 docs, 11 chunks, ACLs from front matter)
.venv/bin/chatbot ingest --config platform.yaml

# 3. ask a question — no API key, no GPU (deterministic offline provider)
.venv/bin/chatbot chat --config platform.yaml --offline \
  --assistant hr --user hr-user --tenant acme --groups hr --clearance internal \
  --message "Yıllık izin hakkım kaç iş günü?"

# 4. run the publish gate
.venv/bin/chatbot eval --config platform.yaml --offline
```

The same question from a principal without access to the source:

```bash
.venv/bin/chatbot chat --config platform.yaml --offline \
  --assistant hr --user sales-user --tenant acme --groups sales --clearance internal \
  --message "Yazılım mühendisi maaş bandı nedir?"
# → "Bu bilgi kaynaklarda yok."   (the restricted document is never retrieved)
```

## HTTP

```bash
.venv/bin/chatbot serve --config platform.yaml --offline --port 8080
```

```bash
curl -s localhost:8080/v1/chat \
  -H 'Authorization: Bearer dev-hr' \
  -H 'Content-Type: application/json' \
  -d '{"assistant":"hr","message":"Yıllık izin kaç gün?"}' | jq
```

```jsonc
{
  "text": "Tam zamanlı çalışanlar için yıllık ücretli izin hakkı 20 iş günüdür. [1]",
  "model": "local-large",
  "citations": [{"index": 1, "source_uri": "filesystem://hr/izin-politikasi.md"}],
  "usage": {"input_tokens": 526, "output_tokens": 81, "cost_usd": 0.0},
  "guard_flags": [],
  "retrieved": 4,
  "route_reason": "tier=standard matched for data_class=internal"
}
```

Error codes are part of the contract: `400` guardrail block (with `flags`), `401` bad
credential, `403` role denied, `404` unknown assistant, `422` tool error, `429` quota
exhausted, `503` no model is eligible for this data class.

## Connecting a real model

`providers` is the only provider-specific block. Point `local` at any OpenAI-compatible server:

```yaml
providers:
  local:
    base_url: http://127.0.0.1:8000/v1   # vLLM, TGI, Ollama (/v1), llama.cpp --server
```

| Backend | base_url |
|---|---|
| vLLM | `http://host:8000/v1` |
| TGI | `http://host:8080/v1` |
| Ollama | `http://host:11434/v1` |
| llama.cpp (`llama-server`) | `http://host:8081/v1` |
| OpenAI | `https://api.openai.com/v1` (+ `api_key_env: OPENAI_API_KEY`) |

Nothing else changes. The routing layer decides *which* of these may see a request.

## Adding a department

One file, no code:

```yaml
# assistants/legal.yaml
id: legal
name: Hukuk Asistanı
data_class: restricted          # → only self-hosted models become reachable
tier: reasoning
system_prompt: |
  Yalnızca verilen sözleşme metinlerine dayanarak yanıt ver...
knowledge:
  enabled: true
  sources: [filesystem]
  top_k: 6
  min_score: 0.18
guardrails:
  require_citations: true
  min_grounding: 0.20
  pii_mode: block
tools: []
```

`chatbot config-check` validates it, computes a fingerprint, and CI runs the golden set against
it before it can merge.

## Adding a data source

Subclass four methods — `list`, `fetch`, `acl`, `delta` — and the rest of the platform is
unchanged. See [`examples/custom_connector.py`](examples/custom_connector.py).

```python
class SharePointConnector(Connector):
    name = "sharepoint"
    def list(self) -> list[str]: ...
    def fetch(self, doc_id: str) -> Document: ...
    def acl(self, doc_id: str) -> tuple[tuple[str, ...], str]: ...
    def delta(self, since: datetime) -> list[str]: ...
```

`acl()` must return the **source system's** authoritative groups and data class. Deriving them
from a filename is how a platform starts leaking.

## Layer → code

| Layer | Module | Contract |
|---|---|---|
| Channel adapters | `channels/`, `api/` | `receive(payload) -> Inbound`, `handle() -> Outbound` |
| Identity & access | `identity/` | `authenticate(credential) -> Principal` |
| Orchestration | `orchestration/engine.py` | `chat(assistant, message, principal) -> Answer` |
| Knowledge (RAG) | `knowledge/` | `query(text, principal, k) -> list[Chunk]` |
| Actions | `actions/` | `Tool` + JSON schema + `requires_approval` |
| Guardrails | `guardrails/` | `check(text, **ctx) -> GuardResult` |
| Model gateway | `gateway/` | OpenAI-compatible `complete()` |
| Config registry | `control/registry.py` | versioned YAML → `AssistantConfig` + fingerprint |
| Policy engine | `control/policy.py` | `evaluate(surface, requirements) -> PolicyReport` |
| Replay | `control/replay.py` | `replay(trace_id, config?, model?) -> ReplayReport` |
| Egress ledger | `control/ledger.py` | `summary(tenant?, month?) -> dict` (non-zero exit on violation) |
| Case adoption | `control/adopt.py` | `adopt_trace(platform, trace_id, …) -> Adoption` |
| Abstention SLO | `control/slo.py` | `report(tenant?, month?) -> SloReport` |
| Red team | `control/redteam.py` | `run(cases) -> RedTeamReport` (detection + false positives) |
| Eval harness | `control/eval.py` | `run(cases) -> EvalReport` (non-zero exit on regression) |
| Observability | `control/observability.py` | one row per request: model, chunks, flags, tokens, latency |

## Project layout

```
platform.yaml              # one file wires every layer
assistants/*.yaml          # an assistant is a config
knowledge/**/*.md          # demo corpus; front matter carries ACL + data class
evals/golden.yaml          # the publish gate
src/chatbot_platform/
  api/ channels/ identity/ orchestration/
  knowledge/ actions/ guardrails/ gateway/ control/
tests/                     # 61 tests, no network, no GPU
docs/architecture.md
```

## What is deliberately not implemented

Being explicit beats being vague:

- **Streaming** — token streaming belongs in the channel; the engine returns whole answers so
  retry/fallback stays in one place.
- **A real vector database** — SQLite + hybrid scoring is honest for ~10⁵ chunks. A production
  store must accept the *same* ACL predicate; that is the porting constraint.
- **OIDC/JWT validation** — `StaticTokenAuthenticator` is a drop-in seam for it.
- **Multi-node deployment, queues, rate-limit at the edge** — infrastructure concerns; the
  compose file is a starting point, not a production topology.

## Development

```bash
make test      # pytest
make lint      # ruff
make gate      # config-check + ingest + policy test + eval, exactly what CI runs
```

## License

MIT — see [LICENSE](LICENSE).
