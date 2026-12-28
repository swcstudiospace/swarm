//! The read-only `orch_status` route as a pure function over a JSON request (P5 slice 2 unit 4,
//! D-P5-11).
//!
//! The host reads the Task Store with sqlx and sends the rows in one request object. This module
//! shapes the answer exactly as `orch_status.py` does and reads no database, file or clock, so it
//! compiles for `wasm32-unknown-unknown`. The wire forms are [`orch_status_invoke`]
//! (request bytes in, reply bytes out) and [`decode_reply_wire`] (the host's side of the reply).

use std::collections::HashMap;

use gsd_codes::ErrorCode;

use crate::{
    check_safe_id, count_state, empty_status, finish, history_fields, jstr, obj_get,
    parse_json_no_duplicates, parse_json_request, presence_for, push_indent, push_latest, py_float,
    satisfied_ids, status_list, status_row, to_python_json, write_str, write_value, Fields, Json,
    LatestRow, Reply, SeamError, StatusRow, Task, MAX_JSON_DEPTH,
};

/// Verdict rows of the request, keyed by task id.
type Verdicts<'a> = HashMap<&'a str, &'a [Json]>;

/// The request fields every mode reads: the caller, the resolved correlation and the store paths.
struct Header<'a> {
    agent: &'a str,
    script: &'a str,
    correlation: Option<&'a str>,
    db_path: &'a str,
    swarm_dir: &'a str,
    events: i64,
    now_wall: f64,
    event_walls: Vec<(String, Vec<f64>)>,
}

/// Builds the input error for a request field that is absent or has the wrong type.
fn bad_field(name: &str) -> SeamError {
    SeamError::new(
        ErrorCode::Input,
        format!("request field {name} is missing or has the wrong type"),
    )
}

/// Builds the contract error for a reply that does not match the wire shape.
fn wire_error(message: &str) -> SeamError {
    SeamError::new(ErrorCode::Contract, message)
}

fn object_of<'a>(value: &'a Json, name: &str) -> Result<&'a [(String, Json)], SeamError> {
    match value {
        Json::Obj(fields) => Ok(fields.as_slice()),
        _ => Err(bad_field(name)),
    }
}

fn str_of<'a>(fields: &'a [(String, Json)], key: &str) -> Result<&'a str, SeamError> {
    str_of_named(fields, key, key)
}

fn str_of_named<'a>(
    fields: &'a [(String, Json)],
    key: &str,
    name: &str,
) -> Result<&'a str, SeamError> {
    match obj_get(fields, key) {
        Some(Json::Str(text)) => Ok(text.as_str()),
        _ => Err(bad_field(name)),
    }
}

fn int_of(fields: &[(String, Json)], key: &str) -> Result<i64, SeamError> {
    match obj_get(fields, key) {
        Some(Json::Int(number)) => Ok(*number),
        _ => Err(bad_field(key)),
    }
}

fn list_of<'a>(fields: &'a [(String, Json)], key: &str) -> Result<&'a [Json], SeamError> {
    list_of_named(fields, key, key)
}

fn list_of_named<'a>(
    fields: &'a [(String, Json)],
    key: &str,
    name: &str,
) -> Result<&'a [Json], SeamError> {
    match obj_get(fields, key) {
        Some(Json::Arr(items)) => Ok(items.as_slice()),
        _ => Err(bad_field(name)),
    }
}

fn has_duplicate_keys_at(value: &Json, depth: usize) -> bool {
    // A branch deeper than MAX_JSON_DEPTH reports true (invalid JSON) here
    // rather than being silently pruned, so encode's duplicate check does
    // not mask a depth fault behind ``ensure_finite_at`` running later.
    let mut stack: Vec<(&Json, usize)> = vec![(value, depth)];
    gsd_continuum::unfold(|| {
        let Some((item, depth)) = stack.pop() else {
            return Some(false);
        };
        if depth > MAX_JSON_DEPTH {
            return Some(true);
        }
        match item {
            Json::Obj(fields) => {
                let mut seen = std::collections::HashSet::new();
                let duplicated = fields.iter().any(|(key, child)| {
                    let duplicate = !seen.insert(key.as_str());
                    if !duplicate {
                        stack.push((child, depth + 1));
                    }
                    duplicate
                });
                if duplicated {
                    return Some(true);
                }
            }
            Json::Arr(items) => stack.extend(items.iter().map(|item| (item, depth + 1))),
            _ => {}
        }
        None
    })
}

const KNOWN_REQUEST_FIELDS: [&str; 12] = [
    "mode",
    "agent",
    "script",
    "correlation",
    "db_path",
    "swarm_dir",
    "events",
    "tasks",
    "verdicts",
    "history",
    "now_wall",
    "event_walls",
];

/// Whole-value wire checks over known fields only: unknown top-level keys
/// are ignored entirely, wire checks included, as they historically were
/// for field semantics. A non-object request is checked whole (depth 0).
fn reject_known_fields(request: &Json) -> Result<(), SeamError> {
    match request {
        Json::Obj(fields) => {
            let mut seen = std::collections::HashSet::new();
            fields.iter().try_for_each(|(key, value)| {
                if KNOWN_REQUEST_FIELDS.contains(&key.as_str()) {
                    if !seen.insert(key.as_str()) {
                        reject_duplicate_keys_at(value, 1)?;
                        return Err(SeamError::new(ErrorCode::Input, "invalid JSON"));
                    }
                    reject_deep_or_nonfinite_at(value, 1)?;
                    reject_duplicate_keys_at(value, 1)?;
                }
                Ok(())
            })
        }
        _ => {
            reject_deep_or_nonfinite_at(request, 0)?;
            reject_duplicate_keys_at(request, 0)
        }
    }
}

/// Mirrors Python ``_check_i64`` on the decode path: every node deeper than
/// [`MAX_JSON_DEPTH`] and every non-finite float in the value is
/// ``invalid JSON``. An overflow literal such as ``1e999`` parses to a
/// non-finite float, so it is rejected here too.
fn reject_deep_or_nonfinite(value: &Json) -> Result<(), SeamError> {
    reject_deep_or_nonfinite_at(value, 0)
}

fn reject_deep_or_nonfinite_at(value: &Json, depth: usize) -> Result<(), SeamError> {
    let invalid = || SeamError::new(ErrorCode::Input, "invalid JSON");
    let mut stack: Vec<(&Json, usize)> = vec![(value, depth)];
    gsd_continuum::unfold(|| {
        let Some((item, depth)) = stack.pop() else {
            return Some(Ok(()));
        };
        if depth > MAX_JSON_DEPTH {
            return Some(Err(invalid()));
        }
        match item {
            Json::Float(number) if !number.is_finite() => return Some(Err(invalid())),
            Json::Arr(items) => stack.extend(items.iter().map(|item| (item, depth + 1))),
            Json::Obj(fields) => stack.extend(fields.iter().map(|(_, item)| (item, depth + 1))),
            _ => {}
        }
        None
    })
}

fn reject_duplicate_keys_at(value: &Json, depth: usize) -> Result<(), SeamError> {
    if has_duplicate_keys_at(value, depth) {
        return Err(SeamError::new(ErrorCode::Input, "invalid JSON"));
    }
    Ok(())
}

/// A wall-clock number as `(value, was_int, original_int)`: the int spelling must
/// survive a decode/encode round-trip, since Python's `json.dumps` renders `5` and
/// `5.0` differently (the host may send either), and an int beyond 2^53 has no
/// exact f64 form to re-render from.
fn wall_number(value: &Json) -> Option<(f64, bool, Option<i64>)> {
    match value {
        Json::Int(number) => Some((*number as f64, true, Some(*number))),
        Json::Float(number) => Some((*number, false, None)),
        _ => None,
    }
}

/// The `now_wall` request field: the host's system time in epoch seconds. Absent or
/// null means no signals were harvested, so the lanes read as unknown whatever it is.
fn now_wall_of(fields: &[(String, Json)]) -> Result<f64, SeamError> {
    Ok(now_wall_value(fields)?.0)
}

fn now_wall_value(fields: &[(String, Json)]) -> Result<(f64, bool, Option<i64>), SeamError> {
    match obj_get(fields, "now_wall") {
        None | Some(Json::Null) => Ok((0.0, false, None)),
        Some(value) => wall_number(value).ok_or_else(|| bad_field("now_wall")),
    }
}

/// The `event_walls` request field: heartbeat/activity walls per lane, harvested by
/// the host from the run log. Absent or null is no signals; a present field must be
/// an object of task id to wall lists, like the Python lane map.
fn event_walls_of(fields: &[(String, Json)]) -> Result<Vec<(String, Vec<f64>)>, SeamError> {
    Ok(event_walls_value(fields)?.0)
}

type EventWalls = (
    Vec<(String, Vec<f64>)>,
    Vec<(String, Vec<bool>)>,
    Vec<(String, Vec<Option<i64>>)>,
);

