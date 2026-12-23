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

  # U17: golden-vector consumer over the single canonical file
  # tests/fixtures/swarm_contract_vectors.json (repo root = ../../.. from this test dir).
  defp contract_vectors do
    Path.expand(Path.join(__DIR__, "../../../tests/fixtures/swarm_contract_vectors.json"))
    |> File.read!()
    |> Jason.decode!()
  end

  test "golden version_payload vectors match Boot.decode_version/1" do
    vectors = contract_vectors()
    assert vectors["schema"] == "swarm.contract_vectors.v1"

    for vc <- vectors["version_payload"]["cases"] do
      input = vc["input"]

      case vc["elixir"]["result"] do
        "ok" ->
          assert Boot.decode_version(input) ==
                   {:ok, %{api: input["api"], crate: input["crate"]}},
                 "#{vc["id"]}: #{inspect(input)}"

          if vc["expect"]["result"] == "ok" do
            assert input["api"] == vc["expect"]["api"], vc["id"]
            assert input["crate"] == vc["expect"]["crate"], vc["id"]
            assert input["api"] == Boot.api_version(), vc["id"]
          end

        "error" ->
          assert Boot.decode_version(input) == {:error, :version_mismatch},
                 "#{vc["id"]}: #{inspect(input)}"
      end
    end
  end

  test "golden typed error wires round-trip by CODE prefix" do
    vectors = contract_vectors()
    known = ["E-INTERNAL", "E-INPUT", "E-POLICY", "E-NOTFOUND"]

    for vc <- vectors["typed_errors"] do
      wire = vc["wire"]

      if vc["code"] do
        assert String.starts_with?(wire, vc["code"] <> ": "), vc["id"]
        assert String.slice(wire, String.length(vc["code"]) + 2, String.length(vc["message"])) ==
                 vc["message"],
               vc["id"]
        assert vc["code"] <> ": " <> vc["message"] == wire, vc["id"]
      else
        assert vc["message"] == wire, vc["id"]
        for code <- known do
          refute String.starts_with?(wire, code <> ": "), vc["id"]
        end
      end
    end
  end

  test "golden orch_status shapes carry the U22 required fields" do
    vectors = contract_vectors()
    section = vectors["orch_status_invoke"]

    request_required =
      ~w(mode agent script correlation db_path swarm_dir events tasks verdicts history)

    for vc <- section["requests_valid"] do
      for key <- request_required do
        assert Map.has_key?(vc["input"], key), "#{vc["id"]}: missing #{key}"
      end

      assert vc["input"]["mode"] == vc["expect"]["mode"], vc["id"]
      assert vc["input"]["agent"] == vc["expect"]["agent"], vc["id"]
      assert vc["input"]["events"] == vc["expect"]["events"], vc["id"]
    end

    for vc <- section["reply_wire_valid"] do
      assert Enum.sort(Map.keys(vc["input"])) == ["exit_code", "stdout"], vc["id"]
    end

    for vc <- section["errors"] do
      assert Enum.sort(Map.keys(vc["input"])) == ["code", "details", "handling", "message"], vc["id"]
      assert String.starts_with?(vc["input"]["message"], vc["input"]["code"] <> ": "), vc["id"]
    end
  end
end
