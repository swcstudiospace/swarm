//! The host `qa_gate` route (phase 14.5, unit U3.6b).
//!
//! Runner detection, the count regexes, the findings and the subprocess (with the call's `--timeout`) match
//! `scripts/qa_gate.py`. The verdict tail is [`TaskStoreWriter::issue_gate`]. Anything this module cannot prove
//! identical to Python is `E-DEP` with `write_state = not_started`, and the selector runs the Python body.

use std::fs;
use std::io::Read;
use std::ops::ControlFlow;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use gsd_envelope::KeyMaterial;
use gsd_failure::ErrorCode;
use gsd_route::{jstr, to_python_json, Json, Reply, SeamError};
use gsd_taskwriter::{
    open_for_write, Decline, GateIssueRequest, SystemIds, TaskStoreWriter, WriterConfig,
};

use super::is_executable_candidate;
use crate::strangler_seam::{
    after_commit, before_any_write, canonical_or, env_value, resolve_swarm_dir, Invocation,
};

const TIERS: [&str; 4] = ["unit", "integration", "e2e", "perf"];

struct Runner {
    name: &'static str,
    cmd: Vec<String>,
    pass_re: &'static str,
    fail_re: &'static str,
    node_test: bool,
}

struct Executed {
    runner: String,
    returncode: i32,
    passed: i64,
    failed: i64,
    tail: String,
    evidence_complete: Option<bool>,
}

/// True when `argv` is the grammar this route serves. `--json` is required so Python's text mode stays Python's.
pub fn served(argv: &[String]) -> bool {
    parse(argv).is_some()
}

struct Args {
    root: Option<String>,
    risk: Option<String>,
    tier: Option<String>,
    timeout: u64,
    min_coverage: i64,
    per_target: Option<String>,
    task_id: Option<String>,
    correlation_id: Option<String>,
    dry_run: bool,
}

fn parse(argv: &[String]) -> Option<Args> {
    let mut out = Args {
        root: None,
        risk: None,
        tier: None,
        timeout: 1800,
        min_coverage: 0,
        per_target: None,
        task_id: None,
        correlation_id: None,
        dry_run: false,
    };
    let mut json = false;
    let mut tokens = argv.iter().map(String::as_str);
    let mut take = |flag: &str, value: Option<String>| -> bool {
        let Some(value) = value else { return false };
        match flag {
            "--root" | "--repo" => out.root = Some(value),
            "--risk-class" if matches!(value.as_str(), "low" | "medium" | "high") => {
                out.risk = Some(value)
            }
            "--tier" => out.tier = Some(value),
            "--timeout" => match value.parse() {
                Ok(n) => out.timeout = n,
                Err(_) => return false,
            },
            "--min-coverage" => match value.parse() {
                Ok(n) => out.min_coverage = n,
                Err(_) => return false,
            },
            "--per-target-findings" => out.per_target = Some(value),
            "--task-id" => out.task_id = Some(value),
            "--correlation-id" => out.correlation_id = Some(value),
            _ => return false,
        }
        true
    };
    gsd_continuum::try_unfold(|| {
        let Some(token) = tokens.next() else {
            return Some(ControlFlow::Break(()));
        };
        if token == "--json" {
            json = true;
            return Some(ControlFlow::Continue(()));
        }
        if token == "--dry-run" {
            out.dry_run = true;
            return Some(ControlFlow::Continue(()));
        }
        let (flag, inline) = token
            .split_once('=')
            .map(|(f, v)| (f, Some(v.to_string())))
            .unwrap_or((token, None));
        if !matches!(
            flag,
            "--root"
                | "--repo"
                | "--risk-class"
                | "--tier"
                | "--timeout"
                | "--min-coverage"
                | "--per-target-findings"
                | "--task-id"
                | "--correlation-id"
        ) {
            return None;
        }
        let value = match inline {
            Some(value) => value,
            None => {
                let next = tokens.next()?;
                if next.starts_with('-') {
                    return None;
                }
                next.to_string()
            }
        };
        if !take(flag, Some(value)) {
            return None;
        }
        Some(ControlFlow::Continue(()))
    })?;
    json.then_some(out)
}

/// The interpreter: the call's `GSD_QA_PYTHON` overlay, else the process value, else `python3`.
fn python_bin(env: &[(String, String)]) -> String {
    env_value(env, "GSD_QA_PYTHON")
        .map(str::to_string)
        .or_else(|| std::env::var("GSD_QA_PYTHON").ok())
        .unwrap_or_else(|| "python3".to_string())
}

fn which(name: &str) -> bool {
    let Ok(path) = std::env::var("PATH") else {
        return false;
    };
    path.split(':')
        .any(|dir| is_executable_candidate(&Path::new(dir).join(name)))
}

/// `import pytest` in the interpreter, under the runner deadline. It runs in the process working directory, as the probe
/// always has, since `python -c` puts that directory on `sys.path`. A spawn failure or a timeout is a refusal: the pytest
/// runner cannot be ruled out, so Python answers.
fn pytest_importable(env: &[(String, String)], timeout: u64) -> Result<bool, SeamError> {
    let cmd = vec![python_bin(env), "-c".into(), "import pytest".into()];
    let (code, _, _) = run_cmd_streams(&cmd, Path::new("."), timeout)?;
    Ok(code == 0)
}

/// Deliberately not a shell parser: only literal simple commands joined by unquoted `&&`.
/// Quotes and escapes decode literal argv; active expansion and other shell syntax decline.
fn literal_commands(script: &str) -> Option<Vec<Vec<String>>> {
    if script.chars().any(|c| matches!(c, '\0' | '\r' | '\n')) {
        return None;
    }
    let mut chars = script.chars().peekable();
    let mut commands = Vec::new();
    let mut words = Vec::new();
    let mut word = String::new();
    let mut started = false;
    let mut quote = None;
    gsd_continuum::try_unfold(|| {
        let Some(c) = chars.next() else {
            return Some(ControlFlow::Break(()));
        };
        match quote {
            Some('\'') => {
                if c == '\'' {
                    quote = None;
                } else {
                    word.push(c);
                }
            }
            Some('"') => match c {
                '"' => quote = None,
                '$' | '`' => return None,
                '\\' => {
                    let next = chars.next()?;
                    // POSIX double quotes only remove backslash for these characters.
                    if !matches!(next, '$' | '`' | '"' | '\\') {
                        word.push('\\');
                    }
                    word.push(next);
                }
                _ => word.push(c),
            },
            None => match c {
                '\'' | '"' => {
                    started = true;
                    quote = Some(c);
                }
                '\\' => {
                    started = true;
                    word.push(chars.next()?);
                }
                ' ' | '\t' => {
                    if started {
                        words.push(std::mem::take(&mut word));
                        started = false;
                    }
                }
                '&' if chars.next() == Some('&') => {
                    if started {
                        words.push(std::mem::take(&mut word));
                        started = false;
                    }
                    if words.is_empty() {
                        return None;
                    }
                    commands.push(std::mem::take(&mut words));
                }
                '&' | ';' | '|' | '<' | '>' | '(' | ')' | '$' | '`' | '#' | '~' | '{' | '}'
                | '*' | '?' | '[' | ']' => return None,
                _ if c.is_control() => return None,
                _ => {
                    started = true;
                    word.push(c);
                }
            },
            _ => unreachable!(),
        }
        Some(ControlFlow::Continue(()))
    })?;
    if quote.is_some() {
        return None;
    }
    if started {
        words.push(word);
    }
    if words.is_empty() {
        return None;
    }
    commands.push(words);
    let literal = commands.iter().all(|command| {
        command.first().is_some_and(|head| {
            let basename = head.rsplit('/').next().unwrap_or(head);
            !(head.is_empty()
                || head.contains('=')
                || matches!(
                    basename,
                    "!" | "{"
                        | "}"
                        | "case"
                        | "do"
                        | "done"
                        | "elif"
                        | "else"
                        | "esac"
                        | "fi"
                        | "for"
                        | "function"
                        | "if"
                        | "in"
                        | "select"
                        | "then"
                        | "time"
                        | "until"
                        | "while"
                        | "coproc"
                        | "break"
                        | "continue"
                        | "return"
                        | "exit"
                        | "exec"
                        | "eval"
                        | "command"
                        | "builtin"
                        | "env"
                        | "sudo"
                        | "xargs"
                        | "."
                        | ":"
                        | "["
                        | "[["
                        | "]]"
                        | "doas"
                        | "source"
                        | "bash"
                        | "sh"
                        | "dash"
                        | "zsh"
                        | "fish"
                        | "nohup"
                        | "timeout"
                        | "nice"
                        | "setsid"
                ))
        })
    });
    literal.then_some(commands)
}

