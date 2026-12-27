defmodule SwarmControl.Auth do
  @moduledoc """
  Bearer-token authentication plug for the `/api` routes.

  The expected token is `SWARM_PHOENIX_TOKEN`, falling back to
  `config :swarm_control, :api_token`. When neither is set (nil or empty) the
  plug fails closed and every `/api` request is 401: the control plane never
  runs unauthenticated. A request must carry `Authorization: Bearer <token>`;
  failures return 401 JSON and halt the plug pipeline.
  """

  @behaviour Plug

  import Plug.Conn

  @impl true
  def init(opts), do: opts

  @impl true
  def call(conn, _opts) do
    case expected_token() do
      token when is_binary(token) and token != "" -> authenticate(conn, token)
      _other -> unauthorized(conn)
    end
  end

  @doc """
  The configured bearer token, or `nil` when unset. Fail-closed
  callers (the plug above, the channel socket) must refuse every
  request when this is unset/empty.
  """
  @spec expected_token() :: String.t() | nil
  def expected_token do
    System.get_env("SWARM_PHOENIX_TOKEN") || Application.get_env(:swarm_control, :api_token)
  end

  defp authenticate(conn, expected) do
    case bearer_token(conn) do
      {:ok, presented} ->
        if Plug.Crypto.secure_compare(presented, expected), do: conn, else: unauthorized(conn)

      :error ->
        unauthorized(conn)
    end
  end

  defp bearer_token(conn) do
    case get_req_header(conn, "authorization") do
      [header] -> parse_bearer(header)
      _other -> :error
    end
  end

  defp parse_bearer(header) when is_binary(header) do
    case String.split(header, " ", parts: 2) do
      [scheme, token] when token != "" ->
        if String.downcase(scheme) == "bearer", do: {:ok, token}, else: :error

      _other ->
        :error
    end
  end

  defp unauthorized(conn) do
    conn
    |> put_resp_content_type("application/json")
    |> send_resp(401, Jason.encode!(%{"error" => "unauthorized"}))
    |> halt()
  end
end
