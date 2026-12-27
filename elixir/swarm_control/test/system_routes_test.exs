defmodule SwarmControl.SystemRoutesTest do
  use ExUnit.Case, async: false

  import Phoenix.ConnTest

  alias SwarmControl.ProjectSupervisor
  alias SwarmControl.Projects

  @endpoint SwarmControl.Endpoint
  @auth "Bearer test-token"

  defp authed_conn do
    build_conn()
    |> Plug.Conn.put_req_header("authorization", @auth)
  end

  defp post_json(conn, path, body) do
    conn
    |> Plug.Conn.put_req_header("content-type", "application/json")
    |> post(path, Jason.encode!(body))
  end

  defp unique(prefix), do: "#{prefix}_#{System.unique_integer([:positive])}"

  test "GET /api/version requires auth and returns the handshake payload" do
    unauthorized = get(build_conn(), "/api/version")
    assert json_response(unauthorized, 401) == %{"error" => "unauthorized"}

    conn = get(authed_conn(), "/api/version")
    body = json_response(conn, 200)
    assert body["api"] == "swarm.nif.v1"
    assert is_binary(body["crate"]) and String.length(body["crate"]) > 0
  end

  test "GET /api/projects/:project/workpool combines runtime state and native breaker summary" do
    project = unique("wp")
    on_exit(fn ->
      ProjectSupervisor.stop_runtime(project)
      Projects.remove_project(project)
    end)

    created = post_json(authed_conn(), "/api/projects", %{"name" => project})
    assert json_response(created, 201)["state"] == "running"

    opened =
      post_json(authed_conn(), "/api/projects/#{project}/threads", %{
        "id" => "t1",
        "subagent_type" => "a01-orchestrator"
      })

    assert json_response(opened, 201) == %{"id" => "t1"}

    conn = get(authed_conn(), "/api/projects/#{project}/workpool")
    body = json_response(conn, 200)
    assert body["name"] == project
    assert body["runtime_state"] == "running"
    assert is_integer(body["transitions"])
    breaker = body["breaker"]
    assert is_map(breaker)
    assert breaker["name"] == project
    assert breaker["state"] == "closed"
    assert is_integer(breaker["live_tickets"])

    unknown = get(authed_conn(), "/api/projects/#{unique("missing")}/workpool")
    assert json_response(unknown, 404) == %{"error" => "E-NOTFOUND: unknown project"}
  end

  test "GET /api/hitl/queue reports open blocking items from the configured ledger" do
    path = Path.join(System.tmp_dir!(), "hitl_#{System.unique_integer([:positive])}.json")

    payload = %{
      "version" => 1,
      "items" => [
        %{
          "id" => "HITL-01",
          "phase" => "PH-7",
          "header" => "NIF panic safety",
          "question" => "Is abort reachable?",
          "default" => "force unwind",
          "blocking" => true,
          "status" => "OPEN"
        },
        %{
          "id" => "HITL-03",
          "phase" => "PH-8",
          "header" => "Bridge",
          "question" => "Direction?",
          "default" => "python imports rust",
          "blocking" => true,
          "status" => "ANSWERED"
        },
        %{
          "id" => "HITL-10",
          "phase" => "PH-7",
          "header" => "Limits",
          "question" => "Caps?",
          "default" => "proposed",
          "blocking" => false,
          "status" => "OPEN"
        }
      ],
      "phase_blockers" => %{"PH-7" => ["HITL-01"]}
    }

    File.write!(path, Jason.encode!(payload))
    Application.put_env(:swarm_control, :hitl_ledger_path, path)

    try do
      conn = get(authed_conn(), "/api/hitl/queue")
      body = json_response(conn, 200)
      assert body["configured"] == true
      assert body["open_blocking"] == 1

      assert body["items"] == [
               %{
                 "id" => "HITL-01",
                 "phase" => "PH-7",
                 "header" => "NIF panic safety",
                 "question" => "Is abort reachable?",
                 "default" => "force unwind",
                 "blocking_ids" => ["HITL-01"]
               }
             ]

      Application.put_env(:swarm_control, :hitl_ledger_path, Path.join(System.tmp_dir!(), "absent_hitl_#{System.unique_integer([:positive])}.json"))
      missing = json_response(get(authed_conn(), "/api/hitl/queue"), 200)
      assert missing == %{"configured" => false, "open_blocking" => 0, "items" => []}

      bad_path = Path.join(System.tmp_dir!(), "bad_hitl_#{System.unique_integer([:positive])}.json")
      File.write!(bad_path, "{not json")
      Application.put_env(:swarm_control, :hitl_ledger_path, bad_path)
      bad = get(authed_conn(), "/api/hitl/queue")
      assert bad.status == 503
      assert json_response(bad, 503)["error"] =~ "E-CONTRACT"
    after
      Application.put_env(:swarm_control, :hitl_ledger_path, nil)
      File.rm(path)
    end
  end

  # HMAC under the approver's own key over the canonical {answer, approver, item_id} entry.
  defp hitl_body(approver, key, answer \\ "yes", issued_at \\ DateTime.to_iso8601(DateTime.utc_now())) do
    canonical = ~s({"answer":"#{answer}","approver":"#{approver}","issued_at":"#{issued_at}","item_id":"HITL-01"})
    proof = :crypto.mac(:hmac, :sha256, key, canonical) |> Base.encode16(case: :lower)
    %{"answer" => answer, "approver" => approver, "issued_at" => issued_at, "approver_proof" => proof}
  end

  test "POST /api/hitl/queue/:item_id/answer records through the ledger client" do
    stamp = System.unique_integer([:positive])
    path = Path.join(System.tmp_dir!(), "hitl_answer_#{stamp}.json")
    store = Path.join(System.tmp_dir!(), "hitl_answer_#{stamp}.jsonl")

    payload = %{
      "version" => 1,
      "items" => [
        %{
          "id" => "HITL-01",
          "phase" => "PH-7",
          "header" => "Gate",
          "question" => "Proceed?",
          "default" => "yes",
          "blocking" => true,
          "status" => "OPEN"
        }
      ],
      "phase_blockers" => %{"PH-7" => ["HITL-01"]}
    }

    File.write!(path, Jason.encode!(payload))
    # __DIR__ is elixir/swarm_control/test; the swarm (python) root is three up.
    Application.put_env(:swarm_control, :hitl_ledger_path, path)
    Application.put_env(:swarm_control, :hitl_ledger_store_path, store)
    Application.put_env(:swarm_control, :swarm_root, Path.expand("../../..", __DIR__))
    System.put_env("SWARM_HITL_LEDGER_KEY", "elixir-hitl-test-key-7c3e9a1f")
    System.put_env("SWARM_HITL_APPROVERS", "alice")
    previous_keys = Application.get_env(:swarm_control, :control_mutation_approver_keys)

    Application.put_env(:swarm_control, :control_mutation_approver_keys, %{
      "alice" => "alice-approver-key-0123456789",
      "mallory" => "mallory-approver-key-0123456789"
    })

    try do
      url = "/api/hitl/queue/HITL-01/answer"

      # An allowlisted name alone, or a proof made with another key or for another answer, records nothing.
      for body <- [
            %{"answer" => "yes", "approver" => "alice"},
            hitl_body("alice", "mallory-approver-key-0123456789"),
            %{hitl_body("alice", "alice-approver-key-0123456789", "no") | "answer" => "yes"},
            hitl_body("alice", "alice-approver-key-0123456789", "yes", "2020-01-01T00:00:00Z")
          ] do
        assert json_response(post_json(authed_conn(), url, body), 403)["error"] =~ "E-POLICY"
      end

      refute File.exists?(store)

      signed = hitl_body("alice", "alice-approver-key-0123456789")
      answered = post_json(authed_conn(), url, signed)

      body = json_response(answered, 200)
      assert body["item_id"] == "HITL-01"
      assert body["idempotency_key"] == "queue-answer:HITL-01"
      assert body["already_recorded"] == false
      assert is_integer(body["seq"])

      queue = json_response(get(authed_conn(), "/api/hitl/queue"), 200)
      assert queue["open_blocking"] == 0

      # A captured proof is single-use: replaying it is refused even inside the freshness window.
      assert json_response(post_json(authed_conn(), url, signed), 403)["error"] =~ "already used"

      duplicate =
        post_json(authed_conn(), "/api/hitl/queue/HITL-01/answer", hitl_body("alice", "alice-approver-key-0123456789"))

      dup = json_response(duplicate, 200)
      assert dup["already_recorded"] == true
      assert dup["seq"] == body["seq"]

      refused =
        post_json(authed_conn(), "/api/hitl/queue/HITL-01/answer", hitl_body("mallory", "mallory-approver-key-0123456789"))

      assert json_response(refused, 403)["error"] =~ "E-POLICY"
      assert File.read!(store <> ".refusals.jsonl") =~ "mallory"
    after
      Application.put_env(:swarm_control, :hitl_ledger_path, nil)
      Application.put_env(:swarm_control, :hitl_ledger_store_path, nil)
      Application.put_env(:swarm_control, :swarm_root, nil)
      System.delete_env("SWARM_HITL_LEDGER_KEY")
      System.delete_env("SWARM_HITL_APPROVERS")
      Application.put_env(:swarm_control, :control_mutation_approver_keys, previous_keys)
      File.rm(path)
      File.rm(store)
      File.rm(store <> ".head")
      File.rm(store <> ".genesis")
      File.rm(store <> ".refusals.jsonl")
    end
  end
end
