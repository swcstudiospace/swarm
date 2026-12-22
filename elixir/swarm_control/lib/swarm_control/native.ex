defmodule SwarmControl.Native do
  @moduledoc """
  Rustler NIF bindings for the multi-project Swarm control plane.

  Every function returns `{:ok, value}` or `{:error, message}`, where
  `message` is a wire-coded `E-...` string. Structured values are JSON strings
  decoded by `SwarmControl.Projects`.
  """

  use Rustler, otp_app: :swarm_control, crate: :gsd_nif

  @spec start(integer() | nil, integer() | nil, integer() | nil, integer() | nil) ::
          {:ok, boolean()} | {:error, String.t()}
  def start(_worker_threads, _max_threads, _failure_threshold, _cooldown_ms),
    do: :erlang.nif_error(:nif_not_loaded)

  @spec version() :: {:ok, String.t()} | {:error, String.t()}
  def version, do: :erlang.nif_error(:nif_not_loaded)

  @spec list_projects() :: {:ok, String.t()} | {:error, String.t()}
  def list_projects, do: :erlang.nif_error(:nif_not_loaded)

  @spec project_summary(String.t()) :: {:ok, String.t()} | {:error, String.t()}
  def project_summary(_project), do: :erlang.nif_error(:nif_not_loaded)

  @spec open_thread(String.t(), String.t(), String.t()) ::
          {:ok, boolean()} | {:error, String.t()}
  def open_thread(_project, _thread_id, _subagent_type),
    do: :erlang.nif_error(:nif_not_loaded)

  @spec submit(String.t(), String.t(), String.t(), String.t(), String.t()) ::
          {:ok, String.t()} | {:error, String.t()}
  def submit(_project, _thread_id, _msg_id, _session_id, _payload),
    do: :erlang.nif_error(:nif_not_loaded)

  @spec poll(String.t(), String.t(), String.t()) ::
          {:ok, String.t()} | {:error, String.t()}
  def poll(_project, _thread_id, _msg_id),
    do: :erlang.nif_error(:nif_not_loaded)

  @spec cancel_thread(String.t(), String.t()) ::
          {:ok, String.t()} | {:error, String.t()}
  def cancel_thread(_project, _thread_id),
    do: :erlang.nif_error(:nif_not_loaded)

  @spec delete_thread(String.t(), String.t()) ::
          {:ok, boolean()} | {:error, String.t()}
  def delete_thread(_project, _thread_id),
    do: :erlang.nif_error(:nif_not_loaded)

  @spec circuit_status(String.t()) :: {:ok, String.t()} | {:error, String.t()}
  def circuit_status(_project), do: :erlang.nif_error(:nif_not_loaded)

  @spec circuit_reset(String.t()) :: {:ok, boolean()} | {:error, String.t()}
  def circuit_reset(_project), do: :erlang.nif_error(:nif_not_loaded)

  @spec remove_project(String.t()) :: {:ok, boolean()} | {:error, String.t()}
  def remove_project(_project), do: :erlang.nif_error(:nif_not_loaded)

  @spec telemetry_snapshot() :: {:ok, String.t()} | {:error, String.t()}
  def telemetry_snapshot, do: :erlang.nif_error(:nif_not_loaded)
end
