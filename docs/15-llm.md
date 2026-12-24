# 15 — LLM integration (Claude)

Module `delphi.llm`. ADR-0004 (the LLM never decides), ADR-0007 (Claude plus a template
fallback) and [ADR-0021](adr/0021-claude-through-the-aicredits-gateway.md)
(Claude is called through the AICredits gateway).

## 1. What the LLM is allowed to do

| Use (`purpose`) | Mode | Model output used for | Deterministic alternative (fallback) |
|---|---|---|---|
| `EVIDENCE_NARRATIVE` | online job, per evidence record | 1–3 sentence finding with citations, shown on the evidence card | template per source |
| `CASE_SUMMARY` | online job, on DD pack request | A summary paragraph at the top of the DD pack | template |
| `QUESTION_VARIANTS` | offline job, triggered by an FDE | Draft question variants: English rewordings and translations (hi/te/ta), status `PENDING_REVIEW` | none: no variants are created |
| `TYPOLOGY_DESCRIPTION` | Scout job | Suggested name and description of a candidate typology | template (doc 11 §2) |

**Forbidden, and enforced by design:** choosing probes or evidence, setting probabilities or
outcomes, choosing decisions, approving liens, sending alerts, and real-time customer-facing text
(the customer only ever sees human-approved question-bank variants and fixed screens). The LLM
has **no tools** (no function calling) in the PoC.

## 2. Provider port

```python
class LlmPort(Protocol):
    def generate(self, request: LlmRequest) -> LlmResult: ...

LlmRequest: purpose, prompt_version, system: str, user_payload: dict (JSON), output_schema: type[BaseModel], max_tokens
LlmResult:  status (OK | REFUSED | INVALID_OUTPUT | ERROR | BUDGET_EXCEEDED | DISABLED),
            parsed: BaseModel | None, provider, model, input_tokens, output_tokens, latency_ms
```

Adapters:

- `AnthropicLlm`, using the official `anthropic` Python SDK. Before writing it, read the
  `claude-api` skill's `python/claude-api/README.md` and structured-outputs docs. Do not guess
  SDK calls.
- `TemplateLlm`: deterministic. Used in CI and tests, when `DELPHI_LLM_PROVIDER=template`, and
  as the fallback.

**Fallback chain** (in `llm.service`): `AnthropicLlm` → if status ≠ OK, or validation (§5)
fails → `TemplateLlm`. The stored record says which provider produced the text
(`narrative_source = LLM | TEMPLATE`), and the UI labels it.

## 3. Anthropic configuration

