defmodule SwarmControl.Channels.UserSocket do
  @moduledoc """
  WebSocket socket for the control plane (U11).

  Connect authentication reuses the HTTP API's bearer token
  (`SwarmControl.Auth.expected_token/0`: `SWARM_PHOENIX_TOKEN` ||
  `:api_token` config, fail-closed when unset). Browsers cannot set a
  header on the WebSocket handshake, so the token travels in the
  connect params as `"token"` and is compared with
  `Plug.Crypto.secure_compare/2`, exactly as the plug does.
  """

  use Phoenix.Socket

  channel("loop:transitions", SwarmControl.Channels.LoopTransitionChannel)

  @impl true
  def connect(params, socket, _connect_info) do
    case SwarmControl.Auth.expected_token() do
      token when is_binary(token) and token != "" ->
        case Map.get(params, "token") do
          presented when is_binary(presented) ->
            if Plug.Crypto.secure_compare(presented, token),
              do: {:ok, socket},
              else: :error

          _other ->
            :error
        end

      _other ->
        :error
    end
  end

  @impl true
  def id(_socket), do: nil
end
