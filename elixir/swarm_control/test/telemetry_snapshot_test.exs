defmodule SwarmControl.TelemetrySnapshotTest do
  use ExUnit.Case, async: false

  alias SwarmControl.Projects

  @event [:swarm_control, :nif, :telemetry_snapshot]

  def handle_event(event, measurements, metadata, %{test_pid: pid}) do
    send(pid, {:telemetry, event, measurements, metadata})
  end

  setup do
    previous = System.get_env("GSD_NIF_CALLER_PROJECTS")

    on_exit(fn ->
      if previous, do: System.put_env("GSD_NIF_CALLER_PROJECTS", previous), else: System.delete_env("GSD_NIF_CALLER_PROJECTS")
    end)

    :ok
  end

  defp attach_telemetry do
    handler_id = "telemetry-snapshot-test-#{System.unique_integer([:positive])}"

    :telemetry.attach(handler_id, @event, &__MODULE__.handle_event/4, %{test_pid: self()})
    on_exit(fn -> :telemetry.detach(handler_id) end)
    :ok
  end

  # The NIF reads GSD_NIF_CALLER_PROJECTS from the C process
  # environment at call time; Erlang's System.put_env only updates the
  # emulator's own env table (os:getenv), which std::env::var never
  # sees. The scoped-denial proof therefore runs in a fresh BEAM whose
  # process env carries the scoped identity from startup.
  test "project-scoped caller is denied the global aggregates" do
    script =
      "Application.ensure_all_started(:swarm_control) |> IO.inspect(label: \"boot\"); " <>
        "SwarmControl.Projects.telemetry_snapshot() |> IO.inspect(label: \"TELEMETRY_RESULT\")"

    {out, 0} =
      System.cmd("mix", ["run", "--no-start", "-e", script],
        cd: Path.expand("..", __DIR__),
        env: [{"GSD_NIF_CALLER_PROJECTS", "only_my_project"}, {"MIX_ENV", "test"}],
        stderr_to_stdout: true
      )

    assert out =~ "TELEMETRY_RESULT:"
    assert out =~ "global telemetry snapshot requires wildcard caller identity"
  end

  test "wildcard caller gets numeric-only measurements with buckets in metadata" do
    System.put_env("GSD_NIF_CALLER_PROJECTS", "*")
    attach_telemetry()

    assert {:ok, samples} = Projects.telemetry_snapshot()
    # F-14: the full bounded set (36 series) with the native JSON keys, each
    # sample carrying a 10-bucket list — an empty/unexpected list fails here.
    assert length(samples) == 36

    for sample <- samples do
      assert is_map(sample)
      assert Map.keys(sample) |> Enum.sort() == ["buckets", "count", "dropped", "max_ns", "operation", "scheduler", "sum_ns"]
      # F-22: labels are closed allowlists, never free-form native strings.
      assert sample["operation"] in ~w(start version list_projects project_summary open_thread submit poll cancel_thread delete_thread circuit_status circuit_reset remove_project)
      assert sample["scheduler"] in ~w(normal dirty_cpu dirty_io)
      assert is_integer(sample["count"]) and is_integer(sample["dropped"]) and sample["dropped"] >= 0 and is_integer(sample["sum_ns"]) and is_integer(sample["max_ns"])
      assert is_list(sample["buckets"]) and length(sample["buckets"]) == 10
      assert Enum.all?(sample["buckets"], &(is_integer(&1) and &1 >= 0))
      assert sample["count"] >= 0 and sample["sum_ns"] >= 0 and sample["max_ns"] >= 0
      assert Enum.sum(sample["buckets"]) == sample["count"]
    end

    assert Enum.any?(samples, &(&1["operation"] == "version" and &1["scheduler"] == "normal")),
           "version/normal series must be present"

    assert_receive {:telemetry, @event, measurements, metadata}
    assert Enum.all?(measurements, fn {_key, value} -> is_number(value) end)
    refute Map.has_key?(measurements, :buckets)
    assert is_list(metadata.buckets)
    assert length(metadata.buckets) == 10
    assert is_binary(metadata.operation)
    assert is_binary(metadata.scheduler)
    assert Map.keys(measurements) |> Enum.sort() == [:count, :dropped, :max_ns, :sum_ns]
    assert_receive {:telemetry, @event, _, _}, 0
  end
end
