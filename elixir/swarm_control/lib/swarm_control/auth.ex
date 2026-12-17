defmodule SwarmControl.Auth do
  @moduledoc """
  Bearer-token authentication plug for the `/api` routes.

  The expected token is `SWARM_PHOENIX_TOKEN`, falling back to
  `config :swarm_control, :api_token`. When the expected token is `nil` or
  empty, requests are allowed (loopback development mode only). Otherwise the
  request must carry `Authorization: Bearer <token>`; failures return 401 JSON
  and halt the plug pipeline.
  """

  @behaviour Plug

  import Plug.Conn

  @impl true
  def init(opts), do: opts

  @impl true
  def call(conn, _opts) do
    case expected_token() do
      token when token in [nil, ""] -> conn
      token when is_binary(token) -> authenticate(conn, token)
      _other -> unauthorized(conn)
    end
  end

  defp expected_token do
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