fn is_node_test_script(script: &str) -> bool {
    let Some(commands) = literal_commands(script) else {
        return false;
    };
    let command = commands.last().expect("a nonempty literal chain");
    if command[0] != "node" {
        return false;
    }
    let mut test = false;
    let mut reporter = false;
    let mut filenames = false;
    let mut args = command[1..].iter().map(String::as_str);
    let accepted = gsd_continuum::try_unfold(|| {
        let Some(arg) = args.next() else {
            return Some(ControlFlow::Break(()));
        };
        if arg == "--test" && !filenames && !test {
            test = true;
        } else if !filenames && !reporter && arg == "--test-reporter" {
            if !matches!(args.next()?, "tap" | "spec") {
                return None;
            }
            reporter = true;
        } else if !filenames
            && !reporter
            && matches!(arg, "--test-reporter=tap" | "--test-reporter=spec")
        {
            reporter = true;
        } else if arg.starts_with('-') || !test {
            return None;
        } else {
            filenames = true;
        }
        Some(ControlFlow::Continue(()))
    });
    accepted.is_some() && test
}

fn detect_runners(
    root: &Path,
    env: &[(String, String)],
    timeout: u64,
) -> Result<Vec<Runner>, SeamError> {
    let mut runners = Vec::new();
    let pytest_marker = root.join("pyproject.toml").exists()
        || root.join("pytest.ini").exists()
        || root.join("tests").read_dir().ok().is_some_and(|mut dir| {
            dir.any(|entry| {
                entry.ok().is_some_and(|item| {
                    item.file_name().to_string_lossy().starts_with("test_")
                        && item.path().extension().is_some_and(|ext| ext == "py")
                })
            })
        });
    if pytest_marker && pytest_importable(env, timeout)? {
        runners.push(Runner {
            name: "pytest",
            cmd: vec![
                python_bin(env),
                "-m".into(),
                "pytest".into(),
                "-q".into(),
                "--maxfail=50".into(),
                "-p".into(),
                "no:cacheprovider".into(),
            ],
            pass_re: r"(\d+) passed",
            fail_re: r"(\d+) failed|(\d+) error",
            node_test: false,
        });
    }
    if let Ok(text) = fs::read_to_string(root.join("package.json")) {
        let package = serde_json::from_str::<serde_json::Value>(&text).ok();
        let test = package
            .as_ref()
            .and_then(|value| value.get("scripts"))
            .and_then(|scripts| scripts.get("test"));
        let has_test = test.is_some();
        let node_test = test
            .and_then(|value| value.as_str())
            .is_some_and(is_node_test_script);
        if has_test && which("npm") {
            let mut cmd = vec!["npm".into(), "test".into(), "--silent".into()];
            if !node_test {
                cmd.extend(["--".into(), "--ci".into()]);
            }
            runners.push(Runner {
                name: "npm test",
                cmd,
                node_test,
                pass_re: r"Tests:\s+(\d+) passed|(\d+) passing",
                fail_re: r"(\d+) failed|(\d+) failing",
            });
        }
    }
    if root.join("go.mod").exists() && which("go") {
        runners.push(Runner {
            name: "go test",
            cmd: vec!["go".into(), "test".into(), "./...".into()],
            pass_re: r"^ok",
            fail_re: r"^FAIL|--- FAIL",
            node_test: false,
        });
    }
    if root.join("Cargo.toml").exists() && which("cargo") {
        runners.push(Runner {
            name: "cargo test",
            cmd: vec!["cargo".into(), "test".into(), "-q".into()],
            pass_re: r"(\d+) passed",
            fail_re: r"(\d+) failed",
            node_test: false,
        });
    }
    Ok(runners)
}

/// Workload suffixes `scripts/_dotnet_quality.py` detects (`_SUFFIXES`), lowercase with the dot.
const DOTNET_SUFFIXES: [&str; 6] = [".sln", ".slnx", ".slnf", ".csproj", ".fsproj", ".vbproj"];

/// Directory names `scripts/_dotnet_quality.py` prunes from its walk (`_SKIP`).
const DOTNET_SKIP: [&str; 7] = [
    ".git",
    ".swarm",
    "node_modules",
    "bin",
    "obj",
    ".venv",
    "venv",
];

/// True when `scripts/_dotnet_quality.py` `project_files(root)` finds a file under `root`, so Python would run the .NET
/// workload. The walk matches how Python's `os.walk` is used there: a symlinked directory is never entered, a symlink to a
/// file or a broken link counts as a file, and an unreadable directory is skipped. This route cannot run .NET, so it refuses.
fn has_dotnet_project(dir: &Path) -> bool {
    let Ok(entries) = fs::read_dir(dir) else {
        return false;
    };
    entries.flatten().any(|entry| {
        let path = entry.path();
        let kind = entry.file_type().ok();
        let is_link = kind.is_some_and(|kind| kind.is_symlink());
        let is_dir = if is_link {
            fs::metadata(&path).is_ok_and(|meta| meta.is_dir())
        } else {
            kind.is_some_and(|kind| kind.is_dir())
        };
        if is_dir {
            let skipped = entry
                .file_name()
                .to_str()
                .is_some_and(|name| DOTNET_SKIP.contains(&name));
            return !is_link && !skipped && has_dotnet_project(&path);
        }
        path.extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| {
                DOTNET_SUFFIXES.contains(&format!(".{}", ext.to_lowercase()).as_str())
            })
    })
}

fn count(pattern: &str, text: &str) -> i64 {
    let Ok(re) = regex::RegexBuilder::new(pattern).multi_line(true).build() else {
        return 0;
    };
    re.find_iter(text)
        .map(|found| {
            re.captures_at(text, found.start())
                .and_then(|caps| {
                    caps.iter()
                        .skip(1)
                        .flatten()
                        .map(|m| m.as_str())
                        .find(|g| !g.is_empty() && g.chars().all(|c| c.is_ascii_digit()))
                })
                .and_then(|g| g.parse().ok())
                .unwrap_or(1)
        })
        .sum()
}

#[derive(Debug, Default, PartialEq)]
struct NodeEvidence {
    passed: i64,
    failed: i64,
    complete: bool,
}

