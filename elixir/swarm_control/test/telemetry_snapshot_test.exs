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

  test "project-scoped caller is denied the global aggregates" do
    System.put_env("GSD_NIF_CALLER_PROJECTS", "only_my_project")
    attach_telemetry()

    assert {:error, "E-POLICY: " <> _reason} = Projects.telemetry_snapshot()
    refute_received {:telemetry, @event, _, _}
  end

  test "wildcard caller gets numeric-only measurements with buckets in metadata" do
    System.put_env("GSD_NIF_CALLER_PROJECTS", "*")
    attach_telemetry()

    assert {:ok, samples} = Projects.telemetry_snapshot()
    assert is_list(samples)

    assert_receive {:telemetry, @event, measurements, metadata}
    assert Enum.all?(measurements, fn {_key, value} -> is_number(value) end)
    refute Map.has_key?(measurements, :buckets)
    assert is_list(metadata.buckets)
    assert is_binary(metadata.operation)
    assert is_binary(metadata.scheduler)
  end
end
