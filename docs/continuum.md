# Continuum: loop-free conventions

A **continuum** is repetition written without a loop statement, in one of two forms:

- **Data traversal:** a comprehension, iterator adapter or array method walks a collection.
- **Explicit-state step:** a step function takes the current state and returns the next state or a final answer. Where the states form a lifecycle, a chart file decides which transitions are legal, not control flow in the code.

First-party source has no `for`, `while`, `do` or `loop` statements. The [loop gate](#loop-gate) enforces this.

## Which idiom to use

1. Use the language's own traversal first: comprehensions, `any`/`all`/`next`/`sum` and `itertools` in Python; array methods in TypeScript; iterator adapters in Rust.
2. Use a kernel only for what those cannot say: an effect per item, an early exit that carries a value, repetition until a condition, or a state machine.
3. Do not use recursion to traverse data in Python: CPython has no tail calls.

Package modules use the helpers below for effects and repetition. Modules that must load standalone (no intra-package import) use the same continuum forms directly with stdlib iterators: `all((apply(item) or True) for item in items)` for an effect per item and `all(iter(step, False))` for repetition until `step` returns `False`. A recursive walk that must spend no extra Python frame per level (schema comparison, AsyncAPI message expansion, Tarjan, Falco macro expansion) keeps a C-level `deque(map/starmap(...), maxlen=0)` drain at the call site; the kernel helpers add a generator frame, which would lower the recursion ceiling and change behaviour on deep inputs.

## Kernels

### Python: `swarm/continuum/kernel.py`

| API | Does |
|---|---|
| `each(apply, items)` | calls `apply(item)` for every item, in order |
| `each_star(apply, items)` | `each` for tuple items, passed as separate arguments |
| `first(step, items)` | first non-`None` answer of `step`; later items are not visited |
| `first_star(step, items)` | `first` for tuple items |
| `unfold(step)` | calls `step()` until it returns something other than `None` |
| `emit_while(more, emit)` | lazily yields from `emit()` while `more()` holds |
| `drive(step, state, observe=None)` | advances `state` until `step` returns `Land(value)`, then returns `value`; `observe(before, after)` sees each non-final transition |

The stack stays flat, and a `StopIteration` raised by a step surfaces as `RuntimeError` instead of ending the walk silently.

### TypeScript: `omp/src/continuum.ts`

Local to the omp extension, so `omp/` imports nothing from outside itself.

| API | Does |
|---|---|
| `unfold(step)` | calls `step()` until it returns something other than `undefined`; throws `RangeError` after 2^52 steps |
| `unfoldAsync(step)` | async `unfold`; each step starts after the previous one settles |
| `each(items, visit)` | `for…of` without early exit |
| `first(items, visit)` | `for…of` that stops at the first non-`undefined` result and returns it |
| `walkIndex(start, end, step)` | index walk where `step(index)` returns the next index, or `undefined` to stop; returns where it stopped |
| `iterate(next)` | iterator over `next()` results until it returns `undefined` |

### Rust: `crates/gsd-continuum`

All run in constant stack and allocate nothing.

| API | Does |
|---|---|
| `unfold(step)` | calls `step` until it returns `Some` |
| `fold_until(state, step)` | threads owned `state` until `step` returns `ControlFlow::Break` |
| `drive(state, step).await` | async `fold_until`; a pending step yields to the executor |
| `try_unfold(step)` | `unfold` for steps that can fail or break (the `Step` trait: `ControlFlow`, or `ControlFlow` inside `Result` or `Option`) |
| `try_each(items, step)` | runs `step` per item until one stops |
| `try_drive(state, step).await` | `drive` whose first error ends the repetition |
| `try_fold_async(items, state, step).await` | awaits `step` per item, threading `state`, until one breaks or fails |

## Chart files

Charts are `swarm.chart.v1` JSON files under `swarm/continuum/charts/`. To change which transitions are legal, change the chart.

| Chart | Describes | Read by |
|---|---|---|
| `task.chart.json` | task states | Python (`swarm/taskstore.py`, `swarm/dataplane/statechart.py`), Rust (`gsd-route`, also used by `gsd-server`) and JavaScript (`swarm/continuum/task-state.machine.mjs`) |
| `run.chart.json` | run lifecycle: events and wait kinds | Python (`swarm/lifecycle.py`) |
| `stage.chart.json` | workflow stages, verdicts and holds | Python (`swarm/scheduler_ports.py`) |

The task store builds `LEGAL_TRANSITIONS` from `task.chart.json`, and the data-plane statechart builds its source sets from it; `tests/ts/task_statechart.test.ts` checks the XState chart against the store.

## Loop gate

```bash
python3 scripts/_check_no_loops.py            # fail on any loop statement (CI runs this)
python3 scripts/_check_no_loops.py --list     # every loop statement as path:line: kind
```

**First-party source** is git-tracked Python, TypeScript/JavaScript and Rust. Tests (including Rust `#[cfg(test)]` and `#[test]` items), fixtures, benches, type declarations, build output, and generated and vendored code are excluded. Comprehensions, iterator adapters and array methods are not loop statements.

**Zero.** No first-party file may contain a loop statement. There is no per-file allowance: each one is printed as `path:line: kind loop statement` and fails the gate.

| Exit code | Meaning |
|---|---|
| 0 | clean (`--list` also exits 0) |
| 1 | a loop statement was found |
| 2 | the scan failed (a source file could not be read or parsed, or git failed), or the arguments are wrong |