/// Only the terminal, contiguous, top-level aggregate block is evidence. A new
/// style, repeated key or intervening nonmetadata line starts a new candidate.
fn node_stream_evidence(text: &str) -> Option<NodeEvidence> {
    use std::sync::LazyLock;
    static ANSI: LazyLock<regex::Regex> = LazyLock::new(|| {
        regex::Regex::new(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
            .expect("ANSI regex")
    });
    static METADATA: LazyLock<regex::Regex> = LazyLock::new(|| {
        regex::Regex::new(
        r"^(#|ℹ) (?:(tests|suites|pass|fail|cancelled|skipped|todo) ([0-9]+)|(duration_ms) ([0-9]+(?:\.[0-9]+)?)|(duration) ([0-9]+(?:\.[0-9]+)?(?:ms|s))|(start|end|time) (.+))$"
    ).expect("Node aggregate regex")
    });
    let normalized = ANSI.replace_all(text, "");
    let mut candidate = None;
    let mut style = "";
    let mut keys: u16 = 0;
    let mut active = false;
    normalized.lines().for_each(|line| {
        let Some(caps) = METADATA.captures(line) else {
            active = false;
            return;
        };
        let next_style = caps.get(1).expect("style").as_str();
        let key = [2, 4, 6, 8]
            .iter()
            .find_map(|i| caps.get(*i))
            .expect("key")
            .as_str();
        let bit = match key {
            "tests" => 1,
            "suites" => 2,
            "pass" => 4,
            "fail" => 8,
            "cancelled" => 16,
            "skipped" => 32,
            "todo" => 64,
            "duration_ms" => 128,
            "duration" => 256,
            "start" => 512,
            "end" => 1024,
            "time" => 2048,
            _ => unreachable!(),
        };
        if !active || style != next_style || keys & bit != 0 {
            candidate = Some(NodeEvidence::default());
            keys = 0;
            style = next_style;
        }
        active = true;
        keys |= bit;
        let evidence = candidate.as_mut().expect("candidate");
        if key == "pass" || key == "fail" {
            let Some(value) = caps.get(3).and_then(|v| v.as_str().parse::<i64>().ok()) else {
                // An unrepresentable count cannot establish a complete aggregate.
                active = false;
                candidate = Some(NodeEvidence::default());
                return;
            };
            if key == "pass" {
                evidence.passed = value;
            } else {
                evidence.failed = value;
            }
        }
        evidence.complete = keys & 12 == 12;
    });
    candidate
}

fn node_evidence(stdout: &str, stderr: &str) -> NodeEvidence {
    match (node_stream_evidence(stdout), node_stream_evidence(stderr)) {
        (Some(_), Some(mut evidence)) => {
            // There is no cross-stream chronology: never combine or pick a pass.
            evidence.complete = false;
            evidence
        }
        (Some(evidence), None) | (None, Some(evidence)) => evidence,
        (None, None) => NodeEvidence::default(),
    }
}

fn node_ok(code: i32, evidence: &NodeEvidence) -> bool {
    code == 0 && evidence.complete && evidence.passed > 0 && evidence.failed == 0
}

/// Grace for the pipes to reach EOF once a runner exits 0 and its process group is killed.
const PIPE_GRACE: Duration = Duration::from_secs(1);

/// Bytes one runner pipe delivered; `failed` once a read errored.
#[derive(Default)]
struct PipeCapture {
    bytes: Vec<u8>,
    failed: bool,
}

/// Reads a pipe to its end on a thread. The bytes read so far stay in the shared capture, so a read cut short by the
/// grace keeps what it captured.
fn drain_pipe<R: Read + Send + 'static>(
    mut pipe: R,
) -> (Arc<Mutex<PipeCapture>>, std::thread::JoinHandle<()>) {
    let sink = Arc::new(Mutex::new(PipeCapture::default()));
    let writer = Arc::clone(&sink);
    let reader = std::thread::spawn(move || {
        let mut chunk = [0u8; 8192];
        gsd_continuum::unfold(|| match pipe.read(&mut chunk) {
            Ok(0) => Some(()),
            Ok(read) => {
                writer
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .bytes
                    .extend_from_slice(&chunk[..read]);
                None
            }
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => None,
            Err(_) => {
                writer.lock().unwrap_or_else(PoisonError::into_inner).failed = true;
                Some(())
            }
        });
    });
    (sink, reader)
}

/// Kills the process group led by `leader`, the runner spawned with `process_group(0)`. An empty group is not an error.
fn kill_group(leader: u32) {
    if let Some(group) = i32::try_from(leader)
        .ok()
        .and_then(rustix::process::Pid::from_raw)
    {
        let _ = rustix::process::kill_process_group(group, rustix::process::Signal::KILL);
    }
}

fn run_cmd_streams(
    cmd: &[String],
    cwd: &Path,
    timeout: u64,
) -> Result<(i32, String, String), SeamError> {
    let mut child = Command::new(&cmd[0])
        .args(&cmd[1..])
        .current_dir(cwd)
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .stdin(std::process::Stdio::null())
        // The runner leads its own process group, so a daemon it leaves behind can be killed with it.
        .process_group(0)
        .spawn()
        .map_err(|_| {
            before_any_write(SeamError::new(
                ErrorCode::Dep,
                "a runner could not be started; Python answers",
            ))
        })?;
    // Both pipes are drained while the child runs. A runner that writes more than a pipe buffer would otherwise block
    // on the write and be reported as a timeout.
    let (Some(out_pipe), Some(err_pipe)) = (child.stdout.take(), child.stderr.take()) else {
        child.kill().ok();
        child.wait().ok();
        return Err(before_any_write(SeamError::new(
            ErrorCode::Dep,
            "a runner's output pipe is missing; Python answers",
        )));
    };
    let (out_sink, out_reader) = drain_pipe(out_pipe);
    let (err_sink, err_reader) = drain_pipe(err_pipe);
    let deadline = std::time::Instant::now() + Duration::from_secs(timeout.max(1));
    let mut exited = None;
    let mut grace_until = None;
    gsd_continuum::try_unfold(|| -> Result<ControlFlow<_>, SeamError> {
        if exited.is_none() {
            exited = child.try_wait().map_err(|_| {
                before_any_write(SeamError::new(
                    ErrorCode::Dep,
                    "a runner could not be waited; Python answers",
                ))
            })?;
            // A runner that exits 0 before the deadline may leave a daemon holding the pipes: the group is killed.
            if exited.is_some_and(|status| status.code() == Some(0))
                && std::time::Instant::now() <= deadline
            {
                kill_group(child.id());
                grace_until = Some(std::time::Instant::now() + PIPE_GRACE);
            }
        }
        if let Some(status) = exited {
            let pipes_done = out_reader.is_finished() && err_reader.is_finished();
            let grace_over = grace_until.is_some_and(|until| std::time::Instant::now() >= until);
            if pipes_done || grace_over {
                let stdout = read_pipe(&out_sink)?;
                let stderr = read_pipe(&err_sink)?;
                return Ok(ControlFlow::Break((
                    status.code().unwrap_or(1),
                    String::from_utf8_lossy(&stdout).into_owned(),
                    String::from_utf8_lossy(&stderr).into_owned(),
                )));
            }
        }
        // A runner that exited 0 has its grace running instead of the deadline.
        if grace_until.is_none() && std::time::Instant::now() > deadline {
            child.kill().ok();
            child.wait().ok();
            // The reader threads are left to finish on their own once the pipes close.
            return Err(before_any_write(SeamError::new(
                ErrorCode::Dep,
                "a runner exceeded --timeout; Python answers",
            )));
        }
        std::thread::sleep(Duration::from_millis(20));
        Ok(ControlFlow::Continue(()))
    })
}

fn run_cmd(cmd: &[String], cwd: &Path, timeout: u64) -> Result<(i32, String), SeamError> {
    let (code, mut stdout, stderr) = run_cmd_streams(cmd, cwd, timeout)?;
    stdout.push_str(&stderr);
    Ok((code, stdout))
}

fn read_pipe(sink: &Mutex<PipeCapture>) -> Result<Vec<u8>, SeamError> {
    let capture = sink.lock().unwrap_or_else(PoisonError::into_inner);
    if capture.failed {
        return Err(before_any_write(SeamError::new(
            ErrorCode::Dep,
            "a runner's output could not be read; Python answers",
        )));
    }
    Ok(capture.bytes.clone())
}

fn finding(
    id: &str,
    severity: &str,
    kind: &str,
    summary: &str,
    evidence: &str,
    owner: &str,
) -> Json {
    Json::Obj(vec![
        ("id".into(), jstr(id)),
        ("severity".into(), jstr(severity)),
        ("kind".into(), jstr(kind)),
        ("summary".into(), jstr(summary)),
        ("evidence".into(), jstr(evidence)),
        ("ac_ref".into(), Json::Null),
        ("owner_suggestion".into(), jstr(owner)),
        ("location".into(), Json::Null),
    ])
}

