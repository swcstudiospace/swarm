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

    assert json_response(post(authed_conn(), "/api/projects/#{name}/pause"), 404) ==
             %{"error" => "unknown project"}

    assert json_response(get(authed_conn(), "/api/projects/#{name}/workpool"), 404) ==
             %{"error" => "E-NOTFOUND: unknown project"}
  end

  test "invalid lifecycle transitions are refused with 409 and keep state" do
    project = unique("deg")
    on_exit(fn -> ProjectSupervisor.stop_runtime(project) end)

    assert json_response(post_json(authed_conn(), "/api/projects", %{"name" => project}), 201)["state"] ==
             "running"

    assert json_response(post(authed_conn(), "/api/projects/#{project}/stop"), 200)["state"] ==
             "stopped"

    paused = post(authed_conn(), "/api/projects/#{project}/pause")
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
