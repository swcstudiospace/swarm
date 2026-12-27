defmodule SwarmControl.LoopTransitionTailer do
  @moduledoc """
  Live tail of the runlog ledger that carries `loop.transition`
  events (U11).

  A supervised GenServer that polls the configured events file
  (`SwarmControl.LoopTransitions.events_path/0`) for appended bytes,
  parses complete lines, and broadcasts each transition on
  `Phoenix.PubSub` topic `"loop.transitions"` as
  `{:loop_transition, %{seq: n, record: record}}` for
  `SwarmControl.Channels.LoopTransitionChannel` subscribers.

  Semantics (pinned):

    * Reader only — this process never writes the ledger. Python's
      `loop_contract` default sink remains the single emission path.
    * On first sight of a (new) path the offset starts at EOF: the
      tailer is live-only. Historical replay is the channel join's
      snapshot read (`LoopTransitions.load_replay/1`), not the tailer's.
    * The file shrinking (runlog rotation replaced it) resets the
      offset to 0 and drops any partial-line buffer.
    * A trailing partial line (no newline yet) stays buffered until
      the rest of the record lands.
  """

  use GenServer

  alias SwarmControl.LoopTransitions

  @pubsub SwarmControl.PubSub
  @topic "loop.transitions"
  @default_interval_ms 250

  @type state :: %{
          path: String.t() | nil,
          offset: non_neg_integer(),
          pending: binary(),
          interval_ms: pos_integer()
        }

  @spec start_link(keyword()) :: GenServer.on_start()
  def start_link(opts \\ []) do
    GenServer.start_link(__MODULE__, opts, name: __MODULE__)
  end

  @doc "Synchronously tails once now (deterministic live-tail tests)."
  @spec poll_now() :: :ok
  def poll_now, do: GenServer.call(__MODULE__, :poll_now)

  @impl true
  def init(_opts) do
    interval = interval_ms()
    schedule(interval)
    {:ok, %{path: nil, offset: 0, pending: "", interval_ms: interval}}
  end

  @impl true
  def handle_call(:poll_now, _from, state) do
    {:reply, :ok, poll(state)}
  end

  @impl true
  def handle_info(:tick, state) do
    schedule(state.interval_ms)
    {:noreply, poll(state)}
  end

  defp schedule(interval_ms), do: Process.send_after(self(), :tick, interval_ms)

  defp interval_ms do
    case Application.get_env(:swarm_control, :loop_tail_interval_ms) do
      value when is_integer(value) and value > 0 -> value
      _other -> @default_interval_ms
    end
  end

  defp poll(state) do
    path = LoopTransitions.events_path()

    state =
      if path != state.path do
        %{state | path: path, offset: file_size(path), pending: ""}
      else
        state
      end

    case path do
      nil -> state
      path -> read_new(state, path)
    end
  end

  defp file_size(nil), do: 0

  defp file_size(path) do
    case File.stat(path) do
      {:ok, %{size: size}} -> size
      {:error, _reason} -> 0
    end
  end

  defp read_new(state, path) do
    size = file_size(path)

    cond do
      size < state.offset ->
        # Rotation/truncation replaced the file under us: start over.
        read_range(%{state | offset: 0, pending: ""}, path, size)

      size == state.offset ->
        state

      true ->
        read_range(state, path, size)
    end
  end

  defp read_range(state, path, size) do
    case :file.open(String.to_charlist(path), [:read, :binary]) do
      {:ok, io} ->
        result =
          case :file.pread(io, state.offset, size - state.offset) do
            {:ok, data} -> data
            _other -> ""
          end

        :file.close(io)
        emit_lines(%{state | offset: size}, state.pending <> result)

      {:error, _reason} ->
        state
    end
  end

  defp emit_lines(state, combined) do
    parts = :binary.split(combined, "\n", [:global])
    {complete, [pending]} = Enum.split(parts, -1)

    Enum.each(complete, fn line ->
      Enum.each(LoopTransitions.parse_line(line), fn transition ->
        Phoenix.PubSub.broadcast(@pubsub, @topic, {:loop_transition, transition})
      end)
    end)

    %{state | pending: pending}
  end
end
