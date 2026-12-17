defmodule SwarmControl.HealthController do
  @moduledoc "Liveness endpoint; requires no authentication."

  use Phoenix.Controller, formats: [:json]

  @spec health(Plug.Conn.t(), map()) :: Plug.Conn.t()
  def health(conn, _params) do
    json(conn, %{"status" => "ok"})
  end
end