fn tiers_for(risk: &str, tier: Option<&str>) -> Vec<String> {
    if let Some(tier) = tier {
        return tier
            .split(',')
            .filter(|item| !item.is_empty())
            .map(str::to_string)
            .collect();
    }
    match risk {
        "low" => vec!["unit".into()],
        "high" => vec![
            "unit".into(),
            "integration".into(),
            "e2e".into(),
            "perf".into(),
        ],
        _ => vec!["unit".into(), "integration".into()],
    }
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// The commit condition of `issue_gate`: a store call (`task_id` given) whose plan has no error and writes rows. The no-task
/// path derives the plan without a store and commits nothing, so its writes are not recorded.
fn committed(request: &GateIssueRequest, plan: &gsd_taskwriter::GatePlan) -> bool {
    request.task_id.is_some() && plan.error.is_none() && !plan.writes.is_empty()
}

/// Writes the verdict file and its directory. A failure after a commit is final: the verdict is recorded and must not be
/// recorded again. Otherwise nothing was committed and the failure is not_started, so Python answers.
fn write_plan_file(
    swarm: &Path,
    plan: &gsd_taskwriter::GatePlan,
    committed: bool,
) -> Result<(), SeamError> {
    let refuse = |reason: &str| {
        if committed {
            after_commit(SeamError::new(
                ErrorCode::Internal,
                format!("the verdict is recorded in the Task Store, but {reason}; the outcome is final and is not run again"),
            ))
        } else {
            before_any_write(SeamError::new(
                ErrorCode::Dep,
                format!("{reason}; Python answers"),
            ))
        }
    };
    if plan.ensure_verdicts_dir {
        fs::create_dir_all(swarm.join("verdicts"))
            .map_err(|_| refuse("the verdicts directory could not be created"))?;
    }
    if let Some(file) = &plan.file {
        fs::write(swarm.join("verdicts").join(&file.name), &file.bytes)
            .map_err(|_| refuse("the verdict file could not be written"))?;
    }
    Ok(())
}

fn reply_of(body: Json, exit_code: i32) -> Reply {
    Reply {
        exit_code,
        stdout: format!("{}\n", to_python_json(&body)),
    }
}

/// Answers one served `qa_gate` call. A [`SeamError`] of `E-DEP` is not-started: the selector runs Python.
pub async fn answer(call: &Invocation) -> Result<Reply, SeamError> {
    answer_with_keys(call, KeyMaterial::from_env).await
}

/// [`answer`] with the key material resolved by `key_material`, so a test supplies keys without touching the process
/// environment. The lookup keeps its place in the call: after the runs and before the store.
async fn answer_with_keys<E>(
    call: &Invocation,
    key_material: impl FnOnce() -> Result<KeyMaterial, E>,
) -> Result<Reply, SeamError> {
    let Some(args) = parse(&call.argv) else {
        return Err(before_any_write(SeamError::new(
            ErrorCode::Dep,
            "qa_gate argv is outside the host grammar; Python answers",
        )));
    };
    let root = canonical_or(&call.root.join(args.root.as_deref().unwrap_or(".")));
    let risk = args.risk.clone().unwrap_or_else(|| "medium".to_string());
    if args.risk.is_none() && (args.task_id.is_some()) {
        return Err(before_any_write(SeamError::new(
            ErrorCode::Dep,
            "a risk class taken from the store is Python's; pass --risk-class",
        )));
    }
    let tiers = tiers_for(&risk, args.tier.as_deref());
    let mut runs: Vec<(String, Json)> = TIERS
        .iter()
        .map(|tier| ((*tier).to_string(), jstr("skipped:not-selected")))
        .collect();
    let mut findings: Vec<Json> = Vec::new();
    let mut executed: Vec<Executed> = Vec::new();
    if args.dry_run {
        tiers.iter().for_each(|tier| {
            if let Some(slot) = runs.iter_mut().find(|(name, _)| name == tier) {
                slot.1 = jstr("pass");
            }
        });
    } else {
        if has_dotnet_project(&root) {
            // scripts/qa_gate.py runs the .NET workload here; the host route does not implement it.
            return Err(before_any_write(SeamError::new(
                ErrorCode::Dep,
                "a .NET project is under the gate root; the host route does not serve .NET, Python answers",
            )));
        }
        let runners = detect_runners(&root, &call.env, args.timeout)?;
        if runners.is_empty() {
            let severity = if risk == "low" { "minor" } else { "major" };
            findings.push(finding(
                "QF-000",
                severity,
                "coverage",
                "no test runner detected in repository",
                &root.display().to_string(),
                "A05",
            ));
            tiers.iter().for_each(|tier| {
                if let Some(slot) = runs.iter_mut().find(|(name, _)| name == tier) {
                    slot.1 = jstr("skipped:infra");
                }
            });
        } else {
            runners.iter().try_for_each(|runner| -> Result<(), SeamError> {
                let (code, mut out, stderr) = run_cmd_streams(&runner.cmd, &root, args.timeout)?;
                let node = runner.node_test.then(|| node_evidence(&out, &stderr));
                out.push_str(&stderr);
                let (passed, failed, ok) = if let Some(evidence) = &node {
                    (evidence.passed, evidence.failed, node_ok(code, evidence))
                } else {
                    let passed = count(runner.pass_re, &out);
                    let failed = count(runner.fail_re, &out);
                    (passed, failed, code == 0 && failed == 0)
                };
                let tail = out
                    .chars()
                    .rev()
                    .take(1500)
                    .collect::<String>()
                    .chars()
                    .rev()
                    .collect::<String>();
                executed.push(Executed {
                    runner: runner.name.into(),
                    returncode: code,
                    passed,
                    failed,
                    tail: tail.clone(),
                    evidence_complete: node.as_ref().map(|e| e.complete),
                });
                // A later passing runner must never overwrite an earlier tier failure (scripts/qa_gate.py).
                ["unit", "integration"].into_iter().for_each(|tier| {
                    if tiers.iter().any(|item| item == tier) {
                        if let Some(slot) = runs.iter_mut().find(|(name, _)| name == tier) {
                            let failed = !ok || slot.1 == jstr("fail");
                            slot.1 = jstr(if failed { "fail" } else { "pass" });
                        }
                    }
                });
                if !ok {
                    let id = format!("QF-{:03}", findings.len() + 1);
                    let evidence: String = out
                        .chars()
                        .rev()
                        .take(800)
                        .collect::<String>()
                        .chars()
                        .rev()
                        .collect();
                    let summary = if code == 0
                        && node.as_ref().is_some_and(|e| !e.complete || e.passed == 0)
                    {
                        "npm test missing Node test evidence (complete pass/fail aggregate with passed > 0 required)".into()
                    } else {
                        format!("{} failed ({failed} failing)", runner.name)
                    };
                    findings.push(finding(
                        &id,
                        "major",
                        "functional",
                        &summary,
                        &evidence,
                        "A05",
                    ));
                }
                Ok(())
            })?;
            ["e2e", "perf"].into_iter().for_each(|tier| {
                if tiers.iter().any(|item| item == tier) {
                    if let Some(slot) = runs.iter_mut().find(|(name, _)| name == tier) {
                        slot.1 = jstr("skipped:infra");
                    }
                    if risk == "high" {
                        let id = format!("QF-{:03}", findings.len() + 1);
                        findings.push(finding(&id, "major", tier, &format!("{tier} tier required for risk_class=high but no harness configured"), "", "A11"));
                    }
                }
            });
        }
        if args.min_coverage > 0 && executed.iter().any(|item| item.runner == "pytest") {
            let (code, out) = run_cmd(
                &[
                    python_bin(&call.env),
                    "-m".into(),
                    "pytest".into(),
                    "-q".into(),
                    "--cov".into(),
                    "--cov-report=term".into(),
                    "-p".into(),
                    "no:cacheprovider".into(),
                ],
                &root,
                args.timeout,
            )?;
            let total = regex::Regex::new(r"TOTAL.*?(\d+)%")
                .ok()
                .and_then(|re| re.captures(&out))
                .and_then(|caps| caps.get(1));
            if let Some(found) = total {
                if found.as_str().parse::<i64>().unwrap_or(100) < args.min_coverage {
                    let id = format!("QF-{:03}", findings.len() + 1);
                    findings.push(finding(
                        &id,
                        "major",
                        "coverage",
                        &format!("coverage {}% < {}%", found.as_str(), args.min_coverage),
                        "",
                        "A05",
                    ));
                }
            } else {
                let id = format!("QF-{:03}", findings.len() + 1);
                let last_lines = out
                    .lines()
                    .rev()
                    .take(10)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join("\n");
                findings.push(finding(
                    &id,
                    "major",
                    "coverage",
                    &format!(
                        "coverage not measured: no TOTAL percent line in the coverage run; required minimum {}%; coverage run exit code {}",
                        args.min_coverage, code
                    ),
                    &last_lines,
                    "A05",
                ));
            }
        }
    }
    let own = load_per_target(args.per_target.as_deref(), findings.len())?;
    let request = GateIssueRequest {
        gate: "quality".into(),
        agent_id: if args.dry_run {
            "A08@dry".into()
        } else {
            "A08@local".into()
        },
        findings: findings.clone(),
        runs: runs.clone(),
        expires_s: 86400,
        extra: Vec::new(),
        simulate: args.dry_run,
        per_target: own.clone(),
        task_id: args.task_id.clone(),
        correlation_id: args.correlation_id.clone(),
        session: env_value(&call.env, "SWARM_AGENT_SESSION") == Some("1"),
        dryrun_fail: std::env::var("SWARM_DRYRUN_FAIL").unwrap_or_default(),
        now: now_secs(),
    };
    let keys = key_material().map_err(|_| {
        before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the signing configuration is Python's",
        ))
    })?;
    let mut ids = SystemIds::open().map_err(|_| {
        before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the id source could not be opened; Python answers",
        ))
    })?;
    let swarm = resolve_swarm_dir(&root, env_value(&call.env, "SWARM_DIR"));
    let plan = if request.task_id.is_none() {
        gsd_taskwriter::derive_gate_issue(
            &request,
            &gsd_taskwriter::StoreFacts::default(),
            &keys,
            &mut ids,
        )
        .map_err(|Decline(reason)| before_any_write(SeamError::new(ErrorCode::Dep, reason)))?
    } else {
        let store = open_for_write(&WriterConfig::new(swarm.join("tasks.db")))
            .await
            .map_err(|error| {
                if error.write_state() == gsd_taskwriter::WriteState::NotStarted {
                    before_any_write(error.to_seam_error())
                } else {
                    error.to_seam_error()
                }
            })?;
        TaskStoreWriter::new(store)
            .issue_gate(&request, &keys, &mut ids)
            .await
            .map_err(|error| {
                if error.write_state() == gsd_taskwriter::WriteState::NotStarted {
                    before_any_write(error.to_seam_error())
                } else {
                    error.to_seam_error()
                }
            })?
    };
    if let Some(error) = &plan.error {
        write_plan_file(&swarm, &plan, committed(&request, &plan))?;
        return Err(error.clone());
    }
    write_plan_file(&swarm, &plan, committed(&request, &plan))?;
    let envelope = plan.envelope.clone().unwrap_or(Json::Obj(vec![]));
    let verdict = verdict_of(&envelope, &plan.recorded);
    let mut reported = findings;
    reported.extend(own.iter().flat_map(|(_, items)| items.iter().cloned()));
    let runners: Vec<String> = executed.iter().map(|item| item.runner.clone()).collect();
    let summary = format!(
        "quality gate {} — runners: {}",
        verdict.to_uppercase(),
        if runners.is_empty() {
            "none".into()
        } else {
            format!("{runners:?}").replace('"', "'")
        }
    );
    let body = Json::Obj(vec![
        (
            "status".into(),
            jstr(if verdict == "pass" { "ok" } else { "fail" }),
        ),
        ("verdict".into(), jstr(&verdict)),
        ("risk_class".into(), jstr(&risk)),
        ("runs".into(), Json::Obj(runs)),
        ("findings".into(), Json::Arr(reported.clone())),
        (
            "executed".into(),
            Json::Arr(executed.iter().map(executed_json).collect()),
        ),
        ("envelope".into(), envelope),
        (
            "recorded".into(),
            Json::Arr(plan.recorded.iter().map(|(id, _)| jstr(id)).collect()),
        ),
        ("summary".into(), jstr(&summary)),
        ("agent".into(), jstr("A08")),
        ("script".into(), jstr("qa_gate")),
    ]);
    let major = reported.iter().any(|item| {
        matches!(
            obj_str(item, "severity"),
            Some("major" | "critical" | "blocker")
        )
    });
    let exit_code = if verdict == "fail" || major { 1 } else { 0 };
    Ok(reply_of(body, exit_code))
}

