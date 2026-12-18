defmodule SwarmControl.NativeLifecycleTest do
  use ExUnit.Case, async: false

  import Phoenix.ConnTest

  alias SwarmControl.Boot
  alias SwarmControl.NativeLifecycle
  alias SwarmControl.Projects

  @endpoint SwarmControl.Endpoint
  @auth "Bearer test-token"
  @degraded_event [:swarm_control, :native, :degraded]
  @recovered_event [:swarm_control, :native, :recovered]
  @metric_event [:swarm_control, :native, :availability]

  def handle_event(event, measurements, metadata, %{test_pid: pid}) do
    send(pid, {:telemetry, event, measurements, metadata})
  end

  defp attach_telemetry do
    handler_id = "native-lifecycle-test-#{System.unique_integer([:positive])}"

    :telemetry.attach_many(
      handler_id,
      [@degraded_event, @recovered_event, @metric_event],
      &__MODULE__.handle_event/4,
      %{test_pid: self()}
    )

    on_exit(fn -> :telemetry.detach(handler_id) end)
    :ok
  end

  defp authed_conn do
    build_conn()
    |> Plug.Conn.put_req_header("authorization", @auth)
  end

  test "missing native dependency records explicit degraded state, event and metric" do
    attach_telemetry()

    pid =
      start_supervised!(
        {NativeLifecycle,
         name: nil,
         retry_interval_ms: 60_000,
         starter: fn -> {:error, "E-DEP: native dependency missing"} end}
      )

    status = NativeLifecycle.status(pid)

    assert status.state == :degraded
    assert status.reason == "E-DEP: native dependency missing"
    assert status.attempts == 1
    assert status.consecutive_failures == 1
    assert is_integer(status.degraded_since_ms)
    assert status.retry_interval_ms == 60_000
    assert status.events == %{degraded: 1, recovered: 0}
    refute NativeLifecycle.available?(pid)

    assert_receive {:telemetry, @degraded_event, measurements, metadata}
    assert measurements.attempts == 1
    assert measurements.consecutive_failures == 1
    assert metadata.state == :degraded
    assert metadata.reason == "E-DEP: native dependency missing"
    assert metadata.transitioned == true

    assert_receive {:telemetry, @metric_event, metric, metric_metadata}
    assert metric.degraded == 1
    assert metric.ready == 0
    assert metric.attempts == 1
    assert metric_metadata.state == :degraded
  end

  test "a crashing native probe is recorded as degraded instead of crashing the owner" do
    pid =
      start_supervised!(
        {NativeLifecycle,
         name: nil,
         retry_interval_ms: 60_000,
         starter: fn -> raise "nif not loaded" end}
      )

    status = NativeLifecycle.status(pid)

    assert status.state == :degraded
    assert status.reason =~ "nif not loaded"
    assert Process.alive?(pid)
  end

  test "recovery clears degraded state and emits a recovered event and ready metric" do
    attach_telemetry()
    flag = :atomics.new(1, [])
    :atomics.put(flag, 1, 0)

    starter = fn ->
      if :atomics.get(flag, 1) == 0 do
        {:error, "E-DEP: native dependency missing"}
      else
        {:ok, true}
      end
    end

    pid =
      start_supervised!(
        {NativeLifecycle, name: nil, retry_interval_ms: 60_000, starter: starter}
      )

    assert NativeLifecycle.status(pid).state == :degraded
    assert_receive {:telemetry, @degraded_event, _, _}
    assert_receive {:telemetry, @metric_event, %{degraded: 1}, _}

    :atomics.put(flag, 1, 1)
    assert {:ok, status} = NativeLifecycle.retry_now(pid)

    assert status.state == :ready
    assert status.reason == nil
    assert status.consecutive_failures == 0
    assert status.degraded_since_ms == nil
    assert status.attempts == 2
    assert is_integer(status.last_recovered_ms)
    assert status.events == %{degraded: 1, recovered: 1}
    assert NativeLifecycle.available?(pid)

    assert_receive {:telemetry, @recovered_event, measurements, metadata}
    assert measurements.attempts == 2
    assert is_integer(measurements.downtime_ms)
    assert metadata.state == :ready
    assert metadata.previous_state == :degraded

    assert_receive {:telemetry, @metric_event, %{ready: 1, degraded: 0}, %{state: :ready}}
  end

  test "degraded owner retries on its timer and recovers without manual intervention" do
    attach_telemetry()
    flag = :atomics.new(1, [])
    :atomics.put(flag, 1, 0)

    starter = fn ->
      if :atomics.get(flag, 1) == 0 do
        {:error, "native dependency missing"}
      else
        {:ok, true}
      end
    end

    pid =
      start_supervised!(
        {NativeLifecycle, name: nil, retry_interval_ms: 25, starter: starter}
      )

    assert_receive {:telemetry, @degraded_event, %{attempts: 1}, _}
    :atomics.put(flag, 1, 1)
    assert_receive {:telemetry, @recovered_event, %{attempts: attempts}, _}, 1_000
    assert attempts >= 2

    status = NativeLifecycle.status(pid)
    assert status.state == :ready
    assert is_integer(status.last_recovered_ms)
  end

  test "degraded lifecycle gives health and API a defined 503 E-DEP fallback" do
    pid =
      start_supervised!(
        {NativeLifecycle,
         name: nil,
         retry_interval_ms: 60_000,
         starter: fn -> {:error, "native dependency missing"} end}
      )

    Application.put_env(:swarm_control, :native_lifecycle_server, pid)

    try do
      health = get(build_conn(), "/health")
      assert health.status == 503
      health_body = json_response(health, 503)
      assert health_body["status"] == "degraded"
      assert health_body["degraded"] == true
      assert health_body["native"]["state"] == "degraded"
      assert health_body["native"]["reason"] == "native dependency missing"

      denied = get(authed_conn(), "/api/version")
      assert denied.status == 503
      api_body = json_response(denied, 503)
      assert api_body["degraded"] == true
      assert api_body["error"] =~ "E-DEP"
      assert api_body["retry_after_ms"] == 60_000
      assert Plug.Conn.get_resp_header(denied, "retry-after") == ["60"]

      assert {:error, message} = Projects.list()
      assert message =~ "E-DEP"
      assert Projects.status_for(message) == 503
    after
      Application.delete_env(:swarm_control, :native_lifecycle_server)
    end
  end

  test "status/1 fails closed to explicit degraded state when no owner is running" do
    status = NativeLifecycle.status(:missing_native_lifecycle_owner)

    assert status.state == :degraded
    assert status.reason =~ "not running"
    assert NativeLifecycle.degradation_error(status) =~ "E-DEP"
    assert NativeLifecycle.public_status(status)["degraded"] == true
  end

  test "application starts a ready supervised lifecycle owner" do
    assert Process.whereis(NativeLifecycle) != nil
    status = NativeLifecycle.status()
    assert status.state == :ready
    assert status.reason == nil
    assert NativeLifecycle.available?()
  end

  test "Boot.validate_version is reusable by lifecycle recovery" do
    assert Boot.validate_version(%{"api" => "swarm.nif.v1", "crate" => "1.0.0"}) == :ok
    assert Boot.validate_version(%{"api" => "other", "crate" => "1.0.0"}) ==
             {:error, :version_mismatch}
  end
end
