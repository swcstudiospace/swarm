defmodule SwarmControl.SupervisionTest.OrderRecorder do
  @moduledoc false
  use GenServer

  def start_link({agent, label}) do
    GenServer.start_link(__MODULE__, {agent, label})
  end

  @impl true
  def init({agent, label}) do
    Agent.update(agent, fn labels -> labels ++ [label] end)
    {:ok, label}
  end
end

defmodule SwarmControl.SupervisionTest.CrashingWorker do
  @moduledoc false
  use GenServer

  def start_link(_opts \\ []) do
    GenServer.start_link(__MODULE__, nil)
  end

  @impl true
  def init(_opts), do: {:ok, nil}

  @impl true
  def handle_call(:crash, _from, _state) do
    raise "supervision test crash"
  end
end

defmodule SwarmControl.SupervisionTest do
  use ExUnit.Case, async: false

  alias SwarmControl.NativeLifecycle
  alias SwarmControl.SupervisionTest.CrashingWorker
  alias SwarmControl.SupervisionTest.OrderRecorder

  @degraded_event [:swarm_control, :native, :degraded]
  @recovered_event [:swarm_control, :native, :recovered]

  def handle_event(event, measurements, metadata, %{test_pid: pid}) do
    send(pid, {:telemetry, event, measurements, metadata})
  end

  defp attach_telemetry do
    handler_id = "supervision-test-#{System.unique_integer([:positive])}"

    :telemetry.attach_many(
      handler_id,
      [@degraded_event, @recovered_event],
      &__MODULE__.handle_event/4,
      %{test_pid: self()}
    )

    on_exit(fn -> :telemetry.detach(handler_id) end)
    :ok
  end

  defp wait_until(fun, attempts \\ 200)
  defp wait_until(_fun, 0), do: flunk("condition not met within deadline")

  defp wait_until(fun, attempts) do
    if fun.() do
      :ok
    else
      Process.sleep(10)
      wait_until(fun, attempts - 1)
    end
  end


  # A start_link'ed supervisor/agent whose parent (the test pid) has
  # exited terminates with :shutdown, so GenServer.stop/3 exits with
  # that reason in the on_exit handler instead of returning :ok. The
  # teardown goal is only "process gone", so swallow the exit.
  defp stop_quietly(pid) do
    if Process.alive?(pid) do
      try do
        GenServer.stop(pid, :normal, 5_000)
      catch
        :exit, _ -> :ok
      end
    end

    :ok
  end

  defp child_ids(supervisor) do
    supervisor
    |> Supervisor.which_children()
    |> Enum.map(fn {id, _pid, _type, _modules} -> id end)
  end

  defp pid_of(supervisor, id) do
    case List.keyfind(Supervisor.which_children(supervisor), id, 0) do
      {_id, pid, _type, _modules} -> pid
      nil -> nil
    end
  end

  test "application supervisor runs the pinned children, all alive, in start order" do
    children = Supervisor.which_children(SwarmControl.Supervisor)

    ids = Enum.map(children, fn {id, _pid, _type, _modules} -> id end)

    expected = [
      SwarmControl.NativeLifecycle,
      Phoenix.PubSub.Supervisor,
      SwarmControl.PollingHits,
      SwarmControl.LoopTransitionTailer,
      SwarmControl.ProjectRegistry,
      SwarmControl.ControlMutationSeen,
      SwarmControl.ProjectSupervisor,
      SwarmControl.Endpoint
    ]

    assert Enum.sort(ids) == Enum.sort(expected)

    assert Enum.all?(children, fn {_id, pid, _type, _modules} ->
             is_pid(pid) and Process.alive?(pid)
           end)

    # which_children may list children in start or reverse-start order
    # depending on OTP internals; the pinned sequence must be monotonic
    # in one direction, never shuffled.
    pinned = [
      SwarmControl.NativeLifecycle,
      SwarmControl.PollingHits,
      SwarmControl.LoopTransitionTailer,
      SwarmControl.ControlMutationSeen,
      SwarmControl.ProjectSupervisor,
      SwarmControl.Endpoint
    ]

    positions = Enum.map(pinned, fn id -> Enum.find_index(ids, &(&1 == id)) end)
    assert positions == Enum.sort(positions) or positions == Enum.sort(positions, :desc)
  end

  test "a supervisor starts children in list order (the order Application uses)" do
    {:ok, agent} = Agent.start_link(fn -> [] end)
    on_exit(fn -> stop_quietly(agent) end)

    specs =
      for label <- [:first, :second, :third] do
        %{
          id: label,
          start: {OrderRecorder, :start_link, [{agent, label}]},
          restart: :permanent
        }
      end

    {:ok, supervisor} = Supervisor.start_link(specs, strategy: :one_for_one)
    on_exit(fn -> stop_quietly(supervisor) end)

    assert Agent.get(agent, & &1) == [:first, :second, :third]
  end

  test "killing one child in an isolated supervisor restarts only it; siblings keep their pids (one_for_one)" do
    # Isolated test instances under a test-owned supervisor, never the
    # globally registered production children: killing the real tailer and
    # relying on the application supervisor to restart it races that
    # restart and can leave the shared tree degraded for following tests.
    specs =
      for label <- [:alpha, :beta, :gamma] do
        %{
          id: label,
          start: {CrashingWorker, :start_link, [[]]},
          restart: :permanent
        }
      end

    {:ok, supervisor} = Supervisor.start_link(specs, strategy: :one_for_one)
    on_exit(fn -> stop_quietly(supervisor) end)

    alpha = pid_of(supervisor, :alpha)
    beta = pid_of(supervisor, :beta)
    gamma = pid_of(supervisor, :gamma)
    assert is_pid(alpha) and is_pid(beta) and is_pid(gamma)
    assert length(Enum.uniq([alpha, beta, gamma])) == 3

    Process.exit(beta, :kill)

    wait_until(fn ->
      case pid_of(supervisor, :beta) do
        pid when is_pid(pid) and pid != beta -> Process.alive?(pid)
        _other -> false
      end
    end)

    assert pid_of(supervisor, :alpha) == alpha
    assert pid_of(supervisor, :gamma) == gamma
    assert Process.alive?(pid_of(supervisor, :beta))
  end

  test "killing the lifecycle owner surfaces degraded, restart re-derives state, then recovers" do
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

    probe = :"native_lifecycle_supervision_probe_#{System.unique_integer([:positive])}"

    spec = %{
      id: probe,
      start:
        {NativeLifecycle, :start_link,
         [[name: probe, retry_interval_ms: 60_000, starter: starter]]},
      restart: :permanent
    }

    {:ok, supervisor} =
      Supervisor.start_link([spec], strategy: :one_for_one, max_restarts: 10, max_seconds: 5)

    on_exit(fn -> stop_quietly(supervisor) end)

    first = pid_of(supervisor, probe)
    assert is_pid(first)
    assert NativeLifecycle.status(first).state == :ready

    # The store (here: the starter flag) goes away, then the owner is killed.
    :atomics.put(flag, 1, 0)
    Process.exit(first, :kill)
    wait_until(fn -> not Process.alive?(first) end)

    # Owner death is fail-closed degraded, never an exit to callers.
    dead = NativeLifecycle.status(first)
    assert dead.state == :degraded
    assert dead.reason == "native lifecycle owner is not running"

    # The supervisor restarts the owner; its init re-probes the store and
    # records degraded (fresh counters: attempts re-derived from 1).
    wait_until(fn ->
      case pid_of(supervisor, probe) do
        pid when is_pid(pid) and pid != first -> true
        _other -> false
      end
    end)

    second = pid_of(supervisor, probe)
    assert_receive {:telemetry, @degraded_event, _measurements, _metadata}, 2_000

    restarted = NativeLifecycle.status(second)
    assert restarted.state == :degraded
    assert restarted.reason == "E-DEP: native dependency missing"
    assert restarted.attempts == 1
    assert restarted.events == %{degraded: 1, recovered: 0}

    # Store returns: retry recovers and the transition is observable.
    :atomics.put(flag, 1, 1)
    assert {:ok, recovered} = NativeLifecycle.retry_now(second)
    assert recovered.state == :ready
    assert recovered.events == %{degraded: 1, recovered: 1}
    assert_receive {:telemetry, @recovered_event, _measurements, _metadata}, 2_000
  end

  test "restart intensity breach terminates the supervisor (fail-closed)" do
    # The supervisor under test is linked; trap its termination exit.
    previous_trap_exit = Process.flag(:trap_exit, true)
    on_exit(fn -> Process.flag(:trap_exit, previous_trap_exit) end)
    spec = Supervisor.child_spec(CrashingWorker, restart: :permanent)

    {:ok, supervisor} =
      Supervisor.start_link([spec], strategy: :one_for_one, max_restarts: 2, max_seconds: 5)

    on_exit(fn -> stop_quietly(supervisor) end)
    ref = Process.monitor(supervisor)

    crash_once = fn ->
      pid = pid_of(supervisor, CrashingWorker)

      try do
        GenServer.call(pid, :crash, 1_000)
      catch
        :exit, _reason -> :ok
      end

      wait_until(fn -> not Process.alive?(pid) end)
      pid
    end

    # max_restarts: 2 — the first two crashes restart the worker, the
    # third breaches intensity and terminates the supervisor itself.
    first = crash_once.()

    wait_until(fn ->
      case pid_of(supervisor, CrashingWorker) do
        pid when is_pid(pid) and pid != first -> true
        _other -> false
      end
    end)

    second = crash_once.()

    wait_until(fn ->
      case pid_of(supervisor, CrashingWorker) do
        pid when is_pid(pid) and pid != second -> true
        _other -> false
      end
    end)

    crash_once.()

    assert_receive {:DOWN, ^ref, :process, ^supervisor, _reason}, 2_000
  end
end
