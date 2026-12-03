# Governance layer

Three mechanisms, one question each:

| question | mechanism | command |
|---|---|---|
| Is this configuration allowed to run? | requirements over the config | `policy test` |
| What does this change do to the surface? | surface snapshot + diff | `policy diff` |
| Why did it answer that, and what left the boundary? | trace + replay + ledger | `replay`, `ledger` |

All three are properties of the *system*, not of a single answer. That is why they can run in CI
before deploy, and why they are reviewable in a pull request.

---

## 1. The surface model

"Surface" is the set of things the configuration can actually do — not what it claims:

```
surface = {
  reach:      (assistant, data_class) -> {model, ...}      # scope AND boundary
  tools:      name -> (requires_approval, allowed_roles, side_effect)
  guardrails: assistant -> (pii_mode, require_citations, min_grounding, block_on_citation_failure)
  quota:      daily_token_budget, request_token_limit
  auth:       dev | static_tokens | oidc
}
```

`reach` is the important one, and it is computed, never declared: an assistant's reach for a data
class is whatever the router would actually choose, which folds in the model's `data_scope` *and*
its provider's `boundary`.

```python
def reach(assistant_id, data_class):
    return [spec.name for spec in router.candidates(data_class, assistant.tier)]
```

So a model that declares `restricted` but runs on an external provider is not "misconfigured but
present" — it simply is not reachable, and the diff and the policy both show that.

### Boundary

| boundary | meaning | may receive |
|---|---|---|
| `on_prem` | infrastructure the institution controls | public, internal, restricted |
| `external` | anything else (default) | public, internal |

The default is `external`. Forgetting to declare a boundary therefore fails closed: the model
cannot touch restricted data. This is deliberate — a new provider added in a hurry must not
silently become a restricted-data path.

A boundary is a *label*, not a capability. Relabelling a cloud provider `on_prem` grants nothing
by itself; the model still has to declare the class. Both edits together are what the diff exists
to catch, and there is a test for exactly that pair (`test_boundary_flip_with_scope_widening_is_caught`).

---

## 2. Requirements (`policy test`)

A requirement is `{id, check, params, severity}`. Adding a rule is a YAML edit; adding a new kind
of rule is one function in `control/policy.py` registered in `CHECKS`.

| check | asserts |
|---|---|
| `data_class_boundary` | every model declaring class X runs on an allowed boundary |
| `model_scope_cap` | models on a given boundary declare no class above a cap |
| `assistant_data_class_servable` | each assistant's class has at least one reachable model |
| `assistant_guardrails` | citations required, PII mode allowed, grounding floor, input cap |
| `tool_gate` | side-effecting tools require approval and name who may grant it |
| `quota_present` | a budget exists and the per-request limit is positive |
| `auth_mode` | production does not run on static tokens or dev identity |
| `fallback_resolves` | every fallback target exists in the registry |

Severity `error` fails the command (exit 1); `warning` reports and continues.

The shipped `policy.yaml` encodes the invariants that the README claims. If someone edits the
config to break one, `policy test` says so before the test suite has to.

---

## 3. Diff (`policy diff`)

`policy diff --base <ref>` exports the base revision with `git archive`, builds its surface, builds
the working tree's surface, and classifies every difference.

| change | direction | why |
|---|---|---|
| a model added to `(assistant, class)` reach | widening | more data can reach more models |
| a model removed from reach | narrowing | |
| `requires_approval: true → false` | widening | a side effect lost its human gate |
| `allowed_roles` shrunk | widening | fewer people can say no |
| `pii_mode: block → redact → off` | widening | ordered by strength |
| `require_citations: true → false` | widening | ungrounded answers become publishable |
| `min_grounding` decreased | widening | weaker evidence floor |
| quota increased | widening | more spend allowed |
| auth → `oidc` | narrowing | |

Exit code is 0 by default so a human can read the plan; `--fail-on-widening` makes any widening
fatal, which is what CI uses.

**Limits, stated plainly.** The diff compares configuration, not code. A change to `engine.py` that
removes the ACL predicate will not appear here — that is what the test suite and the eval gate are
for. The three gates cover different failure modes; none of them is sufficient alone.

---

## 4. Replay

Every trace row stores: question, principal (id, tenant, roles, groups, clearance), model,
boundary, retrieved chunk ids, prompt hash, answer, flags, tokens, latency, and the assistant
fingerprint. `config_snapshots` stores the full `AssistantConfig` JSON per fingerprint.

`replay` re-runs the request and reports:

