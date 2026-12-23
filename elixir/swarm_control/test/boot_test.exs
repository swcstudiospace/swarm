defmodule SwarmControl.BootTest do
  use ExUnit.Case, async: false

  alias SwarmControl.Boot

  @valid_version %{"api" => "swarm.nif.v1", "crate" => "0.1.0"}

  test "default configuration validates with the running native version" do
    assert Boot.validate() == :ok
    assert Boot.validate!() == :ok
    assert Boot.api_version() == "swarm.nif.v1"
  end

  test "Projects.version/0 reports the native handshake payload" do
    assert {:ok, %{"api" => "swarm.nif.v1", "crate" => crate}} = SwarmControl.Projects.version()
    assert is_binary(crate) and String.length(crate) > 0
  end

  test "rejects invalid ports" do
    for bad <- [0, 70_000, -1, "abc", nil] do
      assert Boot.validate(port: bad, token: "t", version_payload: @valid_version) ==
               {:error, {:invalid_port, bad}}
    end
  end

  test "accepts valid ports and tokens" do
    assert Boot.validate(port: 1, token: "t", version_payload: @valid_version) == :ok
    assert Boot.validate(port: 65_535, token: "t", version_payload: @valid_version) == :ok
    assert Boot.validate(port: 4041, token: "t", version_payload: %{"api" => "swarm.nif.v1", "crate" => "9.9.9"}) == :ok
  end

  test "rejects version mismatches and malformed handshakes" do
    bad_payloads = [
      nil,
      %{},
      %{"api" => "v0", "crate" => "1"},
      %{"api" => "swarm.nif.v1"},
      %{"api" => "swarm.nif.v1", "crate" => ""},
      %{"api" => "swarm.nif.v1", "crate" => "   "},
      %{"crate" => "1.0.0"},
      "not a map"
    ]

    for bad <- bad_payloads do
      assert Boot.validate(port: 4041, token: "t", version_payload: bad) == {:error, :version_mismatch}
    end

    assert_raise RuntimeError, ~r/version_mismatch/, fn ->
      Boot.validate!(port: 4041, token: "t", version_payload: %{"api" => "other", "crate" => "1"})
    end
  end

  test "decode_version/1 returns the typed handshake schema" do
    assert Boot.decode_version(@valid_version) == {:ok, %{api: "swarm.nif.v1", crate: "0.1.0"}}
    assert Boot.decode_version(%{api: "swarm.nif.v1", crate: "9.9.9"}) == {:ok, %{api: "swarm.nif.v1", crate: "9.9.9"}}
    # Extra keys are ignored, as validate_version/1 historically accepted a
    # fuller handshake map carrying additional fields (F-13).
    assert Boot.decode_version(%{"api" => "swarm.nif.v1", "crate" => "1", "extra" => true}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{api: "swarm.nif.v1", crate: "1", extra: true}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{"api" => "swarm.nif.v1", "crate" => "1", "extra" => 1, "other" => 2}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.validate_version(%{"api" => "swarm.nif.v1", "crate" => "1", "extra" => true}) == :ok
    assert Boot.validate(port: 4041, token: "t", version_payload: %{"api" => "swarm.nif.v1", "crate" => "1", "extra" => true}) == :ok

    for bad <- [nil, %{}, %{"api" => "v0", "crate" => "1"}, %{"api" => "swarm.nif.v1", "crate" => "  "}, %{"api" => "swarm.nif.v1", api: "swarm.nif.v1", "crate" => "1"}, %{"api" => "swarm.nif.v1", api: "evil", "crate" => "1"}, "not a map"] do
      assert Boot.decode_version(bad) == {:error, :version_mismatch}
      assert Boot.validate_version(bad) == {:error, :version_mismatch}
    end

    assert Boot.validate_version(@valid_version) == :ok

    # F-17: a falsy string-keyed value falls back to the atom-keyed one, as the
    # historical `Map.get(payload, "api") || Map.get(payload, :api)` lookup did;
    # two truthy forms of the same field stay ambiguous and fail closed (above).
    assert Boot.decode_version(%{"api" => nil, api: "swarm.nif.v1", "crate" => "1"}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{"api" => false, api: "swarm.nif.v1", "crate" => "1"}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{"api" => "swarm.nif.v1", "crate" => nil, crate: "1"}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{"api" => "swarm.nif.v1", "crate" => false, crate: "1"}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{"api" => nil, api: "swarm.nif.v1", "crate" => nil, crate: "1"}) == {:ok, %{api: "swarm.nif.v1", crate: "1"}}
    assert Boot.decode_version(%{"api" => nil, api: nil, "crate" => "1"}) == {:error, :version_mismatch}
  end

  test "token requirement fails closed when enabled and token is empty" do
    assert Boot.validate(require_token: true, token: "", version_payload: @valid_version) ==
             {:error, :token_required}

    assert Boot.validate(require_token: true, token: "   ", version_payload: @valid_version) ==
             {:error, :token_required}

    assert Boot.validate(require_token: true, token: "secret", version_payload: @valid_version) == :ok
    assert Boot.validate(require_token: false, token: "", version_payload: @valid_version) == :ok
  end

  test "application env version payload override is honoured" do
    Application.put_env(:swarm_control, :native_version_payload, %{"api" => "nope", "crate" => "1"})

    try do
      assert Boot.validate(port: 4041, token: "t") == {:error, :version_mismatch}
    after
      Application.delete_env(:swarm_control, :native_version_payload)
    end
  end
end