/// Like [`event_walls_of`] plus, per wall, whether the host sent it as a JSON int.
fn event_walls_value(fields: &[(String, Json)]) -> Result<EventWalls, SeamError> {
    let entries = match obj_get(fields, "event_walls") {
        None | Some(Json::Null) => return Ok((Vec::new(), Vec::new(), Vec::new())),
        Some(Json::Obj(entries)) => entries,
        _ => return Err(bad_field("event_walls")),
    };
    let mut walls = Vec::with_capacity(entries.len());
    let mut was_int = Vec::with_capacity(entries.len());
    let mut ints = Vec::with_capacity(entries.len());
    entries.iter().try_for_each(|(lane, values)| {
        let Json::Arr(values) = values else {
            return Err(bad_field("event_walls"));
        };
        let mut lane_walls = Vec::with_capacity(values.len());
        let mut lane_flags = Vec::with_capacity(values.len());
        let mut lane_ints = Vec::with_capacity(values.len());
        values.iter().try_for_each(|value| {
            let Some((wall, is_int, original)) = wall_number(value) else {
                return Err(bad_field("event_walls"));
            };
            lane_walls.push(wall);
            lane_flags.push(is_int);
            lane_ints.push(original);
            Ok(())
        })?;
        walls.push((lane.clone(), lane_walls));
        was_int.push((lane.clone(), lane_flags));
        ints.push((lane.clone(), lane_ints));
        Ok(())
    })?;
    Ok((walls, was_int, ints))
}

fn row_fields(row: &Json, name: &str) -> Result<Fields, SeamError> {
    match row {
        Json::Obj(fields) => Ok(fields.clone()),
        _ => Err(bad_field(name)),
    }
}

/// Groups the `verdicts` entries by task id; a task id may appear once.
fn verdicts_of(entries: &[Json]) -> Result<Verdicts<'_>, SeamError> {
    let mut grouped: Verdicts<'_> = HashMap::new();
    entries.iter().try_for_each(|entry| {
        let fields = object_of(entry, "verdicts")?;
        let task_id = str_of(fields, "task_id")?;
        let rows = list_of(fields, "rows")?;
        if grouped.insert(task_id, rows).is_some() {
            return Err(SeamError::new(
                ErrorCode::Input,
                "request field verdicts has a duplicate task entry",
            ));
        }
        Ok(())
    })?;
    Ok(grouped)
}

/// The latest verdict row per gate for `task_id`, rows taken in the order the host sent them.
fn latest_for(verdicts: &Verdicts<'_>, task_id: &str) -> Result<Vec<LatestRow>, SeamError> {
    let mut latest: Vec<LatestRow> = Vec::new();
    if let Some(rows) = verdicts.get(task_id) {
        rows.iter()
            .try_for_each(|row| push_latest(&mut latest, row_fields(row, "verdicts rows")?))?;
    }
    Ok(latest)
}

/// Answers an `orch_status` request object with the Python-shaped reply.
///
/// Request schema (keys in any order; every key is required unless noted):
/// - `mode`: `"list"` or `"history"`; any other value is an input error.
/// - `agent`, `script`, `db_path`, `swarm_dir`: strings.
/// - `correlation`: a string or null. A non-empty string must pass [`check_safe_id`] in list mode;
///   history mode ignores it.
/// - `events`: integer, the run-log count the host computed (list mode; `0` in history mode).
/// - `tasks`: list of task rows in SQL order (list mode; ignored in history mode).
/// - `verdicts`: list of `{"task_id": string, "rows": [row, ...]}` with the rows already filtered by
///   `ts >= since` and ordered by id. Each task the reply needs has one entry.
/// - `history`: `{"task_id": string, "task": row or null, "transitions": [row, ...]}`, required in
///   history mode and ignored in list mode.
/// - `now_wall`: the host's system time in epoch seconds, and `event_walls`: heartbeat/activity
///   walls per lane harvested by the host from the run log. Both are optional (list mode only):
///   absent or null is no signals, and every lane reads as unknown.
///
/// A row is a JSON object keyed by the Task Store column names. Its `task_id` must pass
/// [`check_safe_id`] in history mode; an absent task row is an `E-INPUT` `unknown task` error.
pub fn orch_status_reply(request: &Json) -> Result<Reply, SeamError> {
    reject_known_fields(request)?;
    let fields = object_of(request, "request")?;
    let mode = str_of(fields, "mode")?;
    let header = Header {
        agent: str_of(fields, "agent")?,
        script: str_of(fields, "script")?,
        correlation: match obj_get(fields, "correlation") {
            Some(Json::Str(text)) => Some(text.as_str()),
            Some(Json::Null) => None,
            _ => return Err(bad_field("correlation")),
        },
        db_path: str_of(fields, "db_path")?,
        swarm_dir: str_of(fields, "swarm_dir")?,
        events: int_of(fields, "events")?,
        now_wall: now_wall_of(fields)?,
        event_walls: event_walls_of(fields)?,
    };
    let verdicts = verdicts_of(list_of(fields, "verdicts")?)?;
    match mode {
        "list" => list_reply(fields, &verdicts, &header),
        "history" => history_reply(fields, &verdicts, &header),
        _ => Err(SeamError::new(
            ErrorCode::Input,
            "request field mode must be \"list\" or \"history\"",
        )),
    }
}

/// `orch_status` with no `--history`: the task table for one correlation, or every task.
fn list_reply(
    fields: &[(String, Json)],
    verdicts: &Verdicts<'_>,
    header: &Header<'_>,
) -> Result<Reply, SeamError> {
    if let Some(id) = header.correlation.filter(|id| !id.is_empty()) {
        check_safe_id(id, "correlation id")?;
    }
    let tasks = list_of(fields, "tasks")?
        .iter()
        .map(|row| Task::from_row(row_fields(row, "tasks")?))
        .collect::<Result<Vec<_>, _>>()?;
    if tasks.is_empty() {
        let answer = empty_status(header.correlation, header.db_path, header.swarm_dir);
        return Ok(finish(answer, header.agent, header.script));
    }
    let satisfied = satisfied_ids(&tasks);
    let mut counts: Vec<(String, i64)> = Vec::new();
    let rows = tasks
        .iter()
        .map(|task| {
            count_state(&mut counts, &task.state);
            let latest = latest_for(verdicts, &task.task_id)?;
            status_row(task, &latest, &satisfied)
        })
        .collect::<Result<Vec<StatusRow>, SeamError>>()?;
    let presence = presence_for(&tasks, &header.event_walls, header.now_wall);
    let answer = status_list(
        header.correlation,
        &rows,
        &counts,
        header.events,
        header.db_path,
        header.swarm_dir,
        &presence,
    );
    Ok(finish(answer, header.agent, header.script))
}

/// `orch_status --history TASK`: transitions, latest verdicts and missing gate reasons of one task.
fn history_reply(
    fields: &[(String, Json)],
    verdicts: &Verdicts<'_>,
    header: &Header<'_>,
) -> Result<Reply, SeamError> {
    let history = match obj_get(fields, "history") {
        Some(Json::Obj(history)) => history.as_slice(),
        _ => return Err(bad_field("history")),
    };
    let task_id = str_of_named(history, "task_id", "history.task_id")?;
    check_safe_id(task_id, "task id")?;
    let task_row = match obj_get(history, "task") {
        Some(Json::Null) => None,
        Some(Json::Obj(row)) => Some(row.clone()),
        _ => return Err(bad_field("history.task")),
    };
    let row = task_row
        .ok_or_else(|| SeamError::new(ErrorCode::Input, "unknown task for history.task_id"))?;
    let task = Task::from_row(row)?;
    let transitions = list_of_named(history, "transitions", "history.transitions")?
        .iter()
        .map(|row| row_fields(row, "history.transitions").map(Json::Obj))
        .collect::<Result<Vec<_>, _>>()?;
    let latest = latest_for(verdicts, task_id)?;
    let answer = history_fields(task_id, transitions, latest, &task)?;
    Ok(finish(answer, header.agent, header.script))
}

/// Encodes a reply as the wire object `{"exit_code": n, "stdout": "..."}`.
fn encode_reply(reply: &Reply) -> String {
    to_python_json(&Json::Obj(vec![
        (
            "exit_code".to_string(),
            Json::Int(i64::from(reply.exit_code)),
        ),
        ("stdout".to_string(), jstr(&reply.stdout)),
    ]))
}

/// The guest entry: UTF-8 request bytes in, encoded reply bytes out.
///
/// Invalid UTF-8, invalid JSON and any request that breaks the schema of [`orch_status_reply`]
/// are `E-INPUT`. Messages name the field and never echo the input value.
pub fn orch_status_invoke(input: &[u8]) -> Result<Vec<u8>, SeamError> {
    let text = std::str::from_utf8(input)
        .map_err(|_| SeamError::new(ErrorCode::Input, "request is not valid UTF-8"))?;
    // Unknown top-level fields are ignored on this path too (duplicate
    // keys and oversize ints in them included), but excess depth still
    // rejects: the parser bounds every value, unknown included, so deep
    // nesting is invalid JSON instead of a stack overflow. Known-field
    // faults still reject, via the parser here and the scoped wire
    // checks in orch_status_reply.
    let request = parse_json_request(text)?;
    let reply = orch_status_reply(&request)?;
    Ok(encode_reply(&reply).into_bytes())
}

/// Decodes the reply wire object written by [`orch_status_invoke`].
///
/// Anything other than an object with exactly an integer `exit_code` and a string `stdout` is
/// `E-CONTRACT`.
pub fn decode_reply_wire(bytes: &[u8]) -> Result<Reply, SeamError> {
    let text = std::str::from_utf8(bytes).map_err(|_| wire_error("reply is not valid UTF-8"))?;
    let value =
        parse_json_no_duplicates(text).map_err(|_| wire_error("reply is not valid JSON"))?;
    reject_deep_or_nonfinite(&value).map_err(|_| wire_error("reply is not valid JSON"))?;
    let Json::Obj(fields) = &value else {
        return Err(wire_error("reply must be a JSON object"));
    };
    if fields.len() != 2 {
        return Err(wire_error("reply must hold exactly exit_code and stdout"));
    }
    let exit = match obj_get(fields, "exit_code") {
        Some(Json::Int(number)) => *number,
        _ => return Err(wire_error("reply exit_code must be an integer")),
    };
    let exit_code =
        i32::try_from(exit).map_err(|_| wire_error("reply exit_code is out of range"))?;
    let stdout = match obj_get(fields, "stdout") {
        Some(Json::Str(text)) => text.clone(),
        _ => return Err(wire_error("reply stdout must be a string")),
    };
    Ok(Reply { exit_code, stdout })
}

