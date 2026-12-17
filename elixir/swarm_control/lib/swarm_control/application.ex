defmodule SwarmControl.Application do
  @moduledoc """
  Starts the native control plane, the per-project runtime Registry and
  `SwarmControl.ProjectSupervisor`, then the HTTP endpoint supervised under
  `SwarmControl.Supervisor`. A native start failure fails application boot.
  """

  use Application

  @impl true
  def start(_type, _args) do
    SwarmControl.Boot.validate!()

    case SwarmControl.Projects.start() do
      {:ok, _started} ->
        children = [
          {Registry, keys: :unique, name: SwarmControl.ProjectRegistry},
          SwarmControl.ProjectSupervisor,
          SwarmControl.Endpoint
        ]

        Supervisor.start_link(children,
          strategy: :one_for_one,
          name: SwarmControl.Supervisor
        )

      {:error, message} ->
        raise "SwarmControl native runtime failed to start: #{message}"

      other ->
        raise "SwarmControl native runtime returned unexpected start result: #{inspect(other)}"
    end
  end
end
