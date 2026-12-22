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

  # Any non-2xx mutation outcome releases the plug-consumed signature
  # so the same signed entry can be legitimately retried.
  defp release_mutation(conn), do: SwarmControl.ControlMutation.release_consumed(conn)

  defp respond_status(conn, {:error, :not_found}) do
    conn |> release_mutation() |> put_status(:not_found) |> json(%{"error" => "unknown project"})
  end

  defp respond_status(conn, {:error, :invalid_transition}) do
    conn |> release_mutation() |> put_status(:conflict) |> json(%{"error" => "invalid transition"})
  end

  defp respond_status(conn, {:error, _other}) do
    conn |> release_mutation() |> put_status(:bad_request) |> json(%{"error" => "invalid request"})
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
      {:error, message} -> error(release_mutation(conn), message)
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