/// The mode of an [`OrchStatusRequest`]: the two modes this boundary serves. Write modes
/// dispatched by `invoke::core_invoke` are not modes here and decode as an input error.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OrchStatusMode {
    List,
    History,
}

impl OrchStatusMode {
    /// The wire spelling of the mode.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::List => "list",
            Self::History => "history",
        }
    }
}

/// One `verdicts` entry: the verdict rows of one task, in the order the host sent them.
#[derive(Debug, Clone, PartialEq)]
pub struct VerdictEntry<'a> {
    pub task_id: &'a str,
    pub rows: &'a [Json],
}

/// The `history` object of a history-mode request.
#[derive(Debug, Clone, PartialEq)]
pub struct HistoryRequest<'a> {
    pub task_id: &'a str,
    /// The task row fields, or `None` when the host sent `task: null`.
    pub task: Option<&'a [(String, Json)]>,
    pub transitions: &'a [Json],
}

/// The typed request of [`orch_status_reply`]: the fields every mode reads, plus the
/// mode's own (`tasks` in list mode, `history` in history mode; the other is empty/`None`).
/// Schema: `schemas/orch_status_invoke.v1.json`.
#[derive(Debug, Clone, PartialEq)]
pub struct OrchStatusRequest<'a> {
    pub mode: OrchStatusMode,
    pub agent: &'a str,
    pub script: &'a str,
    pub correlation: Option<&'a str>,
    pub db_path: &'a str,
    pub swarm_dir: &'a str,
    pub events: i64,
    /// Task rows (list mode only; empty in history mode, where decode requires it empty).
    pub tasks: &'a [Json],
    pub verdicts: Vec<VerdictEntry<'a>>,
    /// The history object (history mode only; `None` in list mode, where decode requires it `None`).
    pub history: Option<HistoryRequest<'a>>,
    pub now_wall: f64,
    /// Whether `now_wall` arrived as a JSON int (renders `5`, not `5.0`).
    pub now_wall_is_int: bool,
    /// The original `now_wall` int when it arrived as one: an int beyond 2^53
    /// has no exact f64 form, so the spelling is kept alongside the value.
    pub now_wall_int: Option<i64>,
    pub event_walls: Vec<(String, Vec<f64>)>,
    /// Per-wall int flags parallel to `event_walls` (same shape; encode
    /// rejects a missing or lane/length-mismatched entry as invalid JSON).
    pub event_walls_is_int: Vec<(String, Vec<bool>)>,
    /// Per-wall original ints parallel to `event_walls` (`None` for a float wall).
    pub event_walls_int: Vec<(String, Vec<Option<i64>>)>,
}

/// Decodes a request object into [`OrchStatusRequest`], with the same helpers, validation
/// order and error messages as [`orch_status_reply`]: header fields, then `verdicts`
/// (a duplicate task entry fails there), then the mode value, then the mode's own fields
/// (`tasks` items in list mode; `history`, its `task_id`, `task` and `transitions` items
/// in history mode). Semantic checks (safe ids, row columns, unknown task) stay with the
/// engine; this is the structural typed form of the schema.
pub fn decode_request(request: &Json) -> Result<OrchStatusRequest<'_>, SeamError> {
    reject_known_fields(request)?;
    let fields = object_of(request, "request")?;
    let mode = str_of(fields, "mode")?;
    let agent = str_of(fields, "agent")?;
    let script = str_of(fields, "script")?;
    let correlation = match obj_get(fields, "correlation") {
        Some(Json::Str(text)) => Some(text.as_str()),
        Some(Json::Null) => None,
        _ => return Err(bad_field("correlation")),
    };
    let db_path = str_of(fields, "db_path")?;
    let swarm_dir = str_of(fields, "swarm_dir")?;
    let events = int_of(fields, "events")?;
    let (now_wall, now_wall_is_int, now_wall_int) = now_wall_value(fields)?;
    let (event_walls, event_walls_is_int, event_walls_int) = event_walls_value(fields)?;
    let mut verdicts: Vec<VerdictEntry<'_>> = Vec::new();
    list_of(fields, "verdicts")?.iter().try_for_each(|entry| {
        let entry_fields = object_of(entry, "verdicts")?;
        let task_id = str_of(entry_fields, "task_id")?;
        let rows = list_of(entry_fields, "rows")?;
        rows.iter()
            .try_for_each(|row| object_of(row, "verdicts rows").map(drop))?;
        if verdicts
            .iter()
            .any(|seen: &VerdictEntry<'_>| seen.task_id == task_id)
        {
            return Err(SeamError::new(
                ErrorCode::Input,
                "request field verdicts has a duplicate task entry",
            ));
        }
        verdicts.push(VerdictEntry { task_id, rows });
        Ok(())
    })?;
    let (mode, tasks, history) = match mode {
        "list" => {
            // The opposite-mode field carries no data in a canonical request;
            // anything but absent/null here would be silently lost on encode.
            match obj_get(fields, "history") {
                None | Some(Json::Null) => {}
                Some(_) => return Err(bad_field("history")),
            }
            let tasks = list_of(fields, "tasks")?;
            tasks
                .iter()
                .try_for_each(|row| object_of(row, "tasks").map(drop))?;
            (OrchStatusMode::List, tasks, None)
        }
        "history" => {
            match obj_get(fields, "tasks") {
                None => {}
                Some(Json::Arr(items)) if items.is_empty() => {}
                Some(_) => return Err(bad_field("tasks")),
            }
            let history = match obj_get(fields, "history") {
                Some(Json::Obj(history)) => history.as_slice(),
                _ => return Err(bad_field("history")),
            };
            let task_id = str_of_named(history, "task_id", "history.task_id")?;
            let task = match obj_get(history, "task") {
                Some(Json::Null) => None,
                Some(Json::Obj(row)) => Some(row.as_slice()),
                _ => return Err(bad_field("history.task")),
            };
            let transitions = list_of_named(history, "transitions", "history.transitions")?;
            transitions
                .iter()
                .try_for_each(|row| object_of(row, "history.transitions").map(drop))?;
            (
                OrchStatusMode::History,
                &[] as &[Json],
                Some(HistoryRequest {
                    task_id,
                    task,
                    transitions,
                }),
            )
        }
        _ => {
            return Err(SeamError::new(
                ErrorCode::Input,
                "request field mode must be \"list\" or \"history\"",
            ));
        }
    };
    Ok(OrchStatusRequest {
        mode,
        agent,
        script,
        correlation,
        db_path,
        swarm_dir,
        events,
        tasks,
        verdicts,
        history,
        now_wall,
        now_wall_is_int,
        now_wall_int,
        event_walls,
        event_walls_is_int,
        event_walls_int,
    })
}

/// Every float in `value` must be finite: NaN/Infinity render as the non-JSON tokens
/// `NaN`/`Infinity`, which [`parse_json`] (and Python's strict decoder) reject, so a
/// typed request carrying one cannot be put on the wire.
fn nonfinite_error() -> SeamError {
    SeamError::new(ErrorCode::Input, "request contains a non-finite number")
}

/// Iterative finite check bounded by the parser's depth guarantee, so a
/// programmatically built deeply nested row fails with `E-INPUT` instead of
/// overflowing the stack.
fn ensure_finite_at(root: &Json, depth: usize) -> Result<(), SeamError> {
    let mut stack: Vec<(&Json, usize)> = vec![(root, depth)];
    gsd_continuum::unfold(|| {
        let Some((value, depth)) = stack.pop() else {
            return Some(Ok(()));
        };
        if matches!(value, Json::Float(number) if !number.is_finite()) {
            return Some(Err(nonfinite_error()));
        }
        if depth > MAX_JSON_DEPTH {
            return Some(Err(SeamError::new(ErrorCode::Input, "invalid JSON")));
        }
        match value {
            Json::Arr(items) => stack.extend(items.iter().map(|item| (item, depth + 1))),
            Json::Obj(fields) => stack.extend(fields.iter().map(|(_, item)| (item, depth + 1))),
            _ => {}
        }
        None
    })
}

fn wall_text_int(wall: f64, was_int: bool, int_value: Option<i64>) -> Result<String, SeamError> {
    // The split (wall, was_int, int) triple must agree, as decode supplies it:
    // an int spelling renders only when was_int holds and wall is that int's
    // f64 form, and was_int without a stored int renders only from an
    // integral wall below 2^53 (at/above it an f64 cannot name the int).
    let inconsistent = || SeamError::new(ErrorCode::Input, "invalid JSON");
    match int_value {
        Some(number) => {
            if !was_int || wall != number as f64 {
                return Err(inconsistent());
            }
            Ok(number.to_string())
        }
        None if was_int => {
            // abs < 2^53 bounds the cast below to i64 range, and -0.0 is
            // rejected explicitly: it passes fract/abs and casts to 0,
            // silently changing the spelling. The exact round-trip check
            // verifies the cast really names this wall (0.0 == -0.0, hence
            // the sign check above cannot be folded into it). NaN/inf
            // fail fract/abs here too.
            if wall.fract() != 0.0
                || wall.abs() >= 9007199254740992.0
                || (wall == 0.0 && wall.is_sign_negative())
            {
                return Err(inconsistent());
            }
            let cast = wall as i64;
            if cast as f64 != wall {
                return Err(inconsistent());
            }
            Ok(cast.to_string())
        }
        None => Ok(py_float(wall)),
    }
}

