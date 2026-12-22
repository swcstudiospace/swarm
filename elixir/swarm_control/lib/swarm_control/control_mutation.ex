defmodule SwarmControl.ControlMutationSeen do
  @moduledoc """
  In-process single-use store for consumed control-mutation signatures.

  Maps a signature to its expiry (unix microseconds); entries are pruned on
  each consume so the map stays bounded by the freshness window. This store
  is in-memory only: it is lost on restart/supervisor restart and is not
  shared across replicas, so a captured entry replayed to a fresh process
  or another replica within its freshness window is not recalled.
  """

  def start_link(_opts) do
    Agent.start_link(fn -> %{} end, name: __MODULE__)
  end

  def child_spec(opts) do
    %{id: __MODULE__, start: {__MODULE__, :start_link, [opts]}}
  end

  # ``expires_at`` is absolute unix microseconds derived from the entry's
  # issued_at (issued + max_age), not now + ttl: a future-dated entry
  # (within clock skew) would otherwise be pruned while still fresh.
  @spec consume(String.t(), integer()) :: :ok | {:error, String.t()}
  def consume(sig, expires_at) do
    now = System.os_time(:microsecond)

    Agent.get_and_update(__MODULE__, fn seen ->
      pruned = Map.reject(seen, fn {_sig, expires} -> expires < now end)

      if Map.has_key?(pruned, sig) do
        {{:error, "replayed"}, pruned}
      else
        {:ok, Map.put(pruned, sig, expires_at)}
      end
    end)
  end
end

