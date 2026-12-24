defmodule SwarmControl.Boot do
  @moduledoc """
  Boot validation and native version handshake.

  `validate!/0` runs at application start before the native control plane starts. It checks
  the HTTP port range, the optional token requirement (`SWARM_PHOENIX_REQUIRE_TOKEN`) and the
  NIF wire contract version (`swarm.nif.v1`) reported by `SwarmControl.Native.version/0`.
  """

  @api_version "swarm.nif.v1"

  @type error_reason ::
          {:invalid_port, term()}
          | {:version_unavailable, String.t()}
          | :version_mismatch
          | :token_required

  @typedoc """
  Decoded `version/0` handshake payload (wire schema `swarm.nif.v1`): the `api` contract
  version and the native crate version, normalized to atom keys by `decode_version/1`.
  """
  @type version_payload :: %{api: String.t(), crate: String.t()}

  @doc "Validates boot configuration; injectable options make the checks unit-testable."
  @spec validate(keyword()) :: :ok | {:error, error_reason()}
  def validate(opts \\ []) do
    port = Keyword.get(opts, :port, configured_port())
    token = Keyword.get(opts, :token, configured_token())
    require_token = Keyword.get(opts, :require_token, configured_require_token())
    allow_unavailable = Keyword.get(opts, :allow_native_unavailable, false)

    with :ok <- validate_port(port),
         :ok <- validate_token(token, require_token) do
      case fetch_version(opts) do
        {:ok, payload} ->
          validate_version(payload)

        {:error, {:version_unavailable, message}} ->
          if allow_unavailable do
            :ok
          else
            {:error, {:version_unavailable, message}}
          end

        {:error, reason} ->
          {:error, reason}
      end
    end
  end

  @doc "Raises when validate/1 fails (fail-closed application boot)."
  @spec validate!(keyword()) :: :ok
  def validate!(opts \\ []) do
    case validate(opts) do
      :ok -> :ok
      {:error, reason} -> raise "SwarmControl boot validation failed: #{inspect(reason)}"
    end
  end

  @doc "The NIF wire contract version this control plane expects."
  @spec api_version() :: String.t()
  def api_version, do: @api_version

  defp validate_port(port) when is_integer(port) and port >= 1 and port <= 65_535, do: :ok
  defp validate_port(port), do: {:error, {:invalid_port, port}}

  defp validate_token(token, require_token) do
    if require_token and (not is_binary(token) or String.trim(token) == "") do
      {:error, :token_required}
    else
      :ok
    end
  end

  @doc """
  Decodes a native version handshake payload into the typed `version_payload` schema:
  `api` equals `swarm.nif.v1` and `crate` is a non-empty binary. String and atom keys are
  both accepted. Extra keys are ignored, as `validate_version/1` has always accepted a
  fuller handshake map carrying additional fields (forward compatibility); a missing
  `api`/`crate` is a `:version_mismatch`, as is the same field present in both string
  and atom form with a truthy value in each (ambiguous). A string-keyed `nil`/`false`
  (the only falsy values, and what the historical
  `Map.get(payload, "api") || Map.get(payload, :api)` fallback skipped) does not block
  the atom-keyed value (F-17).
  """
  @spec decode_version(term()) :: {:ok, version_payload()} | {:error, :version_mismatch}
  def decode_version(payload) when is_map(payload) do
    with {:ok, api} <- fetch_single(payload, "api", :api),
         {:ok, crate} <- fetch_single(payload, "crate", :crate) do
      if api == @api_version and is_binary(crate) and String.trim(crate) != "" do
        {:ok, %{api: api, crate: crate}}
      else
        {:error, :version_mismatch}
      end
    else
      :error -> {:error, :version_mismatch}
    end
  end

  # Fetches the string- or atom-keyed value for `name`. Both forms holding a
  # truthy value is ambiguous and fails closed; a `nil`/`false` string-keyed
  # value falls back to the atom-keyed one, as the historical
  # `Map.get(payload, "api") || Map.get(payload, :api)` lookup did (F-17).
  defp fetch_single(payload, string_key, atom_key) do
    case {Map.fetch(payload, string_key), Map.fetch(payload, atom_key)} do
      {{:ok, value}, :error} ->
        {:ok, value}

      {:error, {:ok, value}} ->
        {:ok, value}

      {{:ok, string_value}, {:ok, atom_value}} ->
        cond do
          truthy?(string_value) and truthy?(atom_value) -> :error
          truthy?(string_value) -> {:ok, string_value}
          true -> {:ok, atom_value}
        end

      _other ->
        :error
    end
  end

  defp truthy?(value), do: value not in [nil, false]

  def decode_version(_payload), do: {:error, :version_mismatch}

  @doc """
  Validates a native version handshake payload (`api` equals `swarm.nif.v1` and
  `crate` is non-empty).
  """
  @spec validate_version(term()) :: :ok | {:error, :version_mismatch}
  def validate_version(payload) do
    case decode_version(payload) do
      {:ok, _decoded} -> :ok
      {:error, reason} -> {:error, reason}
    end
  end

  defp fetch_version(opts) do
    case Keyword.fetch(opts, :version_payload) do
      {:ok, payload} ->
        {:ok, payload}

      :error ->
        case Application.get_env(:swarm_control, :native_version_payload) do
          payload when is_map(payload) ->
            {:ok, payload}

          _other ->
            case safe_native_version() do
              {:ok, payload} -> {:ok, payload}
              {:error, message} -> {:error, {:version_unavailable, message}}
            end
        end
    end
  end

  defp safe_native_version do
    try do
      case SwarmControl.Projects.version() do
        {:ok, payload} -> {:ok, payload}
        {:error, message} -> {:error, to_string(message)}
        other -> {:error, "unexpected native version result: #{inspect(other)}"}
      end
    rescue
      error -> {:error, Exception.message(error)}
    catch
      kind, reason -> {:error, "#{kind}: #{inspect(reason)}"}
    end
  end

  defp configured_port do
    endpoint = Application.get_env(:swarm_control, SwarmControl.Endpoint, [])
    http = if is_list(endpoint), do: Keyword.get(endpoint, :http, []), else: []
    if is_list(http), do: Keyword.get(http, :port, 4041), else: 4041
  end

  defp configured_token do
    Application.get_env(:swarm_control, :api_token) ||
      System.get_env("SWARM_PHOENIX_TOKEN") || ""
  end

  defp configured_require_token do
    case System.get_env("SWARM_PHOENIX_REQUIRE_TOKEN") do
      value when is_binary(value) ->
        String.downcase(String.trim(value)) in ["1", "true", "yes"]

      _other ->
        false
    end
  end
end