fn field_sep(out: &mut String, first: &mut bool, level: usize) {
    if !*first {
        out.push(',');
    }
    *first = false;
    out.push('\n');
    push_indent(out, level);
}

fn write_array(values: &[Json], level: usize, out: &mut String) {
    if values.is_empty() {
        out.push_str("[]");
        return;
    }
    out.push('[');
    values.iter().enumerate().for_each(|(index, item)| {
        if index > 0 {
            out.push(',');
        }
        out.push('\n');
        push_indent(out, level + 1);
        write_value(item, level + 1, out);
    });
    out.push('\n');
    push_indent(out, level);
    out.push(']');
}

fn write_fields_obj(fields: &[(String, Json)], level: usize, out: &mut String) {
    if fields.is_empty() {
        out.push_str("{}");
        return;
    }
    out.push('{');
    fields.iter().enumerate().for_each(|(index, (key, item))| {
        if index > 0 {
            out.push(',');
        }
        out.push('\n');
        push_indent(out, level + 1);
        write_str(key, out);
        out.push_str(": ");
        write_value(item, level + 1, out);
    });
    out.push('\n');
    push_indent(out, level);
    out.push('}');
}

/// Renders a typed request in the host builder's key order (`strangler_seam::request_json`),
/// byte for byte what [`decode_request`] reads back. Absent list-mode `history` renders as
/// `null` and history-mode `tasks` as `[]`, as the host sends them (decode rejects a
/// non-empty opposite-mode field, so this canonical form is the only one it accepts).
/// Fails with `E-INPUT` when `now_wall`, an `event_walls` entry, or any
/// row float is non-finite, since that would render non-JSON `NaN`/`Infinity` tokens.
pub fn encode_request(request: &OrchStatusRequest<'_>) -> Result<String, SeamError> {
    // Wire depths (mirroring Parser::value and Python _check_i64): the request
    // object is depth 0, tasks[] rows depth 2, verdicts[]entry>rows[] rows
    // depth 4, history task values and transitions[] rows depth 3. Every
    // check below uses that same counting, so encode, the Rust parser and
    // the Python decoder accept/reject boundary rows identically.
    // Order mirrors ``decode_request`` so encode reports the same first
    // fault as decode for a combined-fault typed request: verdicts (each
    // entry's rows, then its duplicate task id), then the opposite-mode
    // field, then the mode's own rows.
    {
        let mut seen = std::collections::HashSet::new();
        request.verdicts.iter().try_for_each(|entry| {
            entry.rows.iter().try_for_each(|row| {
                object_of(row, "verdicts rows")?;
                reject_duplicate_keys_at(row, 4)
            })?;
            if !seen.insert(entry.task_id) {
                return Err(SeamError::new(
                    ErrorCode::Input,
                    "request field verdicts has a duplicate task entry",
                ));
            }
            Ok(())
        })?;
    }
    match request.mode {
        OrchStatusMode::List if request.history.is_some() => return Err(bad_field("history")),
        OrchStatusMode::History if !request.tasks.is_empty() => return Err(bad_field("tasks")),
        OrchStatusMode::History if request.history.is_none() => return Err(bad_field("history")),
        _ => {}
    }
    match request.mode {
        OrchStatusMode::List => {
            request.tasks.iter().try_for_each(|row| {
                object_of(row, "tasks")?;
                reject_duplicate_keys_at(row, 2)
            })?;
        }
        OrchStatusMode::History => {
            if let Some(history) = &request.history {
                if let Some(task) = history.task {
                    let mut seen = std::collections::HashSet::new();
                    if !task.iter().all(|(key, _)| seen.insert(key.as_str())) {
                        return Err(SeamError::new(ErrorCode::Input, "invalid JSON"));
                    }
                    task.iter()
                        .try_for_each(|(_, value)| reject_duplicate_keys_at(value, 3))?;
                }
                history.transitions.iter().try_for_each(|row| {
                    object_of(row, "history.transitions")?;
                    reject_duplicate_keys_at(row, 3)
                })?;
            }
        }
    }
    {
        let mut seen = std::collections::HashSet::new();
        if !request
            .event_walls
            .iter()
            .all(|(lane, _)| seen.insert(lane.as_str()))
        {
            return Err(SeamError::new(ErrorCode::Input, "invalid JSON"));
        }
    }
    if !request.now_wall.is_finite() {
        return Err(nonfinite_error());
    }
    if request
        .event_walls
        .iter()
        .any(|(_, walls)| walls.iter().any(|wall| !wall.is_finite()))
    {
        return Err(nonfinite_error());
    }
    // Parallel int vectors must match event_walls exactly (lanes in order,
    // per-lane lengths), and every wall triple must agree, both before the
    // row finite checks below and before anything is written: Python
    // _request_value reports wall faults (duplicate lane, non-finite)
    // ahead of row finite faults, so a wall-triple fault combined with a
    // row fault reports invalid JSON first, not halfway through rendering.
    if request.event_walls_is_int.len() != request.event_walls.len()
        || request.event_walls_int.len() != request.event_walls.len()
        || request
            .event_walls
            .iter()
            .zip(&request.event_walls_is_int)
            .zip(&request.event_walls_int)
            .any(|(((lane, walls), (flag_lane, flags)), (int_lane, ints))| {
                lane != flag_lane
                    || lane != int_lane
                    || flags.len() != walls.len()
                    || ints.len() != walls.len()
            })
    {
        return Err(SeamError::new(ErrorCode::Input, "invalid JSON"));
    }
    wall_text_int(
        request.now_wall,
        request.now_wall_is_int,
        request.now_wall_int,
    )?;
    request
        .event_walls
        .iter()
        .zip(&request.event_walls_is_int)
        .zip(&request.event_walls_int)
        .try_for_each(
            |(((_lane, walls), (_flag_lane, flags)), (_int_lane, ints))| {
                walls
                    .iter()
                    .zip(flags)
                    .zip(ints)
                    .try_for_each(|((wall, was_int), int_value)| {
                        wall_text_int(*wall, *was_int, *int_value).map(drop)
                    })
            },
        )?;
    request
        .tasks
        .iter()
        .try_for_each(|row| ensure_finite_at(row, 2))?;
    request
        .verdicts
        .iter()
        .flat_map(|entry| entry.rows)
        .try_for_each(|row| ensure_finite_at(row, 4))?;
    if let Some(history) = &request.history {
        if let Some(task) = history.task {
            task.iter()
                .try_for_each(|(_, value)| ensure_finite_at(value, 3))?;
        }
        history
            .transitions
            .iter()
            .try_for_each(|row| ensure_finite_at(row, 3))?;
    }
    let mut out = String::from("{");
    let mut first = true;
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"mode\": ");
    write_str(request.mode.as_str(), &mut out);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"agent\": ");
    write_str(request.agent, &mut out);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"script\": ");
    write_str(request.script, &mut out);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"correlation\": ");
    match request.correlation {
        Some(text) => write_str(text, &mut out),
        None => out.push_str("null"),
    }
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"db_path\": ");
    write_str(request.db_path, &mut out);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"swarm_dir\": ");
    write_str(request.swarm_dir, &mut out);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"events\": ");
    out.push_str(&request.events.to_string());
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"tasks\": ");
    write_array(request.tasks, 1, &mut out);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"verdicts\": ");
    if request.verdicts.is_empty() {
        out.push_str("[]");
    } else {
        out.push('[');
        request
            .verdicts
            .iter()
            .enumerate()
            .for_each(|(index, entry)| {
                if index > 0 {
                    out.push(',');
                }
                out.push('\n');
                push_indent(&mut out, 2);
                out.push('{');
                out.push('\n');
                push_indent(&mut out, 3);
                out.push_str("\"task_id\": ");
                write_str(entry.task_id, &mut out);
                out.push(',');
                out.push('\n');
                push_indent(&mut out, 3);
                out.push_str("\"rows\": ");
                write_array(entry.rows, 3, &mut out);
                out.push('\n');
                push_indent(&mut out, 2);
                out.push('}');
            });
        out.push('\n');
        push_indent(&mut out, 1);
        out.push(']');
    }
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"history\": ");
    match &request.history {
        None => out.push_str("null"),
        Some(history) => {
            out.push('{');
            out.push('\n');
            push_indent(&mut out, 2);
            out.push_str("\"task_id\": ");
            write_str(history.task_id, &mut out);
            out.push(',');
            out.push('\n');
            push_indent(&mut out, 2);
            out.push_str("\"task\": ");
            match history.task {
                Some(task) => write_fields_obj(task, 2, &mut out),
                None => out.push_str("null"),
            }
            out.push(',');
            out.push('\n');
            push_indent(&mut out, 2);
            out.push_str("\"transitions\": ");
            write_array(history.transitions, 2, &mut out);
            out.push('\n');
            push_indent(&mut out, 1);
            out.push('}');
        }
    }
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"now_wall\": ");
    out.push_str(&wall_text_int(
        request.now_wall,
        request.now_wall_is_int,
        request.now_wall_int,
    )?);
    field_sep(&mut out, &mut first, 1);
    out.push_str("\"event_walls\": ");
    if request.event_walls.is_empty() {
        out.push_str("{}");
    } else {
        out.push('{');
        // Indexed access, not ``zip``: a length/lane mismatch is invalid
        // JSON here too, never a silently truncated rendering.
        request.event_walls.iter().enumerate().try_for_each(
            |(index, (lane, walls))| -> Result<(), SeamError> {
                let flags = request
                    .event_walls_is_int
                    .get(index)
                    .map(|(_, flags)| flags)
                    .ok_or_else(|| SeamError::new(ErrorCode::Input, "invalid JSON"))?;
                let ints = request
                    .event_walls_int
                    .get(index)
                    .map(|(_, ints)| ints)
                    .ok_or_else(|| SeamError::new(ErrorCode::Input, "invalid JSON"))?;
                if index > 0 {
                    out.push(',');
                }
                out.push('\n');
                push_indent(&mut out, 2);
                write_str(lane, &mut out);
                out.push_str(": ");
                if walls.is_empty() {
                    out.push_str("[]");
                } else {
                    out.push('[');
                    walls.iter().enumerate().try_for_each(
                        |(j, wall)| -> Result<(), SeamError> {
                            let was_int = flags
                                .get(j)
                                .copied()
                                .ok_or_else(|| SeamError::new(ErrorCode::Input, "invalid JSON"))?;
                            let original = ints
                                .get(j)
                                .copied()
                                .ok_or_else(|| SeamError::new(ErrorCode::Input, "invalid JSON"))?;
                            if j > 0 {
                                out.push(',');
                            }
                            out.push('\n');
                            push_indent(&mut out, 3);
                            out.push_str(&wall_text_int(*wall, was_int, original)?);
                            Ok(())
                        },
                    )?;
                    out.push('\n');
                    push_indent(&mut out, 2);
                    out.push(']');
                }
                Ok(())
            },
        )?;
        out.push('\n');
        push_indent(&mut out, 1);
        out.push('}');
    }
    out.push_str("\n}");
    Ok(out)
}

