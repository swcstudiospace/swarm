defmodule SwarmControl.DegradationTest do
  use ExUnit.Case, async: false

  import Phoenix.ConnTest

  alias SwarmControl.Boot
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

  defp unique(prefix), do: "#{prefix}_#{System.unique_integer([:positive])}"

  test "unauthenticated requests to mutating routes are refused" do
    create = post_json(build_conn(), "/api/projects", %{"name" => unique("denied")})
    assert json_response(create, 401) == %{"error" => "unauthorized"}

    pause = post(build_conn(), "/api/projects/#{unique("denied")}/pause")
    assert json_response(pause, 401) == %{"error" => "unauthorized"}

    version = get(build_conn(), "/api/version")
    assert json_response(version, 401) == %{"error" => "unauthorized"}
  end

  test "unknown projects report 404 on status, lifecycle and workpool routes" do
    name = unique("ghost")

    assert json_response(get(authed_conn(), "/api/projects/#{name}/status"), 404) ==
             %{"error" => "unknown project"}

    assert json_response(signed_post(authed_conn(), "/api/projects/#{name}/pause", "pause", name), 404) ==
             %{"error" => "unknown project"}

    assert json_response(get(authed_conn(), "/api/projects/#{name}/workpool"), 404) ==
             %{"error" => "E-NOTFOUND: unknown project"}
  end

  test "invalid lifecycle transitions are refused with 409 and keep state" do
    project = unique("deg")
    on_exit(fn -> ProjectSupervisor.stop_runtime(project) end)

    assert json_response(post_json(authed_conn(), "/api/projects", %{"name" => project}), 201)["state"] ==
             "running"

    assert json_response(signed_post(authed_conn(), "/api/projects/#{project}/stop", "stop", project), 200)["state"] ==
             "stopped"

    paused = signed_post(authed_conn(), "/api/projects/#{project}/pause", "pause", project)
    assert json_response(paused, 409) == %{"error" => "invalid transition"}

    status = json_response(get(authed_conn(), "/api/projects/#{project}/status"), 200)
    assert status["state"] == "stopped"
  end

  test "unknown message tickets on an open thread report 404" do
    project = unique("tickets")
    on_exit(fn ->
      ProjectSupervisor.stop_runtime(project)
      Projects.remove_project(project)
    end)

    opened =
      post_json(authed_conn(), "/api/projects/#{project}/threads", %{
        "id" => "t1",
        "subagent_type" => "a01-orchestrator"
      })

    assert json_response(opened, 201) == %{"id" => "t1"}

    missing =
      get(authed_conn(), "/api/projects/#{project}/threads/t1/messages/m-never/result")

    assert json_response(missing, 404) == %{"error" => "unknown ticket"}
  end

  test "boot validation fails closed on bad config and version mismatch" do
    assert Boot.validate(port: 0, token: "t", version_payload: %{"api" => "swarm.nif.v1", "crate" => "1"}) ==
             {:error, {:invalid_port, 0}}

    assert Boot.validate(port: 4041, token: "t", version_payload: %{"api" => "other", "crate" => "1"}) ==
             {:error, :version_mismatch}

    assert Boot.validate(port: 4041, token: "", require_token: true, version_payload: %{"api" => "swarm.nif.v1", "crate" => "1"}) ==
             {:error, :token_required}

    assert_raise RuntimeError, ~r/token_required/, fn ->
      Boot.validate!(port: 4041, token: "", require_token: true, version_payload: %{"api" => "swarm.nif.v1", "crate" => "1"})
    end
  end
end
