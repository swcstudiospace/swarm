import_config "config.exs"

config :logger, level: :warning

config :swarm_control, SwarmControl.Endpoint, server: false

config :swarm_control, :api_token, "test-token"
