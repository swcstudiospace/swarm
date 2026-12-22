defmodule SwarmControl.TaskReadRoutesTest do
  @moduledoc """
  U12: Task Store read routes (`GET /api/tasks`, `GET /api/tasks/:task_id/history`).

  Auth is the existing `:api` pipeline (`SwarmControl.Auth`): unauthenticated
  requests are refused 401 before any config lookup. Unconfigured store
  path/swarm root fails closed 503 `E-DEP` (U16 posture). The configured
  cases seed a real Task Store through the host `python3` (same posture as
  the U16 answer test) and read it back through the routes.
  """

  use ExUnit.Case, async: false

  import Phoenix.ConnTest

  @endpoint SwarmControl.Endpoint
  @auth "Bearer test-token"

  defp authed_conn do
    build_conn()
    |> Plug.Conn.put_req_header("authorization", @auth)
  end

  defp swarm_root, do: Path.expand("../../..", __DIR__)

  defp seed_store(path) do
    script = """
    import sys
    from swarm.taskstore import TaskStore
    with TaskStore(sys.argv[1]) as store:
        for i in range(1, 6):
            store.create(task_id=f"T-{i}", correlation_id="c-1", capability="code.backend", title=f"T-{i}")
        store.transition("T-4", "VALIDATED")
        store.transition("T-5", "VALIDATED")
    """

    case System.cmd("python3", ["-c", script, path], cd: swarm_root(), stderr_to_stdout: true) do
      {_output, 0} -> :ok
      {output, status} -> raise "seed failed (#{status}): #{output}"
    end
  end

  defp with_env(key, value, fun) do
    previous = System.get_env(key)
    if value, do: System.put_env(key, value), else: System.delete_env(key)

    try do
      fun.()
    after
      if previous, do: System.put_env(key, previous), else: System.delete_env(key)
    end
  end

  test "task read routes refuse unauthenticated requests" do
    assert json_response(get(build_conn(), "/api/tasks"), 401) == %{"error" => "unauthorized"}

    assert json_response(get(build_conn(), "/api/tasks/T-1/history"), 401) == %{
             "error" => "unauthorized"
           }
  end

  test "unconfigured task store fails closed with 503 E-DEP" do
    Application.put_env(:swarm_control, :task_store_path, nil)
    Application.put_env(:swarm_control, :swarm_root, nil)

    try do
      with_env("SWARM_TASK_STORE_PATH", nil, fn ->
        with_env("SWARM_ROOT", nil, fn ->
          listed = get(authed_conn(), "/api/tasks")
          assert listed.status == 503
          assert json_response(listed, 503)["error"] =~ "E-DEP"

          history = get(authed_conn(), "/api/tasks/T-1/history")
          assert history.status == 503
          assert json_response(history, 503)["error"] =~ "E-DEP"
        end)
      end)
    after
      Application.put_env(:swarm_control, :task_store_path, nil)
      Application.put_env(:swarm_control, :swarm_root, nil)
    end
  end

  test "configured routes paginate, filter and return history; bad params are typed E-INPUT" do
    path =
      Path.join(System.tmp_dir!(), "task_read_#{System.unique_integer([:positive])}.db")

    seed_store(path)
    Application.put_env(:swarm_control, :task_store_path, path)
    Application.put_env(:swarm_control, :swarm_root, swarm_root())

    try do
      page = json_response(get(authed_conn(), "/api/tasks?limit=2&offset=4"), 200)
      assert page["total"] == 5
      assert page["limit"] == 2
      assert page["offset"] == 4
      assert Enum.map(page["tasks"], & &1["task_id"]) == ["T-5"]

      filtered = json_response(get(authed_conn(), "/api/tasks?state=VALIDATED"), 200)
      assert filtered["total"] == 2
      assert Enum.map(filtered["tasks"], & &1["task_id"]) == ["T-4", "T-5"]

      history = json_response(get(authed_conn(), "/api/tasks/T-4/history"), 200)
      assert history["task_id"] == "T-4"
      assert List.last(history["history"])["to_state"] == "VALIDATED"

      bad = get(authed_conn(), "/api/tasks?limit=0")
      assert bad.status == 400
      assert json_response(bad, 400)["error"] =~ "E-INPUT"

      bad_negative = get(authed_conn(), "/api/tasks?limit=-5&offset=-1")
      assert bad_negative.status == 400
      assert json_response(bad_negative, 400)["error"] =~ "E-INPUT"

      missing = get(authed_conn(), "/api/tasks/T-nope/history")
      assert missing.status == 400
      assert json_response(missing, 400)["error"] =~ "E-INPUT"

      dash = get(authed_conn(), "/api/tasks/--store/history")
      assert dash.status == 400
      assert json_response(dash, 400)["error"] =~ "E-INPUT"
    after
      Application.put_env(:swarm_control, :task_store_path, nil)
      Application.put_env(:swarm_control, :swarm_root, nil)
      File.rm(path)
    end
  end
end
