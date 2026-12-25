defmodule SwarmControl.ProjectController do
  @moduledoc """
  JSON endpoints over the multi-project Swarm control plane.

  Path parameters identify the project, thread and message ticket; request
  bodies are JSON objects already parsed by `Plug.Parsers` into
  `conn.body_params`.
  """

  use Phoenix.Controller, formats: [:json]

  import Plug.Conn, only: [put_resp_header: 3, put_status: 2]

  alias SwarmControl.ControlMutation
  alias SwarmControl.ProjectSupervisor
  alias SwarmControl.Projects

  @spec list_projects(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def list_projects(conn, _params) do
    case Projects.list() do
      {:ok, projects} when is_list(projects) -> json(conn, %{"projects" => projects})
      {:ok, _other} -> error(conn, "E-INTERNAL: malformed project list")
      {:error, message} -> error(conn, message)
    end
  end

  @spec delete_project(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def delete_project(conn, _params) do
    project = path_param(conn, "project")

    case Projects.remove_project(project) do
      {:ok, removed} ->
        if removed, do: ProjectSupervisor.stop_runtime(project)
        json(conn, %{"removed" => removed})

      {:error, message} ->
        error(conn, message)
    end
  end

  @spec create_project(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def create_project(conn, _params) do
    with {:ok, params} <- body(conn) do
      case Map.fetch(params, "name") do
        {:ok, name} when is_binary(name) ->
          conn
          |> put_status(:created)
          |> respond_created(ProjectSupervisor.start_project(name))

        _other ->
          conn
          |> put_status(:bad_request)
          |> json(%{"error" => "invalid project name"})
      end
    else
      {:error, message} -> bad_request(conn, message)
    end
  end

  @spec project_status(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def project_status(conn, _params) do
    respond_status(conn, ProjectSupervisor.status(path_param(conn, "project")))
  end

  @spec pause_project(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def pause_project(conn, _params) do
    respond_status(conn, ProjectSupervisor.pause(path_param(conn, "project")))
  end

  @spec resume_project(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def resume_project(conn, _params) do
    respond_status(conn, ProjectSupervisor.resume(path_param(conn, "project")))
  end

  @spec stop_project(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def stop_project(conn, _params) do
    respond_status(conn, ProjectSupervisor.stop(path_param(conn, "project")))
  end

  @spec list_runtimes(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def list_runtimes(conn, _params) do
    runtimes = ProjectSupervisor.list() |> Enum.map(&status_json/1)
    json(conn, %{"runtimes" => runtimes})
  end

  @spec version(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def version(conn, _params) do
    case Projects.version() do
      {:ok, payload} -> json(conn, payload)
      {:error, message} -> error(conn, message)
    end
  end

  @spec project_workpool(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def project_workpool(conn, _params) do
    project = path_param(conn, "project")

    case Projects.project_summary(project) do
      {:ok, summary} when is_map(summary) ->
        {runtime_state, transitions} =
          case ProjectSupervisor.status(project) do
            {:ok, status} -> {status.state, status.transitions}
            _other -> {"untracked", 0}
          end

        json(conn, %{
          "name" => project,
          "runtime_state" => runtime_state,
          "transitions" => transitions,
          "breaker" => summary
        })

      {:ok, _other} ->
        error(conn, "E-CONTRACT: malformed project summary")

      {:error, message} ->
        error(conn, message)
    end
  end

  @spec hitl_queue(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def hitl_queue(conn, _params) do
    case hitl_ledger_path() do
      nil ->
        json(conn, %{"configured" => false, "open_blocking" => 0, "items" => []})

      path ->
        with true <- File.exists?(path),
             {:ok, raw} <- File.read(path),
             {:ok, %{"items" => items}} when is_list(items) <- Jason.decode(raw) do
          open =
            items
            |> Enum.filter(&(&1["blocking"] == true and &1["status"] == "OPEN"))
            |> Enum.map(fn item ->
              item
              |> Map.take(["id", "phase", "header", "question", "default"])
              |> Map.put("blocking_ids", [item["id"]])
            end)

          json(conn, %{"configured" => true, "open_blocking" => length(open), "items" => open})
        else
          false ->
            json(conn, %{"configured" => false, "open_blocking" => 0, "items" => []})

          _other ->
            conn
            |> put_status(:service_unavailable)
            |> json(%{"error" => "E-CONTRACT: malformed HITL ledger"})
        end
    end
  end

  @doc """
  Answers one HITL queue item through the append-only ledger client.

  The caller authenticates as the approver with `approver_proof`: the HMAC,
  under that approver's own key, of the canonical
  `{"answer","approver","issued_at","item_id"}` JSON, with `issued_at` inside
  the control-mutation freshness window. A missing, stale or wrong proof is
  `E-POLICY` (403) and nothing is written: the helper signs the ledger record
  with the server key, so it must never run for an unproven name. A proof is
  single-use: it is consumed in the control-mutation replay store before the
  write, so presenting it again is `E-POLICY` (a retry signs a fresh
  `issued_at`); an unavailable replay store is `E-DEP` (503). A write that
  fails after the proof was consumed still burns it: the error names the
  consumed proof, and the retry signs a fresh `issued_at`.

  The write itself is delegated to `python3 -m swarm.hitl_queue_answer`
  (run from the swarm root): the python store is the single writer and the
  approver allowlist authority. Unconfigured store path or swarm root fails
  closed with `E-DEP` (503) before any append.
  """
  @spec hitl_answer_queue_item(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def hitl_answer_queue_item(conn, %{"item_id" => item_id}) do
    with {:ok, body} <- body(conn),
         {:ok, answer} <- required_string(body, "answer"),
         {:ok, approver} <- required_string(body, "approver") do
      entry = %{
        "answer" => answer,
        "approver" => approver,
        "issued_at" => body["issued_at"],
        "item_id" => item_id
      }

      proof =
        with true <-
               ControlMutation.approver_proof?(
                 approver,
                 body["approver_proof"],
                 entry,
                 ~w(answer approver issued_at item_id)
               ),
             {:ok, issued_at} <- ControlMutation.verify_freshness(entry) do
          {:ok, String.trim(body["approver_proof"]), issued_at}
        end

      case {hitl_store_path(), swarm_root(), proof} do
        {store, root, {:ok, sig, issued_at}} when is_binary(store) and is_binary(root) ->
          case ControlMutation.consume(sig, issued_at) do
            :ok ->
              args = [
                "-m",
                "swarm.hitl_queue_answer",
                "--store",
                store,
                "--item-id",
                item_id,
                "--answer",
                answer,
                "--approver",
                approver
              ]

              args =
                case hitl_ledger_path() do
                  nil -> args
                  path -> args ++ ["--json", path]
                end

              run_hitl_answer(conn, root, args)

            {:error, "replayed"} ->
              error(conn, "E-POLICY: approver_proof already used; sign a fresh issued_at")

            {:error, reason} ->
              error(conn, "E-DEP: HITL answer replay store unavailable: #{reason}")
          end

        {store, root, _unproven} when is_binary(store) and is_binary(root) ->
          error(conn, "E-POLICY: missing or wrong approver_proof for this item, answer and approver, or stale issued_at")

        _other ->
          error(
            conn,
            "E-DEP: HITL queue answering is not configured (no ledger store path or swarm root)"
          )
      end
    else
      {:error, message} -> bad_request(conn, message)
    end
  end

  @doc """
  Lists one filtered, paginated page of Task Store tasks.

  The read itself is delegated to `python3 -m swarm.task_read` (run from the
  swarm root, mirroring the U16 HITL-answer seam): the python helper opens
  the store read-only and owns filtering/pagination validation, so this
  action only forwards the query params and maps the helper's typed reply.
  Unconfigured store path or swarm root fails closed with `E-DEP` (503).
  Query params are forwarded verbatim (strings); the helper refuses bad
  values with typed `E-INPUT`.
  """
  @spec list_tasks(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def list_tasks(conn, params) do
    case {task_store_path(), swarm_root()} do
      {store, root} when is_binary(store) and is_binary(root) ->
        args =
          ["-m", "swarm.task_read", "--store", store] ++
            query_args(params, ["correlation_id", "state", "limit", "offset"])

        run_task_read(conn, root, args, ["tasks", "total", "limit", "offset"])

      _other ->
        error(
          conn,
          "E-DEP: Task Store reads are not configured (no task store path or swarm root)"
        )
    end
  end

  @doc """
  Returns one task's transition history from the Task Store.

  Same seam and fail-closed posture as `list_tasks/2`; an unknown task id is
  the helper's typed `E-INPUT` refusal (400 via `error/2`).
  """
  @spec task_history(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def task_history(conn, %{"task_id" => task_id}) do
    case {task_store_path(), swarm_root()} do
      {store, root} when is_binary(store) and is_binary(root) ->
        args = ["-m", "swarm.task_read", "--store", store, "--task-id=#{task_id}"]
        run_task_read(conn, root, args, ["task_id", "history"])

      _other ->
        error(
          conn,
          "E-DEP: Task Store reads are not configured (no task store path or swarm root)"
        )
    end
  end

  defp query_args(params, keys) do
    Enum.flat_map(keys, fn key ->
      case Map.fetch(params, key) do
        {:ok, value} when is_binary(value) -> ["--" <> String.replace(key, "_", "-") <> "=" <> value]
        _other -> []
      end
    end)
  end

  defp run_task_read(conn, root, args, required_keys) do
    case System.cmd("python3", args, cd: root, stderr_to_stdout: false) do
      {output, _exit_status} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"error" => message}} when is_binary(message) ->
            error(conn, message)

          {:ok, payload} when is_map(payload) ->
            if Enum.all?(required_keys, &Map.has_key?(payload, &1)) do
              json(conn, payload)
            else
              error(conn, "E-DEP: malformed Task Store read response")
            end

          _other ->
            error(conn, "E-DEP: malformed Task Store read response")
        end
    end
  rescue
    exc -> error(conn, "E-DEP: Task Store read helper unavailable: #{Exception.message(exc)}")
  catch
    kind, reason ->
      error(conn, "E-DEP: Task Store read helper unavailable: #{kind}: #{inspect(reason)}")
  end

  # the approver proof is consumed before the helper runs, so every failure here burns it
  @proof_burned "; approver_proof consumed, sign a fresh issued_at to retry"

  defp run_hitl_answer(conn, root, args) do
    case System.cmd("python3", args, cd: root, stderr_to_stdout: false) do
      {output, _exit_status} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"error" => message}} when is_binary(message) ->
            error(conn, message <> @proof_burned)

          {:ok, %{"item_id" => _item_id, "seq" => seq} = decision} when is_integer(seq) ->
            json(conn, decision)

          _other ->
            error(conn, "E-DEP: malformed HITL answer response" <> @proof_burned)
        end
    end
  rescue
    exc -> error(conn, "E-DEP: HITL answer helper unavailable: #{Exception.message(exc)}" <> @proof_burned)
  catch
    kind, reason ->
      error(conn, "E-DEP: HITL answer helper unavailable: #{kind}: #{inspect(reason)}" <> @proof_burned)
  end

  defp task_store_path do
    configured =
      Application.get_env(:swarm_control, :task_store_path) ||
        System.get_env("SWARM_TASK_STORE_PATH")

    case configured do
      path when is_binary(path) and path != "" -> path
      _other -> nil
    end
  end

  defp hitl_store_path do
    configured =
      Application.get_env(:swarm_control, :hitl_ledger_store_path) ||
        System.get_env("SWARM_HITL_LEDGER_STORE")

    case configured do
      path when is_binary(path) and path != "" -> path
      _other -> nil
    end
  end

  defp swarm_root do
    configured =
      Application.get_env(:swarm_control, :swarm_root) || System.get_env("SWARM_ROOT")

    case configured do
      path when is_binary(path) and path != "" -> path
      _other -> nil
    end
  end

  defp hitl_ledger_path do
    configured =
      Application.get_env(:swarm_control, :hitl_ledger_path) ||
        System.get_env("SWARM_HITL_DECISIONS_JSON")

    case configured do
      path when is_binary(path) and path != "" -> path
      _other -> nil
    end
  end

  defp respond_created(conn, {:ok, status}), do: json(conn, status_json(status))

  defp respond_created(conn, {:error, :invalid_name}) do
    conn |> put_status(:bad_request) |> json(%{"error" => "invalid project name"})
  end

  defp respond_created(conn, {:error, :already_exists}) do
    conn |> put_status(:conflict) |> json(%{"error" => "project already exists"})
  end

  defp respond_created(conn, {:error, :internal}) do
    conn |> put_status(:internal_server_error) |> json(%{"error" => "internal error"})
  end

  defp respond_created(conn, {:error, _other}) do
    conn |> put_status(:bad_request) |> json(%{"error" => "invalid project"})
  end

  defp respond_status(conn, {:ok, status}), do: json(conn, status_json(status))

  defp respond_status(conn, {:error, :not_found}) do
    conn |> put_status(:not_found) |> json(%{"error" => "unknown project"})
  end

  defp respond_status(conn, {:error, :invalid_transition}) do
    conn |> put_status(:conflict) |> json(%{"error" => "invalid transition"})
  end

  defp respond_status(conn, {:error, _other}) do
    conn |> put_status(:bad_request) |> json(%{"error" => "invalid request"})
  end

  defp status_json(status) do
    %{"name" => status.name, "state" => status.state, "transitions" => status.transitions}
  end

  @spec open_thread(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def open_thread(conn, _params) do
    project = path_param(conn, "project")

    with :ok <- accepting_work(project),
         {:ok, body} <- body(conn),
         {:ok, id} <- required_string(body, "id"),
         {:ok, subagent_type} <- required_string(body, "subagent_type") do
      case Projects.open_thread(project, id, subagent_type) do
        {:ok, _opened} -> conn |> put_status(:created) |> json(%{"id" => id})
        {:error, message} -> error(conn, message)
      end
    else
      {:halted, state} -> halted(conn, state)
      {:error, message} -> bad_request(conn, message)
    end
  end

  @spec delete_thread(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def delete_thread(conn, _params) do
    project = path_param(conn, "project")
    thread_id = path_param(conn, "thread")

    case Projects.delete_thread(project, thread_id) do
      {:ok, _deleted} -> json(conn, %{"deleted" => true})
      {:error, message} -> error(conn, message)
    end
  end

  @spec submit_message(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def submit_message(conn, _params) do
    project = path_param(conn, "project")
    thread_id = path_param(conn, "thread")

    with :ok <- accepting_work(project),
         {:ok, body} <- body(conn),
         {:ok, msg_id} <- required_string(body, "msg_id"),
         {:ok, session_id} <- required_string(body, "session_id"),
         {:ok, payload} <- required_binary(body, "payload") do
      case Projects.submit(project, thread_id, msg_id, session_id, payload) do
        {:ok, %{"outcome" => outcome} = result} when is_binary(outcome) ->
          response = %{
            "msg_id" => Map.get(result, "msg_id", msg_id),
            "thread_id" => Map.get(result, "thread_id", thread_id),
            "outcome" => outcome
          }

          conn |> put_status(:accepted) |> json(response)

        {:ok, _other} ->
          error(conn, "E-INTERNAL: malformed native submit response")

        {:error, message} ->
          error(conn, message)
      end
    else
      {:halted, state} -> halted(conn, state)
      {:error, message} -> bad_request(conn, message)
    end
  end

  # The native pool has no pause or stop, so work is refused here. A project
  # without a runtime is not lifecycle-managed and is accepted.
  defp accepting_work(project) do
    case ProjectSupervisor.status(project) do
      {:ok, %{state: state}} when state != "running" -> {:halted, state}
      _other -> :ok
    end
  end

  defp halted(conn, state) do
    conn |> put_status(:conflict) |> json(%{"error" => "project is " <> state})
  end

  @doc """
  Polls one message ticket's result — the deprecated polling endpoint
  (U11, HITL-11). It is KEPT behind the deprecation window: every hit
  increments `SwarmControl.PollingHits` (see `polling_hits/2` for the
  removal-proof query) and the response carries `Deprecation: true`.
  Streaming consumers should subscribe to the `loop:transitions`
  channel instead; this endpoint is removed only at zero hits over
  the window or on HITL confirmation.
  """
  @spec get_result(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def get_result(conn, _params) do
    SwarmControl.PollingHits.hit()
    conn = put_resp_header(conn, "deprecation", "true")
    project = path_param(conn, "project")
    thread_id = path_param(conn, "thread")
    msg_id = path_param(conn, "msg_id")

    case Projects.poll(project, thread_id, msg_id) do
      {:ok, %{"status" => "pending"}} ->
        conn |> put_status(:accepted) |> json(%{"pending" => true})

      {:ok, %{"status" => "ok", "payload" => payload}} ->
        json(conn, %{"payload" => payload})

      {:ok, %{"status" => "failed", "error" => error}} ->
        json(conn, %{"failed" => error})

      {:ok, %{"status" => "cancelled"}} ->
        json(conn, %{"cancelled" => true})

      {:ok, %{"status" => "unknown"}} ->
        conn |> put_status(:not_found) |> json(%{"error" => "unknown ticket"})

      {:ok, %{"status" => other}} ->
        conn
        |> put_status(:internal_server_error)
        |> json(%{"error" => "unexpected ticket status: #{inspect(other)}"})

      {:ok, _other} ->
        conn
        |> put_status(:internal_server_error)
        |> json(%{"error" => "malformed native poll response"})

      {:error, message} ->
        error(conn, message)
    end
  end

  @doc """
  HITL-11 removal proof for the deprecated polling endpoint: returns
  the `SwarmControl.PollingHits` snapshot — the hit count for
  `get_result`, its route, and the removal rule. Zero hits over the
  deprecation window (or HITL confirmation) is the precondition for
  removing `get_result`; this query itself stays.
  """
  @spec polling_hits(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def polling_hits(conn, _params) do
    json(conn, SwarmControl.PollingHits.snapshot())
  end

  @spec circuit_status(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def circuit_status(conn, _params) do
    project = path_param(conn, "project")

    case Projects.circuit_status(project) do
      {:ok, snapshot} when is_map(snapshot) -> json(conn, snapshot)
      {:ok, _other} -> error(conn, "E-INTERNAL: malformed circuit snapshot")
      {:error, message} -> error(conn, message)
    end
  end

  @spec circuit_reset(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def circuit_reset(conn, _params) do
    project = path_param(conn, "project")

    case Projects.circuit_reset(project) do
      {:ok, _reset} -> json(conn, %{"reset" => true})
      {:error, message} -> error(conn, message)
    end
  end

  defp bad_request(conn, message) do
    conn |> put_status(:bad_request) |> json(%{"error" => message})
  end

  defp error(conn, message) do
    status = Projects.status_for(message)
    conn = put_status(conn, status)

    if status == 503 do
      retry_ms = Projects.retry_after_ms(message)
      retry_seconds = max(1, div(retry_ms + 999, 1000))

      conn
      |> put_resp_header("retry-after", Integer.to_string(retry_seconds))
      |> json(%{"error" => message, "retry_after_ms" => retry_ms})
    else
      json(conn, %{"error" => message})
    end
  end

  defp path_param(conn, name), do: conn.path_params[name]

  defp body(%Plug.Conn{body_params: %Plug.Conn.Unfetched{}}),
    do: {:error, "request body must be a JSON object"}

  defp body(%Plug.Conn{body_params: params}) when is_map(params), do: {:ok, params}
  defp body(_conn), do: {:error, "request body must be a JSON object"}

  defp required_string(body, key) do
    case Map.fetch(body, key) do
      {:ok, value} when is_binary(value) ->
        if String.trim(value) == "", do: {:error, "missing #{key}"}, else: {:ok, value}

      {:ok, _other} ->
        {:error, "#{key} must be a string"}

      :error ->
        {:error, "missing #{key}"}
    end
  end

  defp required_binary(body, key) do
    case Map.fetch(body, key) do
      {:ok, value} when is_binary(value) -> {:ok, value}
      {:ok, _other} -> {:error, "#{key} must be a string"}
      :error -> {:error, "missing #{key}"}
    end
  end
end
