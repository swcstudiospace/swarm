defmodule SwarmControl.NifLifecycleTest do
  @moduledoc """
  U39 NIF lifecycle stages over the supervised `NativeLifecycle` owner:
  load, call, typed error, absence, reload and crash. The owner probe is
  injected (the U15/U18 pattern) so every stage is deterministic whether or
  not the host has the Rustler NIF built; the one real-NIF test branches on
  whether `Native.version/0` is actually loaded and never assumes it.
  """

  use ExUnit.Case, async: false

  alias SwarmControl.Boot
  alias SwarmControl.Native
  alias SwarmControl.NativeLifecycle
  alias SwarmControl.Projects

  @degraded_event [:swarm_control, :native, :degraded]
  @recovered_event [:swarm_control, :native, :recovered]
  @metric_event [:swarm_control, :native, :availability]

  # Telemetry handler lives on a nested module, not the *Test module
  # itself: :telemetry applies it by MFA so it must be public, but keeping
  # it off the test module leaves no stray public API on the test module.
  defmodule TelemetryHandler do
    @moduledoc false

    @doc false
    def handle_event(event, measurements, metadata, %{test_pid: pid}) do
      send(pid, {:telemetry, event, measurements, metadata})
    end

    def handle_event(_event, _measurements, _metadata, _config), do: :ok
  end

  defp attach_telemetry do
    handler_id = "nif-lifecycle-test-#{System.unique_integer([:positive])}"

    :telemetry.attach_many(
      handler_id,
      [@degraded_event, @recovered_event, @metric_event],
      &__MODULE__.TelemetryHandler.handle_event/4,
      %{test_pid: self()}
    )

    on_exit(fn -> :telemetry.detach(handler_id) end)
    :ok
  end

  # A starter with the same shape as NativeLifecycle.default_start/0:
  # start the native side, then require the Boot version handshake.
  defp handshake_starter(version_payload) do
    fn ->
      case Boot.validate_version(version_payload) do
        :ok ->
          {:ok, true}

        {:error, reason} ->
          {:error, "E-CONTRACT: native version handshake failed: #{inspect(reason)}"}
      end
    end
  end

  defp valid_payload, do: %{"api" => Boot.api_version(), "crate" => "gsd-nif-test"}

  defp start_owner(starter) do
    # Unique child id per call (F-18): the default `NativeLifecycle` id
    # collides on the second start in one test (`already_started`), so
    # later starter shapes would silently reuse the first owner. Each
    # owner is stopped with stop_supervised/1 when the test exits.
    id = :"native_lifecycle_owner_#{System.unique_integer([:positive])}"

    pid =
      start_supervised!(%{
        id: id,
        start:
          {NativeLifecycle, :start_link,
           [[name: nil, retry_interval_ms: 60_000, starter: starter]]},
        restart: :temporary
      })

    on_exit(fn ->
      try do
        stop_supervised(id)
      rescue
        _ -> :ok
      end
    end)

    pid
  end

  defp wait_until(fun, attempts \\ 600)
  defp wait_until(_fun, 0), do: flunk("condition not met within deadline")

  defp wait_until(fun, attempts) do
    if fun.() do
      :ok
    else
      Process.sleep(10)
      wait_until(fun, attempts - 1)
    end
  end

  defp pid_of(supervisor, id) do
    if Process.alive?(supervisor) do
      supervisor
      |> Supervisor.which_children()
      |> Enum.find_value(fn
        {^id, pid, _type, _modules} when is_pid(pid) -> pid
        _child -> nil
      end)
    end
  end

  test "load+call ok: a valid handshake probe records ready on the first attempt" do
    attach_telemetry()
    pid = start_owner(handshake_starter(valid_payload()))

    status = NativeLifecycle.status(pid)

    assert status.state == :ready
    assert status.reason == nil
    assert status.attempts == 1
    assert status.consecutive_failures == 0
    assert status.events == %{degraded: 0, recovered: 0}
    assert NativeLifecycle.available?(pid)

    assert_receive {:telemetry, @metric_event, %{ready: 1, degraded: 0, attempts: 1},
                    %{state: :ready}}
  end

  # Scoped to the Projects.version/0 call only: a raised :nif_not_loaded
  # there is the absent-NIF branch, while an ErlangError from any later
  # assertion (or from Native.version/0 itself) must fail this test.
  defp safe_projects_version do
    try do
      Projects.version()
    rescue
      e in ErlangError -> {:raised, {:erlang_error, e.original}}
      e in UndefinedFunctionError -> {:raised, {:undefined_function, e}}
      e -> {:raised, {:other_error, {e.__struct__, e}}}
    catch
      kind, reason -> {:raised, {:other_error, {kind, reason}}}
    end
  end

  test "real NIF surface: loaded version passes the Boot handshake, absent NIF fails closed" do
    case safe_projects_version() do
      {:ok, payload} ->
        # NIF built and loaded (CI with the Rustler artifact): the direct
        # Native.version/0 call must succeed and decode to the very payload
        # Projects.version/0 returned, and boot without any allowance must
        # pass the handshake on it.
        assert {:ok, json} = Native.version()
        assert Jason.decode!(json) == payload
        assert Boot.validate_version(payload) == :ok
        assert Boot.validate([]) == :ok

      {:error, message} when is_binary(message) ->
        # NIF absent: version surfaces as a typed unavailable error carrying
        # exactly this message, boot stays fail-closed without the allowance
        # and usable with it.
        assert {:error, {:version_unavailable, ^message}} = Boot.validate([])

        assert Boot.validate(allow_native_unavailable: true) == :ok

        # Pin the exact cause: a loaded-but-broken NIF raising a
        # different ErlangError (badarg, ...) instead of :nif_not_loaded
        # must fail here, not pass on the absent-NIF branch.
        error = assert_raise ErlangError, fn -> Native.version() end
        assert error.original == :nif_not_loaded

      {:raised, {:erlang_error, :nif_not_loaded}} ->
        assert_raise ErlangError, fn -> Native.version() end
        assert {:error, {:version_unavailable, _}} = Boot.validate([])
        assert Boot.validate(allow_native_unavailable: true) == :ok

      {:raised, {:undefined_function, _error}} ->
        assert_raise UndefinedFunctionError, fn -> Native.version() end
        assert {:error, {:version_unavailable, _}} = Boot.validate([])
        assert Boot.validate(allow_native_unavailable: true) == :ok

      {:raised, {:other_error, error}} ->
        # Any other raise/throw/exit (e.g. a corrupt NIF return surfacing
        # as FunctionClauseError/badarg) is a real regression, not the
        # absent-NIF case: fail here instead of passing on Boot alone.
        flunk("unexpected error from Projects.version(): #{inspect(error)}")

      {:error, other} ->
        flunk("unexpected Projects.version() error shape (expected {:error, binary}): #{inspect(other)}")

      other ->
        flunk("unexpected Projects.version() result shape: #{inspect(other)}")
    end
  end

  test "error surfaces typed: handshake mismatch and malformed probe results degrade with their reason" do
    pid =
      start_owner(handshake_starter(%{"api" => "swarm.nif.v0", "crate" => "gsd-nif-test"}))

    status = NativeLifecycle.status(pid)

    assert status.state == :degraded
    assert status.reason == "E-CONTRACT: native version handshake failed: :version_mismatch"
    assert status.consecutive_failures == 1
    refute NativeLifecycle.available?(pid)

    malformed = start_owner(fn -> :bogus end)
    malformed_status = NativeLifecycle.status(malformed)

    assert malformed_status.state == :degraded
    assert malformed_status.reason =~ "E-INTERNAL: unexpected native probe result: :bogus"
  end

  test "starter contract: wrong arity/shape and raising starters degrade typed, :ok is ready" do
    # NativeLifecycle.default_start/0 is arity-0 returning {:ok, _} | {:error, _} | :ok;
    # invoke_starter rejects every other shape instead of crashing the owner.
    for {starter, reason} <- [
          {fn _arg -> {:ok, true} end, "E-INTERNAL: invalid native probe"},
          {:not_a_function, "E-INTERNAL: invalid native probe"},
          {fn -> raise "boom" end, "boom"}
        ] do
      status = NativeLifecycle.status(start_owner(starter))
      assert status.state == :degraded, inspect(starter)
      assert status.reason =~ reason
    end

    assert NativeLifecycle.status(start_owner(fn -> :ok end)).state == :ready
  end

  test "absence: a not-loaded NIF probe degrades fail-closed and the owner stays alive" do
    attach_telemetry()

    pid =
      start_owner(fn -> :erlang.nif_error(:nif_not_loaded) end)

    status = NativeLifecycle.status(pid)

    assert status.state == :degraded
    assert status.reason =~ "nif_not_loaded"
    assert status.consecutive_failures == 1
    assert Process.alive?(pid)

    assert_receive {:telemetry, @degraded_event, _measurements,
                    %{state: :degraded, transitioned: true}}
  end

  test "reload: retry_now re-probes an absent dependency and recovers when it appears" do
    attach_telemetry()
    flag = :atomics.new(1, [])
    :atomics.put(flag, 1, 0)

    starter = fn ->
      if :atomics.get(flag, 1) == 0 do
        :erlang.nif_error(:nif_not_loaded)
      else
        handshake_starter(valid_payload()).()
      end
    end

    pid = start_owner(starter)
    assert NativeLifecycle.status(pid).state == :degraded
    assert_receive {:telemetry, @degraded_event, _, _}

    :atomics.put(flag, 1, 1)
    assert {:ok, status} = NativeLifecycle.retry_now(pid)

    assert status.state == :ready
    assert status.reason == nil
    assert status.attempts == 2
    assert status.events == %{degraded: 1, recovered: 1}

    assert_receive {:telemetry, @recovered_event, _measurements,
                    %{state: :ready, previous_state: :degraded}}
  end

  test "crash: owner kill surfaces degraded, supervisor restart re-derives, then recovers" do
    attach_telemetry()
    flag = :atomics.new(1, [])
    :atomics.put(flag, 1, 1)

    starter = fn ->
      if :atomics.get(flag, 1) == 0 do
        {:error, "E-DEP: native dependency missing"}
      else
        {:ok, true}
      end
    end

    probe = :"nif_lifecycle_crash_probe_#{System.unique_integer([:positive])}"

    spec = %{
      id: probe,
      start:
        {NativeLifecycle, :start_link,
         [[name: probe, retry_interval_ms: 60_000, starter: starter]]},
      restart: :permanent
    }

    # start_supervised!/1 owns the probe supervisor under the ExUnit
    # supervisor instead of linking it to the test pid: exceeding
    # max_restarts then cannot propagate an exit into the test process,
    # and ExUnit stops it however the test ends.
    supervisor =
      start_supervised!(%{
        id: :"#{probe}_supervisor",
        start:
          {Supervisor, :start_link,
           [[spec], [strategy: :one_for_one, max_restarts: 3, max_seconds: 5]]},
        restart: :temporary
      })

    first = pid_of(supervisor, probe)
    assert is_pid(first)
    assert NativeLifecycle.status(first).state == :ready

    # Dependency vanishes, then the owner is killed: callers see fail-closed
    # degraded on the dead pid, never an exit.
    :atomics.put(flag, 1, 0)
    Process.exit(first, :kill)
    wait_until(fn -> not Process.alive?(first) end)

    dead = NativeLifecycle.status(first)
    assert dead.state == :degraded
    assert dead.reason == "native lifecycle owner is not running"

    # U18 restart: a fresh owner re-derives state (attempts back to 1) and
    # records degraded against the still-absent dependency.
    wait_until(fn ->
      case pid_of(supervisor, probe) do
        pid when is_pid(pid) and pid != first -> true
        _other -> false
      end
    end)

    second = pid_of(supervisor, probe)
    restarted = NativeLifecycle.status(second)

    assert restarted.state == :degraded
    assert restarted.reason == "E-DEP: native dependency missing"
    assert restarted.attempts == 1

    # Dependency returns: reload recovers the restarted owner.
    :atomics.put(flag, 1, 1)
    assert {:ok, recovered} = NativeLifecycle.retry_now(second)

    assert recovered.state == :ready
    assert recovered.attempts == 2
    assert recovered.events.recovered == 1
    assert_receive {:telemetry, @recovered_event, _, _}
  end
end