/// Encodes a reply as the wire bytes [`decode_reply_wire`] reads back — the same bytes
/// [`orch_status_invoke`] returns for the reply that produced it.
pub fn encode_reply_wire(reply: &Reply) -> Vec<u8> {
    encode_reply(reply).into_bytes()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::parse_json;

    type TestResult = Result<(), String>;

    fn message(error: SeamError) -> String {
        error.message().to_string()
    }

    fn cols(pairs: &[(&str, Json)]) -> Fields {
        pairs
            .iter()
            .map(|(key, value)| (key.to_string(), value.clone()))
            .collect()
    }

    fn task_json(id: &str, state: &str, depends_on: &str) -> Json {
        Json::Obj(cols(&[
            ("task_id", jstr(id)),
            ("state", jstr(state)),
            ("agent_id", jstr("A05")),
            ("dag_depth", Json::Int(1)),
            ("attempt", Json::Int(0)),
            ("rework_loops", Json::Int(0)),
            ("risk_class", jstr("low")),
            ("depends_on", jstr(depends_on)),
            ("notes", jstr("{}")),
            ("outputs", jstr("[]")),
        ]))
    }

    fn verdict_json(id: &str) -> Json {
        Json::Obj(cols(&[
            ("task_id", jstr(id)),
            ("gate", jstr("review")),
            ("verdict", jstr("pass")),
            ("findings", jstr("[]")),
            ("envelope_json", Json::Null),
            ("ts", Json::Float(2.0)),
        ]))
    }

    fn request(mode: &str, tasks: Vec<Json>, verdicts: Vec<Json>, history: Json) -> Json {
        Json::Obj(cols(&[
            ("mode", jstr(mode)),
            ("agent", jstr("A01")),
            ("script", jstr("orch_status")),
            ("correlation", jstr("C1")),
            ("db_path", jstr("/x/tasks.db")),
            ("swarm_dir", jstr("/x")),
            ("events", Json::Int(3)),
            ("tasks", Json::Arr(tasks)),
            ("verdicts", Json::Arr(verdicts)),
            ("history", history),
        ]))
    }

    fn verdict_entry(id: &str) -> Json {
        Json::Obj(cols(&[
            ("task_id", jstr(id)),
            ("rows", Json::Arr(vec![verdict_json(id)])),
        ]))
    }

    /// The reply's stdout as ordered top-level fields.
    fn answer(reply: &Reply) -> Result<Fields, String> {
        match parse_json(reply.stdout.trim_end()).map_err(message)? {
            Json::Obj(fields) => Ok(fields),
            _ => Err("reply stdout is not an object".to_string()),
        }
    }

    fn get(fields: &[(String, Json)], key: &str) -> Result<Json, String> {
        obj_get(fields, key)
            .cloned()
            .ok_or_else(|| format!("missing key {key}"))
    }

    fn get_of(value: &Json, key: &str) -> Result<Json, String> {
        match value {
            Json::Obj(fields) => get(fields, key),
            _ => Err(format!("{key} parent is not an object")),
        }
    }

    fn input_error(result: Result<Reply, SeamError>) -> Result<String, String> {
        match result {
            Ok(_) => Err("expected an error".to_string()),
            Err(error) => {
                assert!(matches!(error.code(), ErrorCode::Input));
                Ok(message(error))
            }
        }
    }

    #[test]
    fn empty_list_gives_the_empty_status_reply_through_the_wire() -> TestResult {
        let bytes = to_python_json(&request("list", Vec::new(), Vec::new(), Json::Null));
        let out = orch_status_invoke(bytes.as_bytes()).map_err(message)?;
        let reply = decode_reply_wire(&out).map_err(message)?;
        let expected = "{\n  \"status\": \"ok\",\n  \"correlation_id\": \"C1\",\n  \"tasks\": [],\n  \"capabilities\": {\n    \"status\": \"unknown\",\n    \"functions\": {\n      \"index\": \"unknown\",\n      \"ledger\": \"unknown\",\n      \"cache\": \"unknown\",\n      \"memory\": \"unknown\",\n      \"docs\": \"unknown\",\n      \"embeddings\": \"unknown\",\n      \"anchor\": \"unknown\"\n    },\n    \"recall_planning\": {\n      \"proceed\": true,\n      \"reason\": null\n    }\n  },\n  \"presence\": {\n    \"graphs\": {},\n    \"lanes\": [],\n    \"waiting_on_lane\": [],\n    \"summary\": \"presence: 0 graph(s), 0 alive / 0 dead / 0 unknown lane(s); 0 waiting-on-lane\"\n  },\n  \"db\": \"/x/tasks.db\",\n  \"swarm_dir\": \"/x\",\n  \"summary\": \"no tasks (run orch_plan.py first)\",\n  \"agent\": \"A01\",\n  \"script\": \"orch_status\"\n}\n";
        assert_eq!(reply.exit_code, 0);
        assert_eq!(reply.stdout, expected);
        Ok(())
    }

    #[test]
    fn two_tasks_give_rows_counts_and_summary() -> TestResult {
        let req = request(
            "list",
            vec![
                task_json("T-A", "IN_REVIEW", "[]"),
                task_json("T-B", "PLANNED", "[\"T-A\"]"),
            ],
            vec![verdict_entry("T-A")],
            Json::Null,
        );
        let fields = answer(&orch_status_reply(&req).map_err(message)?)?;
        assert_eq!(
            get(&fields, "counts")?,
            Json::Obj(cols(&[
                ("IN_REVIEW", Json::Int(1)),
                ("PLANNED", Json::Int(1))
            ]))
        );
        assert_eq!(get(&fields, "events")?, Json::Int(3));
        assert_eq!(get(&fields, "complete")?, Json::Bool(false));
        assert_eq!(get(&fields, "escalated")?, Json::Arr(Vec::new()));
        assert_eq!(get(&fields, "correlation_id")?, jstr("C1"));
        let Json::Str(summary) = get(&fields, "summary")? else {
            return Err("summary is not text".to_string());
        };
        assert!(summary.contains(
            "counts: {'IN_REVIEW': 1, 'PLANNED': 1}   escalated: none   complete: False"
        ));
        assert!(summary.contains(
            "presence: 1 graph(s), 0 alive / 0 dead / 2 unknown lane(s); 0 waiting-on-lane"
        ));
        let presence = match get(&fields, "presence")? {
            Json::Obj(presence) => presence,
            _ => return Err("presence is not an object".to_string()),
        };
        let graphs = match get(&presence, "graphs")? {
            Json::Obj(graphs) => graphs,
            _ => return Err("graphs is not an object".to_string()),
        };
        let unbound = match get(&graphs, "unbound") {
            Ok(Json::Obj(bucket)) => bucket,
            _ => return Err("missing unbound graph".to_string()),
        };
        assert_eq!(
            get(&unbound, "unknown")?,
            Json::Arr(vec![jstr("T-A"), jstr("T-B")])
        );

        let Json::Arr(rows) = get(&fields, "tasks")? else {
            return Err("tasks is not a list".to_string());
        };
        assert_eq!(rows.len(), 2);
        assert_eq!(get_of(&rows[0], "ready")?, Json::Bool(false));
        assert_eq!(
            get_of(&rows[0], "gates_required")?,
            Json::Arr(vec![jstr("review")])
        );
        assert_eq!(
            get_of(&rows[0], "missing_gates")?,
            Json::Arr(vec![jstr("review")])
        );
        assert_eq!(
            get_of(&rows[0], "verdicts")?,
            Json::Obj(cols(&[("review", jstr("pass"))]))
        );
        assert_eq!(get_of(&rows[1], "ready")?, Json::Bool(true));
        assert_eq!(get_of(&rows[1], "missing_gates")?, Json::Arr(Vec::new()));
        assert_eq!(get_of(&rows[1], "verdicts")?, Json::Obj(Vec::new()));
        assert_eq!(
            get_of(&rows[1], "depends_on")?,
            Json::Arr(vec![jstr("T-A")])
        );
        Ok(())
    }

    #[test]
    fn known_history_task_gives_transitions_and_missing_reasons() -> TestResult {
        let task = task_json("T-A", "DONE", "[]");
        let transition = Json::Obj(cols(&[
            ("to_state", jstr("CREATED")),
            ("from_state", Json::Null),
        ]));
        let history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", task),
            ("transitions", Json::Arr(vec![transition.clone()])),
        ]));
        let req = request("history", Vec::new(), vec![verdict_entry("T-A")], history);
        let reply = orch_status_reply(&req).map_err(message)?;
        assert_eq!(reply.exit_code, 0);
        let fields = answer(&reply)?;
        assert_eq!(get(&fields, "task_id")?, jstr("T-A"));
        assert_eq!(get(&fields, "history")?, Json::Arr(vec![transition]));
        assert_eq!(
            get(&fields, "missing_gate_reasons")?,
            Json::Obj(cols(&[("review", jstr("unsigned"))]))
        );
        assert_eq!(
            get_of(&get(&fields, "verdicts")?, "review").and_then(|row| get_of(&row, "verdict"))?,
            jstr("pass")
        );
        assert_eq!(get(&fields, "summary")?, jstr("history for T-A"));
        assert_eq!(
            fields.last(),
            Some(&("script".to_string(), jstr("orch_status")))
        );
        Ok(())
    }

    #[test]
    fn unknown_history_task_is_an_input_error() -> TestResult {
        let history = Json::Obj(cols(&[
            ("task_id", jstr("T-X")),
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let req = request("history", Vec::new(), Vec::new(), history);
        assert_eq!(
            input_error(orch_status_reply(&req))?,
            "E-INPUT: unknown task for history.task_id"
        );
        Ok(())
    }

    #[test]
    fn oversized_risk_class_is_not_echoed_in_the_error() -> TestResult {
        let risk = "Q".repeat(1_000_000);
        let Json::Obj(mut row) = task_json("T-A", "DONE", "[]") else {
            return Err("task row is not an object".to_string());
        };
        for (key, value) in row.iter_mut() {
            if key.as_str() == "risk_class" {
                *value = jstr(&risk);
            }
        }
        let history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Obj(row)),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let req = request("history", Vec::new(), vec![verdict_entry("T-A")], history);
        let text = input_error(orch_status_reply(&req))?;
        assert!(!text.contains('Q'));
        assert!(text.len() < 200, "{text}");
        Ok(())
    }

    #[test]
    fn wrong_shape_and_unknown_mode_are_input_errors() -> TestResult {
        assert!(input_error(orch_status_reply(&Json::Arr(Vec::new()))).is_ok());
        let no_mode = Json::Obj(cols(&[("agent", jstr("A01"))]));
        assert!(input_error(orch_status_reply(&no_mode)).is_ok());
        let bogus = request("bogus", Vec::new(), Vec::new(), Json::Null);
        let text = input_error(orch_status_reply(&bogus))?;
        assert!(!text.contains("bogus"));
        let bad_id = Json::Obj(cols(&[
            ("mode", jstr("list")),
            ("agent", jstr("A01")),
            ("script", jstr("orch_status")),
            ("correlation", jstr("bad id!")),
            ("db_path", jstr("/x/tasks.db")),
            ("swarm_dir", jstr("/x")),
            ("events", Json::Int(0)),
            ("tasks", Json::Arr(Vec::new())),
            ("verdicts", Json::Arr(Vec::new())),
            ("history", Json::Null),
        ]));
        assert!(
            input_error(orch_status_reply(&bad_id))?.starts_with("E-INPUT: invalid correlation id")
        );
        Ok(())
    }

    #[test]
    fn invalid_utf8_and_invalid_json_are_input_errors() -> TestResult {
        let utf8 = orch_status_invoke(&[0x7b, 0xff, 0xfe])
            .err()
            .map(|e| e.code());
        assert_eq!(utf8, Some(ErrorCode::Input));
        let json = orch_status_invoke(b"{").err().map(|e| e.code());
        assert_eq!(json, Some(ErrorCode::Input));
        Ok(())
    }

    #[test]
    fn reply_round_trips_newlines_and_non_ascii() -> TestResult {
        let reply = Reply {
            exit_code: 2,
            stdout: "first line\nnaïve \"quoted\" é\n".to_string(),
        };
        let bytes = encode_reply(&reply);
        assert_eq!(decode_reply_wire(bytes.as_bytes()), Ok(reply));
        Ok(())
    }

    #[test]
    fn malformed_reply_wire_is_a_contract_error() -> TestResult {
        let shape = decode_reply_wire(b"{\"exit_code\": 0}")
            .err()
            .map(|e| e.code());
        assert_eq!(shape, Some(ErrorCode::Contract));
        let text = decode_reply_wire(b"{\"exit_code\": 0, \"stdout\": 1}")
            .err()
            .map(|e| e.code());
        assert_eq!(text, Some(ErrorCode::Contract));
        Ok(())
    }

    #[test]
    fn typed_decode_reads_list_and_history_requests() -> TestResult {
        let list = request(
            "list",
            vec![task_json("T-A", "PLANNED", "[]")],
            vec![verdict_entry("T-A")],
            Json::Null,
        );
        let typed = decode_request(&list).map_err(message)?;
        assert_eq!(typed.mode, OrchStatusMode::List);
        assert_eq!(typed.agent, "A01");
        assert_eq!(typed.correlation, Some("C1"));
        assert_eq!(typed.events, 3);
        assert_eq!(typed.tasks.len(), 1);
        assert_eq!(typed.verdicts.len(), 1);
        assert_eq!(typed.verdicts[0].task_id, "T-A");
        assert_eq!(typed.verdicts[0].rows.len(), 1);
        assert!(typed.history.is_none());
        let history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let req = request("history", Vec::new(), vec![verdict_entry("T-A")], history);
        let typed = decode_request(&req).map_err(message)?;
        assert_eq!(typed.mode, OrchStatusMode::History);
        assert!(typed.tasks.is_empty());
        let history = typed.history.ok_or("missing history")?;
        assert_eq!(history.task_id, "T-A");
        assert!(history.task.is_none());
        Ok(())
    }

    #[test]
    fn typed_encode_round_trips_through_decode() -> TestResult {
        let list = request(
            "list",
            vec![task_json("T-A", "PLANNED", "[]")],
            vec![verdict_entry("T-A")],
            Json::Null,
        );
        let typed = decode_request(&list).map_err(message)?;
        let wire = encode_request(&typed).map_err(message)?;
        let reparsed = parse_json(&wire).map_err(message)?;
        assert_eq!(decode_request(&reparsed).map_err(message)?, typed);
        let history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", task_json("T-A", "DONE", "[]")),
            (
                "transitions",
                Json::Arr(vec![Json::Obj(cols(&[("to_state", jstr("CREATED"))]))]),
            ),
        ]));
        let req = request("history", Vec::new(), vec![verdict_entry("T-A")], history);
        let typed = decode_request(&req).map_err(message)?;
        let reparsed = parse_json(&encode_request(&typed).map_err(message)?).map_err(message)?;
        assert_eq!(decode_request(&reparsed).map_err(message)?, typed);
        Ok(())
    }

    #[test]
    fn typed_decode_errors_match_the_engine_messages() -> TestResult {
        let no_agent = Json::Obj(cols(&[("mode", jstr("list")), ("script", jstr("s"))]));
        assert_eq!(
            message(decode_request(&no_agent).err().ok_or("expected an error")?),
            "E-INPUT: request field agent is missing or has the wrong type"
        );
        let bogus = request("bogus", Vec::new(), Vec::new(), Json::Null);
        assert_eq!(
            message(decode_request(&bogus).err().ok_or("expected an error")?),
            "E-INPUT: request field mode must be \"list\" or \"history\""
        );
        let bad_rows = request(
            "list",
            Vec::new(),
            vec![Json::Obj(cols(&[
                ("task_id", jstr("T-A")),
                ("rows", Json::Arr(vec![Json::Int(1)])),
            ]))],
            Json::Null,
        );
        assert_eq!(
            message(decode_request(&bad_rows).err().ok_or("expected an error")?),
            "E-INPUT: request field verdicts rows is missing or has the wrong type"
        );
        let duplicate = request(
            "list",
            Vec::new(),
            vec![verdict_entry("T-A"), verdict_entry("T-A")],
            Json::Null,
        );
        assert_eq!(
            message(
                decode_request(&duplicate)
                    .err()
                    .ok_or("expected an error")?
            ),
            "E-INPUT: request field verdicts has a duplicate task entry"
        );
        Ok(())
    }

    #[test]
    fn oversize_int_in_a_row_is_invalid_json_and_non_finite_encode_fails() -> TestResult {
        let err = orch_status_invoke(br#"{"tasks":[{"n":99999999999999999999}]}"#)
            .err()
            .ok_or("expected an error")?;
        assert_eq!(message(err), "E-INPUT: invalid JSON");
        let list = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut typed = decode_request(&list).map_err(message)?;
        typed.now_wall = f64::INFINITY;
        assert_eq!(
            encode_request(&typed).err().map(|e| e.code()),
            Some(ErrorCode::Input)
        );
        typed.now_wall = 0.0;
        typed.event_walls.push(("T-A".to_string(), vec![f64::NAN]));
        assert!(encode_request(&typed).is_err());
        Ok(())
    }

    #[test]
    fn typed_int_walls_history_names_opposite_and_depth() -> TestResult {
        let Json::Obj(mut fields) = request(
            "list",
            vec![task_json("T-A", "PLANNED", "[]")],
            vec![verdict_entry("T-A")],
            Json::Null,
        ) else {
            return Err("request is not an object".to_string());
        };
        fields.push(("now_wall".to_string(), Json::Int(5)));
        fields.push((
            "event_walls".to_string(),
            Json::Obj(vec![(
                "T-A".to_string(),
                Json::Arr(vec![Json::Int(7), Json::Float(2.5)]),
            )]),
        ));
        let req = Json::Obj(fields);
        let typed = decode_request(&req).map_err(message)?;
        assert!(typed.now_wall_is_int);
        assert_eq!(
            encode_request(&typed).map_err(message)?,
            to_python_json(&req)
        );
        let bad_history = Json::Obj(cols(&[
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let req2 = request("history", Vec::new(), Vec::new(), bad_history);
        assert_eq!(
            message(decode_request(&req2).err().ok_or("expected an error")?),
            "E-INPUT: request field history.task_id is missing or has the wrong type"
        );
        assert_eq!(
            message(orch_status_reply(&req2).err().ok_or("expected an error")?),
            "E-INPUT: request field history.task_id is missing or has the wrong type"
        );
        let bad_transitions = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Null),
            ("transitions", jstr("x")),
        ]));
        let req3 = request("history", Vec::new(), Vec::new(), bad_transitions);
        assert_eq!(
            message(decode_request(&req3).err().ok_or("expected an error")?),
            "E-INPUT: request field history.transitions is missing or has the wrong type"
        );
        let good_history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let listed = request(
            "list",
            vec![task_json("T-A", "PLANNED", "[]")],
            Vec::new(),
            good_history.clone(),
        );
        assert_eq!(
            message(decode_request(&listed).err().ok_or("expected an error")?),
            "E-INPUT: request field history is missing or has the wrong type"
        );
        let histored = request(
            "history",
            vec![task_json("T-A", "PLANNED", "[]")],
            Vec::new(),
            good_history,
        );
        assert_eq!(
            message(decode_request(&histored).err().ok_or("expected an error")?),
            "E-INPUT: request field tasks is missing or has the wrong type"
        );
        let mut deep = Json::Int(1);
        for _ in 0..1000 {
            deep = Json::Arr(vec![deep]);
        }
        let row = Json::Obj(cols(&[("n", deep)]));
        let req4 = request("list", vec![row], Vec::new(), Json::Null);
        assert_eq!(
            message(decode_request(&req4).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        Ok(())
    }

    #[test]
    fn encode_rejects_duplicate_history_task_keys_and_event_wall_lanes() -> TestResult {
        let dup_task: Fields = vec![
            ("task_id".to_string(), jstr("T-A")),
            ("state".to_string(), jstr("DONE")),
            ("state".to_string(), jstr("PLANNED")),
        ];
        let history = HistoryRequest {
            task_id: "T-A",
            task: Some(dup_task.as_slice()),
            transitions: &[],
        };
        let typed = OrchStatusRequest {
            mode: OrchStatusMode::History,
            agent: "A01",
            script: "orch_status",
            correlation: None,
            db_path: "/x/tasks.db",
            swarm_dir: "/x",
            events: 0,
            tasks: &[],
            verdicts: Vec::new(),
            history: Some(history),
            now_wall: 0.0,
            now_wall_is_int: false,
            now_wall_int: None,
            event_walls: Vec::new(),
            event_walls_is_int: Vec::new(),
            event_walls_int: Vec::new(),
        };
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        let __held_dup_lanes = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut dup_lanes = decode_request(&__held_dup_lanes).map_err(message)?;
        dup_lanes.event_walls = vec![
            ("T-A".to_string(), vec![1.0]),
            ("T-A".to_string(), vec![2.0]),
        ];
        assert_eq!(
            message(
                encode_request(&dup_lanes)
                    .err()
                    .ok_or("expected an error")?
            ),
            "E-INPUT: invalid JSON"
        );
        let rows = vec![verdict_json("T-A")];
        let __held_dup_verdicts = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut dup_verdicts = decode_request(&__held_dup_verdicts).map_err(message)?;
        dup_verdicts.verdicts = vec![
            VerdictEntry {
                task_id: "T-A",
                rows: &rows,
            },
            VerdictEntry {
                task_id: "T-A",
                rows: &rows,
            },
        ];
        assert_eq!(
            message(
                encode_request(&dup_verdicts)
                    .err()
                    .ok_or("expected an error")?
            ),
            "E-INPUT: request field verdicts has a duplicate task entry"
        );
        Ok(())
    }

    #[test]
    fn encode_rejects_mode_opposite_field_combos() -> TestResult {
        let history = HistoryRequest {
            task_id: "T-A",
            task: None,
            transitions: &[],
        };
        let __held_listed = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut listed = decode_request(&__held_listed).map_err(message)?;
        listed.history = Some(history);
        assert_eq!(
            message(encode_request(&listed).err().ok_or("expected an error")?),
            "E-INPUT: request field history is missing or has the wrong type"
        );
        let good_history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let tasks: &'static [Json] =
            Box::leak(vec![task_json("T-A", "PLANNED", "[]")].into_boxed_slice());
        let __held_histored = request("history", Vec::new(), Vec::new(), good_history);
        let mut histored = decode_request(&__held_histored).map_err(message)?;
        histored.tasks = tasks;
        assert_eq!(
            message(encode_request(&histored).err().ok_or("expected an error")?),
            "E-INPUT: request field tasks is missing or has the wrong type"
        );
        histored.tasks = &[];
        histored.history = None;
        assert_eq!(
            message(encode_request(&histored).err().ok_or("expected an error")?),
            "E-INPUT: request field history is missing or has the wrong type"
        );
        Ok(())
    }

    #[test]
    fn encode_rejects_non_object_rows_and_reports_depth_as_invalid_json() -> TestResult {
        let bad_rows: &'static [Json] = Box::leak(vec![Json::Int(1)].into_boxed_slice());
        let __held_typed = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut typed = decode_request(&__held_typed).map_err(message)?;
        typed.tasks = bad_rows;
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: request field tasks is missing or has the wrong type"
        );
        typed.tasks = &[];
        typed.verdicts = vec![VerdictEntry {
            task_id: "T-A",
            rows: bad_rows,
        }];
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: request field verdicts rows is missing or has the wrong type"
        );
        let good_history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let __held_histored = request("history", Vec::new(), Vec::new(), good_history);
        let mut histored = decode_request(&__held_histored).map_err(message)?;
        if let Some(history) = &mut histored.history {
            history.transitions = bad_rows;
        }
        assert_eq!(
            message(encode_request(&histored).err().ok_or("expected an error")?),
            "E-INPUT: request field history.transitions is missing or has the wrong type"
        );
        let mut deep = Json::Int(1);
        for _ in 0..1000 {
            deep = Json::Arr(vec![deep]);
        }
        let row = Json::Obj(cols(&[("n", deep)]));
        let deep_req = request("list", vec![row.clone()], Vec::new(), Json::Null);
        assert_eq!(
            message(decode_request(&deep_req).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        let deep_rows: &'static [Json] = Box::leak(vec![row].into_boxed_slice());
        let __held_deep_typed = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut deep_typed = decode_request(&__held_deep_typed).map_err(message)?;
        deep_typed.tasks = deep_rows;
        assert_eq!(
            message(
                encode_request(&deep_typed)
                    .err()
                    .ok_or("expected an error")?
            ),
            "E-INPUT: invalid JSON"
        );
        Ok(())
    }

    #[test]
    fn typed_reply_wire_matches_invoke_bytes() -> TestResult {
        let bytes = to_python_json(&request("list", Vec::new(), Vec::new(), Json::Null));
        let out = orch_status_invoke(bytes.as_bytes()).map_err(message)?;
        let reply = decode_reply_wire(&out).map_err(message)?;
        assert_eq!(encode_reply_wire(&reply), out);
        assert_eq!(
            message(
                decode_reply_wire(br#"{"exit_code": 1e999, "stdout": "x"}"#)
                    .err()
                    .ok_or("expected an error")?
            ),
            "E-CONTRACT: reply is not valid JSON"
        );
        Ok(())
    }

    #[test]
    fn duplicate_keys_and_large_int_walls() -> TestResult {
        let err = orch_status_invoke(br#"{"mode":"list","mode":"history"}"#)
            .err()
            .ok_or("expected an error")?;
        assert_eq!(message(err), "E-INPUT: invalid JSON");
        let dup = Json::Obj(vec![
            ("mode".to_string(), jstr("list")),
            ("mode".to_string(), jstr("history")),
        ]);
        assert_eq!(
            message(decode_request(&dup).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        let Json::Obj(mut fields) = request("list", Vec::new(), Vec::new(), Json::Null) else {
            return Err("request is not an object".to_string());
        };
        fields.push(("now_wall".to_string(), Json::Int(9007199254740993)));
        fields.push((
            "event_walls".to_string(),
            Json::Obj(vec![(
                "T-A".to_string(),
                Json::Arr(vec![Json::Int(i64::MAX)]),
            )]),
        ));
        let __held_typed = Json::Obj(fields);
        let typed = decode_request(&__held_typed).map_err(message)?;
        let wire = encode_request(&typed).map_err(message)?;
        assert!(wire.contains("9007199254740993"), "{wire}");
        assert!(wire.contains("9223372036854775807"), "{wire}");
        Ok(())
    }

    #[test]
    fn encode_rejects_inconsistent_wall_triples() -> TestResult {
        let __held_base = request("list", Vec::new(), Vec::new(), Json::Null);
        let base = decode_request(&__held_base).map_err(message)?;
        for (wall, was_int, int_value) in [
            (5.0, false, Some(999)),
            (5.0, false, Some(5)),
            (5.0, true, Some(999)),
            (5.5, true, None),
            (-0.0, true, None),
        ] {
            let mut typed = base.clone();
            typed.now_wall = wall;
            typed.now_wall_is_int = was_int;
            typed.now_wall_int = int_value;
            assert_eq!(
                message(encode_request(&typed).err().ok_or("expected an error")?),
                "E-INPUT: invalid JSON",
                "{wall} {was_int} {int_value:?}"
            );
        }
        let mut typed = base.clone();
        typed.event_walls = vec![("T-A".to_string(), vec![5.0])];
        typed.event_walls_is_int = vec![("T-A".to_string(), vec![false])];
        typed.event_walls_int = vec![("T-A".to_string(), vec![Some(999)])];
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        typed.event_walls = vec![("T-A".to_string(), vec![5.5])];
        typed.event_walls_is_int = vec![("T-A".to_string(), vec![true])];
        typed.event_walls_int = vec![("T-A".to_string(), vec![None])];
        assert!(encode_request(&typed).is_err());
        // Missing or lane/length-mismatched parallel vectors must not
        // silently downgrade an int wall above 2^53 to its float form.
        for (flags, ints) in [
            (Vec::new(), Vec::new()),
            (
                vec![("OTHER".to_string(), vec![true])],
                vec![("OTHER".to_string(), vec![Some(9007199254740993)])],
            ),
            (
                vec![("T-A".to_string(), Vec::new())],
                vec![("T-A".to_string(), vec![Some(9007199254740993)])],
            ),
        ] {
            let mut typed = base.clone();
            typed.event_walls = vec![("T-A".to_string(), vec![9007199254740993f64])];
            typed.event_walls_is_int = flags;
            typed.event_walls_int = ints;
            assert_eq!(
                message(encode_request(&typed).err().ok_or("expected an error")?),
                "E-INPUT: invalid JSON"
            );
        }
        let mut good = base;
        good.now_wall = 5.0;
        good.now_wall_is_int = true;
        good.now_wall_int = Some(5);
        let wire = encode_request(&good).map_err(message)?;
        assert!(wire.contains("\"now_wall\": 5,"), "{wire}");
        good.now_wall_int = None;
        assert!(encode_request(&good)
            .map_err(message)?
            .contains("\"now_wall\": 5,"));
        Ok(())
    }

    #[test]
    fn deep_duplicate_keys_are_invalid_json_on_decode() -> TestResult {
        let mut deep = Json::Obj(vec![
            ("k".to_string(), Json::Int(1)),
            ("k".to_string(), Json::Int(2)),
        ]);
        for _ in 0..200 {
            deep = Json::Arr(vec![deep]);
        }
        let row = Json::Obj(cols(&[("n", deep)]));
        let req = request("list", vec![row], Vec::new(), Json::Null);
        assert_eq!(
            message(decode_request(&req).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        assert_eq!(
            message(orch_status_reply(&req).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        Ok(())
    }

    #[test]
    fn unknown_top_level_fields_are_ignored_entirely() -> TestResult {
        let mut deep = Json::Int(1);
        for _ in 0..200 {
            deep = Json::Arr(vec![deep]);
        }
        let Json::Obj(mut fields) = request("list", Vec::new(), Vec::new(), Json::Null) else {
            return Err("request is not an object".to_string());
        };
        fields.push(("extra".to_string(), Json::Float(f64::INFINITY)));
        fields.push(("extra_deep".to_string(), deep));
        fields.push(("extra".to_string(), Json::Float(f64::NAN)));
        let req = Json::Obj(fields);
        decode_request(&req).map_err(message)?;
        orch_status_reply(&req).map_err(message)?;
        Ok(())
    }

    #[test]
    fn invoke_ignores_unknown_field_faults_but_rejects_known_ones() -> TestResult {
        let base = to_python_json(&request("list", Vec::new(), Vec::new(), Json::Null));
        let inject = |extra: &str| {
            let trimmed = base.trim_end();
            format!("{}, {extra}}}", &trimmed[..trimmed.len() - 1])
        };
        let deep = format!("{}1{}", "[".repeat(100), "]".repeat(100));
        let text = inject(&format!(
            "\"extra\": 1e999, \"extra\": {deep}, \"extra\": 99999999999999999999999"
        ));
        orch_status_invoke(text.as_bytes()).map_err(message)?;
        // Excess depth in an unknown field still rejects (bounded parse,
        // no stack overflow), however deep it is nested.
        for nesting in [200usize, 100_000] {
            let too_deep = format!("{}1{}", "[".repeat(nesting), "]".repeat(nesting));
            let text = inject(&format!("\"extra\": {too_deep}"));
            assert_eq!(
                message(
                    orch_status_invoke(text.as_bytes())
                        .err()
                        .ok_or("expected an error")?
                ),
                "E-INPUT: invalid JSON",
                "{nesting} nested arrays in an unknown field"
            );
        }
        for extra in [
            "\"mode\": \"list\"".to_string(),
            "\"now_wall\": 1e999".to_string(),
            "\"now_wall\": 99999999999999999999999".to_string(),
            format!("\"tasks\": [{{\"n\": {deep}}}]"),
        ] {
            // The tasks case duplicates the known tasks key; every case is
            // a known-field fault and must stay E-INPUT invalid JSON. The
            // deep-tasks injection replaces via duplicate detection.
            let text = inject(&extra);
            assert_eq!(
                message(
                    orch_status_invoke(text.as_bytes())
                        .err()
                        .ok_or("expected an error")?
                ),
                "E-INPUT: invalid JSON",
                "{extra}"
            );
        }
        Ok(())
    }

    #[test]
    fn decode_rejects_nonfinite_and_encode_order_matches_python() -> TestResult {
        let row = Json::Obj(cols(&[("n", Json::Float(f64::INFINITY))]));
        let req = request("list", vec![row], Vec::new(), Json::Null);
        assert_eq!(
            message(decode_request(&req).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        let bad_rows: &'static [Json] = Box::leak(vec![Json::Int(1)].into_boxed_slice());
        let __held_typed = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut typed = decode_request(&__held_typed).map_err(message)?;
        typed.tasks = bad_rows;
        typed.history = Some(HistoryRequest {
            task_id: "T-A",
            task: None,
            transitions: &[],
        });
        // Opposite-field check comes before the tasks rows, as in decode.
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: request field history is missing or has the wrong type"
        );
        let inf_rows: &'static [Json] =
            Box::leak(vec![Json::Obj(cols(&[("n", Json::Float(f64::NAN))]))].into_boxed_slice());
        typed.tasks = inf_rows;
        typed.history = None;
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: request contains a non-finite number"
        );
        Ok(())
    }

    #[test]
    fn wall_triple_fault_beats_row_nonfinite_on_encode() -> TestResult {
        let nan_rows: &'static [Json] =
            Box::leak(vec![Json::Obj(cols(&[("n", Json::Float(f64::NAN))]))].into_boxed_slice());
        let __held_typed = request("list", Vec::new(), Vec::new(), Json::Null);
        let mut typed = decode_request(&__held_typed).map_err(message)?;
        typed.tasks = nan_rows;
        typed.now_wall = 5.5;
        typed.now_wall_is_int = true;
        typed.now_wall_int = None;
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        typed.now_wall = 0.0;
        typed.now_wall_is_int = false;
        typed.event_walls = vec![("T-A".to_string(), vec![5.5])];
        typed.event_walls_is_int = vec![("T-A".to_string(), vec![true])];
        typed.event_walls_int = vec![("T-A".to_string(), vec![None])];
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        typed.event_walls_is_int = Vec::new();
        typed.event_walls_int = Vec::new();
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        Ok(())
    }

    #[test]
    fn history_task_depth_boundary_on_encode() -> TestResult {
        fn nested(layers: usize, leaf: Json) -> Json {
            let mut value = leaf;
            for _ in 0..layers {
                value = Json::Arr(vec![value]);
            }
            value
        }
        let history = Json::Obj(cols(&[
            ("task_id", jstr("T-A")),
            ("task", Json::Null),
            ("transitions", Json::Arr(Vec::new())),
        ]));
        let __held_typed = request("history", Vec::new(), Vec::new(), history);
        let mut typed = decode_request(&__held_typed).map_err(message)?;
        // Task object depth 2, its "n" value depth 3: 125 arrays put the
        // scalar at 128 (accepted), 126 at 129 (invalid JSON).
        for (layers, ok) in [(125usize, true), (126usize, false)] {
            let fields: &'static [(String, Json)] =
                Box::leak(vec![("n".to_string(), nested(layers, Json::Int(1)))].into_boxed_slice());
            typed.history = Some(HistoryRequest {
                task_id: "T-A",
                task: Some(fields),
                transitions: &[],
            });
            assert_eq!(encode_request(&typed).is_ok(), ok, "{layers} layers");
        }
        let dup = Json::Obj(vec![
            ("k".to_string(), Json::Int(1)),
            ("k".to_string(), Json::Int(2)),
        ]);
        let fields: &'static [(String, Json)] =
            Box::leak(vec![("n".to_string(), nested(125, dup))].into_boxed_slice());
        typed.history = Some(HistoryRequest {
            task_id: "T-A",
            task: Some(fields),
            transitions: &[],
        });
        assert_eq!(
            message(encode_request(&typed).err().ok_or("expected an error")?),
            "E-INPUT: invalid JSON"
        );
        Ok(())
    }
}
