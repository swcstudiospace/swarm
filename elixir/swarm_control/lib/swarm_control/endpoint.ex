defmodule SwarmControl.Endpoint do
  @moduledoc """
  HTTP server entry point.

  Bandit listens on loopback port 4041 (override with `SWARM_PHOENIX_PORT`;
  tests set `server: false`). JSON parsing is configured on the router
  pipelines.
  """

  use Phoenix.Endpoint, otp_app: :swarm_control

  # WebSocket entry for Phoenix Channels (U11): loop.transition streaming
  # on topic "loop:transitions". Connect auth is the shared API token
  # (see SwarmControl.Channels.UserSocket).
  socket "/socket", SwarmControl.Channels.UserSocket,
    websocket: [connect_info: [:user_agent]]

  plug(Plug.RequestId)

  plug(SwarmControl.Router)
end
