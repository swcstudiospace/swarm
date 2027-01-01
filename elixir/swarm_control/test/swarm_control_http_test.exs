defmodule SwarmControl.HttpTest do
  use ExUnit.Case, async: false

  import Phoenix.ConnTest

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

  defp mutation_key, do: Application.get_env(:swarm_control, :control_mutation_key)

  defp signed_body(action, project) do
    base = %{
      "action" => action,
      "target" => project,
      "approver" => "operator-1",
      "issued_at" => DateTime.utc_now() |> DateTime.to_iso8601()
    }

    key_id =
      :crypto.hash(:sha256, mutation_key())
      |> Base.encode16(case: :lower)
      |> String.slice(0, 16)

    canonical =
      "{\"action\":" <> Jason.encode!(action) <>
        ",\"approver\":" <> Jason.encode!(base["approver"]) <>
        ",\"issued_at\":" <> Jason.encode!(base["issued_at"]) <>
        ",\"key_id\":" <> Jason.encode!(key_id) <>
        ",\"target\":" <> Jason.encode!(project) <> "}"

    sig =
      :crypto.mac(:hmac, :sha256, mutation_key(), canonical)
      |> Base.encode16(case: :lower)

    approver_proof =
      :crypto.mac(:hmac, :sha256, "test-approver-key-0123456789abcdef", canonical)
      |> Base.encode16(case: :lower)

    Map.merge(base, %{"key_id" => key_id, "sig" => sig, "approver_proof" => approver_proof})
  end

  defp signed_post(conn, path, action, project),
    do: post_json(conn, path, signed_body(action, project))

  defp open_thread(project, thread_id, subagent_type \\ "a01-orchestrator") do
    post_json(
      authed_conn(),
      "/api/projects/#{project}/threads",
      %{"id" => thread_id, "subagent_type" => subagent_type}
    )
  end

  defp submit_message(project, thread_id, msg_id, session_id, payload) do
    post_json(
      authed_conn(),
      "/api/projects/#{project}/threads/#{thread_id}/messages",
      %{"msg_id" => msg_id, "session_id" => session_id, "payload" => payload}
    )
  end

  defp await_result(project, thread_id, msg_id, attempts) do
    path = "/api/projects/#{project}/threads/#{thread_id}/messages/#{msg_id}/result"
    do_await_result(path, attempts)
  end

  defp do_await_result(_path, 0), do: flunk("timed out waiting for result")

  defp do_await_result(path, remaining) do
    conn = get(authed_conn(), path)

    case conn.status do
      200 ->
        conn

      202 ->
        Process.sleep(20)
        do_await_result(path, remaining - 1)

      status ->
        flunk("unexpected result status #{status}: #{conn.resp_body}")
    end
  end

  test "GET /health answers without authentication" do
    conn = get(build_conn(), "/health")

    assert json_response(conn, 200) == %{"status" => "ok"}
  end

  test "GET /api/projects requires a bearer token" do
    unauthorized = get(build_conn(), "/api/projects")
    assert json_response(unauthorized, 401) == %{"error" => "unauthorized"}

    authorized = get(authed_conn(), "/api/projects")
    assert authorized.status == 200
    assert is_list(json_response(authorized, 200)["projects"])
  end

  test "thread lifecycle: open, submit, poll, delete" do
    project = "e2e_project"
    thread_id = "t1"

    assert json_response(open_thread(project, thread_id), 201) == %{"id" => thread_id}

    submit_conn = submit_message(project, thread_id, "m1", "s1", "hello-e2e")

    assert %{"msg_id" => "m1", "thread_id" => "t1", "outcome" => "Enqueued"} =
             json_response(submit_conn, 202)

    result_conn = await_result(project, thread_id, "m1", 100)
    assert json_response(result_conn, 200) == %{"payload" => "hello-e2e"}

    delete_conn = delete(authed_conn(), "/api/projects/#{project}/threads/#{thread_id}")
    assert json_response(delete_conn, 200) == %{"deleted" => true}
  end

  test "projects are isolated from one another" do
    alpha = "isolation_alpha"
    beta = "isolation_beta"

    assert json_response(open_thread(alpha, "t1"), 201) == %{"id" => "t1"}
    assert json_response(open_thread(beta, "t1"), 201) == %{"id" => "t1"}

    assert %{"outcome" => "Enqueued"} =
             json_response(
               submit_message(alpha, "t1", "m1", "s1", "alpha-payload"),
               202
             )

    assert %{"outcome" => "Enqueued"} =
             json_response(
               submit_message(beta, "t1", "m1", "s1", "beta-payload"),
               202
             )

    alpha_conn = await_result(alpha, "t1", "m1", 100)
    beta_conn = await_result(beta, "t1", "m1", 100)

    assert json_response(alpha_conn, 200) == %{"payload" => "alpha-payload"}
    assert json_response(beta_conn, 200) == %{"payload" => "beta-payload"}

    listed = json_response(get(authed_conn(), "/api/projects"), 200)
    projects = listed["projects"]
    assert is_list(projects)
    encoded = Jason.encode!(projects)
    assert encoded =~ alpha
    assert encoded =~ beta
  end

  test "an approver proof over a truncated or non-string entry is refused" do
    key = "test-approver-key-0123456789abcdef"
    proof = :crypto.mac(:hmac, :sha256, key, ~s({"approver":"operator-1"})) |> Base.encode16(case: :lower)
    check = &SwarmControl.ControlMutation.approver_proof?("operator-1", proof, &1, &2)

    assert check.(%{"approver" => "operator-1"}, ["approver"])
    refute check.(%{"approver" => "operator-1"}, ["approver", "issued_at"])
    refute check.(%{"approver" => 1}, ["approver"])
  end

  test "circuit status reports closed and reset succeeds" do
    project = "circuit_project"

    assert json_response(open_thread(project, "t1"), 201) == %{"id" => "t1"}

    status_conn = get(authed_conn(), "/api/projects/#{project}/circuit")
    snapshot = json_response(status_conn, 200)
    assert is_map(snapshot)
    assert snapshot["state"] == "closed"

    reset_conn =
      signed_post(authed_conn(), "/api/projects/#{project}/circuit/reset", "circuit-reset", project)
    assert json_response(reset_conn, 200) == %{"reset" => true}
  end

  test "invalid request is 400 and unknown ticket is 404" do
    invalid_conn =
      post_json(
        authed_conn(),
        "/api/projects/invalid_project/threads",
        %{"subagent_type" => "a01-orchestrator"}
      )

    assert json_response(invalid_conn, 400) == %{"error" => "missing id"}

    project = "unknown_ticket_project"
    assert json_response(open_thread(project, "t1"), 201) == %{"id" => "t1"}

    unknown_conn =
      get(authed_conn(), "/api/projects/#{project}/threads/t1/messages/missing/result")

    assert json_response(unknown_conn, 404) == %{"error" => "unknown ticket"}
  end

  test "wire error helpers map codes and retry-after" do
    assert Projects.status_for("E-INPUT: bad") == 400
    assert Projects.status_for("E-NOTFOUND: gone") == 404
    assert Projects.status_for("E-CONFLICT: exists") == 409
    assert Projects.status_for("E-CAPACITY: full") == 429
    assert Projects.status_for("E-CIRCUIT: open") == 503
    assert Projects.status_for("E-POLICY: denied") == 403
    assert Projects.status_for("E-INTERNAL: weird") == 400

    assert Projects.retry_after_ms("E-CIRCUIT: open; retry after 1500 ms") == 1500
    assert Projects.retry_after_ms("E-CIRCUIT: open; retry after 250ms") == 250
    assert Projects.retry_after_ms("E-CIRCUIT: open") == 0
    assert Projects.retry_after_ms("E-INPUT: retry after 99 ms") == 0
  end

  test "consumed signature remains replayed after seen-store restart" do
    sig = Base.encode16(:crypto.strong_rand_bytes(32), case: :lower)
    expires_at = System.os_time(:microsecond) + 300_000_000
    assert :ok == SwarmControl.ControlMutationSeen.consume(sig, expires_at)

    # Supervisor.restart_child/2 refuses a running child
    # ({:error, :running}); terminate first, then restart it so the
    # new Agent re-derives its seen map from the persisted file.
    case Supervisor.terminate_child(SwarmControl.Supervisor, SwarmControl.ControlMutationSeen) do
      :ok -> :ok
      other -> flunk("seen-store terminate failed: #{inspect(other)}")
    end

    case Supervisor.restart_child(SwarmControl.Supervisor, SwarmControl.ControlMutationSeen) do
      {:ok, _pid} -> :ok
      {:ok, _pid, _info} -> :ok
      other -> flunk("seen-store restart failed: #{inspect(other)}")
    end

    assert {:error, "replayed"} == SwarmControl.ControlMutationSeen.consume(sig, expires_at)
  end

  test "plug-consumed signature is not released on controller 404 (F-70)" do
    body = signed_body("pause", "replay_404_project")
    first = post_json(authed_conn(), "/api/projects/replay_404_project/pause", body)
    assert json_response(first, 404) == %{"error" => "unknown project"}
    second = post_json(authed_conn(), "/api/projects/replay_404_project/pause", body)
    assert json_response(second, 403) == %{"error" => "control mutation refused: replayed"}
  end

  test "circuit reset accepts Jason-canonical approver with html-special and unicode" do
    project = "circuit_unicode_project"
    assert json_response(open_thread(project, "t1"), 201) == %{"id" => "t1"}

    approver = "op<1>&é"

    base = %{
      "action" => "circuit-reset",
      "target" => project,
      "approver" => approver,
      "issued_at" => DateTime.utc_now() |> DateTime.to_iso8601()
    }

    key_id =
      :crypto.hash(:sha256, mutation_key())
      |> Base.encode16(case: :lower)
      |> String.slice(0, 16)

    canonical =
      "{\"action\":" <> Jason.encode!(base["action"]) <>
        ",\"approver\":" <> Jason.encode!(approver) <>
        ",\"issued_at\":" <> Jason.encode!(base["issued_at"]) <>
        ",\"key_id\":" <> Jason.encode!(key_id) <>
        ",\"target\":" <> Jason.encode!(project) <> "}"

    sig =
      :crypto.mac(:hmac, :sha256, mutation_key(), canonical)
      |> Base.encode16(case: :lower)

    approver_proof =
      :crypto.mac(:hmac, :sha256, "test-approver-key-0123456789abcdef", canonical)
      |> Base.encode16(case: :lower)

    body = Map.merge(base, %{"key_id" => key_id, "sig" => sig, "approver_proof" => approver_proof})
    conn = post_json(authed_conn(), "/api/projects/#{project}/circuit/reset", body)
    assert json_response(conn, 200) == %{"reset" => true}
  end

  test "circuit reset canonicalises only White_Space trim and Jason unicode escapes" do
    project = "circuit_edge_project"
    assert json_response(open_thread(project, "t1"), 201) == %{"id" => "t1"}

    # U+001C/U+001F are not White_Space (preserved by String.trim);
    # U+0008/U+000C canonicalise as \u0008/\u000c, never \b/\f.
    approver = "\x1Cop\b\f\x1F"

    base = %{
      "action" => "circuit-reset",
      "target" => project,
      "approver" => approver,
      "issued_at" => DateTime.utc_now() |> DateTime.to_iso8601()
    }

    key_id =
      :crypto.hash(:sha256, mutation_key())
      |> Base.encode16(case: :lower)
      |> String.slice(0, 16)

    approver_json = "\"" <> "\\u001c" <> "op" <> "\\u0008" <> "\\u000c" <> "\\u001f" <> "\""

    canonical =
      "{\"action\":" <> Jason.encode!(base["action"]) <>
        ",\"approver\":" <> approver_json <>
        ",\"issued_at\":" <> Jason.encode!(base["issued_at"]) <>
        ",\"key_id\":" <> Jason.encode!(key_id) <>
        ",\"target\":" <> Jason.encode!(project) <> "}"

    sig =
      :crypto.mac(:hmac, :sha256, mutation_key(), canonical)
      |> Base.encode16(case: :lower)

    approver_proof =
      :crypto.mac(:hmac, :sha256, "test-approver-key-0123456789abcdef", canonical)
      |> Base.encode16(case: :lower)

    body = Map.merge(base, %{"key_id" => key_id, "sig" => sig, "approver_proof" => approver_proof})
    conn = post_json(authed_conn(), "/api/projects/#{project}/circuit/reset", body)
    assert json_response(conn, 200) == %{"reset" => true}
  end

  test "control-key holder naming an approver without its proof is refused (F-82)" do
    project = "forged_approver_project"
    body = signed_body("pause", project)
    forged = Map.put(body, "approver_proof", String.duplicate("0", 64))
    conn = post_json(authed_conn(), "/api/projects/#{project}/pause", forged)

    assert json_response(conn, 403) == %{
             "error" => "control mutation refused: bad-approver-proof"
           }

    conn =
      post_json(authed_conn(), "/api/projects/#{project}/pause", Map.delete(body, "approver_proof"))

    assert json_response(conn, 403) == %{
             "error" => "control mutation refused: missing-approver_proof"
           }
  end
end
