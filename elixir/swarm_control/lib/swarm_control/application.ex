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

  Supervision (U18): `:one_for_one`, so a crashing worker restarts alone
  without disturbing its siblings. No narrowed restart intensity is set on
  this top-level supervisor: intensity counts restarts cumulatively across
  all children, so a tight bound here would let a few unrelated one-off
  crashes (e.g. each pinned worker restarting once on a shared fault such
  as a transient I/O error) terminate the entire tree — Endpoint and
  PubSub included — with no upper supervisor to restart it. OTP's default
  intensity applies instead. The pinned GenServers (lifecycle owner,
  polling counter, transition tailer)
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
      SwarmControl.ControlMutationSeen,
      SwarmControl.ProjectSupervisor,
      SwarmControl.Endpoint
    ]

    Supervisor.start_link(children,
      strategy: :one_for_one,
      name: SwarmControl.Supervisor
    )
  end
end
