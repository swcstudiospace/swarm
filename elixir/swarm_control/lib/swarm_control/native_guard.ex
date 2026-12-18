defmodule SwarmControl.NativeGuard do
  @moduledoc """
  Fails `/api` requests closed with `503 E-DEP` while the native control-plane
  dependency is degraded.

  The plug reads `SwarmControl.NativeLifecycle.status/0` (or an explicitly
  configured lifecycle server for tests) and never calls the NIF itself, so a
  missing native dependency produces a recorded degraded response instead of a
  crash. Recovery is handled by `SwarmControl.NativeLifecycle`; the next request
  after recovery passes through without restarting Phoenix.
  """

  @behaviour Plug

  import Plug.Conn

  alias SwarmControl.NativeLifecycle

  @impl true
  def init(opts) do
    case Keyword.get(opts, :lifecycle, :default) do
      :default -> :default
      server -> server
    end
  end

  @impl true
  def call(conn, lifecycle) do
    status = lifecycle_status(lifecycle)

    case status do
      %{state: :ready} ->
        conn

      status ->
        retry_ms = status.retry_interval_ms
        retry_seconds = max(1, div(retry_ms + 999, 1000))

        conn
        |> put_resp_content_type("application/json")
        |> put_resp_header("retry-after", Integer.to_string(retry_seconds))
        |> send_resp(
          503,
          Jason.encode!(%{
            "error" => NativeLifecycle.degradation_error(status),
            "degraded" => true,
            "retry_after_ms" => retry_ms,
            "native" => NativeLifecycle.public_status(status)
          })
        )
        |> halt()
    end
  end

  defp lifecycle_status(:default), do: NativeLifecycle.status()
  defp lifecycle_status(server), do: NativeLifecycle.status(server)
end
