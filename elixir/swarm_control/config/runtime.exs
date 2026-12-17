import Config

# The endpoint secret is read at boot, never committed. Outside the test
# environment the control plane refuses to start without it.
if config_env() != :test do
  secret =
    System.get_env("SWARM_PHOENIX_SECRET_KEY_BASE") ||
      raise "SWARM_PHOENIX_SECRET_KEY_BASE (>= 64 bytes) must be set"

  if byte_size(secret) < 64 do
    raise "SWARM_PHOENIX_SECRET_KEY_BASE must be at least 64 bytes"
  end

  config :swarm_control, SwarmControl.Endpoint, secret_key_base: secret
end
