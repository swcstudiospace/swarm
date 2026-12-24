defmodule SwarmControl.PollingHits do
  @moduledoc """
  Hit counter for the deprecated polling endpoint (U11, HITL-11).

  HITL-11 keeps the polling endpoint behind a deprecation window with
  a hit counter/metric and allows removal only at zero hits or on HITL
  confirmation. The counted endpoint is `get_result`
  (`GET /api/projects/:project/threads/:thread/messages/:msg_id/result`):
  `ProjectController.get_result/2` calls `hit/0` on every request
  before polling the native ticket, so the count is the removal proof,
  not a sample.

  Each hit also emits the existing-control-plane telemetry pattern
  (`:telemetry.execute([:swarm_control, :polling, :hit], %{hits: n},
  %{endpoint: "get_result"})`, as in `SwarmControl.NativeLifecycle`),
  so external metrics can alert on a non-zero count without scraping
  this process.
  """

  use GenServer

  @endpoint "get_result"
  @route "GET /api/projects/:project/threads/:thread/messages/:msg_id/result"
  @removal_rule "remove only at zero hits over the deprecation window or HITL confirmation (HITL-11)"

  @spec start_link(keyword()) :: GenServer.on_start()
  def start_link(opts \\ []) do
    GenServer.start_link(__MODULE__, opts, name: __MODULE__)
  end

  @doc "Records one polling hit and returns the running total."
  @spec hit() :: non_neg_integer()
  def hit, do: GenServer.call(__MODULE__, :hit)

  @spec hits() :: non_neg_integer()
  def hits, do: GenServer.call(__MODULE__, :hits)

  @doc "Resets the counter (test support; the removal proof reads `snapshot/0`)."
  @spec reset() :: :ok
  def reset, do: GenServer.call(__MODULE__, :reset)

  @doc """
  The removal-proof query shape (also served at `GET /api/polling-hits`).
  At zero polling consumers this returns the identical map with
  `"hits" => 0` — that is the HITL-11 removal precondition.
  """
  @spec snapshot() :: map()
  def snapshot do
    %{
      "endpoint" => @endpoint,
      "route" => @route,
      "hits" => hits(),
      "deprecated" => true,
      "removal_rule" => @removal_rule
    }
  end

  @impl true
  def init(_opts), do: {:ok, 0}

  @impl true
  def handle_call(:hit, _from, count) do
    next = count + 1

    :telemetry.execute(
      [:swarm_control, :polling, :hit],
      %{hits: next},
      %{endpoint: @endpoint}
    )

    {:reply, next, next}
  end

  def handle_call(:hits, _from, count), do: {:reply, count, count}
  def handle_call(:reset, _from, _count), do: {:reply, :ok, 0}
end
