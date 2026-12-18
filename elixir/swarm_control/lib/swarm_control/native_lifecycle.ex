defmodule SwarmControl.NativeLifecycle do
  @moduledoc """
  Supervised lifecycle owner for the native control-plane dependency.

  The process owns native availability for the Phoenix node. It probes the
  native control plane at startup (starting the Rust registry and validating
  the wire version handshake) and records an explicit state:

    * `:ready` — the native control plane started and passed the handshake.
    * `:degraded` — the dependency is absent or failed to start; the reason is
      recorded and the owner retries after `retry_interval_ms`.

  A missing dependency never crashes application boot: `SwarmControl.Application`
  starts this owner alongside the endpoint and the HTTP API fails closed with
  `E-DEP` until the dependency recovers. Recovery clears the degraded state and
  emits a `[:swarm_control, :native, :recovered]` event.

  ## Telemetry

  Every probe emits the availability metric event
  `[:swarm_control, :native, :availability]` with measurements `ready`,
  `degraded`, `attempts` and `consecutive_failures`. Failed probes emit
  `[:swarm_control, :native, :degraded]` (metadata `transitioned`), and a
  degraded -> ready transition emits `[:swarm_control, :native, :recovered]`.
  """

  use GenServer

  require Logger

  alias SwarmControl.Boot
  alias SwarmControl.Projects

  @default_retry_interval_ms 5_000
  @call_timeout 5_000

  @type availability_state :: :ready | :degraded

  @type status :: %{
          state: availability_state(),
          reason: String.t() | nil,
          attempts: non_neg_integer(),
          consecutive_failures: non_neg_integer(),
          retry_interval_ms: pos_integer(),
          degraded_since_ms: integer() | nil,
          last_attempt_ms: integer() | nil,
          last_recovered_ms: integer() | nil,
          events: %{degraded: non_neg_integer(), recovered: non_neg_integer()}
        }

  @spec start_link(keyword()) :: GenServer.on_start()
  def start_link(opts \\ []) do
    opts = if is_list(opts), do: opts, else: []
    name = Keyword.get(opts, :name, __MODULE__)
    gen_opts = if is_nil(name), do: [], else: [name: name]
    GenServer.start_link(__MODULE__, opts, gen_opts)
  end

  @doc "Returns the configured lifecycle server (overridable for tests)."
  @spec server() :: GenServer.server()
  def server do
    case Application.get_env(:swarm_control, :native_lifecycle_server, __MODULE__) do
      nil -> __MODULE__
      server -> server
    end
  end

  @doc "Returns the explicit native availability status."
  @spec status() :: status()
  def status, do: status(server())

  @spec status(GenServer.server()) :: status()
  def status(server) do
    GenServer.call(server, :status, @call_timeout)
  catch
    :exit, _reason -> unavailable_status()
  end

  @doc "Returns true only while the native dependency is ready."
  @spec available?() :: boolean()
  def available?, do: available?(server())

  @spec available?(GenServer.server()) :: boolean()
  def available?(server), do: status(server).state == :ready

  @doc "Triggers an immediate retry probe, synchronously returning the new status."
  @spec retry_now() :: {:ok, status()} | {:error, :not_running}
  def retry_now, do: retry_now(server())

  @spec retry_now(GenServer.server()) :: {:ok, status()} | {:error, :not_running}
  def retry_now(server) do
    GenServer.call(server, :retry_now, @call_timeout)
  catch
    :exit, _reason -> {:error, :not_running}
  end

  @doc "The wire-coded error returned by routes while the dependency is degraded."
  @spec degradation_error() :: String.t()
  def degradation_error, do: degradation_error(status())

  @spec degradation_error(status()) :: String.t()
  def degradation_error(%{reason: reason}) when is_binary(reason) do
    if String.starts_with?(reason, "E-DEP") do
      reason
    else
      "E-DEP: native control plane unavailable: #{reason}"
    end
  end

  def degradation_error(_status), do: "E-DEP: native control plane unavailable"

  @doc "JSON-friendly snapshot of the availability status."
  @spec public_status() :: map()
  def public_status, do: public_status(status())

  @spec public_status(status()) :: map()
  def public_status(status) do
    %{
      "state" => Atom.to_string(status.state),
      "degraded" => status.state == :degraded,
      "reason" => status.reason,
      "attempts" => status.attempts,
      "consecutive_failures" => status.consecutive_failures,
      "retry_interval_ms" => status.retry_interval_ms,
      "degraded_since_ms" => status.degraded_since_ms,
      "last_attempt_ms" => status.last_attempt_ms,
      "last_recovered_ms" => status.last_recovered_ms,
      "events" => %{
        "degraded" => status.events.degraded,
        "recovered" => status.events.recovered
      }
    }
  end

  @impl true
  def init(opts) do
    opts = if is_list(opts), do: opts, else: []

    state = %{
      state: :starting,
      reason: nil,
      attempts: 0,
      consecutive_failures: 0,
      retry_interval_ms: retry_interval_ms(opts),
      starter: Keyword.get(opts, :starter, &default_start/0),
      timer: nil,
      degraded_since_ms: nil,
      last_attempt_ms: nil,
      last_recovered_ms: nil,
      events: %{degraded: 0, recovered: 0}
    }

    {:ok, attempt(state)}
  end

  @impl true
  def handle_call(:status, _from, state) do
    {:reply, public(state), state}
  end

  def handle_call(:retry_now, _from, state) do
    next =
      state
      |> cancel_timer()
      |> attempt()

    {:reply, {:ok, public(next)}, next}
  end

  @impl true
  def handle_info(:retry, state) do
    {:noreply, attempt(%{state | timer: nil})}
  end

  def handle_info(_message, state) do
    {:noreply, state}
  end

  defp attempt(state) do
    now = System.monotonic_time(:millisecond)
    result = invoke_starter(state.starter)
    state = %{state | attempts: state.attempts + 1, last_attempt_ms: now}

    case result do
      {:ok, _value} ->
        recovered? = state.state == :degraded
        downtime_ms = downtime_ms(state, now)
        restored_event_count = if recovered?, do: state.events.recovered + 1, else: state.events.recovered

        next = %{
          state
          | state: :ready,
            reason: nil,
            consecutive_failures: 0,
            degraded_since_ms: nil,
            last_recovered_ms: if(recovered?, do: now, else: state.last_recovered_ms),
            timer: cancel_timer_ref(state.timer),
            events: %{state.events | recovered: restored_event_count}
        }

        emit_metric(next)
        if recovered?, do: emit_recovered(next, downtime_ms)
        next

      {:error, reason} ->
        reason = stringify_reason(reason)
        transitioned? = state.state != :degraded
        degraded_event_count = state.events.degraded + 1

        next =
          %{
            state
            | state: :degraded,
              reason: reason,
              consecutive_failures: state.consecutive_failures + 1,
              degraded_since_ms: state.degraded_since_ms || now,
              events: %{state.events | degraded: degraded_event_count}
          }
          |> schedule_retry()

        if transitioned? do
          Logger.warning("SwarmControl native control plane degraded: #{reason}")
        end

        emit_metric(next)
        emit_degraded(next, transitioned?)
        next
    end
  end

  defp invoke_starter(starter) when is_function(starter, 0) do
    case starter.() do
      {:ok, _value} = ok ->
        ok

      :ok ->
        {:ok, true}

      {:error, reason} ->
        {:error, reason}

      other ->
        {:error, "E-INTERNAL: unexpected native probe result: #{inspect(other)}"}
    end
  rescue
    error -> {:error, Exception.message(error)}
  catch
    kind, reason -> {:error, "#{kind}: #{inspect(reason)}"}
  end

  defp invoke_starter(_starter), do: {:error, "E-INTERNAL: invalid native probe"}

  defp default_start do
    case Projects.start() do
      {:ok, started} ->
        case Projects.version() do
          {:ok, payload} ->
            case Boot.validate_version(payload) do
              :ok ->
                {:ok, started}

              {:error, reason} ->
                {:error, "E-CONTRACT: native version handshake failed: #{inspect(reason)}"}
            end

          {:error, message} ->
            {:error, message}
        end

      {:error, message} ->
        {:error, message}

      other ->
        {:error, "E-INTERNAL: unexpected native start result: #{inspect(other)}"}
    end
  end

  defp downtime_ms(%{degraded_since_ms: nil}, _now), do: 0
  defp downtime_ms(%{degraded_since_ms: since}, now), do: max(0, now - since)

  defp schedule_retry(%{timer: ref} = state) when not is_nil(ref), do: state

  defp schedule_retry(state) do
    ref = Process.send_after(self(), :retry, state.retry_interval_ms)
    %{state | timer: ref}
  end

  defp cancel_timer(%{timer: ref} = state), do: %{state | timer: cancel_timer_ref(ref)}

  defp cancel_timer_ref(nil), do: nil

  defp cancel_timer_ref(ref) do
    Process.cancel_timer(ref)
    nil
  end

  defp retry_interval_ms(opts) do
    configured =
      case Application.get_env(:swarm_control, :native_lifecycle, []) do
        options when is_list(options) -> Keyword.get(options, :retry_interval_ms)
        _other -> nil
      end

    case Keyword.get(opts, :retry_interval_ms) || configured do
      value when is_integer(value) and value > 0 -> value
      _other -> @default_retry_interval_ms
    end
  end

  defp stringify_reason(reason) when is_binary(reason), do: reason
  defp stringify_reason(reason), do: inspect(reason)

  defp emit_metric(state) do
    :telemetry.execute(
      [:swarm_control, :native, :availability],
      %{
        ready: if(state.state == :ready, do: 1, else: 0),
        degraded: if(state.state == :degraded, do: 1, else: 0),
        attempts: state.attempts,
        consecutive_failures: state.consecutive_failures
      },
      %{
        state: state.state,
        reason: state.reason,
        retry_interval_ms: state.retry_interval_ms
      }
    )
  end

  defp emit_degraded(state, transitioned?) do
    :telemetry.execute(
      [:swarm_control, :native, :degraded],
      %{
        attempts: state.attempts,
        consecutive_failures: state.consecutive_failures,
        retry_interval_ms: state.retry_interval_ms
      },
      %{
        state: :degraded,
        reason: state.reason,
        transitioned: transitioned?
      }
    )
  end

  defp emit_recovered(state, downtime_ms) do
    :telemetry.execute(
      [:swarm_control, :native, :recovered],
      %{
        attempts: state.attempts,
        downtime_ms: downtime_ms,
        retry_interval_ms: state.retry_interval_ms
      },
      %{state: :ready, previous_state: :degraded}
    )
  end

  defp public(state) do
    %{
      state: state.state,
      reason: state.reason,
      attempts: state.attempts,
      consecutive_failures: state.consecutive_failures,
      retry_interval_ms: state.retry_interval_ms,
      degraded_since_ms: state.degraded_since_ms,
      last_attempt_ms: state.last_attempt_ms,
      last_recovered_ms: state.last_recovered_ms,
      events: state.events
    }
  end

  defp unavailable_status do
    %{
      state: :degraded,
      reason: "native lifecycle owner is not running",
      attempts: 0,
      consecutive_failures: 0,
      retry_interval_ms: default_retry_interval_ms(),
      degraded_since_ms: nil,
      last_attempt_ms: nil,
      last_recovered_ms: nil,
      events: %{degraded: 0, recovered: 0}
    }
  end

  defp default_retry_interval_ms do
    retry_interval_ms([])
  end
end
