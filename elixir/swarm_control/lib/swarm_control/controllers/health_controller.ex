defmodule SwarmControl.HealthController do
  @moduledoc """
  Health endpoint; requires no authentication.

  Returns `200 {"status":"ok"}` while the native control plane is ready. While
  `SwarmControl.NativeLifecycle` is degraded it answers `503` with the explicit
  degraded state and reason instead of crashing or reporting healthy.
  """

  use Phoenix.Controller, formats: [:json]

  import Plug.Conn, only: [put_status: 2]

  alias SwarmControl.NativeLifecycle

  @spec health(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def health(conn, _params) do
    case NativeLifecycle.status() do
      %{state: :ready} ->
        json(conn, %{"status" => "ok"})

      status ->
        conn
        |> put_status(:service_unavailable)
        |> json(%{
          "status" => "degraded",
          "degraded" => true,
          "native" => NativeLifecycle.public_status(status)
        })
    end
  end
end
