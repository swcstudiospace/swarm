defmodule SwarmControl.ProjectRuntime do
  @moduledoc """
  Per-project runtime state supervised by `SwarmControl.ProjectSupervisor`.

  Each project gets its own child process, registered under its name in the
  `SwarmControl.ProjectRegistry` registry. Lifecycle transitions: `running ->
  paused`, `paused -> running`, and `running | paused -> stopped`; every other
  transition is `{:error, :invalid_transition}`.
  """

  use GenServer

  @type state_name :: :running | :paused | :stopped

  @spec start_link(String.t()) :: GenServer.on_start()
  def start_link(name) when is_binary(name) do
    GenServer.start_link(__MODULE__, name, name: via(name))
  end

  @spec via(String.t()) :: {:via, Registry, {atom(), String.t()}}
  def via(name), do: {:via, Registry, {SwarmControl.ProjectRegistry, name}}

  @spec status(GenServer.server()) :: {:ok, map()}
  def status(pid), do: GenServer.call(pid, :status)

  @spec pause(GenServer.server()) :: {:ok, map()} | {:error, :invalid_transition}
  def pause(pid), do: GenServer.call(pid, :pause)

  @spec resume(GenServer.server()) :: {:ok, map()} | {:error, :invalid_transition}
  def resume(pid), do: GenServer.call(pid, :resume)

  @spec stop(GenServer.server()) :: {:ok, map()} | {:error, :invalid_transition}
  def stop(pid), do: GenServer.call(pid, :stop)

  @impl true
  def init(name) do
    now = System.monotonic_time(:millisecond)

    {:ok,
     %{
       name: name,
       state: :running,
       created_at: now,
       updated_at: now,
       transitions: 0
     }}
  end

  @impl true
  def handle_call(:status, _from, state) do
    {:reply, {:ok, public(state)}, state}
  end

  def handle_call(:pause, _from, state), do: reply_move(state, [:running], :paused)
  def handle_call(:resume, _from, state), do: reply_move(state, [:paused], :running)
  def handle_call(:stop, _from, state), do: reply_move(state, [:running, :paused], :stopped)

  defp reply_move(state, allowed_from, target) do
    if state.state in allowed_from do
      next = %{
        state
        | state: target,
          updated_at: System.monotonic_time(:millisecond),
          transitions: state.transitions + 1
      }

      {:reply, {:ok, public(next)}, next}
    else
      {:reply, {:error, :invalid_transition}, state}
    end
  end

  defp public(state) do
    %{
      name: state.name,
      state: state.state,
      created_at: state.created_at,
      updated_at: state.updated_at,
      transitions: state.transitions
    }
  end
end
