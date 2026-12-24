# ADR-0021: Claude is called through the AICredits gateway

- **Status:** Accepted (2026-12-23). Amends ADR-0007: its endpoint and model only.
- **Date:** 2026-12-23

## Context

ADR-0007 chose the Claude API with `claude-opus-5-5`. That needs an Anthropic account and key, which the
project never had, so the model path stayed off (TD-12). The owner has bought credits on
AICredits, a gateway that serves Claude models in Anthropic's own Messages format and bills in
rupees.

The 30-case evaluation (docs/15 §8) has run on this gateway. With the `v2` prompts, Claude Haiku
5.5 passed all 30 cases in two runs (#568). No other model has a passing run.

## Decision

- **Endpoint:** `ANTHROPIC_BASE_URL=https://api.aicredits.in`, without `/v1`. The official
  `anthropic` SDK reads this variable, so `AnthropicLlm` stays the only model adapter.
- **Model:** `DELPHI_LLM_MODEL=anthropic/claude-haiku-5.5`.
- **Server-side fallback off:** `DELPHI_LLM_SERVER_FALLBACK=false` (#568). Haiku 5.5 has no
  fallback models, and the gateway sends a request that carries `fallbacks` to a route that does
  not enforce the JSON schema.
- **Key:** an AICredits inference key in `ANTHROPIC_API_KEY`, in the Secret `delphi-worker`, with a
  rupee budget set on the key.
- **Gateway guardrails** (such as PII masking) stay off for this key: with them on, the gateway
  converts requests instead of forwarding them in Anthropic's format.
- **Unchanged:** the port, the validators, the template fallback, the kill switch and the rule that
  the LLM never decides (ADR-0004).

These are deployment settings. The code defaults stay as they are: the template provider, and
Anthropic's own endpoint if no base URL is set.

## Alternatives considered

- **The Claude API directly (ADR-0007):** one party fewer sees the payloads. It needs an account
  that the project does not have. Going back is a change of settings, followed by an evaluation run.
- **Claude Opus 5.5 or Sonnet 5.6 on the gateway:** by the gateway's prices on 2026-12-23, about 40
  and 20 times the price of Haiku 5.5. Sonnet 5.6 passed 28 of 30 with the `v1` prompts and has not
  been run with `v2`; Opus 5.5 has not been run.
- **Templates only:** still the default, and what every failure falls back to.

## Consequences

- **Positive:** the model path can be used. At those prices (₹10 per million input tokens, ₹49 per
  million output), a 30-case evaluation costs under ₹1, and a day that uses the whole
  2,000,000-token budget costs under ₹100.
- **Negative:** a second company handles the payloads. AICredits says it normally keeps request and
  response content for 7 days and does not train on it. Payloads are synthetic and pseudonymised
  (docs/15 §6), so this is acceptable for the PoC. It must be decided again before any real
  customer data is used.
- **Negative:** the gateway is one more service that can fail. Then the templates are used (NFR-12).
- **Negative:** the model id is the gateway's own (`anthropic/claude-haiku-5.5`), not Anthropic's.
- **Follow-up:** #569 committed the passing run on these settings, and a person has read its answers
  (#568), so TD-12 is repaid. The model stays off on the live site until a release with #569 is
  deployed.
