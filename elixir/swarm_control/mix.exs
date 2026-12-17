defmodule SwarmControl.MixProject do
  use Mix.Project

  @version "0.1.0"

  def project do
    [
      app: :swarm_control,
      version: @version,
      elixir: "~> 1.17",
      start_permanent: Mix.env() == :prod,
      deps: deps(),
      compilers: [:rustler] ++ Mix.compilers()
    ]
  end

  def application do
    [
      mod: {SwarmControl.Application, []},
      extra_applications: [:logger]
    ]
  end

  defp deps do
    [
      {:phoenix, "~> 1.8"},
      {:bandit, "~> 1.6"},
      {:jason, "~> 1.4"},
      {:rustler, "~> 0.34.0", runtime: false}
    ]
  end
end