fn obj_str<'a>(value: &'a Json, key: &str) -> Option<&'a str> {
    let Json::Obj(fields) = value else {
        return None;
    };
    fields
        .iter()
        .find(|(name, _)| name == key)
        .and_then(|(_, value)| match value {
            Json::Str(text) => Some(text.as_str()),
            _ => None,
        })
}

fn executed_json(item: &Executed) -> Json {
    let mut fields = vec![
        ("runner".into(), jstr(&item.runner)),
        ("returncode".into(), Json::Int(i64::from(item.returncode))),
        ("passed".into(), Json::Int(item.passed)),
        ("failed".into(), Json::Int(item.failed)),
        ("tail".into(), jstr(&item.tail)),
    ];
    if let Some(complete) = item.evidence_complete {
        fields.push(("evidence_complete".into(), Json::Bool(complete)));
    }
    Json::Obj(fields)
}

fn verdict_of(envelope: &Json, recorded: &[(String, Json)]) -> String {
    let fail = std::iter::once(envelope)
        .chain(recorded.iter().map(|(_, env)| env))
        .any(|env| {
            let Json::Obj(fields) = env else {
                return false;
            };
            let Some(Json::Obj(payload)) = fields
                .iter()
                .find(|(name, _)| name == "payload")
                .map(|(_, value)| value)
            else {
                return false;
            };
            obj_str(&Json::Obj(payload.clone()), "verdict") == Some("fail")
        });
    if fail { "fail" } else { "pass" }.into()
}

