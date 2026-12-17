defmodule SwarmControl.ProjectSupervisor do
  @moduledoc """
  DynamicSupervisor for per-project runtimes plus their Registry lookup.

  Each project gets its own supervised subtree (a `SwarmControl.ProjectRuntime`
  child registered in `SwarmControl.ProjectRegistry` under its name). Project
  names are validated strings; no atoms are created from request input.
  """

  use DynamicSupervisor

  alias SwarmControl.ProjectRuntime

  @name_regex ~r/^[A-Za-z0-9._-]{1,64}$/

  @spec start_link(term()) :: Supervisor.on_start()
  def start_link(_arg \\ []) do
    DynamicSupervisor.start_link(__MODULE__, nil, name: __MODULE__)
  end

  @impl true
  def init(nil) do
    DynamicSupervisor.init(strategy: :one_for_one, max_restarts: 3, max_seconds: 5)
  end

  @spec valid_name?(term()) :: boolean()
  def valid_name?(name) when is_binary(name) do
    size = String.length(name)
    size >= 1 and size <= 64 and name not in [".", ".."] and Regex.match?(@name_regex, name)
  end

  def valid_name?(_other), do: false

  @spec start_project(term()) ::
          {:ok, map()} | {:error, :invalid_name | :already_exists | :internal}
  def start_project(name) do
    cond do
      not valid_name?(name) ->
        {:error, :invalid_name}

      lookup(name) != [] ->
        {:error, :already_exists}

      true ->
        case DynamicSupervisor.start_child(__MODULE__, {ProjectRuntime, name}) do
          {:ok, pid} -> status_of_pid(pid, name)
          {:error, {:already_started, _pid}} -> {:error, :already_exists}
          {:error, _reason} -> {:error, :internal}
        end
    end
  end

  @spec status(term()) :: {:ok, map()} | {:error, :not_found}
  def status(name) when is_binary(name) do
    case lookup(name) do
      [{pid, _value}] -> call_status(pid, name)
      [] -> {:error, :not_found}
    end
  end

  def status(_other), do: {:error, :not_found}

  @spec pause(term()) :: {:ok, map()} | {:error, :not_found | :invalid_transition}
  def pause(name), do: move(name, :pause)

  @spec resume(term()) :: {:ok, map()} | {:error, :not_found | :invalid_transition}
  def resume(name), do: move(name, :resume)

  @spec stop(term()) :: {:ok, map()} | {:error, :not_found | :invalid_transition}
  def stop(name), do: move(name, :stop)

  @spec list() :: [map()]
  def list do
    SwarmControl.ProjectRegistry
    |> Registry.select([{{:"$1", :_, :_}, [], [:"$1"]}])
    |> Enum.filter(&is_binary/1)
    |> Enum.sort()
    |> Enum.flat_map(fn name ->
      case status(name) do
        {:ok, runtime} -> [runtime]
        _other -> []
      end
    end)
  end

  @spec stop_runtime(term()) :: :ok
  def stop_runtime(name) when is_binary(name) do
    case lookup(name) do
      [{pid, _value}] ->
        case DynamicSupervisor.terminate_child(__MODULE__, pid) do
          :ok -> :ok
          {:error, :not_found} -> :ok
        end

      [] ->
        :ok
    end
  end

  def stop_runtime(_other), do: :ok

  defp lookup(name) when is_binary(name) do
    Registry.lookup(SwarmControl.ProjectRegistry, name)
  end

  defp lookup(_other), do: []

  defp status_of_pid(pid, name) do
    case safe_call(fn -> ProjectRuntime.status(pid) end) do
      {:ok, raw} -> {:ok, public(name, raw)}
      _other -> {:error, :internal}
    end
  end

  defp call_status(pid, name) do
    case safe_call(fn -> ProjectRuntime.status(pid) end) do
      {:ok, raw} -> {:ok, public(name, raw)}
      _other -> {:error, :not_found}
    end
  end

  defp move(name, action) do
    case lookup(name) do
      [{pid, _value}] ->
        case safe_call(fn -> apply(ProjectRuntime, action, [pid]) end) do
          {:ok, raw} -> {:ok, public(name, raw)}
          {:error, :invalid_transition} -> {:error, :invalid_transition}
          _other -> {:error, :not_found}
        end

      [] ->
        {:error, :not_found}
    end
  end

  defp safe_call(fun) do
    try do
      fun.()
    rescue
      _ -> :error
    catch
      :exit, _ -> :error
    end
  end

  defp public(name, raw) do
    %{name: name, state: Atom.to_string(raw.state), transitions: raw.transitions}
  end
end
