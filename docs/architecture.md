# Architecture

> One page, two planes, five invariants. This document describes the design; the tests
> describe the enforcement.

## 1. Thesis

A department that asks for "a chatbot" is asking for four things: *answers grounded in our
documents*, *our permissions*, *our model*, and *an audit trail*. None of those is a chatbot
feature — they are platform features. So the unit of extension is not a chat window but an
**assistant configuration**: prompt, sources, tools, ACL scope, model tier — versioned in Git,
reviewed like code, rolled back like code.

```
assistant = (system_prompt, knowledge_scope, tool_set, acl_scope, model_tier, guardrails)
```

Two consequences follow, and they are the reason this repository exists:

- the next team's request is a YAML file, not a sprint;
- the platform owner has exactly one place to enforce cost, access and quality.

## 2. Two planes

### Data plane — the request path

```
channel adapter        Web UI · Teams/Slack · Telegram · REST
      ↓
identity & access      SSO · RBAC/ABAC · rate limit · audit
      ↓
orchestration          session · intent routing · tool loop · (streaming)
   ├── knowledge       connector → index → retriever → reranker
   ├── actions         tool schemas · approval flow · delegation
   └── guardrails      input check · output check · citation check
      ↓
model gateway          single OpenAI-compatible surface · routing · quota · fallback
      ↓
model serving          self-hosted (vLLM/TGI) or provider API
```

The order is not cosmetic. Guardrails run **before** retrieval (a blocked request must not
touch the index). Retrieval runs **before** routing (the data class of what was retrieved
raises the class of the request). Quota is checked **after** prompt assembly (that is when the
token count is known) and **before** the call.

### Control plane — never in the request path

| Component | Responsibility | Feeds the data plane by |
|---|---|---|
| Config registry | assistant definitions, versions, fingerprints | loading at boot / reload |
| Model registry | model × data scope × tier × price | routing decisions |
| Eval harness | golden set, thresholds, verdict | blocking a release |
| Observability | one row per request | dashboards, on-call |
| Admin plane | onboarding, quota, retention | configuration |

## 3. The five invariants

### 3.1 The gateway is never bypassed

Every model call goes through one interface. If an application could call a provider directly,
five capabilities would disappear at once: quota, audit, cost attribution, fallback, and the
ability to change models without a redeploy. The gateway is the only component that knows a
provider's name.

### 3.2 Routing follows the data class

```
public < internal < restricted
```

A model declares `data_scope`. A request carries an effective class, computed as the **maximum**
of the assistant's declared class and the class of every retrieved chunk. A `restricted` request
can therefore never reach a model that does not list `restricted` — *including through the
fallback chain*, which is filtered the same way.

This is the single most important line of defence in an on-prem/hybrid deployment: it is what
keeps a salary table from being sent to a hosted API because the local GPU was busy.

```python
# gateway/router.py
eligible = self.registry.eligible(data_class)      # never "all models, then filter"
if not eligible:
    raise NoEligibleModel(...)                     # fail closed, never downgrade
```

### 3.3 Authorization is a `WHERE` clause

```sql
SELECT ... FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
WHERE c.data_class IN (?, ?)                       -- clearance
  AND ( NOT EXISTS (SELECT 1 FROM chunk_acl a WHERE a.chunk_id = c.chunk_id)
        OR EXISTS (SELECT 1 FROM chunk_acl a
                   WHERE a.chunk_id = c.chunk_id AND a.grp IN (?, ?)) )
```

Filtering *after* retrieval is a bug with two symptoms:

1. **Leak.** A forbidden chunk influenced the ranking of what you did return, and it is one
   logging statement away from being shown.
2. **Precision loss.** `top_k` gets filled with rows the caller may not see, so the answer is
   built from the remainder.

The predicate must move to the vector store unchanged when you outgrow SQLite. That is the
porting constraint, and it is the first question to ask of any vector database.

### 3.4 Platform plus configuration

