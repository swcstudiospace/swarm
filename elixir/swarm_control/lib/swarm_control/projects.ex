defmodule SwarmControl.Projects do
  @moduledoc """
  Context over the multi-project Swarm control plane.

  Each function delegates to `SwarmControl.Native`. JSON payloads from the NIF
  are decoded with Jason; all functions return `{:ok, value}` or
  `{:error, message}` where `message` is a wire-coded `E-...` string.
  """

  alias SwarmControl.Native

  @type project :: String.t()
  @type thread_id :: String.t()
  @type msg_id :: String.t()
  @type error :: String.t()

  @retry_after_regex ~r/retry after\s+(\d+)\s*ms/i

  @doc """
  Starts the native control plane.

  Optional tuning is read from `config :swarm_control, :swarm`
  (`worker_threads`, `max_threads`, `failure_threshold`, `cooldown_ms`);
  missing or non-integer values use the NIF defaults.
  """
  @spec start() :: {:ok, boolean()} | {:error, error()}
  def start do
    options = swarm_options()

    Native.start(
      option(options, :worker_threads),
      option(options, :max_threads),
      option(options, :failure_threshold),
      option(options, :cooldown_ms)
    )
  end

  @doc "Returns the native version handshake payload (`api` and `crate`)."
  @spec version() :: {:ok, map()} | {:error, error()}
  def version do
    case Native.version() |> decode_json() do
      {:ok, %{"api" => api, "crate" => crate} = payload}
      when is_binary(api) and is_binary(crate) ->
        {:ok, payload}

      {:ok, _other} ->
        {:error, "E-CONTRACT: malformed native version payload"}

      {:error, message} ->
        {:error, message}
    end
  end

  @doc "Lists every known project summary (decoded JSON)."
  @spec list() :: {:ok, term()} | {:error, error()}
  def list do
    Native.list_projects() |> decode_json()
  end

  @doc "Returns one existing project's summary (decoded JSON map)."
  @spec project_summary(project()) :: {:ok, map()} | {:error, error()}
  def project_summary(project) do
    case Native.project_summary(project) |> decode_json() do
      {:ok, %{} = summary} -> {:ok, summary}
      {:ok, _other} -> {:error, "E-CONTRACT: malformed project summary"}
      {:error, message} -> {:error, message}
    end
  end

  @doc "Opens a chat thread on a project."
  @spec open_thread(project(), thread_id(), String.t()) ::
          {:ok, boolean()} | {:error, error()}
  def open_thread(project, thread_id, subagent_type) do
    Native.open_thread(project, thread_id, subagent_type)
  end

  @doc "Submits a message to a thread (decoded JSON with `outcome`)."
  @spec submit(project(), thread_id(), msg_id(), String.t(), String.t()) ::
          {:ok, map()} | {:error, error()}
  def submit(project, thread_id, msg_id, session_id, payload) do
    Native.submit(project, thread_id, msg_id, session_id, payload)
    |> decode_json()
  end

  @doc "Polls a submitted message ticket (decoded JSON with `status`)."
  @spec poll(project(), thread_id(), msg_id()) :: {:ok, map()} | {:error, error()}
  def poll(project, thread_id, msg_id) do
    Native.poll(project, thread_id, msg_id) |> decode_json()
  end

  @doc "Cancels every queued and in-flight message on a thread (decoded JSON)."
  @spec cancel_thread(project(), thread_id()) :: {:ok, map()} | {:error, error()}
  def cancel_thread(project, thread_id) do
    Native.cancel_thread(project, thread_id) |> decode_json()
  end

  @doc "Deletes a thread from a project."
  @spec delete_thread(project(), thread_id()) ::
          {:ok, boolean()} | {:error, error()}
  def delete_thread(project, thread_id) do
    Native.delete_thread(project, thread_id)
  end

  @doc "Returns a project's circuit-breaker snapshot (decoded JSON map)."
  @spec circuit_status(project()) :: {:ok, map()} | {:error, error()}
  def circuit_status(project) do
    Native.circuit_status(project) |> decode_json()
  end

  @doc "Resets a project's circuit breaker."
  @spec circuit_reset(project()) :: {:ok, boolean()} | {:error, error()}
  def circuit_reset(project) do
    Native.circuit_reset(project)
  end

  @doc "Removes a project; the boolean reports whether it existed."
  @spec remove_project(project()) :: {:ok, boolean()} | {:error, error()}
  def remove_project(project) do
    Native.remove_project(project)
  end

  @doc "Maps a wire-coded native error message to an HTTP status code."
  @spec status_for(String.t()) :: pos_integer()
  def status_for(message) when is_binary(message) do
    cond do
      String.starts_with?(message, "E-INPUT") -> 400
      String.starts_with?(message, "E-NOTFOUND") -> 404
      String.starts_with?(message, "E-CONFLICT") -> 409
      String.starts_with?(message, "E-CAPACITY") -> 429
      String.starts_with?(message, "E-CIRCUIT") -> 503
      String.starts_with?(message, "E-POLICY") -> 403
      true -> 400
    end
  end

  def status_for(_message), do: 400

  @doc """
  Parses `retry after N ms` from an `E-CIRCUIT` message; returns 0 when absent
  or for other error codes.
  """
  @spec retry_after_ms(String.t()) :: non_neg_integer()
  def retry_after_ms(message) when is_binary(message) do
    if String.starts_with?(message, "E-CIRCUIT") do
      case Regex.run(@retry_after_regex, message) do
        [_, milliseconds] -> String.to_integer(milliseconds)
        _ -> 0
      end
    else
      0
    end
  end

  def retry_after_ms(_message), do: 0

  defp decode_json({:ok, json}) when is_binary(json) do
    case Jason.decode(json) do
      {:ok, value} -> {:ok, value}
      {:error, reason} -> {:error, "E-INTERNAL: invalid native JSON: #{inspect(reason)}"}
    end
  end

  defp decode_json({:error, message}) when is_binary(message), do: {:error, message}
  defp decode_json({:error, message}), do: {:error, to_string(message)}
  defp decode_json({:ok, value}), do: {:ok, value}
  defp decode_json(other), do: {:error, "E-INTERNAL: unexpected native result: #{inspect(other)}"}

  defp swarm_options do
    case Application.get_env(:swarm_control, :swarm, []) do
      options when is_list(options) -> options
      options when is_map(options) -> Map.to_list(options)
      _other -> []
    end
  end

  defp option(options, key) do
    case Keyword.get(options, key) do
      value when is_integer(value) -> value
      _other -> nil
    end
  end
end
