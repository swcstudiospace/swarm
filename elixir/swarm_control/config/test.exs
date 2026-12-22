import Config

config :logger, level: :warning

config :swarm_control, SwarmControl.Endpoint,
  server: false,
  secret_key_base: String.duplicate("swarm-control-test-only-", 3)

config :swarm_control, :api_token, "test-token"
config :swarm_control, :control_mutation_key, "test-control-mutation-key-0123456789"
