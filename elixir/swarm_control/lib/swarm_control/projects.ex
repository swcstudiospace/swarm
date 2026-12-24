defmodule SwarmControl.Projects do
  @moduledoc """
  Context over the multi-project Swarm control plane.

  Each function delegates to `SwarmControl.Native`. JSON payloads from the NIF
  are decoded with Jason; all functions return `{:ok, value}` or
  `{:error, message}` where `message` is a wire-coded `E-...` string.

  Runtime calls are gated by `SwarmControl.NativeLifecycle`: while the native
  dependency is degraded they return a typed `E-DEP` error instead of calling
  the NIF. `start/0` and `version/0` stay direct so the lifecycle owner and boot
  handshake can probe the dependency itself.
  """

  alias SwarmControl.Native
  alias SwarmControl.NativeLifecycle

  @type project :: String.t()
  @type thread_id :: String.t()
  @type msg_id :: String.t()
  @type error :: String.t()

  @retry_after_regex ~r/retry after\s+(\d+)\s*ms/i

  # F-22: closed allowlists mirroring telemetry.rs Operation/SchedulerClass.
  # Any other (empty/oversized/free-form) label from a malformed or future
  # native payload is rejected here, never emitted as :telemetry metadata,
  # so downstream cardinality stays bounded by construction.
  @operations ~w(start version list_projects project_summary open_thread submit poll cancel_thread delete_thread circuit_status circuit_reset remove_project)
  @schedulers ~w(normal dirty_cpu dirty_io)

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
    try do
      case Native.version() |> decode_json() do
        {:ok, %{"api" => api, "crate" => crate} = payload}
        when is_binary(api) and is_binary(crate) ->
          {:ok, payload}

        {:ok, _other} ->
          {:error, "E-CONTRACT: malformed native version payload"}

        {:error, message} ->
          {:error, message}
      end
    rescue
      error -> {:error, "E-DEP: native control plane unavailable: #{Exception.message(error)}"}
    catch
      kind, reason -> {:error, "E-DEP: native control plane unavailable: #{kind}: #{inspect(reason)}"}
    end
  end

  @doc "Lists every known project summary (decoded JSON)."
  @spec list() :: {:ok, term()} | {:error, error()}
  def list do
    with_native(fn -> Native.list_projects() |> decode_json() end)
  end

  @doc "Returns one existing project's summary (decoded JSON map)."
  @spec project_summary(project()) :: {:ok, map()} | {:error, error()}
  def project_summary(project) do
    with_native(fn ->
      case Native.project_summary(project) |> decode_json() do
        {:ok, %{} = summary} -> {:ok, summary}
        {:ok, _other} -> {:error, "E-CONTRACT: malformed project summary"}
        {:error, message} -> {:error, message}
      end
    end)
  end

  @doc "Opens a chat thread on a project."
  @spec open_thread(project(), thread_id(), String.t()) ::
          {:ok, boolean()} | {:error, error()}
  def open_thread(project, thread_id, subagent_type) do
    with_native(fn -> Native.open_thread(project, thread_id, subagent_type) end)
  end

  @doc "Submits a message to a thread (decoded JSON with `outcome`)."
  @spec submit(project(), thread_id(), msg_id(), String.t(), String.t()) ::
          {:ok, map()} | {:error, error()}
  def submit(project, thread_id, msg_id, session_id, payload) do
    with_native(fn ->
      Native.submit(project, thread_id, msg_id, session_id, payload)
      |> decode_json()
    end)
  end

  @doc "Polls a submitted message ticket (decoded JSON with `status`)."
  @spec poll(project(), thread_id(), msg_id()) :: {:ok, map()} | {:error, error()}
  def poll(project, thread_id, msg_id) do
    with_native(fn -> Native.poll(project, thread_id, msg_id) |> decode_json() end)
  end

  @doc "Cancels every queued and in-flight message on a thread (decoded JSON)."
  @spec cancel_thread(project(), thread_id()) :: {:ok, map()} | {:error, error()}
  def cancel_thread(project, thread_id) do
    with_native(fn -> Native.cancel_thread(project, thread_id) |> decode_json() end)
  end

  @doc "Deletes a thread from a project."
  @spec delete_thread(project(), thread_id()) ::
          {:ok, boolean()} | {:error, error()}
  def delete_thread(project, thread_id) do
    with_native(fn -> Native.delete_thread(project, thread_id) end)
  end

  @doc "Returns a project's circuit-breaker snapshot (decoded JSON map)."
  @spec circuit_status(project()) :: {:ok, map()} | {:error, error()}
  def circuit_status(project) do
    with_native(fn -> Native.circuit_status(project) |> decode_json() end)
  end

  @doc "Resets a project's circuit breaker."
  @spec circuit_reset(project()) :: {:ok, boolean()} | {:error, error()}
  def circuit_reset(project) do
    with_native(fn -> Native.circuit_reset(project) end)
  end

  @doc "Removes a project; the boolean reports whether it existed."
  @spec remove_project(project()) :: {:ok, boolean()} | {:error, error()}
  def remove_project(project) do
    with_native(fn -> Native.remove_project(project) end)
  end

  @doc """
  Returns the native latency histograms (decoded JSON list) and emits each
  series to `:telemetry` as `[:swarm_control, :nif, :telemetry_snapshot]`.
  `count` may under-report timed calls under write-lock contention; the
  per-series `dropped` measurement (F-21) distinguishes that from low volume.
  """
  @spec telemetry_snapshot() :: {:ok, list()} | {:error, error()}
  def telemetry_snapshot do
    with_native(fn ->
      # F-12: no Elixir-side wildcard gate — the NIF-side check is the single
      # authoritative policy. Duplicating it here from a second environment
      # source could diverge from the Rust check; propagate its E-POLICY.
      case Native.telemetry_snapshot() |> decode_json() do
        {:ok, samples} when is_list(samples) ->
          # F-13: validate every sample before emitting anything; a malformed
          # native reply is an E-CONTRACT error, never a fabricated 0.
          case validate_samples(samples) do
            :ok ->
              Enum.each(samples, fn sample ->
                :telemetry.execute(
                  [:swarm_control, :nif, :telemetry_snapshot],
                  # :telemetry measurements must be numeric; the bucket list
                  # travels as metadata instead of a measurement.
                  %{
                    count: sample["count"],
                    dropped: sample["dropped"],
                    sum_ns: sample["sum_ns"],
                    max_ns: sample["max_ns"]
                  },
                  %{
                    operation: sample["operation"],
                    scheduler: sample["scheduler"],
                    buckets: sample["buckets"]
                  }
                )
              end)

              {:ok, samples}

            {:error, _message} = error ->
              error
          end

        {:ok, _other} ->
          {:error, "E-CONTRACT: malformed telemetry snapshot in native reply"}

        {:error, message} ->
          {:error, message}
      end
    end)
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
      String.starts_with?(message, "E-DEP") -> 503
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

  # F-13: every sample must carry the native JSON keys with numeric counters
  # and a numeric bucket list; anything else is a contract violation. Buckets
  # must match the native contract exactly: the 10 counts of
  # HISTOGRAM_BUCKETS_NS (telemetry.rs), each a non-negative integer.
  defp validate_samples(samples) do
    valid? =
      Enum.all?(samples, fn sample ->
        is_map(sample) and sample["operation"] in @operations and sample["scheduler"] in @schedulers and
          is_integer(sample["count"]) and sample["count"] >= 0 and
          is_integer(sample["dropped"]) and sample["dropped"] >= 0 and
          is_integer(sample["sum_ns"]) and sample["sum_ns"] >= 0 and
          is_integer(sample["max_ns"]) and sample["max_ns"] >= 0 and
          is_list(sample["buckets"]) and length(sample["buckets"]) == 10 and
          Enum.all?(sample["buckets"], &(is_integer(&1) and &1 >= 0))
      end)

    if valid?,
      do: :ok,
      else: {:error, "E-CONTRACT: malformed telemetry sample in native reply"}
  end

  defp with_native(fun) do
    case NativeLifecycle.status() do
      %{state: :ready} -> fun.()
      status -> {:error, NativeLifecycle.degradation_error(status)}
    end
  end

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