`AssistantConfig` is validated, fingerprinted (SHA-256 over the canonical JSON), and stored with
every trace row. Two consequences: an incident can be tied to an exact configuration version, and
a config diff is reviewable.

### 3.5 Eval is the publish gate

```
change → PR → eval (golden set) ── below threshold ──► block
                        ↓
                 shadow (%5–10)  →  canary  →  full
```

Measured by retrieval recall on the *expected source*, not by "the answer looks fine". A model
can produce a fluent, wrong answer; a recall number cannot be talked into agreement.

## 4. Contracts

Portability comes from the interfaces, not from the products behind them.

| Contract | Signature | Swapping it must not affect |
|---|---|---|
| `LLMClient` | `complete(model, messages, tools) -> Completion` | orchestration |
| `Connector` | `list / fetch / acl / delta` | chunking, retrieval |
| `Embedder` | `embed(texts) -> list[vector]` | store, reranker |
| Retrieval | `query(text, principal, k, sources) -> list[Chunk]` | prompt assembly |
| `Tool` | JSON schema + handler + `requires_approval` | the model |
| `Guard` | `check(text, **ctx) -> GuardResult` | the prompt |
| `Channel` | `receive(payload) -> Inbound`, `handle() -> Outbound` | everything upstream |

## 5. Trust boundaries

| Input | Trusted? | Handling |
|---|---|---|
| User message | no | injection heuristic (block), PII flagged for audit |
| Retrieved chunk | **no** | fenced and labelled as data; never concatenated into instructions |
| Model output | no | PII redaction, citation validation, grounding check |
| Tool output | no | treated as data; never executed |
| Config file | yes (reviewed) | validated at load; fingerprint recorded |

The retrieved-document row matters most: a document is attacker-controlled input whenever an
employee can write a wiki page.

## 6. What is deliberately not implemented

An architecture document that claims everything is a sales brochure.

| Not built | Why | Where it plugs in |
|---|---|---|
| Streaming responses | retry/fallback belongs in one place; channels stream, the engine does not | `channels/base.py` |
| A vector database | SQLite is honest to ~10⁵ chunks; the ACL predicate is the porting constraint | `knowledge/store.py` |
| OIDC/JWT | a deployment concern; the seam is one method | `identity/auth.py` |
| Reranker model | lexical+vector hybrid is enough to show the contract | `knowledge/ingest.py` |
| Multi-node / queues | infrastructure, not architecture; compose file is a starting point | deployment |
| Cost dashboards | `tracer.stats()` is the data source; a dashboard is a consumer | `control/observability.py` |

## 7. Failure behaviour

Failure modes are part of the design, so they are stated as policy:

| Failure | Behaviour | Rationale |
|---|---|---|
| All models in the chain fail | `GatewayRetry` → 500 | never silently answer from a worse model |
| No model eligible for the data class | `NoEligibleModel` → 503 | fail closed; do not downgrade the class |
| Quota exhausted | `QuotaExceeded` → 429 | the budget is not advisory |
| Guardrail block | `GuardrailBlocked` → 400 + flags | the caller needs to know why |
| Tool needs approval | answer returns `pending_approval` | the side effect has not happened yet |
| Retrieval returns nothing | answer refuses ("kaynaklarda yok") | an ungrounded answer is a bug |
| Bad connector document | skipped, reported in `IngestReport` | one broken file must not stop a run |

## 8. Extending to production

In rough order of necessity:

1. **Vector store** with the same ACL predicate (pgvector, Qdrant, OpenSearch).
2. **OIDC/JWT** principal resolution; delete the static token block.
3. **Real reranker** (`bge-reranker`, Cohere) between retrieval and prompt assembly.
4. **Streaming** in the channel adapter, with TTFT as the SLO.
5. **Shadow deployment** — route a percentage of traffic to a candidate config and compare
   eval + trace metrics before cutover.
6. **Retention policy** — traces carry questions; PII redaction is on, but retention is a legal
   decision, not a technical one.
