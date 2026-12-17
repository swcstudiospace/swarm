defmodule SwarmControl.ProjectLifecycleTest do
  use ExUnit.Case, async: false

  import Phoenix.ConnTest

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

  test "POST /api/projects requires auth and validates the project name" do
    unauth = post_json(build_conn(), "/api/projects", %{"name" => "proj-auth"})
    assert json_response(unauth, 401) == %{"error" => "unauthorized"}

    created = post_json(authed_conn(), "/api/projects", %{"name" => "proj-a"})

    assert json_response(created, 201) == %{
             "name" => "proj-a",
             "state" => "running",
             "transitions" => 0
           }

    duplicate = post_json(authed_conn(), "/api/projects", %{"name" => "proj-a"})
    assert json_response(duplicate, 409) == %{"error" => "project already exists"}

    invalid = post_json(authed_conn(), "/api/projects", %{"name" => "bad name!"})
    assert json_response(invalid, 400) == %{"error" => "invalid project name"}

    missing = post_json(authed_conn(), "/api/projects", %{"other" => "x"})
    assert json_response(missing, 400) == %{"error" => "invalid project name"}
  end

  test "status, pause, resume and stop follow the lifecycle transitions" do
    assert json_response(post_json(authed_conn(), "/api/projects", %{"name" => "proj-b"}), 201)[
             "state"
           ] == "running"

    status_conn = get(authed_conn(), "/api/projects/proj-b/status")

    assert json_response(status_conn, 200) == %{
             "name" => "proj-b",
             "state" => "running",
             "transitions" => 0
           }

    unknown = get(authed_conn(), "/api/projects/proj-missing/status")
    assert json_response(unknown, 404) == %{"error" => "unknown project"}

    paused = post(authed_conn(), "/api/projects/proj-b/pause")

    assert json_response(paused, 200) == %{
             "name" => "proj-b",
             "state" => "paused",
             "transitions" => 1
           }

    paused_again = post(authed_conn(), "/api/projects/proj-b/pause")
    assert json_response(paused_again, 409) == %{"error" => "invalid transition"}

    resumed = post(authed_conn(), "/api/projects/proj-b/resume")

    assert json_response(resumed, 200) == %{
             "name" => "proj-b",
             "state" => "running",
             "transitions" => 2
           }

    resumed_again = post(authed_conn(), "/api/projects/proj-b/resume")
    assert json_response(resumed_again, 409) == %{"error" => "invalid transition"}

    stopped = post(authed_conn(), "/api/projects/proj-b/stop")

    assert json_response(stopped, 200) == %{
             "name" => "proj-b",
             "state" => "stopped",
             "transitions" => 3
           }

    pause_after_stop = post(authed_conn(), "/api/projects/proj-b/pause")
    assert json_response(pause_after_stop, 409) == %{"error" => "invalid transition"}

    after_stop = get(authed_conn(), "/api/projects/proj-b/status")
    assert json_response(after_stop, 200)["state"] == "stopped"
  end

  test "project runtimes are listed and require auth" do
    assert json_response(post_json(authed_conn(), "/api/projects", %{"name" => "proj-c"}), 201)[
             "state"
           ] == "running"

    unauthorized = get(build_conn(), "/api/project-runtimes")
    assert json_response(unauthorized, 401) == %{"error" => "unauthorized"}

    listed = json_response(get(authed_conn(), "/api/project-runtimes"), 200)
    runtimes = listed["runtimes"]
    assert is_list(runtimes)
    names = Enum.map(runtimes, & &1["name"])
    assert "proj-c" in names
    entry = Enum.find(runtimes, &(&1["name"] == "proj-c"))
    assert entry["state"] == "running"
    assert is_integer(entry["transitions"])
  end

  test "concurrent duplicate creates yield exactly one success" do
    tasks =
      for _ <- 1..6 do
        Task.async(fn -> SwarmControl.ProjectSupervisor.start_project("proj-race") end)
      end

    results = Enum.map(tasks, &Task.await/1)
    assert Enum.count(results, &match?({:ok, _}, &1)) == 1
    assert Enum.count(results, &(&1 == {:error, :already_exists})) == 5
  end

  test "delete of an unknown native project leaves the runtime untouched" do
    assert match?({:ok, _}, SwarmControl.ProjectSupervisor.start_project("proj-orphan"))
    conn = delete(authed_conn(), "/api/projects/proj-orphan")
    assert json_response(conn, 200) == %{"removed" => false}
    assert match?({:ok, _}, SwarmControl.ProjectSupervisor.status("proj-orphan"))
  end

  test "stop on an unknown project is a 404 and invalid names are rejected" do
    unknown = post(authed_conn(), "/api/projects/proj-never/stop")
    assert json_response(unknown, 404) == %{"error" => "unknown project"}

    invalid = post_json(authed_conn(), "/api/projects", %{"name" => ".."})
    assert json_response(invalid, 400) == %{"error" => "invalid project name"}
  end
end
