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
  """

  use Application

  @impl true
  def start(_type, _args) do
    SwarmControl.Boot.validate!(allow_native_unavailable: true)

    children = [
      SwarmControl.NativeLifecycle,
      {Phoenix.PubSub, name: SwarmControl.PubSub},
      SwarmControl.PollingHits,
      SwarmControl.LoopTransitionTailer,
      {Registry, keys: :unique, name: SwarmControl.ProjectRegistry},
      SwarmControl.ProjectSupervisor,
      SwarmControl.Endpoint
    ]

    Supervisor.start_link(children,
      strategy: :one_for_one,
      name: SwarmControl.Supervisor
    )
  end
end
