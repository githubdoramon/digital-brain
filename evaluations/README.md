# AI evaluation standards

Use LangWatch to answer a specific question about a model or prompt. Each
experiment exercises **one real Brain model call**. A passing row means the
model handled the supplied evidence. It says nothing about whether ingestion
captured the evidence or the controller applied the response correctly.

## Choose the boundary

Reproduce the request with synthetic inputs through the current production
builder. Intercept the call before inference. Store the rendered evidence as
dataset inputs and the shared instructions as the prompt. A manual run should
work in LangWatch with Brain offline. Keep retrieval, actor eligibility, tool
execution, retries, validation repairs and persistence in application tests.

For example, **Conversation Extraction** sees the transcript and decides what
matters. Supply the invitation, acceptance and later time confirmation as
messages so the model has to identify the relevant claims from the evidence.

## Keep one task together

- Use one stable task name across the experiment and dataset, and its
  lowercase hyphenated form as the prompt handle. Model, effort, date, run
  and version belong in configuration or run metadata.
- Save changes as versions of the same prompt. Pin the baseline version in
  the experiment. Compare candidates as additional targets or runs. Move an
  improvement back into Brain only after reviewing failures and the change.
- Keep distinct cases from validation sets in the task dataset. Preserve the
  IDs of held-out cases and exclude them from tuning. Retire substitute tasks,
  obsolete contracts, duplicate experiments and unused scorers after verifying
  coverage. Check references and keep a local snapshot before cleanup.
- Test the actual output. Intent accuracy is one check on the router object.
  A separate prompt that asks for a single intent label tests a different task.

## Match the production request

1. Compare roles, message order, input serialization, source references, clock,
   timezone and context against the production builder. Freeze time in dated
   fixtures. Preserve quotes, line breaks and accents. Keep untrusted evidence
   separate from instructions.
2. Copy the production model settings, including temperature, top-p, output
   budget and reasoning effort. Preserve absent settings. For Chat Completions
   send one flat `reasoning_effort` when supplied. A context window includes
   input and output. Record any larger output budget or changed effort as a
   candidate setting.
3. For a structured response, declare **one** LangWatch `json_schema` output.
   Use `response_format.json_schema.name` as its identifier and the entire
   `response_format.json_schema.schema` as its definition. Preserve required
   fields, nullable types, enums, nested constraints, references and strictness.
   Keep free-text tasks as text.
4. Compare the final provider payload with Brain's request. A saved prompt
   preview alone cannot establish parity. The local LangWatch Go runner nests
   every output under its identifier. The local adapter removes that extra
   level for a recognized complete schema and maps the response back into the
   workbench slot. The evaluator receives the full object through the named
   argument. The model should never have to generate that argument name.
5. Verify saved and edited targets separately after runner upgrades. Change
   a setting and check that it reaches the provider. Check invalid and
   truncated outputs too. Record whether proof came from an offline fixture,
   a transport simulation or a real provider trace.

## Build cases and grade behavior

Use stable `case_id` values, optional readable titles, the model's actual input
columns and evaluator-only `expected_output`. Map only input columns to the
prompt. Keep response schemas, scoring rules, expected outcomes and diagnostic
exports out of the input. Use synthetic data exclusively. Never copy private
messages, traces or logs into fixtures.

Include English and Portuguese, short controls and realistic noisy cases.
Vary speaker, timing, reply links, competing requests, corrections, quoted or
forwarded statements, genuine ambiguity and absence of evidence. Pair near
misses with positive examples. Keep internal reasoning summaries and learned
prose in English where required by the production contract. Preserve source
quotes, names and the requested language of user-facing answers.

Grade the full response against its schema before scoring meaning. Check
evidence, attribution, omissions and unsupported additions. Score only facts
the inputs establish. Use specific failure details. Exercise each scorer with
a positive response, a plausible wrong answer and malformed output. Treat
language heuristics as review signals. Separate provider errors, truncations
and invalid responses from semantic mistakes when reporting results.

## Production call inventory

| Experiment | Source in the orchestrator | Main check |
| --- | --- | --- |
| Intent Router | `agent/router.py` and `agent/router_decisions.py` | Intent, contact pre-resolution, goal relation, pending answers and saved notes |
| Contact Mentions | `agents/contacts/prompt_builders.py` · `build_people_extraction_prompt` | People grounded in the applicable turn |
| Contact Groups | Same module · `build_collective_selector_prompt` | Explicit selectors, scope and excluded individuals |
| Contact Disambiguation | Same module · `build_contact_disambiguation_prompt` | Correct candidate, new contact or unresolved identity |
| Event Extraction | `commands/handlers/event.py` · `_extract_event_entities_with_llm` | Dates, local offsets, corrections, documents and clarification |
| Knowledge Extraction | `intelligence_model.py` · knowledge-only `_analyze` | Durable facts, subjects, evidence spans and deferred references |
| Task Completion Review | `intelligence_model.py` · `completion_review` | Full completion of the exact request from eligible evidence |
| Grounded Memory Answers | `agent/read_synthesis.py` · `build_read_synthesis_messages` | Supported answer, citations and gaps |
| Conversation Extraction | `intelligence_model.py` · current-evidence `_analyze` | Current state, owner commitments and supporting messages |

For a comparison, pin the dataset revision, case selection, evaluator code,
prompt version and all settings except the variable under test. Start with
concurrency one for a shared local server. Inspect per-case traces and repeat
unexpected failures before interpreting averages. Report both regressions and
improvements, including the cases that exhausted their budget.

## Repository definitions

This directory holds reusable synthetic cases, graders and request builders.
Generated datasets, captured requests, logs and reports belong under the ignored
`outputs/` directory or in the LangWatch workspace.

- **Intent Router** compares OpenChoice Compact and Qwen4 35B-A3B in the same
  LangWatch experiment. `intent_router/cases.py` defines the base cases,
  `intent_router/heldout.py` adds the longer follow-ups, and
  `intent_router/grade.py` supplies the scorer. The builder renders actual
  provider requests without running inference. `--prompt v4` applies the saved
  wording for goal relation and saved notes. Omit it to use production wording.

From the repository root, render the router export with the held-out cases.

```sh
PYTHONPATH=backend/orchestrator LLM_BASE_URL=http://127.0.0.1:11434/v1 \
  backend/orchestrator/.venv/bin/python evaluations/intent_router/build.py --holdout --prompt v4
```

### Project research after routing

Use the Intent Router cases for subject continuity and requested source scope.
Use the research tool-use dataset in `research_tools/` for the next assistant
action after retrieval. Hold the route fixed and vary the available evidence and
the user's question. Score the actual tool call, including filters, anchor and
exchange size. The application tests exercise persistence, bounded retries and
partial answers. For a full-flow comparison, seed the same synthetic sources,
run the controller with real model decisions, and score inspected originals,
the final supported claim, missing-source disclosure and input tokens.

The messenger cases distinguish browsing a chat by its ID from finding a literal ID in the text of messages. Render them locally from the repository root.

```sh
PYTHONPATH=backend/orchestrator LLM_BASE_URL=http://127.0.0.1:11434/v1 \
  LLM_CHAT_MODEL_SMART=qwen4-35b-a3b LLM_CHAT_MODEL_FAST=qwen4-35b-a3b \
  backend/orchestrator/.venv/bin/python evaluations/research_tools/build.py
```
