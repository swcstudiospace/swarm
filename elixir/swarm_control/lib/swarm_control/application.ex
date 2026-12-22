defmodule SwarmControl.Application do
  @moduledoc """
  Starts the supervised `SwarmControl.NativeLifecycle` owner, the per-project
  runtime Registry and `SwarmControl.ProjectSupervisor`, then the HTTP endpoint
  supervised under `SwarmControl.Supervisor`.

  Configuration errors (bad port, missing required token, native version
  mismatch) still fail boot closed. A missing or failing native dependency is
  recorded as a degraded lifecycle state by `SwarmControl.NativeLifecycle`
  instead of crashing application boot; the API answers `503 E-DEP` until the
  owner recovers.

  Supervision (U18): `:one_for_one` with bounded intensity
  (`max_restarts: 3` per `max_seconds: 5`, matching `ProjectSupervisor`), so a
  crashing worker restarts alone and a restart storm terminates this
  supervisor — failing the whole tree closed instead of leaving it half-alive.
  The pinned GenServers (lifecycle owner, polling counter, transition tailer)
  carry explicit `restart: :permanent` child specs below; on restart each
  re-derives its state (`NativeLifecycle` re-probes the native handshake, the
  tailer re-derives the events-file EOF offset; the counter is in-memory and
  resets to zero).
  """

  use Application

  @impl true
  def start(_type, _args) do
    SwarmControl.Boot.validate!(allow_native_unavailable: true)

    children = [
      Supervisor.child_spec(SwarmControl.NativeLifecycle, restart: :permanent),
      {Phoenix.PubSub, name: SwarmControl.PubSub},
      Supervisor.child_spec(SwarmControl.PollingHits, restart: :permanent),
      Supervisor.child_spec(SwarmControl.LoopTransitionTailer, restart: :permanent),
      {Registry, keys: :unique, name: SwarmControl.ProjectRegistry},
      SwarmControl.ProjectSupervisor,
      SwarmControl.Endpoint
    ]

    Supervisor.start_link(children,
      strategy: :one_for_one,
      max_restarts: 3,
      max_seconds: 5,
      name: SwarmControl.Supervisor
    )
  end
end
