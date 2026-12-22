defmodule SwarmControl.ProjectController do
  @moduledoc """
  JSON endpoints over the multi-project Swarm control plane.

  Path parameters identify the project, thread and message ticket; request
  bodies are JSON objects already parsed by `Plug.Parsers` into
  `conn.body_params`.
  """

  use Phoenix.Controller, formats: [:json]

  import Plug.Conn, only: [put_resp_header: 3, put_status: 2]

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

  The write itself is delegated to `python3 -m swarm.hitl_queue_answer`
  (run from the swarm root): the python store is the single writer and the
  approver-authorization authority, so this action only forwards the item id,
  answer and approver and maps the helper's typed reply. Unconfigured store
  path or swarm root fails closed with `E-DEP` (503) before any append.
  """
  @spec hitl_answer_queue_item(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def hitl_answer_queue_item(conn, %{"item_id" => item_id}) do
    with {:ok, body} <- body(conn),
         {:ok, answer} <- required_string(body, "answer"),
         {:ok, approver} <- required_string(body, "approver") do
      case {hitl_store_path(), swarm_root()} do
        {store, root} when is_binary(store) and is_binary(root) ->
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

        _other ->
          error(conn, "E-DEP: HITL queue answering is not configured (no ledger store path or swarm root)")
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
        case query_args(params, ["correlation_id", "state", "limit", "offset"]) do
          {:ok, extra} ->
            args = ["-m", "swarm.task_read", "--store=" <> store] ++ extra
            run_task_read(conn, root, args, ["tasks", "total", "limit", "offset"])

          {:error, message} ->
            error(conn, message)
        end

      _other ->
        error(conn, "E-DEP: Task Store reads are not configured (no task store path or swarm root)")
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
        args = ["-m", "swarm.task_read", "--store=" <> store, "--task-id=" <> task_id]
        run_task_read(conn, root, args, ["task_id", "history"])

      _other ->
        error(conn, "E-DEP: Task Store reads are not configured (no task store path or swarm root)")
    end
  end

  defp query_args(params, keys) do
    Enum.reduce_while(keys, {:ok, []}, fn key, {:ok, acc} ->
      case Map.fetch(params, key) do
        :error ->
          {:cont, {:ok, acc}}

        {:ok, value} when is_binary(value) ->
          {:cont, {:ok, acc ++ ["--" <> String.replace(key, "_", "-") <> "=" <> value]}}

        {:ok, _other} ->
          {:halt, {:error, "E-INPUT: #{key} must be a single scalar value"}}
      end
    end)
  end

  defp run_task_read(conn, root, args, required_keys) do
    case run_task_read_helper(root, args) do
      {:ok, output, status} ->
        payload =
          case Jason.decode(String.trim(output)) do
            {:ok, %{} = decoded} -> decoded
            _other -> nil
          end

        cond do
          # Typed errors only on the helper's typed-error exit (1). Any other
          # status is a crash (503), and an "error" key on a 0 exit is
          # malformed, never a success or a forwarded client error.
          status == 1 and is_map(payload) and is_binary(payload["error"]) ->
            error(conn, helper_error_message(payload["error"]))

          status == 0 and is_map(payload) and not Map.has_key?(payload, "error") and
              Enum.all?(required_keys, &Map.has_key?(payload, &1)) ->
            json(conn, payload)

          true ->
            error(conn, "E-DEP: Task Store read helper failed")
        end

      {:error, :timeout} ->
        error(conn, "E-DEP: Task Store read helper timed out")

      {:error, _reason} ->
        error(conn, "E-DEP: Task Store read helper unavailable")
    end
  rescue
    _exc -> error(conn, "E-DEP: Task Store read helper unavailable")
  catch
    _kind, _reason -> error(conn, "E-DEP: Task Store read helper unavailable")
  end

  # Never forward helper detail verbatim (it may embed internal paths or
  # validation internals): keep only the code class, with a generic message.
  defp helper_error_message(message) do
    if String.starts_with?(message, "E-INPUT") do
      "E-INPUT: invalid task read parameters"
    else
      "E-DEP: Task Store read helper failed"
    end
  end

  defp run_task_read_helper(root, args) do
    case System.find_executable("python3") do
      nil ->
        {:error, :enoent}

      exe ->
        port =
          Port.open({:spawn_executable, exe}, [:binary, :exit_status, {:cd, root}, {:args, args}])

        os_pid = Port.info(port)[:os_pid]
        deadline = System.monotonic_time(:millisecond) + task_read_timeout_ms()
        collect_task_read_port(port, os_pid, deadline, "")
    end
  end

  defp collect_task_read_port(port, os_pid, deadline, acc) do
    remaining = deadline - System.monotonic_time(:millisecond)

    if remaining <= 0 do
      kill_task_read_port(port, os_pid)
    else
      receive do
        {^port, {:data, data}} ->
          collect_task_read_port(port, os_pid, deadline, acc <> data)

        {^port, {:exit_status, status}} ->
          {:ok, acc, status}
      after
        remaining -> kill_task_read_port(port, os_pid)
      end
    end
  end

  defp kill_task_read_port(port, os_pid) do
    if is_integer(os_pid), do: System.cmd("kill", ["-KILL", Integer.to_string(os_pid)])
    drain_task_read_port(port, 1_000)
    {:error, :timeout}
  rescue
    _exc -> {:error, :timeout}
  end

  defp drain_task_read_port(port, timeout_ms) do
    receive do
      {^port, {:exit_status, _status}} ->
        :ok

      {^port, {:data, _data}} ->
        drain_task_read_port(port, timeout_ms)
    after
      timeout_ms ->
        try do
          if Port.info(port), do: Port.close(port)
        rescue
          ArgumentError -> :ok
        end
    end
  end

  defp task_read_timeout_ms do
    configured =
      Application.get_env(:swarm_control, :task_read_timeout_ms) ||
        System.get_env("SWARM_TASK_READ_TIMEOUT_MS")

    case configured do
      ms when is_integer(ms) and ms > 0 ->
        ms

      value when is_binary(value) ->
        case Integer.parse(value) do
          {ms, ""} when ms > 0 -> ms
          _other -> 10_000
        end

      _other ->
        10_000
    end
  end

  defp run_hitl_answer(conn, root, args) do
    case System.cmd("python3", args, cd: root, stderr_to_stdout: false) do
      {output, _exit_status} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"error" => message}} when is_binary(message) ->
            error(conn, message)

          {:ok, %{"item_id" => _item_id, "seq" => seq} = decision} when is_integer(seq) ->
            json(conn, decision)

          _other ->
            error(conn, "E-DEP: malformed HITL answer response")
        end
    end
  rescue
    exc -> error(conn, "E-DEP: HITL answer helper unavailable: #{Exception.message(exc)}")
  catch
    kind, reason -> error(conn, "E-DEP: HITL answer helper unavailable: #{kind}: #{inspect(reason)}")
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

    with {:ok, body} <- body(conn),
         {:ok, id} <- required_string(body, "id"),
         {:ok, subagent_type} <- required_string(body, "subagent_type") do
      case Projects.open_thread(project, id, subagent_type) do
        {:ok, _opened} -> conn |> put_status(:created) |> json(%{"id" => id})
        {:error, message} -> error(conn, message)
      end
    else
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

    with {:ok, body} <- body(conn),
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
      {:error, message} -> bad_request(conn, message)
    end
  end

  @spec get_result(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def get_result(conn, _params) do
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