fn load_per_target(
    path: Option<&str>,
    offset: usize,
) -> Result<Vec<(String, Vec<Json>)>, SeamError> {
    let Some(path) = path else {
        return Ok(Vec::new());
    };
    let text = fs::read_to_string(path).map_err(|_| {
        before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the findings file could not be read; Python answers",
        ))
    })?;
    let value: serde_json::Value = serde_json::from_str(&text).map_err(|_| {
        before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the findings file is not JSON this route proves; Python answers",
        ))
    })?;
    let Some(object) = value.as_object() else {
        return Err(before_any_write(SeamError::new(
            ErrorCode::Dep,
            "the findings file is not an object; Python answers",
        )));
    };
    let mut index = offset;
    object
        .iter()
        .map(|(target, items)| {
            let Some(list) = items.as_array() else {
                return Err(before_any_write(SeamError::new(
                    ErrorCode::Dep,
                    "a findings value is not a list; Python answers",
                )));
            };
            let parsed = list
                .iter()
                .map(|item| {
                    index += 1;
                    let Some(object) = item.as_object() else {
                        return Err(before_any_write(SeamError::new(
                            ErrorCode::Dep,
                            "a finding is not an object; Python answers",
                        )));
                    };
                    let severity = object
                        .get("severity")
                        .and_then(|v| v.as_str())
                        .unwrap_or("minor");
                    let id = object
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(str::to_string)
                        .unwrap_or_else(|| format!("QF-{index:03}"));
                    let kind = object
                        .get("kind")
                        .and_then(|v| v.as_str())
                        .unwrap_or("semantic");
                    let summary = object.get("summary").and_then(|v| v.as_str()).unwrap_or("");
                    let evidence = object
                        .get("evidence")
                        .and_then(|v| v.as_str())
                        .unwrap_or("");
                    let owner = object
                        .get("owner_suggestion")
                        .and_then(|v| v.as_str())
                        .unwrap_or("A05");
                    Ok(finding(&id, severity, kind, summary, evidence, owner))
                })
                .collect::<Result<Vec<_>, _>>()?;
            Ok((target.clone(), parsed))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::{
        committed, count, has_dotnet_project, is_node_test_script, literal_commands, node_evidence,
        node_ok, parse, pytest_importable, run_cmd, write_plan_file, NodeEvidence,
    };
    use gsd_envelope::{KeyFilePresence, KeyMaterial};
    use gsd_failure::ErrorCode;
    use gsd_route::{Json, SeamError};
    use gsd_taskwriter::{GateFile, GateIssueRequest, GatePlan, GateWrite};
    use std::ffi::OsString;

    #[test]
    fn a_flag_value_is_consumed_once_and_never_read_again_as_a_flag() {
        let argv = |words: &[&str]| {
            words
                .iter()
                .map(|word| word.to_string())
                .collect::<Vec<_>>()
        };
        let task_id = |words: &[&str]| parse(&argv(words)).map(|args| args.task_id);
        let t1 = Some(Some("T1".to_string()));
        assert_eq!(task_id(&["--json", "--task-id", "T1", "--json"]), t1);
        // A following word that starts with `-` is refused, so `--json` cannot be swallowed as a value.
        assert_eq!(task_id(&["--task-id", "--json", "--json"]), None);
        // An inline value is data: it does not count as the `--json` the route requires.
        assert_eq!(task_id(&["--task-id=--json"]), None);
        assert_eq!(
            task_id(&["--task-id=--json", "--json"]),
            Some(Some("--json".to_string()))
        );
    }

    #[test]
    fn the_count_sums_the_first_digit_group_of_each_match() {
        assert_eq!(count(r"(\d+) passed", "3 passed, 1 passed"), 4);
        assert_eq!(count(r"(\d+) failed|(\d+) error", "2 failed\n1 error"), 3);
        assert_eq!(count(r"^ok", "ok\nok"), 2);
    }

    #[test]
    fn legacy_npm_accounting_parses_jest_and_mocha_samples() {
        let pass_re = r"Tests:\s+(\d+) passed|(\d+) passing";
        let fail_re = r"(\d+) failed|(\d+) failing";
        assert_eq!(count(pass_re, "Tests: 3 passed\n2 passing"), 5);
        assert_eq!(count(fail_re, "1 failed\n2 failing"), 3);
        assert_eq!(count(pass_re, "# pass 3\n# fail 0\n"), 0);
        assert_eq!(count(fail_re, "# pass 0\n# fail 2\n"), 0);
    }

    #[test]
    fn node_selector_accepts_only_literal_terminal_node_test_commands() {
        for script in [
            "node --test",
            "node --test 'dist/test/**/*.test.js'",
            "tsc -p tsconfig.json && node --test \"dist/test/**/*.test.js\"",
            "node --test-reporter=tap --test test.js",
            "node --test --test-reporter spec test.js",
            "node --test-reporter spec --test test.js",
            "node --test --test-reporter=spec test.js",
            "'node' --test 'literal;$.test.js'",
            "tsc -p 'a && b.json'&&node --test a\\ b.test.js",
            "/usr/bin/tsc -p tsconfig.json && node --test ''",
        ] {
            assert!(is_node_test_script(script), "{script}");
        }
        let parsed =
            literal_commands("tsc -p tsconfig.json && node --test \"dist/test/**/*.test.js\"")
                .expect("literal Realm chain");
        assert_eq!(parsed[1][2], "dist/test/**/*.test.js");
    }

    #[test]
    fn node_selector_declines_shell_and_runner_lookalikes() {
        for script in [
            "",
            "node",
            "nodejs --test",
            "./node --test",
            "/usr/bin/node --test",
            "echo 'node --test'",
            "echo node --test",
            "node 'node --test'",
            "node -e 'node --test'",
            "node --eval 'node --test'",
            "node -p 'node --test'",
            "node --test-reporter 'node --test'",
            "node --test-reporter=json --test",
            "node --test --test",
            "node --test-reporter=tap --test --test-reporter=spec",
            "node --test --unknown",
            "node --test a.js --test-reporter=tap",
            "node --test -- a.js",
            "node --test dist/**/*.test.js",
            "node --test $TESTS",
            "node --test \"${TESTS}\"",
            "node --test $(echo a.js)",
            "node --test `echo a.js`",
            "node --test > output",
            "node --test | cat",
            "node --test; echo ok",
            "node --test || echo ok",
            "node --test &",
            "node --test &&",
            "&& node --test",
            "true && && node --test",
            "if true && node --test",
            "env X=1 && node --test",
            "X=1 && node --test",
            "sh -c true && node --test",
            "command node --test",
            "time node --test",
            "node --test\n",
            "node --test\\\na.js",
            "node --test 'unclosed",
            "node --test a\\",
            "node --test # comment",
            "node --test ~/a.js",
            "node --test {a,b}.js",
            "node --test \"$(echo a)\"",
            "node --test\0",
            "/bin/sh -c true && node --test",
            "/usr/bin/env true && node --test",
            "./tools/sudo true && node --test",
            "node --test\u{000b}file.js",
            "node --test\u{000c}file.js",
            "node --test\u{007f}file.js",
            "node --test\u{0085}file.js",
        ] {
            assert!(!is_node_test_script(script), "{script:?}");
        }
    }

    #[test]
    fn node_counts_use_only_the_terminal_top_level_block() {
        for (text, passed, failed, complete) in [
            (
                "# tests 3\n# pass 2\n# fail 1\n# duration_ms 1.5\n",
                2,
                1,
                true,
            ),
            (
                "ℹ tests 2\nℹ pass 2\nℹ fail 0\nℹ duration_ms 1\n",
                2,
                0,
                true,
            ),
            (
                "    # pass 8\n    # fail 4\nok 1 - nested\n# pass 1\n# fail 0\n",
                1,
                0,
                true,
            ),
            (
                "\x1b[32mℹ pass 1\x1b[39m\n\x1b[32mℹ fail 0\x1b[39m\n",
                1,
                0,
                true,
            ),
            ("# pass 2\n# fail 0\n# pass 1\n", 1, 0, false),
            ("# pass 2\n# fail 0\n\n# tests 0\n", 0, 0, false),
            ("# pass 2\n# fail 0\nℹ pass 1\n", 1, 0, false),
            ("# pass 2\nℹ fail 0\n", 0, 0, false),
            ("# pass 2\nnoise\n# fail 0\n", 0, 0, false),
            (
                "# pass 9\n# fail 2\n# tests 1\n# tests 1\n# pass 1\n# fail 0\n",
                1,
                0,
                true,
            ),
            ("ok 1 - individual\n", 0, 0, false),
            ("# pass 0\n# fail 0\n# skipped 1\n# todo 1\n", 0, 0, true),
            ("", 0, 0, false),
        ] {
            assert_eq!(
                node_evidence(text, ""),
                NodeEvidence {
                    passed,
                    failed,
                    complete
                },
                "{text:?}"
            );
        }
        assert_eq!(
            node_evidence("# pass 2\n# fail 0\n", "ℹ pass 1\nℹ fail 0\n"),
            NodeEvidence {
                passed: 1,
                failed: 0,
                complete: false
            },
        );
        assert_eq!(
            node_evidence("# pass 2\n", "# fail 1\n"),
            NodeEvidence {
                passed: 0,
                failed: 1,
                complete: false
            },
        );
    }

    #[test]
    fn node_verdict_requires_real_positive_evidence_and_successful_exit() {
        assert!(node_ok(0, &node_evidence("# pass 1\n# fail 0\n", "")));
        assert!(!node_ok(1, &node_evidence("# pass 1\n# fail 0\n", "")));
        assert!(!node_ok(0, &node_evidence("# pass 1\n# fail 1\n", "")));
        assert!(!node_ok(0, &node_evidence("# pass 0\n# fail 0\n", "")));
        assert!(!node_ok(0, &node_evidence("# pass 1\n", "")));
        assert!(!node_ok(0, &node_evidence("", "")));
    }

    fn write_state(error: &SeamError) -> Option<&str> {
        error.details().iter().find_map(|(key, value)| match value {
            Json::Str(state) if key == "write_state" => Some(state.as_str()),
            _ => None,
        })
    }

    fn plan(writes: Vec<GateWrite>) -> GatePlan {
        GatePlan {
            file: Some(GateFile {
                name: "T-1.quality.json".into(),
                bytes: "{}".into(),
            }),
            writes,
            ..GatePlan::default()
        }
    }

    #[test]
    fn a_verdict_file_that_fails_after_the_commit_is_final() {
        let dir = tempfile::tempdir().expect("tempdir");
        // `verdicts` is a file, so the verdict file cannot be created under it.
        std::fs::write(dir.path().join("verdicts"), "not a directory").expect("collide");
        let committed = plan(vec![GateWrite::Notes {
            task_id: "T-1".into(),
            text: "{}".into(),
            updated_at: 1.0,
        }]);
        let error = write_plan_file(dir.path(), &committed, true).expect_err("the write fails");
        assert_eq!(write_state(&error), Some("final"));
        assert_eq!(error.code(), ErrorCode::Internal);
        assert!(
            error.message().contains("the verdict is recorded"),
            "{}",
            error.message()
        );
    }

    #[test]
    fn a_verdict_file_that_fails_without_a_commit_is_not_started() {
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(dir.path().join("verdicts"), "not a directory").expect("collide");
        let error =
            write_plan_file(dir.path(), &plan(Vec::new()), false).expect_err("the write fails");
        assert_eq!(write_state(&error), Some("not_started"));
        assert_eq!(error.code(), ErrorCode::Dep);
    }

    fn no_task_request() -> GateIssueRequest {
        GateIssueRequest {
            gate: "quality".into(),
            agent_id: "A08".into(),
            findings: Vec::new(),
            runs: Vec::new(),
            expires_s: 3600,
            extra: Vec::new(),
            simulate: false,
            per_target: Vec::new(),
            task_id: None,
            correlation_id: None,
            session: false,
            dryrun_fail: String::new(),
            now: 1_700_000_000.0,
        }
    }

    #[test]
    fn a_no_task_verdict_file_failure_is_not_started() {
        let dir = tempfile::tempdir().expect("tempdir");
        // `verdicts` is a file, so the verdict file cannot be created under it.
        std::fs::write(dir.path().join("verdicts"), "not a directory").expect("collide");
        let derived = plan(vec![GateWrite::Notes {
            task_id: "T-1".into(),
            text: "{}".into(),
            updated_at: 1.0,
        }]);
        let commits = committed(&no_task_request(), &derived);
        assert!(!commits, "the no-task path writes no store rows");
        let error = write_plan_file(dir.path(), &derived, commits).expect_err("the write fails");
        assert_eq!(write_state(&error), Some("not_started"));
        assert_eq!(error.code(), ErrorCode::Dep);
    }

    #[test]
    fn a_runner_that_writes_more_than_a_pipe_buffer_is_not_a_timeout() {
        let dir = tempfile::tempdir().expect("tempdir");
        // 256 KiB is several pipe buffers: an undrained pipe blocks the runner until the deadline.
        let cmd = vec![
            "sh".to_string(),
            "-c".to_string(),
            "head -c 262144 /dev/zero".to_string(),
        ];
        let (code, text) =
            run_cmd(&cmd, dir.path(), 10).expect("a runner that exits 0 is not a timeout");
        assert_eq!(code, 0);
        assert_eq!(text.len(), 262_144);
    }

    #[test]
    fn a_hung_interpreter_is_refused_at_the_runner_deadline() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().expect("tempdir");
        let interpreter = dir.path().join("sleepy-python");
        std::fs::write(&interpreter, "#!/bin/sh\nexec sleep 30\n").expect("write");
        std::fs::set_permissions(&interpreter, std::fs::Permissions::from_mode(0o755))
            .expect("chmod");
        let env = vec![(
            "GSD_QA_PYTHON".to_string(),
            interpreter.display().to_string(),
        )];
        let started = std::time::Instant::now();
        let outcome = pytest_importable(&env, 1);
        assert!(
            started.elapsed() < std::time::Duration::from_secs(20),
            "the probe waited past its one-second deadline"
        );
        let error = outcome.expect_err("a probe that exceeds the deadline is a refusal");
        assert_eq!(error.code(), ErrorCode::Dep);
    }

    #[test]
    fn a_dotnet_project_file_of_each_listed_kind_is_refused() {
        for suffix in [
            ".sln", ".slnx", ".slnf", ".csproj", ".fsproj", ".vbproj", ".CSPROJ",
        ] {
            let dir = tempfile::tempdir().expect("tempdir");
            std::fs::write(dir.path().join(format!("app{suffix}")), "").expect("write");
            assert!(
                has_dotnet_project(dir.path()),
                "{suffix} is a .NET workload"
            );
        }
        let nested = tempfile::tempdir().expect("tempdir");
        std::fs::create_dir_all(nested.path().join("src/app")).expect("mkdir");
        std::fs::write(nested.path().join("src/app/app.fsproj"), "").expect("write");
        assert!(
            has_dotnet_project(nested.path()),
            "a nested project file is found"
        );
    }

    #[test]
    fn a_root_without_a_dotnet_project_file_is_served() {
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::create_dir_all(dir.path().join("src")).expect("mkdir");
        std::fs::write(dir.path().join("Cargo.toml"), "").expect("write");
        std::fs::write(dir.path().join("src/lib.rs"), "").expect("write");
        std::fs::write(dir.path().join("notes.csproj.bak"), "").expect("write");
        std::fs::write(dir.path().join(".csproj"), "").expect("write");
        assert!(
            !has_dotnet_project(dir.path()),
            "no .NET project file is present"
        );
        assert!(
            !has_dotnet_project(&dir.path().join("missing")),
            "a missing root has no workload"
        );
    }

    #[test]
    fn a_dotnet_project_file_in_an_excluded_directory_is_not_refused() {
        for skipped in [
            ".git",
            ".swarm",
            "node_modules",
            "bin",
            "obj",
            ".venv",
            "venv",
        ] {
            let dir = tempfile::tempdir().expect("tempdir");
            std::fs::create_dir_all(dir.path().join(skipped).join("nested")).expect("mkdir");
            std::fs::write(dir.path().join(skipped).join("nested/app.csproj"), "").expect("write");
            assert!(!has_dotnet_project(dir.path()), "{skipped} is pruned");
            std::fs::create_dir_all(dir.path().join("src")).expect("mkdir");
            std::fs::write(dir.path().join("src/app.csproj"), "").expect("write");
            assert!(
                has_dotnet_project(dir.path()),
                "a project beside {skipped} is found"
            );
        }
        let outside = tempfile::tempdir().expect("tempdir");
        std::fs::write(outside.path().join("app.csproj"), "").expect("write");
        let root = tempfile::tempdir().expect("tempdir");
        std::os::unix::fs::symlink(outside.path(), root.path().join("linked")).expect("symlink");
        assert!(
            !has_dotnet_project(root.path()),
            "a symlinked directory is never entered"
        );
    }

    /// `qa_gate --json --min-coverage 80` on a pytest repo whose coverage run prints no TOTAL line. The stand-in
    /// interpreter fails `--cov` runs the way pytest does without pytest-cov, so no coverage percent is measured.
    #[test]
    fn min_coverage_without_total_line_adds_coverage_finding() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(
            dir.path().join("pyproject.toml"),
            "[project]\nname = \"fixture\"\n",
        )
        .expect("write pyproject");
        let python = dir.path().join("fake-python");
        std::fs::write(
            &python,
            r#"#!/bin/sh
case "$*" in
  "-c import pytest") exit 0 ;;
  *--cov*) echo "pytest: error: unrecognized arguments: --cov --cov-report=term"; exit 4 ;;
  *) echo "1 passed in 0.01s"; exit 0 ;;
