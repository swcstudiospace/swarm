import Config

config :phoenix, :json_library, Jason
config :logger, level: :info

port =
  case Integer.parse(System.get_env("SWARM_PHOENIX_PORT") || "") do
    {value, ""} when value > 0 and value < 65_536 -> value
    _ -> 4041
  end

# The endpoint secret is read at boot from SWARM_PHOENIX_SECRET_KEY_BASE in
# config/runtime.exs; it is never committed.
config :swarm_control, SwarmControl.Endpoint,
  # PubSub backing the loop.transition channel (U11); started in
  # SwarmControl.Application.
  pubsub_server: SwarmControl.PubSub,
  adapter: Bandit.PhoenixAdapter,
  http: [ip: {127, 0, 0, 1}, port: port],
  server: true

# The Rustler crate lives two levels above the Mix project. Path.expand makes
# the location independent of the directory Mix is invoked from.
config :swarm_control, SwarmControl.Native,
  crate: :gsd_nif,
  path: Path.expand("../../../crates/gsd-nif", __DIR__),
  mode: :debug

# Optional native control-plane tuning. nil uses the NIF defaults.
config :swarm_control, :swarm,
  worker_threads: nil,
  max_threads: nil,
  failure_threshold: nil,
  cooldown_ms: nil

# Load the environment-specific overrides when present (config/test.exs here).
env_config = Path.expand("#{config_env()}.exs", __DIR__)
if File.exists?(env_config), do: import_config(env_config)
