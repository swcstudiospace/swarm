# XML tag scheme

One scheme, three layers. Every XML surface that describes or carries a
registry tool uses the tag grammar defined here — specified once, in this
document, instead of per layer. The layers already exist in code; this
document is their shared specification, and `swarm/tool_xml.py`'s scheme
validator checks all three mechanically (see "Validator" below).

**Definitions stay JSON.** `agents.json` is the definition of record: its
entries are validated against the JSON Schema contract
(`swarm/schemas/tool.contract.v1.json`) by `swarm/tool_registry.py`, and the
generated contract tests are derived from it. XML is the *envelope* — how a
tool is presented to an agent (prompt layer), listed (catalog layer), and how
the outcome of one call is carried back (result layer). Converting the
definitions themselves to XML would break the schema validation and the
generated tests for no gain: nothing consumes a tool definition as XML.

## Layer 1 — prompt layer

Lives in the generated agent prompts (`prompts/Axx-*.md` and their generated
copies). Two blocks:

### `<TOOL_INVENTORY>` — the tool grammar

```xml
<TOOL_INVENTORY count="N">
<TOOL name=".." owner="..">
<PURPOSE>..</PURPOSE>
<WHEN_TO_USE>..</WHEN_TO_USE>
<WHEN_NOT_TO_USE>..</WHEN_NOT_TO_USE>
<INPUTS>..</INPUTS>
<OUTPUTS>..</OUTPUTS>
<SIDE_EFFECT_TIER>..</SIDE_EFFECT_TIER>
<IDEMPOTENT>..</IDEMPOTENT>
<TIMEOUT_S>..</TIMEOUT_S>
<FAILURE_HANDLING>..</FAILURE_HANDLING>
<EXAMPLE><![CDATA[ .. ]]></EXAMPLE>
</TOOL>
</TOOL_INVENTORY>
```

Rules:

- `count` equals the number of `<TOOL>` children. `<TOOL>` carries `name`
  and `owner` attributes; no other element may appear inside
  `<TOOL_INVENTORY>`.
- Every `<TOOL>` has exactly the ten children above, in exactly that order,
  each a text leaf (no nested elements). This tag set is the scheme's prompt
  grammar — no new tags are invented per tool or per agent.
- Payloads (example inputs/outputs) are JSON carried in a CDATA section, and
  CDATA is permitted **only** inside `<EXAMPLE>`.
- DTD and entity declarations (`<!DOCTYPE`, `<!ENTITY`) are forbidden.

### `<registry_tools>` — the per-agent tool list (#153)

```xml
<registry_tools agent="A05" count="N">
<tool name=".." tier=".."/>
</registry_tools>
<tool_use_rule>..</tool_use_rule>
```

Each agent prompt carries exactly one block listing the registry tools that
agent may call (self-closing `<tool name tier/>` elements, names unique,
`count` matching), followed by the `<tool_use_rule>` element stating the
call contract. It is validated by `validate_agent_tools_xml` in
`swarm/tool_xml.py` and pinned by `tests/test_agent_tools_xml.py`.

## Layer 2 — catalog layer

`swarm/tool_xml.py`'s `render_tool_xml` renders the whole registry as one
document (also `python3 -m swarm.tool_registry xml`):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<TOOL_CATALOG count="N">
  <TOOL name=".." owner=".." side_effect_tier=".." timeout_s=".." idempotency="..">
    <PURPOSE>..</PURPOSE>
    <INPUT_SCHEMA>{..}</INPUT_SCHEMA>
    <OUTPUT_SCHEMA>{..}</OUTPUT_SCHEMA>
    <ERRORS>{..}</ERRORS>
    <ENTRYPOINT>..</ENTRYPOINT>
    <HANDLER>..</HANDLER>
  </TOOL>
</TOOL_CATALOG>
```

Rules: tools sorted by name; `count` equals the number of `<TOOL>` children;
every `<TOOL>` carries the five attributes shown and exactly the six
children shown, in that order; schemas and the error list are embedded as
JSON text (the JSON definition, carried — not translated into XML);
`<PURPOSE>` is non-empty. The catalog describes tools; it never carries a
call result.

## Layer 3 — result layer

`swarm/tool_envelope.py` renders and parses one strict envelope per tool
invocation result. Full detail in `docs/tool-envelope.md`; the scheme-level
contract is:

```xml
<TOOL_ENVELOPE version="1">
  <STATUS>succeeded</STATUS>
  <TOOL name=".." owner=".."/>
  <CORRELATION phase=".." step=".." worker=".." attempt=".."/>
  <RESULT>..</RESULT>
  <ERROR code=".." category=".." retryable=".." side_effects="..">..</ERROR>
  <EVIDENCE><ITEM kind=".." ref=".."/></EVIDENCE>
</TOOL_ENVELOPE>
```

Rules: single root, `version="1"`; children are singletons in the fixed
order `STATUS, TOOL, CORRELATION, RESULT, ERROR, EVIDENCE` (`ITEM` repeats
only inside `EVIDENCE`); `STATUS` and `TOOL` are required; `ERROR` is
present exactly when `STATUS` is not `succeeded`; the document is at most
1 MiB (`MAX_ENVELOPE_BYTES`) and at most depth 20 (`MAX_DEPTH`); DOCTYPE,
ENTITY and CDATA markup are forbidden — the layer fails closed on all
three, unlike the prompt layer where CDATA has exactly one sanctioned home.

## Validator

`python3 -m swarm.tool_registry validate-scheme [--format text|json]`
(API: `conformance_report` / `render_conformance_report` in
`swarm/tool_xml.py`) checks all three layers against this scheme over the
full registry inventory:

- **prompt renders** — every agent prompt's `<TOOL_INVENTORY>` grammar
  (missing, unknown, duplicate and mis-nested tags named per tool), tools
  with no `<TOOL>` entry in any inventory, and each `<registry_tools>`
  block via the layer's own validator;
- **catalog output** — the `render_tool_xml` document, per tool;
- **result envelopes** — a success envelope (and an `INVALID_INPUT`
  failure envelope when the tool declares that state) rendered per tool
  through `render_call_result` and checked structurally and by the strict
  parser.

It emits a per-tool conformance report: headline counts overall and per
layer, then every problem named per tool. The report is the migration
backlog for the caller-first migration (prompt producers first, then the
untagged layer, then definition consumers).

**Report-only.** The validator blocks nothing: `validate-scheme` exits 0
with non-conformance reported, and no call path consults it. Enforcement —
refusing a non-conforming render or call — is a separate later step (PR-4)
that turns on only after the migration the report drives has landed.
