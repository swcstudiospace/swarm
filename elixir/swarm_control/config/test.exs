import Config

config :logger, level: :warning

config :swarm_control, SwarmControl.Endpoint,
  server: false,
  secret_key_base: String.duplicate("swarm-control-test-only-", 3)

config :swarm_control, :api_token, "test-token"
config :swarm_control, :control_mutation_seen_path,
  Path.join(System.tmp_dir!(), "swarm_control_test_seen.tsv")
config :swarm_control, :control_mutation_key,
  Base.encode16(:crypto.strong_rand_bytes(32), case: :lower)

config :swarm_control, :control_mutation_approver_keys, %{
  "operator-1" => "test-approver-key-0123456789abcdef",
  "op<1>&é" => "test-approver-key-0123456789abcdef",
  "\x1Cop\b\f\x1F" => "test-approver-key-0123456789abcdef"
}
