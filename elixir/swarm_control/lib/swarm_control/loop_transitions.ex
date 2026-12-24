defmodule SwarmControl.LoopTransitions do
  @moduledoc """
  Pure reader over the Python runlog ledger that carries
  `loop.transition` events (U11).

  The single emission path is unchanged: Python
  `swarm.loop_contract.emit_transition/1` (default sink) appends to
  `events.jsonl` via `swarm.runlog.emit/3` — one record per transition,
  shaped `%{"ts", "type" => "loop.transition", "source", "payload" => %{
  "kind" => "transition", ..., "seq" => n}}` where `seq` is the
  per-ledger monotonic integer `loop_contract` stamps on the event.
  This module only *reads* that file; it never writes it, so there is
  no second emitter and no double-write.

  Cursor semantics (pinned for the channel):

    * `last_seq` is the last `payload.seq` a client has seen; absent
      means `0` (replay everything retained).
    * Replay returns retained events with `seq > last_seq`, ascending.
    * Rotation prunes old events: when the smallest retained seq is
      greater than `last_seq + 1` (and `last_seq > 0`), the caller is
      told about the gap so the client resyncs instead of assuming
      continuity — the missed events are gone, not replayable.
    * Records without an integer `payload.seq` are skipped: the cursor
      is defined only over seq-stamped events, and every
      `emit_transition` event carries one.
  """

  @type transition :: %{seq: pos_integer(), record: map()}

  @spec events_path() :: String.t() | nil
  def events_path do
    configured =
      Application.get_env(:swarm_control, :loop_events_path) ||
        System.get_env("SWARM_LOOP_EVENTS_PATH")

    case configured do
      path when is_binary(path) and path != "" ->
        path

      _other ->
        case Application.get_env(:swarm_control, :swarm_root) || System.get_env("SWARM_ROOT") do
          root when is_binary(root) and root != "" ->
            Path.join([root, ".swarm", "events.jsonl"])

          _other ->
            nil
        end
    end
  end

  @spec parse_cursor(term()) :: {:ok, non_neg_integer()} | :error
  def parse_cursor(nil), do: {:ok, 0}
  def parse_cursor(value) when is_integer(value) and value >= 0, do: {:ok, value}

  def parse_cursor(value) when is_binary(value) do
    case Integer.parse(value) do
      {n, ""} when n >= 0 -> {:ok, n}
      _other -> :error
    end
  end

  def parse_cursor(_value), do: :error

  @spec parse_content(binary()) :: [transition()]
  def parse_content(content) when is_binary(content) do
    content
    |> String.split("\n")
    |> Enum.flat_map(&parse_line/1)
    |> Enum.sort_by(& &1.seq)
  end

  @spec parse_line(binary()) :: [transition()]
  def parse_line(""), do: []

  def parse_line(line) do
    case Jason.decode(line) do
      {:ok, %{"type" => "loop.transition", "payload" => %{"seq" => seq}} = record}
      when is_integer(seq) and seq > 0 ->
        [%{seq: seq, record: record}]

      _other ->
        []
    end
  end

  @doc """
  Selects the replay window after `last_seq` from already-parsed
  transitions. Returns `{replayed, gap}` where `gap` is `nil` or
  `%{"from_last_seq" => n, "first_retained_seq" => m}`.
  """
  @spec replay([transition()], non_neg_integer()) :: {[transition()], map() | nil}
  def replay(transitions, last_seq) do
    sorted = Enum.sort_by(transitions, & &1.seq)
    replayed = Enum.filter(sorted, &(&1.seq > last_seq))

    gap =
      case {last_seq, sorted} do
        {0, _sorted} ->
          nil

        {_last, []} ->
          nil

        {last, [%{seq: first} | _rest]} when first > last + 1 ->
          %{"from_last_seq" => last, "first_retained_seq" => first}

        _other ->
          nil
      end

    {replayed, gap}
  end

  @spec load_replay(non_neg_integer()) :: {[transition()], map() | nil}
  def load_replay(last_seq) do
    case events_path() do
      nil ->
        {[], nil}

      path ->
        case File.read(path) do
          {:ok, content} -> replay(parse_content(content), last_seq)
          {:error, _reason} -> {[], nil}
        end
    end
  end
end
