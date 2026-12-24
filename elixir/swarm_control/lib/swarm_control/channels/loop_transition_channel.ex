defmodule SwarmControl.Channels.LoopTransitionChannel do
  @moduledoc """
  Streams `loop.transition` events to subscribed clients (U11).

  Topic: `"loop:transitions"` (pinned — no channel naming existed
  before this unit; the topic mirrors the `loop.transition` runlog
  event type the Python `loop_contract` emitter publishes).

  Join params: `%{"last_seq" => n}` — the reconnect cursor. Absent
  means `0` (replay all retained). On join the channel subscribes to
  live broadcasts first, then pushes a snapshot replay of every
  retained event with `payload.seq > last_seq`, ascending, as
  `"loop.transition"` pushes of `%{"seq" => n, "record" => record}`.
  Live events appended to the runlog after the snapshot follow via
  `SwarmControl.LoopTransitionTailer`; broadcasts at or below the
  last seq sent are dropped, which closes the snapshot/subscribe race
  (an event landing between the two could otherwise be sent twice).

  If rotation pruned unseen events (`last_seq > 0` but smaller than
  the first retained seq minus one), the first push is
  `"loop.transition.gap"` with `%{"from_last_seq", "first_retained_seq"}`
  so the client resyncs state instead of assuming continuity. An
  invalid cursor (negative, float, non-numeric) rejects the join.

  The join reply is `%{"last_seq" => n}` — the cursor the client
  should persist and present on its next reconnect.
  """

  use Phoenix.Channel

  alias SwarmControl.LoopTransitions

  @pubsub SwarmControl.PubSub
  @pubsub_topic "loop.transitions"

  @impl true
  def join("loop:transitions", params, socket) do
    case LoopTransitions.parse_cursor(Map.get(params, "last_seq")) do
      {:ok, last_seq} ->
        Phoenix.PubSub.subscribe(@pubsub, @pubsub_topic)
        {replayed, gap} = LoopTransitions.load_replay(last_seq)

        last_sent =
          case List.last(replayed) do
            %{seq: seq} -> seq
            nil -> last_seq
          end

        # Phoenix forbids push/3 before the join completes
        # (assert_joined!): defer the replay snapshot (and any gap
        # notice) to handle_info. Live broadcasts arriving in the
        # window are queued in :pending_live and flushed after the
        # replay, preserving seq order.
        send(self(), {:after_join_replay, gap, replayed})

        socket =
          socket
          |> assign(:last_sent_seq, last_sent)
          |> assign(:pending_live, [])

        {:ok, %{"last_seq" => last_sent}, socket}

      :error ->
        {:error, %{"reason" => "invalid last_seq"}}
    end
  end

  @impl true
  def handle_info({:after_join_replay, gap, replayed}, socket) do
    if gap, do: push(socket, "loop.transition.gap", gap)
    Enum.each(replayed, &push_transition(socket, &1))

    socket =
      Enum.reduce(socket.assigns.pending_live || [], socket, fn %{seq: seq} = transition, acc ->
        if seq > acc.assigns.last_sent_seq do
          push_transition(acc, transition)
          assign(acc, :last_sent_seq, seq)
        else
          acc
        end
      end)

    {:noreply, assign(socket, :pending_live, nil)}
  end

  def handle_info({:loop_transition, %{seq: seq} = transition}, socket) do
    cond do
      not is_nil(socket.assigns[:pending_live]) ->
        pending = socket.assigns.pending_live ++ [transition]
        {:noreply, assign(socket, :pending_live, pending)}

      seq > socket.assigns.last_sent_seq ->
        push_transition(socket, transition)
        {:noreply, assign(socket, :last_sent_seq, seq)}

      true ->
        {:noreply, socket}
    end
  end

  def handle_info(_message, socket), do: {:noreply, socket}

  defp push_transition(socket, %{seq: seq, record: record}) do
    push(socket, "loop.transition", %{"seq" => seq, "record" => record})
  end
end
