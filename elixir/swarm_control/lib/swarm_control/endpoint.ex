defmodule SwarmControl.Endpoint do
  @moduledoc """
  HTTP server entry point.

  Bandit listens on loopback port 4041 (override with `SWARM_PHOENIX_PORT`;
  tests set `server: false`). JSON parsing is configured on the router
  pipelines.
  """

  use Phoenix.Endpoint, otp_app: :swarm_control

  plug Plug.RequestId

  plug SwarmControl.Router
end