esac
"#,
        )
        .expect("write fake python");
        std::fs::set_permissions(&python, std::fs::Permissions::from_mode(0o755)).expect("chmod");
        // Throwaway test value, not a real key: the gate refuses without a signing key. It reaches the gate through the key
        // seam, and the interpreter through the call's env overlay; the process environment is never written.
        const THROWAWAY_SIGNING_KEY: &str =
            "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff";
        let call = crate::strangler_seam::Invocation {
            agent: "A08".into(),
            script: "qa_gate".into(),
            argv: [
                "--json",
                "--root",
                ".",
                "--risk-class",
                "low",
                "--min-coverage",
                "80",
            ]
            .iter()
            .map(|item| item.to_string())
            .collect(),
            root: dir.path().to_path_buf(),
            env: vec![("GSD_QA_PYTHON".into(), python.display().to_string())],
            deadline: std::time::Duration::from_secs(60),
            effects_path: None,
        };
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let reply = runtime.block_on(super::answer_with_keys(&call, || {
            KeyMaterial::from_lookup(
                |name| (name == "SWARM_SIGNING_KEY").then(|| OsString::from(THROWAWAY_SIGNING_KEY)),
                |_| KeyFilePresence::Absent,
            )
        }));
        let reply = reply.expect("the gate answers");
        let body = gsd_route::parse_json(&reply.stdout).expect("stdout is one JSON object");
        let Some(Json::Arr(findings)) = field(&body, "findings") else {
            panic!("the reply carries a findings array: {body:?}");
        };
        let coverage_major = findings.iter().any(|item| {
            matches!(
                (field(item, "severity"), field(item, "kind")),
                (Some(Json::Str(severity)), Some(Json::Str(kind)))
                    if severity == "major" && kind == "coverage"
            )
        });
        assert!(
            coverage_major,
            "--min-coverage 80 with no TOTAL line must add a major coverage finding; findings: {findings:?}"
        );
    }

    fn field<'a>(value: &'a Json, key: &str) -> Option<&'a Json> {
        let Json::Obj(fields) = value else {
            return None;
        };
        fields
            .iter()
            .find(|(name, _)| name == key)
            .map(|(_, item)| item)
    }

    /// ADG-08: a failing runner in the unit tier makes `runs.unit` fail, whichever runner runs last. The fixture runs a failing
    /// pytest (a stand-in interpreter) and then a passing `npm test`. It is skipped when `npm` is not on PATH, because the npm
    /// runner is then absent and the case cannot arise.
    #[test]
    fn unit_tier_reports_fail_when_any_runner_fails() {
        use std::os::unix::fs::PermissionsExt;
        let npm_on_path = std::env::var_os("PATH")
            .is_some_and(|path| std::env::split_paths(&path).any(|dir| dir.join("npm").is_file()));
        if !npm_on_path {
            eprintln!("skipped: npm is not on PATH, so the npm test runner is absent");
            return;
        }
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(
            dir.path().join("pyproject.toml"),
            "[project]\nname = \"fixture\"\n",
        )
        .expect("write pyproject");
        std::fs::write(
            dir.path().join("package.json"),
            r#"{"name": "fixture", "scripts": {"test": "true"}}"#,
        )
        .expect("write package.json");
        let python = dir.path().join("fake-python");
        std::fs::write(
            &python,
            r#"#!/bin/sh
case "$*" in
  "-c import pytest") exit 0 ;;
  *) echo "1 failed in 0.01s"; exit 1 ;;
