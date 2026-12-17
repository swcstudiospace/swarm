import Config

config :phoenix, :json_library, Jason
config :logger, level: :info

port =
  case Integer.parse(System.get_env("SWARM_PHOENIX_PORT") || "") do
    {value, ""} when value > 0 and value < 65_536 -> value
    _ -> 4041
  end

# The endpoint secret comes from the environment outside tests: a committed
# literal would let anyone with repository access forge signed data.
secret_key_base =
  case {config_env(), System.get_env("SWARM_PHOENIX_SECRET_KEY_BASE")} do
    {:test, _} ->
      String.duplicate("swarm-control-test-only-", 3)

    {_env, value} when is_binary(value) and byte_size(value) >= 64 ->
      value

    {env, _} ->
      raise "SWARM_PHOENIX_SECRET_KEY_BASE (>= 64 bytes) must be set when config_env is #{env}"
  end

config :swarm_control, SwarmControl.Endpoint,
  adapter: Bandit.PhoenixAdapter,
  http: [ip: {127, 0, 0, 1}, port: port],
  server: true,
  secret_key_base: secret_key_base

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