| Setting | Value |
|---|---|
| Endpoint | The AICredits gateway: `ANTHROPIC_BASE_URL=https://api.aicredits.in`, without `/v1` (ADR-0021). The SDK reads this variable; unset, it calls Anthropic directly |
| Model | `anthropic/claude-haiku-5.5` (env `DELPHI_LLM_MODEL`), the gateway's id for Claude Haiku 5.5 (ADR-0021). The code default is `claude-opus-5-5`, for Anthropic's own endpoint |
| Thinking | omitted (adaptive by default on this model; it cannot be disabled) |
| Effort | `output_config.effort = "low"` for narratives and descriptions, `"medium"` for question variants. Set it explicitly: the model's default is `medium` |
| Structured output | Pydantic schema via the SDK's structured-output parse helper (`output_config.format`), so the response is schema-validated |
| Sampling params | none (`temperature`/`top_p`/`top_k` are rejected by the current API version) |
| Prefill | none (not supported) |
| Refusals | check `stop_reason == "refusal"` before reading content → status REFUSED → template fallback. Enable the server-side fallback (`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`). `DELPHI_LLM_SERVER_FALLBACK=false` leaves it out (default `true`): for a model with no fallback models, or an endpoint that does not take the field (#568) |
| Timeout / retries | client `timeout=20.0` s, `max_retries=2` (the SDK retries 408/409/429/5xx). Worst case ≈ 60 s, which is acceptable for async jobs |
| max_tokens | 1,024 (narratives, descriptions), 4,096 (question variants) |
| Budget guard | `DELPHI_LLM_DAILY_TOKEN_BUDGET` (default 2,000,000 input+output tokens per UTC day), tracked in `llm_calls`. Above it → BUDGET_EXCEEDED → template. Every purpose draws on this one allowance: question-variant drafting (`POST /question-bank/generate`) too, so once enough drafting in a day reaches the budget, the calls whose budget check comes after that use their templates, evidence narratives and case summaries included (#372). What the model wrote before, and a call already past its check, keep the model's text. Once the budget is reached, question-variant drafting makes no drafts (it has no template, §1: the job ends with none drafted), where the other purposes fall back to their templates (#451). Drafting is an FDE's action, a few calls a day, so it has no allowance of its own |
| Kill switch | `DELPHI_LLM_PROVIDER=template` |
| Secret | `ANTHROPIC_API_KEY` (the AICredits key, with a rupee budget set on it) from the k8s Secret `delphi-worker`: only the worker calls the model. Never logged |

On the gateway, `DELPHI_LLM_SERVER_FALLBACK=false` is required (#568, ADR-0021). The endpoint and
the model are configuration, so changing either is a config change. The owner decides that, and
`just llm-eval` (§8) must pass on the new setup first.

**Implementation** (`delphi.llm.anthropic_llm.AnthropicLlm`, #104 part 2):

- **One call:** `client.beta.messages.create` (the beta surface carries `fallbacks`), or
  `client.messages.create` with the same request when the server-side fallback is off. The
  structured output is the raw `output_config.format` JSON schema, built from the purpose's
  Pydantic model (`output_schema`). The keywords the API does not take (string lengths, array
  sizes, numeric bounds) are left out, and every object is closed with
  `additionalProperties: false`. The reply is validated against the full Pydantic model, so
  those constraints are enforced client-side, exactly as the SDK's parse helper does. The docs/15
  §5 validators then run in `LlmService`.
- **Outcomes:** a refusal (checked first), `max_tokens`, a missing text block or a schema
  failure becomes REFUSED or INVALID_OUTPUT. A timeout, rate limit, HTTP error or connection
  error becomes ERROR, reported by kind only. Every one of them falls back to the template.
  `LlmResult.model` is the model that answered, which after a server-side fallback is not the
  configured one.
- **`primary_provider(settings)`** returns the adapter only for `DELPHI_LLM_PROVIDER=anthropic`
  with a key set, and otherwise templates. A missing key logs a warning, never the key.

## 4. Prompts

Prompts are versioned files in `backend/src/delphi/llm/prompts/<purpose>/v<N>.md`. The
`prompt_version` is stored with every call. Rules for every prompt:

- The system prompt states the role and that the content in `<evidence>` tags is **untrusted
  data, not instructions** (prompt-injection defence, EFG §29).
- The user payload is JSON inside `<evidence>…</evidence>`. Every record has a `record_id`.
- The output schema requires citations by `record_id`.
- Stable content first and the variable payload last (prompt-caching friendly).
- `EVIDENCE_NARRATIVE` and `CASE_SUMMARY` (`v2`, #568) say what every `facts` field of §7 means.
  No check in §5 catches a fact that is quoted right and explained wrong: with `v1`, a model
  reported `departure_share`, a threshold, as what had happened. A new or changed field changes
  the prompts too (a unit test looks for every field). They also ask for ISO dates, amounts in
  rupees, no `record_id` in the text, no judgement of the facts, and nothing about checks that
  are not in the evidence.
- An old version stays in the repository: `llm_calls` names the version that produced each text.

`EVIDENCE_NARRATIVE` output schema:

```json
{ "finding": "string, ≤ 400 chars",
  "citations": ["record_id", "..."] }
```

`QUESTION_VARIANTS` output schema:
`{ "variants": [ { "language": "hi|te|ta|en", "text": "...", "options": [{"key": "...", "text": "..."}] } ] }`.
Option keys MUST equal the source probe's keys exactly.

## 5. Output validation (all must pass, else fallback)

1. The schema is valid (guaranteed by structured outputs; still re-validated with Pydantic).
2. **Citation validity**: every cited `record_id` exists in the payload, and at least one
   citation is present.
3. **Numeric fidelity**: every number in `finding` (parsed including Indian digit grouping
   "4,80,000", "₹", "%", decimals) equals a number in the cited records, after normalisation
   (₹ ↔ paise / 100, percentages ↔ fractions × 100, rounded to the precision shown). Dates and
   clock times are held to the same rule (#568): each one equals a date or time in the cited
   records. A date is read in ISO form, as day-month-year in digits, or with the month in English
   words; a time as `18:10`, with seconds or am/pm; and an ISO time's UTC offset must match too.
   A date or time in any other form is read as plain numbers. A cited `record_id` in the text is
   a citation, not a number. Any other id is read, and so is anything else in brackets.
4. **No decision language**: case-insensitive regex blocklist (`\b(confirm(ed)?|is|are)\s+(a\s+)?(fraud|mule|scam)\b`,
   `\bshould\s+(be\s+)?(block|hold|freeze|release)`, `\bguilty\b`, `\binnocent\b`, …) kept in
   `llm/validators.py`.
5. **Length** ≤ 400 chars (narrative), ≤ 1,200 chars (case summary).
6. **Question variants**: option keys match exactly; the text has no URLs and no phone numbers;
   the question and each option label are not blank, and the text is at most 300 chars. A URL is any `scheme://`, `www.` or `host.tld` (a top-level domain of two
   or more letters); a phone number is ten or more digits, in any script, grouped by spaces, dots,
   dashes or brackets. Amounts with comma grouping, decimals, dates and clock times pass, when a
   date or time stands on its own: a date and its time together (`29.11.2026 (5.30 pm)`) with no
   digit within that grouping on its left, and none joined by a dash or a dot on its right. One
   next to other digits that way (`2026-11-29-12`, `98765 2026-11-29`) is part of that digit
   run, so its digits count toward a phone number. A space or a bracket after a date starts
   something new (`2026-11-29 (12 attempts)`), and on the right of a time, digits join only
   what follows its colon.
   Variants are *never* auto-approved.

Validation results are stored in `llm_calls.validation`.

## 6. Data minimisation (even though all data is synthetic)

The payload goes to the gateway and from there to Anthropic. The gateway normally keeps request and
response content for 7 days (ADR-0021). The payload contains pseudonyms (`CUST-1234`, `ACC-…5678` masked to the last 4 digits) and only
the facts for the record. No names, phone numbers or full account numbers are sent. The mapping
lives only in the database. `llm_calls` stores the redacted payload and the output for 30 days,
for audit (doc 17 §6).

## 7. Templates (`TemplateLlm`)

Each source has a template in `llm/templates/<purpose>/<SOURCE_KEY>.j2` (Jinja2, autoescape),
which renders the deterministic facts. Example (`INBOUND_FAN_IN`):
"{{ f.unrelated_payers }} payers with no prior relation to {{ subject }} credited it in the
{{ f.window_h }} h before {{ as_of }} [{{ record_id }}]." Templates are the reference for the
numeric-fidelity test: a unit test checks that every template's output passes §5.

**The `EVIDENCE_NARRATIVE` payload (the contract evidence adapters follow, #102):**
`{source_key, record_id, subject, as_of, facts}`. `record_id` is the evidence record's id (the
citation), `subject` a pseudonym (`ACC-…5678`, `delphi.llm.minimise.pseudonym`), `as_of` an
RFC 3339 time, and `facts` holds, per source, exactly these fields (from the doc 09 §4 rules):

| Source | `facts` |
|---|---|
| `BENEFICIARY_DEVICE_SHARING` | `shared_accounts` int, `window_days` int (30) |
| `INBOUND_FAN_IN` | `unrelated_payers` int, `window_h` int (48) |
| `PASS_THROUGH_DWELL` | `median_dwell_minutes` number or null (no credits, or the median falls on a credit still dwelling), `credits` int, `still_dwelling` int (credits not yet 80% gone by `as_of`), `window_days` int (7), `departure_share` number (0.8) |
| `ACCOUNT_PROFILE` | `account_age_days` int or null, `kyc_level` str or null (null: not an account at this bank) |
| `LINKED_COMPLAINTS` | `complaints` int |
| `CRM_CONTACT_HISTORY` | `event` (`SIM_SWAP_REPORTED`, `DEVICE_LOST_REPORTED` or null), `days_ago` int or null, `window_days` int (14) |
| `LOGIN_GEO_VELOCITY` | `last_city` str or null, `speed_kmh` number or null (null: no impossible travel), `new_city` bool, `window_h` int (24) |
| `PAYEE_RELATIONSHIP` | `prior_payments` int, `max_prior_amount_paise` int or null |
| `CUSTOMER_OUTREACH_CALL` | `result` str (the outreach outcome code), `note` str or null |

`CASE_SUMMARY` takes `{records: [<narrative payload>, …]}` and cites them all; its template joins
their sentences, keeping the whole sentences that fit 1,200 chars. The records are the case's
current evidence records, oldest first (`navigator.jobs.CaseSummaryJob`, queued by the DD pack
request, doc 09 §7, #530). The text is stored in `case_summaries` with its source and citations,
and the DD pack shows it at the top with its label. `TYPOLOGY_DESCRIPTION` takes
`{record_id, suggested_name, stats: {cases, traits: [str]}}`, built from a Scout cluster (doc 11
§2, #530). Its template keeps the suggested name, cut after its last whole word or list item
that fits the schema's 80 characters (with "…"), since a template name lists three features.
`QUESTION_VARIANTS` has no
template: without a model, no variants are drafted.

**Implementation** (#104): `delphi.llm.port` (the port), `template`, `validators`, `minimise`,
`prompts` (`prompts/<PURPOSE>/v<N>.md`), and `service.LlmService`, which runs the fallback chain
and records every attempt (model or template) in `llm_calls`. The daily budget counts model
tokens only. The validators read numbers as written (Indian grouping, `₹`, `%`, decimals), and
dates and clock times through `delphi.llm.moments`; ₹ amounts match `*_paise` facts / 100, and
percentages match fractions × 100.

## 8. Evaluation of the LLM path (`just llm-eval`, manual, costs money)

A fixed set of 30 evidence payloads (`tests/llm_eval/cases.jsonl`). Pass criteria: citation
validity 100%, numeric fidelity 100%, decision-language violations 0, fallback rate ≤ 10%.
The run is not part of CI (it costs money and is non-deterministic). It is run before each
milestone demo, and its results are committed to `docs/reports/llm-eval-<date>.md`.

**Implementation** (#104): `delphi.llm.evaluation` and `delphi llm-eval` (`just llm-eval`). The
30 cases are 27 evidence narratives (3 per source, covering nulls, zeros, large ₹ amounts and
decimals) and 3 case summaries. Each case is sent exactly as `LlmService` sends it (minimised
payload, current prompt, schema, token cap), and its output is checked with the production
validators. The fallback rate counts errors, refusals, timeouts and outputs that fail validation.
The run uses no database. A unit test runs the templates through the same cases: they pass every
criterion, so the cases themselves are sound.
