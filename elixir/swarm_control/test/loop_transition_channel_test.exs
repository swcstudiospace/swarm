defmodule SwarmControl.LoopTransitionChannelTest do
  @moduledoc """
  U11: loop.transition channel replay/cursor/gap, live tail, and the
  HITL-11 polling hit counter. Mix is deferred to CI in the worker
  session; run with `mix test test/loop_transition_channel_test.exs`.
  """
  use ExUnit.Case, async: false

  import Phoenix.ChannelTest
  import Phoenix.ConnTest, except: [connect: 3]

  alias SwarmControl.LoopTransitions
  alias SwarmControl.PollingHits

  @endpoint SwarmControl.Endpoint
  @auth "Bearer test-token"
  @pubsub_topic "loop.transitions"

  defp record(seq, from, to) do
    %{
      "ts" => "2026-12-22T00:00:00Z",
      "type" => "loop.transition",
      "source" => "swarm.loop_contract",
      "correlation_id" => nil,
      "task_id" => nil,
      "payload" => %{
        "contract" => "loop-contract",
        "contract_version" => "1",
        "kind" => "transition",
        "table" => "swarm.taskstore",
        "entity" => %{"kind" => "task", "id" => "T"},
        "from" => from,
        "to" => to,
        "seq" => seq
      },
      "msg_id" => "m#{seq}"
    }
  end

  defp write_events!(seq_from_to) do
    path =
      Path.join(
        System.tmp_dir!(),
        "u11-events-#{System.unique_integer([:positive])}.jsonl"
      )

    content =
      seq_from_to
      |> Enum.map(fn {seq, from, to} -> Jason.encode!(record(seq, from, to)) end)
      |> Enum.join("\n")

    File.write!(path, content <> "\n")
    on_exit(fn -> File.rm(path) end)
    path
  end

  defp use_events_path(path) do
    Application.put_env(:swarm_control, :loop_events_path, path)
    on_exit(fn -> Application.delete_env(:swarm_control, :loop_events_path) end)
  end

  defp authed_conn do
    build_conn() |> Plug.Conn.put_req_header("authorization", @auth)
  end

  defp post_json(conn, path, body) do
    conn
    |> Plug.Conn.put_req_header("content-type", "application/json")
    |> post(path, Jason.encode!(body))
  end

  setup do
    PollingHits.reset()
    :ok
  end

  # --- pure cursor/replay semantics -------------------------------------

  test "parse_cursor accepts absent, integer and decimal-string cursors only" do
    assert {:ok, 0} = LoopTransitions.parse_cursor(nil)
    assert {:ok, 3} = LoopTransitions.parse_cursor(3)
    assert {:ok, 3} = LoopTransitions.parse_cursor("3")
    assert :error = LoopTransitions.parse_cursor(-1)
    assert :error = LoopTransitions.parse_cursor("-1")
    assert :error = LoopTransitions.parse_cursor("soon")
    assert :error = LoopTransitions.parse_cursor(1.5)
  end

  test "replay returns seq > last_seq ascending and reports rotation gaps" do
    transitions =
      LoopTransitions.parse_content(
        Jason.encode!(record(3, "VALIDATED", "PLANNED")) <>
          "\n" <>
          Jason.encode!(record(2, "CREATED", "VALIDATED")) <>
          "\n" <>
          "{\"type\":\"phase.init\"}\n" <>
          "torn-line\n"
      )

    assert Enum.map(transitions, & &1.seq) == [2, 3]

    assert {[2, 3], nil} =
             LoopTransitions.replay(transitions, 0)
             |> then(fn {replayed, gap} -> {Enum.map(replayed, & &1.seq), gap} end)

    assert {[3], nil} =
             LoopTransitions.replay(transitions, 2)
             |> then(fn {replayed, gap} -> {Enum.map(replayed, & &1.seq), gap} end)

    {_replayed, gap} = LoopTransitions.replay(transitions, 1)
    assert gap == nil

    gapped = LoopTransitions.parse_content(Jason.encode!(record(5, "A", "B")) <> "\n")
    {replayed, gap} = LoopTransitions.replay(gapped, 2)
    assert Enum.map(replayed, & &1.seq) == [5]
    assert gap == %{"from_last_seq" => 2, "first_retained_seq" => 5}
  end

  # --- channel join / reconnect cursor -----------------------------------

  test "join replays retained events after last_seq, then streams live ones" do
    path =
      write_events!([
        {1, nil, "CREATED"},
        {2, "CREATED", "VALIDATED"},
        {3, "VALIDATED", "PLANNED"}
      ])

    use_events_path(path)

    {:ok, socket} =
      connect(SwarmControl.Channels.UserSocket, %{"token" => "test-token"}, %{})

    {:ok, _reply, _socket} = join(socket, "loop:transitions", %{"last_seq" => 1})

    assert_push("loop.transition", %{
      "seq" => 2,
      "record" => %{"payload" => %{"to" => "VALIDATED"}}
    })

    assert_push("loop.transition", %{"seq" => 3})

    # Live broadcast at/below the cursor is dropped (snapshot race dedupe);
    # the next newer live event still arrives.
    Phoenix.PubSub.broadcast(
      SwarmControl.PubSub,
      @pubsub_topic,
      {:loop_transition, %{seq: 2, record: record(2, "CREATED", "VALIDATED")}}
    )

    Phoenix.PubSub.broadcast(
      SwarmControl.PubSub,
      @pubsub_topic,
      {:loop_transition, %{seq: 4, record: record(4, "PLANNED", "CLAIMED")}}
    )

    assert_push("loop.transition", %{"seq" => 4})
  end

  test "join without a cursor replays from the start of the retained ledger" do
    path = write_events!([{1, nil, "CREATED"}])
    use_events_path(path)

    {:ok, socket} =
      connect(SwarmControl.Channels.UserSocket, %{"token" => "test-token"}, %{})

    {:ok, _reply, _socket} = join(socket, "loop:transitions", %{})
    assert_push("loop.transition", %{"seq" => 1})
  end

  test "join across a rotation gap pushes the gap notice before replaying" do
    path = write_events!([{5, "A", "B"}, {6, "B", "C"}])
    use_events_path(path)

    {:ok, socket} =
      connect(SwarmControl.Channels.UserSocket, %{"token" => "test-token"}, %{})

    {:ok, _reply, _socket} = join(socket, "loop:transitions", %{"last_seq" => 2})
    assert_push("loop.transition.gap", %{"from_last_seq" => 2, "first_retained_seq" => 5})
    assert_push("loop.transition", %{"seq" => 5})
    assert_push("loop.transition", %{"seq" => 6})
  end

  test "join rejects an invalid cursor and connect rejects a bad token" do
    path = write_events!([{1, nil, "CREATED"}])
    use_events_path(path)

    {:ok, socket} =
      connect(SwarmControl.Channels.UserSocket, %{"token" => "test-token"}, %{})

    assert {:error, _reply} = join(socket, "loop:transitions", %{"last_seq" => -1})

    refute match?(
             {:ok, _socket},
             connect(SwarmControl.Channels.UserSocket, %{"token" => "nope"}, %{})
           )

    refute match?({:ok, _socket}, connect(SwarmControl.Channels.UserSocket, %{}, %{}))
  end

  # --- tailer -------------------------------------------------------------

  test "tailer broadcasts only lines appended after it first sights the file" do
    path = write_events!([{1, nil, "CREATED"}])
    use_events_path(path)
    Phoenix.PubSub.subscribe(SwarmControl.PubSub, @pubsub_topic)

    assert :ok = SwarmControl.LoopTransitionTailer.poll_now()
    refute_receive {:loop_transition, _transition}, 100

    File.write!(path, Jason.encode!(record(2, "CREATED", "VALIDATED")) <> "\n", [:append])

    assert :ok = SwarmControl.LoopTransitionTailer.poll_now()
    assert_receive {:loop_transition, %{seq: 2, record: %{"type" => "loop.transition"}}}
  end

  # --- HITL-11 polling counter --------------------------------------------

  test "polling hits counter increments and the zero-hit snapshot shape is stable" do
    assert PollingHits.snapshot() == %{
             "endpoint" => "get_result",
             "route" => "GET /api/projects/:project/threads/:thread/messages/:msg_id/result",
             "hits" => 0,
             "deprecated" => true,
             "removal_rule" =>
               "remove only at zero hits over the deprecation window or HITL confirmation (HITL-11)"
           }

    assert PollingHits.hit() == 1
    assert PollingHits.hit() == 2
    assert PollingHits.hits() == 2
    assert PollingHits.snapshot()["hits"] == 2
  end

  test "GET /api/polling-hits serves the counter; get_result hits it and answers Deprecation" do
    before = get(authed_conn(), "/api/polling-hits")
    body = json_response(before, 200)
    assert body["endpoint"] == "get_result"
    assert body["deprecated"] == true
    assert is_integer(body["hits"])
    hits_before = body["hits"]

    project = "u11poll#{System.unique_integer([:positive])}"
    on_exit(fn ->
      SwarmControl.ProjectSupervisor.stop_runtime(project)
      SwarmControl.Projects.remove_project(project)
    end)

    created = post_json(authed_conn(), "/api/projects", %{"name" => project})
    assert json_response(created, 201)["state"] == "running"

    opened =
      post_json(authed_conn(), "/api/projects/#{project}/threads", %{
        "id" => "t1",
        "subagent_type" => "a01-orchestrator"
      })

    assert json_response(opened, 201) == %{"id" => "t1"}

    submitted =
      post_json(
        authed_conn(),
        "/api/projects/#{project}/threads/t1/messages",
        %{"msg_id" => "m1", "session_id" => "s1", "payload" => "hello"}
      )

    assert json_response(submitted, 202)

    polled = get(authed_conn(), "/api/projects/#{project}/threads/t1/messages/m1/result")
    assert Plug.Conn.get_resp_header(polled, "deprecation") == ["true"]
    assert polled.status in [200, 202, 404]

    after_conn = get(authed_conn(), "/api/polling-hits")
    assert json_response(after_conn, 200)["hits"] == hits_before + 1
  end
end