esac
"#,
        )
        .expect("write fake python");
        std::fs::set_permissions(&python, std::fs::Permissions::from_mode(0o755)).expect("chmod");
        // Throwaway test value, not a real key: the gate refuses without a signing key. It reaches the gate through the key
        // seam, and the interpreter through the call's env overlay; the process environment is never written.
        const THROWAWAY_SIGNING_KEY: &str =
            "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff";
        let call = crate::strangler_seam::Invocation {
            agent: "A08".into(),
            script: "qa_gate".into(),
            argv: ["--json", "--root", ".", "--risk-class", "low"]
                .iter()
                .map(|item| item.to_string())
                .collect(),
            root: dir.path().to_path_buf(),
            env: vec![("GSD_QA_PYTHON".into(), python.display().to_string())],
            deadline: std::time::Duration::from_secs(60),
            effects_path: None,
        };
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let reply = runtime.block_on(super::answer_with_keys(&call, || {
            KeyMaterial::from_lookup(
                |name| (name == "SWARM_SIGNING_KEY").then(|| OsString::from(THROWAWAY_SIGNING_KEY)),
                |_| KeyFilePresence::Absent,
            )
        }));
        let reply = reply.expect("the gate answers");
        let body = gsd_route::parse_json(&reply.stdout).expect("stdout is one JSON object");
        let Some(runs) = field(&body, "runs") else {
            panic!("the reply carries a runs map: {body:?}");
        };
        assert!(
            matches!(field(runs, "unit"), Some(Json::Str(state)) if state == "fail"),
            "a failing runner must fail the unit tier; runs: {runs:?}"
        );
    }

    /// True once `/proc/<pid>` is gone, or the process has exited and awaits reaping (state `Z` or `X`).
    fn process_has_exited(pid: u32) -> bool {
        match std::fs::read_to_string(format!("/proc/{pid}/stat")) {
            Err(_) => true,
            Ok(stat) => stat
                .rsplit_once(')')
                .and_then(|(_, rest)| rest.trim_start().chars().next())
                .is_some_and(|state| matches!(state, 'Z' | 'X')),
        }
    }

    #[test]
    fn runner_exiting_zero_with_daemon_holding_pipe_completes_promptly() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("runner.sh");
        let pid_file = dir.path().join("daemon.pid");
        // The runner leaves a daemon behind that inherits both pipes and would hold them for 30 seconds. It records
        // the daemon's pid, prints one line and exits 0.
        std::fs::write(
            &script,
            format!(
                "#!/bin/sh\nsleep 30 &\necho $! > '{}'\necho runner-ok\nexit 0\n",
                pid_file.display()
            ),
        )
        .expect("write the fixture");
        let timeout: u64 = 5;
        let cmd = vec![
            "/bin/sh".to_string(),
            script.to_str().expect("utf-8 path").to_string(),
        ];
        let started = std::time::Instant::now();
        let outcome = super::run_cmd_streams(&cmd, dir.path(), timeout);
        let elapsed = started.elapsed();
        let daemon: u32 = std::fs::read_to_string(&pid_file)
            .expect("the runner recorded the daemon pid")
            .trim()
            .parse()
            .expect("the recorded daemon pid is a number");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while !process_has_exited(daemon) && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        let daemon_gone = process_has_exited(daemon);
        if !daemon_gone {
            // Do not leave the daemon running behind a failing test.
            let _ = std::process::Command::new("kill")
                .args(["-KILL", &daemon.to_string()])
                .status();
        }
        let bound = std::time::Duration::from_secs(timeout - 1);
        assert!(
            elapsed < bound,
            "the runner returned after {elapsed:?}; it must return before the {timeout}s timeout"
        );
        let (code, stdout, _stderr) = match outcome {
            Ok(parts) => parts,
            Err(error) => panic!(
                "a runner that exited 0 must not be a timeout: {}",
                error.message()
            ),
        };
        assert_eq!(code, 0);
        assert!(stdout.contains("runner-ok"), "stdout: {stdout:?}");
        assert!(
            daemon_gone,
            "the daemon holding the pipe must be killed with the runner's process group"
        );
    }
}