defmodule SwarmControl.ControlMutation do
  @moduledoc """
  Server-side verification of signed control mutations (pause/stop/circuit-reset).

  Fail-closed: a request to a mutation route must carry the HMAC-signed
  entry (`action`, `target`, `approver`, `issued_at`, `key_id`, `sig`)
  produced by the Python `control_mutation_guard`, verified here with
  `SWARM_CONTROL_MUTATION_KEY` (or `config :swarm_control,
  :control_mutation_key`). Bearer auth alone is not sufficient. The entry
  must bind the expected action/target, be fresh (300s window, 60s future
  skew, mirroring the Python guard), and its signature is single-use
  within this process's lifetime only (the consumed-signature store is
  in-memory, lost on restart and not shared across replicas): a consumed
  signature is rejected as replayed. A missing/weak key
  refuses every mutation route. Non-mutation routes pass through.
  """

  @behaviour Plug

  import Plug.Conn

  @max_age_seconds 300
  @clock_skew_seconds 60
  @signed_fields ["action", "target", "approver", "issued_at"]
  @allowed_fields @signed_fields ++ ["key_id", "sig"]
  @weak_keys ["dev-insecure-key", "test", "secret", "password", "changeme",
              "test-signing-key", "insecure", "default", "example",
              "u40-ephemeral-key-0123456789ab",
              "test-control-mutation-key-0123456789"]

  # Formerly shipped deterministic test keys (hex SHA-256 of public seeds):
  # computable by anyone, so never accepted as deployment keys.
  @weak_key_seeds ["u40-ephemeral-seed-control-mutation", "u40-ephemeral-seed-other",
                   "u40-ephemeral-seed-ledger", "u40-ephemeral-seed-phoenix-test",
                   "swarm-control-test-mutation-seed"]

  @impl true
  def init(opts), do: opts

  @impl true
  def call(conn, _opts) do
    case mutation_route(conn) do
      nil -> conn
      {project, expected_action} -> verify(conn, project, expected_action)
    end
  end

  defp mutation_route(%{method: "POST", request_path: path}) do
    case String.split(path, "/", trim: true) do
      ["api", "projects", project, "pause"] -> {URI.decode(project), "pause"}
      ["api", "projects", project, "stop"] -> {URI.decode(project), "stop"}
      ["api", "projects", project, "circuit", "reset"] -> {URI.decode(project), "circuit-reset"}
      _other -> nil
    end
  end

  defp mutation_route(_conn), do: nil

  defp verify(conn, project, expected_action) do
    with {:ok, key} <- mutation_key(),
         {:ok, body} <- body_params(conn),
         :ok <- validate_fields(body, project, expected_action),
         :ok <- verify_signature(body, key),
         {:ok, issued_at} <- verify_freshness(body),
         :ok <- consume(body["sig"], issued_at) do
      conn
    else
      {:error, reason} -> refuse(conn, reason)
    end
  end

  defp mutation_key do
    raw =
      Application.get_env(:swarm_control, :control_mutation_key) ||
        System.get_env("SWARM_CONTROL_MUTATION_KEY")

    case raw do
      key when is_binary(key) ->
        trimmed = String.trim(key)

        if byte_size(trimmed) >= 16 and not weak_key?(trimmed) do
          {:ok, trimmed}
        else
          {:error, "weak-key"}
        end

      _other ->
        {:error, "missing-key"}
    end
  end

  defp weak_key?(trimmed) do
    lowered = String.downcase(trimmed)

    lowered in @weak_keys or
      Enum.any?(@weak_key_seeds, fn seed ->
        Base.encode16(:crypto.hash(:sha256, seed), case: :lower) == lowered
      end)
  end

  defp body_params(%Plug.Conn{body_params: %Plug.Conn.Unfetched{}}),
    do: {:error, "missing-signature"}

  defp body_params(%Plug.Conn{body_params: params}) when is_map(params), do: {:ok, params}
  defp body_params(_conn), do: {:error, "missing-signature"}

  defp validate_fields(body, project, expected_action) do
    cond do
      Enum.any?(Map.keys(body), &(&1 not in @allowed_fields)) ->
        {:error, "unexpected-field"}

      true ->
        with :ok <- require_fields(body),
             :ok <- check_action(body, expected_action),
             :ok <- check_target(body, project) do
          :ok
        end
    end
  end

  defp require_fields(body) do
    Enum.reduce_while(@allowed_fields, :ok, fn field, :ok ->
      case Map.fetch(body, field) do
        {:ok, value} when is_binary(value) ->
          if String.trim(value) == "",
            do: {:halt, {:error, "missing-" <> field}},
            else: {:cont, :ok}

        _other ->
          {:halt, {:error, "missing-" <> field}}
      end
    end)
  end

  defp check_action(body, expected_action) do
    action = String.trim(body["action"])

    cond do
      action not in ["pause", "stop", "circuit-reset"] -> {:error, "unknown-action"}
      action != expected_action -> {:error, "action-mismatch"}
      true -> :ok
    end
  end

  defp check_target(body, project) do
    if String.trim(body["target"]) == project, do: :ok, else: {:error, "target-mismatch"}
  end

  defp verify_signature(body, key) do
    sig = body["sig"]

    cond do
      not Regex.match?(~r/\A[0-9a-f]{64}\z/, sig) ->
        {:error, "tampered"}

      not Plug.Crypto.secure_compare(String.trim(body["key_id"]), key_fingerprint(key)) ->
        {:error, "key-mismatch"}

      Plug.Crypto.secure_compare(sig, expected_sig(body, key)) ->
        :ok

      true ->
        {:error, "tampered"}
    end
  end

  defp expected_sig(body, key) do
    :crypto.mac(:hmac, :sha256, key, canonical_bytes(body))
    |> Base.encode16(case: :lower)
  end

  defp key_fingerprint(key) do
    :crypto.hash(:sha256, key)
    |> Base.encode16(case: :lower)
    |> String.slice(0, 16)
  end

  # Canonical JSON mirroring the Python guard: alphabetical keys, no
  # spaces, stripped string values, `sig` excluded.
  defp canonical_bytes(body) do
    fields = ["action", "approver", "issued_at", "key_id", "target"]

    inner =
      Enum.map_join(fields, ",", fn field ->
        Jason.encode!(field) <> ":" <> Jason.encode!(String.trim(body[field]))
      end)

    "{" <> inner <> "}"
  end

  defp verify_freshness(body) do
    case DateTime.from_iso8601(String.trim(body["issued_at"])) do
      {:ok, issued, _offset} ->
        age = DateTime.diff(DateTime.utc_now(), issued, :microsecond)

        cond do
          age < -@clock_skew_seconds * 1_000_000 -> {:error, "not-yet-valid"}
          age > @max_age_seconds * 1_000_000 -> {:error, "expired"}
          true -> {:ok, DateTime.to_unix(issued, :microsecond)}
        end

      _other ->
        {:error, "invalid-issued-at"}
    end
  end

  defp consume(sig, issued_at) do
    case SwarmControl.ControlMutationSeen.consume(sig, issued_at + @max_age_seconds * 1_000_000) do
      :ok -> :ok
      {:error, reason} -> {:error, reason}
    end
  rescue
    _ -> {:error, "replay-store-unavailable"}
  end

  defp refuse(conn, reason) do
    conn
    |> put_resp_content_type("application/json")
    |> send_resp(403, Jason.encode!(%{"error" => "control mutation refused: " <> reason}))
    |> halt()
  end
end