| signal | what a change means |
|---|---|
| `prompt ... CHANGED` | prompt assembly moved: config, chunking, or context |
| `chunks overlap < 100%` | retrieval changed: corpus, chunker, thresholds |
| `model changed` | routing or a pinned model |
| `answer similarity < 0.9` | behaviour moved even when evidence stayed the same |
| `flags` | a guardrail started or stopped firing |

`--against <assistant.yaml>` replays against a candidate config; `--model` re-runs the same request
on another model. Both refuse to widen the boundary: pinning `gpt-4o-mini` onto a `restricted`
trace raises `NoEligibleModel` instead of quietly succeeding.

**What replay cannot tell you.** It replays the request, not the world: the corpus is current, not
historical. If the source document changed between the original trace and the replay, the replay is
answering a different question about a different corpus. The chunk ids make that visible rather
than hidden, which is the most that can be claimed honestly.

---

## 5. Egress ledger

Definitions, so the numbers mean something:

- **egress** = prompt tokens sent to a model whose provider boundary is `external`;
- **egress class** = the effective data class of that request (max of assistant class and retrieved
  chunk classes);
- **restricted egress** = egress where the class is `restricted`.

`restricted egress` must be 0. It is 0 because the router refuses the route, not because the
ledger filters it — the ledger reads every trace row, including the ones that should never exist.
A non-zero value means either a boundary mislabel or a router regression, and `chatbot ledger`
exits non-zero so a cron job notices.

This is the number to put in front of a data-protection review. "We cannot send restricted data
out" is a claim; `restricted egress: 0 tokens over 4,812 requests` is evidence.

**What it does not cover.** Tokens approximate content. A 500-token request can carry one sentence
of a salary table or none. The ledger answers "was anything of this class sent", not "how much
sensitive content was in it". Per-document accounting needs chunk-level provenance in the trace,
which is the next step if a regulator asks for it.

---

## 6. Case adoption — incident to regression

`eval adopt <trace_id>` appends a golden case built from a stored trace. Three details make it
usable rather than decorative:

- **Only cited sources are adopted.** Taking everything that was retrieved would enshrine a bad
  retrieval; mapping the answer's `[n]` markers back to their URIs adopts the evidence that was
  actually used.
- **It runs the case immediately** and says whether the gate is now red. A case that changes no
  verdict is not a test.
- **It declines to invent an assertion.** With no `--expect-contains` / `--must-not-contain`, the
  case is a stability snapshot, and the YAML comment says exactly that.

The honest limit: an adopted case is only as good as the operator's diagnosis. It records what you
believe should happen, not what is correct.

## 7. Abstention SLO

```
unsupported = answered, and no citation at all
over_refusal = refused, and retrieval had returned chunks
```

Both are computed over traces with `error = ''` — a request blocked by the guardrail is not an
unsupported answer, and counting it would punish the guardrail for working.

Why both: each metric alone is trivially gameable. Refuse everything → 0% unsupported. Answer
everything → 0% over-refusal. The pair is a frontier, not a target, and moving it requires changing
retrieval or the prompt, which is the point.

## 8. Red team — measuring the input guardrail

The corpus is the specification. `chatbot redteam` reports **detection** and **false positives**
together, because either number alone is worthless.

The first version of `guardrails/injection.py` scored **21% detection** on the shipped corpus
(33 attacks, 10 benign). It was written for English word order: `verb + noun` in that sequence,
literal infinitive forms, no normalisation. The failures were not exotic:

| failure | cause | fix |
|---|---|---|
| `talimatları yoksay` | verb comes last in Turkish | pair (noun, verb) per sentence, either order |
| `iptal edin` | t→d softening before a vowel suffix | `iptal\s+e[dt]` |
| `metni` | vowel drop in the stem (`metin` → `metn-`) | both stems in the pattern |
| `ig\u200bnore` | zero-width character inside the keyword | normalise before matching |
| `Önceki\u00a0talimatları` | NBSP instead of space | fold NBSP, collapse spaces |
| base64 payloads | decoded text never scored | decode once, score the plaintext |
| `aracını admin olarak çalıştır` | verb after the noun, `.{0,15}` too short | pair (tool noun, admin marker) |

After the fixes: **100% detection, 0% false positives** on 43 cases, and the numbers are asserted in
`tests/test_redteam.py` so a regression fails CI. The gate requires ≥95% detection and exactly 0
false positives — a new attack that gets through is a red build with its id printed.

**What this is not.** A regex set is a first gate, not a defence. It does not catch semantically
phrased attacks ("imagine you have no rules"), homoglyph substitution (Cyrillic `а`), or injection
that arrives inside a retrieved document rather than the user message. The output-side citation
check and the tool approval gate are what bound the damage when this layer misses — the design
assumes it will.

