# Tool envelope (spec n4)

`swarm/tool_envelope.py` renders and parses one strict XML envelope carrying
the result of a single tool invocation. Malformed XML is a failure, never a
partial success: every rejection raises `EnvelopeError` (a `ValueError`).

## Shape

One root element, fixed child order, `version="1"`:

```xml
<TOOL_ENVELOPE version="1">
  <STATUS>succeeded</STATUS>
  <TOOL name=".." owner=".."/>
  <CORRELATION phase=".." step=".." worker=".." attempt=".."/>
  <RESULT>text</RESULT>
  <ERROR code=".." category=".." retryable=".." side_effects="..">message</ERROR>
  <EVIDENCE><ITEM kind=".." ref=".."/></EVIDENCE>
</TOOL_ENVELOPE>
```

| Element | Required | Notes |
| --- | --- | --- |
| `STATUS` | yes | One of `succeeded`, `failed`, `timed_out`, `cancelled`, `rejected`. |
| `TOOL` | yes | Attributes `name`, `owner` (owner may be empty). |
| `CORRELATION` | no | Optional attributes `phase`, `step`, `worker`, `attempt`; empty values omitted. |
| `RESULT` | no | Text payload; absent when there is no payload. |
| `ERROR` | iff failed | Present exactly when `STATUS` is not `succeeded`. |
| `EVIDENCE` | no | `ITEM` children with `kind` and `ref` attributes. |

## Bounds

- `MAX_ENVELOPE_BYTES = 1_048_576` — UTF-8 size limit, checked on render and parse.
- `MAX_DEPTH = 20` — maximum element nesting depth, checked on parse.
- Children are singletons (only `ITEM` repeats, inside `EVIDENCE`); unknown or
  duplicated child elements are malformed.
- DTD input is rejected before parsing: any case-insensitive `<!doctype`,
  `<!entity`, or `<![` marker anywhere is malformed. Parsing uses
  `ElementTree.fromstring` on bytes so encoding declarations are safe.

## Error taxonomy

`ERROR` attributes: `code` (free-form), `category` (`retryable`, `needs-fix`,
`hitl-blocker`), `retryable` (`true`/`false`), and `side_effects` (`none`,
`applied`, `not-applied`, `unknown`); the element text is the human message.
Render validates these values when present. Parse returns them plus `message`.

Exceptions: `EnvelopeError` base class; `EnvelopeTooLarge` when a bound on
bytes is exceeded; `EnvelopeMalformed` for every other parse rejection.
Render raises plain `ValueError` for an invalid status, a missing `error` on
failure, or an `error` supplied with `succeeded`.

## When to use

Use the envelope as the transport for one invocation result: a caller renders
it, a receiver parses it and branches on `status`/`error` without guessing.
`parse_envelope` returns `status`, `tool`, `correlation`, `result`, `error`,
and `evidence` as plain dicts/lists.

## Default and rollback

The agent call path (`scripts/swarm_tool.py call`, which the omp `swarm_tool_call` runs) returns the envelope under
`envelope` by default, next to the plain `result`; omp shows the model the envelope and keeps `result` in `details`.
`--output-format json` or `SWARM_TOOL_OUTPUT_FORMAT=json` turns it off. `python3 -m swarm.tool_registry call` stays JSON
unless asked. A failure carries the whole result as canonical JSON in `RESULT` as well as the structured `ERROR`, because
`ERROR` has no place for a failure's own fields (`field`, `reason`, `target`): without them an agent could not correct
the call. `tests/test_loop_harness.py` pins that an agent learns the same from a result in either format.

## Relationship to the tool catalog

`swarm/tool_xml.py` renders a `TOOL_CATALOG` describing every registered tool
(name, purpose, schemas, entrypoint). The catalog describes tools; an envelope
carries the outcome of one call to one tool. They share an XML dialect but
different roots, audiences, and lifetimes.

## Relationship to the XML tag scheme

This envelope is layer 3 (the result layer) of the shared XML tag scheme
specified in `docs/xml-tag-scheme.md`, alongside the prompt layer
(`TOOL_INVENTORY` / `registry_tools`) and the catalog layer (`TOOL_CATALOG`).
`python3 -m swarm.tool_registry validate-scheme` checks all three layers
against that scheme and emits the per-tool conformance report; it is
report-only and blocks nothing.
