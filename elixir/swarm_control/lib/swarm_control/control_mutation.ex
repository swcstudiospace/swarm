defmodule SwarmControl.ControlMutationSeen do
  @moduledoc """
  File-backed single-use store for consumed control-mutation signatures.

  Maps a signature to its expiry (unix microseconds); entries are pruned on
  each consume so the map stays bounded by the freshness window. Each
  consume re-reads/merges the file (path from config
  `:control_mutation_seen_path` or env `SWARM_CONTROL_MUTATION_SEEN_PATH`,
  defaulting to a service-owned dir under XDG state/HOME (0700, never the
  shared tmpdir)) under an exclusive lock directory beside
  it, then rewrites the file with only the live entries (temp file +
  atomic rename) instead of appending, so the check-and-record step is
  atomic across processes/replicas sharing the path and the file never
  grows past the live entries. Single-use therefore survives
  process/supervisor restart on the same filesystem and a fresh
  client/direct POST cannot bypass it. Replicas sharing the configured
  path (shared filesystem) likewise share consumed signatures; replicas
  pointed at disjoint paths lose cross-replica recall, so deployments
  must share the path. A failed persist (or a contended lock) fails
  closed (`replay-store-unavailable`) without consuming. With no
  configured path the per-host XDG default (`default_seen_path/0`) is
  used. That default is single-replica only: multi-replica deployments
  MUST configure a shared `SWARM_CONTROL_MUTATION_SEEN_PATH`, or a
  captured signed POST replayed to a disjoint replica will not be
  recognised there within its freshness window. On load the file is
  trusted only when it is a regular (non-symlink) service-owned file
  with no group/other permission bits, every sig is 64 lowercase hex,
  and every expiry is within the freshness window; anything else
  fails closed instead of silently truncating or bricking entries.
  """

  def start_link(_opts) do
    path = seen_path()
    Agent.start_link(fn -> {load(path), path} end, name: __MODULE__)
  end

  def child_spec(opts) do
    %{id: __MODULE__, start: {__MODULE__, :start_link, [opts]}}
  end

  # ``expires_at`` is absolute unix microseconds derived from the entry's
  # issued_at (issued + max_age), not now + ttl: a future-dated entry
  # (within clock skew) would otherwise be pruned while still fresh.
  @spec consume(String.t(), integer()) :: :ok | {:error, String.t()}
  def consume(sig, expires_at) do
    case seen_path() do
      nil ->
        {:error, "replay-store-unavailable"}

      _configured ->
        Agent.get_and_update(__MODULE__, fn {seen, path} ->
          lock_path = path <> ".lock"

      case acquire_lock(lock_path, 100) do
        {:ok, lock_token} ->
          try do
            now = System.os_time(:microsecond)

            case load_checked(path, now) do
              {:ok, on_disk} ->
                merged = Map.merge(prune(seen, now), on_disk)

                if Map.has_key?(merged, sig) do
                  # Best-effort: drop expired lines from the file too, so a
                  # replay attempt cannot leave the file unbounded.
                  _ = persist(path, merged)
                  {{:error, "replayed"}, {merged, path}}
                else
                  entries = Map.put(merged, sig, expires_at)

                  case persist(path, entries) do
                    :ok -> {:ok, {entries, path}}
                    {:error, _reason} -> {{:error, "replay-store-unavailable"}, {seen, path}}
                  end
                end

              :error ->
                {{:error, "replay-store-unavailable"}, {seen, path}}
            end
          after
            release_lock(lock_path, lock_token)
          end

        :error ->
          {{:error, "replay-store-unavailable"}, {seen, path}}
          end
        end)
    end
  end

  # Release a previously consumed signature (controller/NativeGuard
  # failure after the plug consumed it): remove it under the same lock
  # so a legitimate retry with the same signed entry can proceed. A
  # no-op when the entry is absent; persist failures fail closed by
  # leaving the entry consumed.
  @spec release(String.t()) :: :ok
  def release(sig) do
    Agent.update(__MODULE__, fn {seen, path} ->
      lock_path = path <> ".lock"

      case acquire_lock(lock_path, 100) do
        {:ok, lock_token} ->
          try do
            now = System.os_time(:microsecond)

            case load_checked(path, now) do
              {:ok, on_disk} ->
                merged = Map.merge(prune(seen, now), on_disk)
                entries = Map.delete(merged, sig)

                case persist(path, entries) do
                  :ok -> {entries, path}
                  {:error, _reason} -> {seen, path}
                end

              :error ->
                {seen, path}
            end
          after
            release_lock(lock_path, lock_token)
          end

        :error ->
          {seen, path}
      end
    end)

    :ok
  end

  # Cross-process mutual exclusion via an atomic mkdir lock directory
  # beside the seen file: replicas (and other processes) sharing the
  # path serialise their load-check-rewrite, so two of them cannot both
  # pass the seen check for the same signature. A lock left behind by a
  # crashed holder is stolen once it is stale.
  defp acquire_lock(lock_path, attempts_left) do
    token = unique_token()
    content = Integer.to_string(System.os_time(:second)) <> "\t" <> token <> "\n"

    with :ok <- ensure_dir(Path.dirname(lock_path)) do
      case File.mkdir(lock_path) do
        :ok ->
          owner = Path.join(lock_path, "owner")

          with :ok <- File.write(owner, content),
               :ok <- File.chmod(owner, 0o600) do
            {:ok, token}
          else
            _other ->
              File.rm_rf(lock_path)
              :error
          end

        {:error, :eexist} when attempts_left > 0 ->
          if stale_lock?(lock_path) do
            # Re-verify after the rename: a holder that finished and a
            # successor that acquired between the stale check and the
            # rename must not have their fresh lock stolen. Only
            # proceed when the moved lock is exactly the stale lock
            # observed; otherwise restore it (when the path is free)
            # and retry without entering the critical section.
            observed = lock_owner(lock_path)
            stolen = lock_path <> ".stolen." <> unique_token()

            case File.rename(lock_path, stolen) do
              :ok ->
                if lock_owner(stolen) == observed and observed != nil and
                     stale_lock?(stolen) do
                  File.rm_rf(stolen)
                  Process.sleep(10)
                  acquire_lock(lock_path, attempts_left - 1)
                else
                  case File.rename(stolen, lock_path) do
                    :ok -> :ok
                    _other -> File.rm_rf(stolen)
                  end

                  Process.sleep(10)
                  acquire_lock(lock_path, attempts_left - 1)
                end

              _other ->
                Process.sleep(10)
                acquire_lock(lock_path, attempts_left - 1)
            end
          else
            Process.sleep(10)
            acquire_lock(lock_path, attempts_left - 1)
          end

        _other ->
          :error
      end
    else
      _other -> :error
    end
  end

  # Ownership-safe release: only the holder whose token is still in the
  # owner file may remove the lock, and removal is via an atomic rename
  # to a unique trash path, so a successor holder's lock (created after a
  # steal) is never deleted by the previous holder.
  defp release_lock(lock_path, token) do
    case lock_owner(lock_path) do
      {_ts, ^token} ->
        trash = lock_path <> ".release." <> unique_token()

        case File.rename(lock_path, trash) do
          :ok -> File.rm_rf(trash)
          _other -> :ok
        end

      _other ->
        :ok
    end
  end

  defp lock_owner(lock_path) do
    case File.read(Path.join(lock_path, "owner")) do
      {:ok, data} ->
        case String.split(String.trim(data), "\t") do
          [ts, tok] ->
            case Integer.parse(ts) do
              {n, ""} -> {n, tok}
              _other -> nil
            end

          _other ->
            nil
        end

      _other ->
        nil
    end
  end

  defp unique_token do
    Integer.to_string(System.unique_integer([:positive, :monotonic])) <>
      "-" <> Base.encode16(:crypto.strong_rand_bytes(16), case: :lower)
  end

  # Staleness uses the holder-written POSIX timestamp (System.os_time),
  # never local-time mtime vs universal_time (which skewed by the local
  # UTC offset). The mtime fallback converts local time to UTC first.
  defp stale_lock?(lock_path) do
    now = System.os_time(:second)

    case lock_owner(lock_path) do
      {ts, _tok} ->
        now - ts > 30

      nil ->
        case File.stat(lock_path) do
          {:ok, %File.Stat{mtime: mtime}} ->
            case mtime_posix(mtime) do
              nil -> false
              posix -> now - posix > 30
            end

          _other ->
            false
        end
    end
  end

  defp mtime_posix(mtime) do
    to_posix = fn dt -> :calendar.datetime_to_gregorian_seconds(dt) - 62167219200 end

    case :calendar.local_time_to_universal_time(mtime) do
      {:ambiguous, utc1, _utc2} -> to_posix.(utc1)
      utc -> to_posix.(utc)
    end
  rescue
    _ -> nil
  end

  # Create/verify a real (non-symlink) directory; absolute dirs are
  # tightened to 0700 so other local users cannot plant/read/replace
  # entries in the default service-owned store.
  defp ensure_dir(dir) do
    case File.lstat(dir) do
      {:ok, %File.Stat{type: :directory}} ->
        if Path.type(dir) == :absolute, do: File.chmod(dir, 0o700), else: :ok
        :ok

      {:ok, _stat} ->
        :error

      {:error, :enoent} ->
        case File.mkdir_p(dir) do
          :ok ->
            case File.lstat(dir) do
              {:ok, %File.Stat{type: :directory}} ->
                if Path.type(dir) == :absolute, do: File.chmod(dir, 0o700), else: :ok
                :ok

              _other ->
                :error
            end

          _other ->
            :error
        end

      _other ->
        :error
    end
  end

  defp prune(seen, now), do: Map.reject(seen, fn {_sig, expires} -> expires < now end)

  defp load(nil), do: %{}

  defp load(path) do
    case load_checked(path, System.os_time(:microsecond)) do
      {:ok, seen} -> seen
      :error -> %{}
    end
  end

  # A missing file is an empty store; a present-but-untrusted file is
  # not. Verify regular-file type (lstat: symlink is not :regular),
  # owner == euid, no group/other bits, bounded size, 64-hex sigs and
  # expiries within [now, now + freshness+skew]. Malformed lines are
  # dropped only when the file itself is trusted; an untrusted file
  # fails closed so planted bogus far-future entries cannot brick the
  # store and a truncated file cannot silently enable replay.
  @max_seen_bytes 1_000_000
  @max_expiry_ahead_us 360_000_000

  defp load_checked(path, now) do
    case File.lstat(path) do
      {:error, :enoent} ->
        {:ok, %{}}

      {:ok, %File.Stat{type: :regular, size: size, mode: mode, uid: uid}} ->
        if size > @max_seen_bytes or Bitwise.band(mode, 0o077) != 0 or
             (not is_nil(uid) and not is_nil(uid_of()) and uid != uid_of()) do
          :error
        else
          case File.read(path) do
            {:ok, data} -> {:ok, parse_seen(data, now)}
            _other -> :error
          end
        end

      _other ->
        :error
    end
  end

  defp uid_of do
    try do
      :os.getuid()
    rescue
      _ -> nil
    end
  end

  defp parse_seen(data, now) do
    data
    |> String.split("\n", trim: true)
    |> Enum.reduce(%{}, fn line, acc ->
      case String.split(line, "\t") do
        [sig, expires] ->
          with true <- Regex.match?(~r/\A[0-9a-f]{64}\z/, sig),
               {value, ""} <- Integer.parse(expires),
               true <- value >= now and value <= now + @max_expiry_ahead_us do
            Map.put(acc, sig, value)
          else
            _other -> acc
          end

        _other ->
          acc
      end
    end)
  end

  # Rewrite (never append) the live entries via a temp file + atomic
  # rename in the same directory, so expired lines are dropped from the
  # file as well as the map and the file stays bounded.
  defp persist(path, entries) do
    dir = Path.dirname(path)
    tmp = path <> ".tmp." <> unique_token()

    data =
      Enum.map_join(entries, "", fn {sig, expires_at} ->
        sig <> "\t" <> Integer.to_string(expires_at) <> "\n"
      end)

    with :ok <- ensure_dir(dir),
         :ok <- write_tmp(tmp, data),
         :ok <- File.rename(tmp, path),
         :ok <- sync_dir(dir) do
      :ok
    else
      _other ->
        File.rm(tmp)
        {:error, :persist}
    end
  end

  # O_EXCL creation (never follows a pre-planted symlink at the tmp
  # path), 0600, fsync before close/rename; the rename then atomically
  # replaces any pre-planted symlink target path itself.
  defp write_tmp(tmp, data) do
    case :file.open(tmp, [:write, :exclusive]) do
      {:ok, fd} ->
        result =
          with :ok <- File.chmod(tmp, 0o600),
               :ok <- :file.write(fd, data),
               :ok <- :file.sync(fd),
               do: :ok

        _ = :file.close(fd)

        case result do
          :ok -> :ok
          _other -> File.rm(tmp); :error
        end

      _other ->
        :error
    end
  end

  # fsync the containing directory so the rename itself is durable.
  # OTP's file driver refuses to open directories ({:error, :eisdir}), so
  # when no directory fd is available fall back to the external `sync`
  # command: GNU sync syncs the filesystem containing the path operand,
  # and a bare `sync` (BSD) flushes all filesystems. Any failure still
  # fails closed (:error), exactly like an fd sync failure.
  defp sync_dir(dir) do
    case :file.open(dir, [:read, :raw]) do
      {:ok, fd} ->
        result = :file.sync(fd)
        _ = :file.close(fd)
        result

      _other ->
        case :file.open(dir, [:read]) do
          {:ok, fd} ->
            result = :file.sync(fd)
            _ = :file.close(fd)
            result

          _other2 ->
            sync_dir_external(dir)
        end
    end
  end

  defp sync_dir_external(dir) do
    case cmd_sync([dir]) do
      :ok ->
        :ok

      :error ->
        cmd_sync([])
    end
  end

  defp cmd_sync(args) do
    {_, 0} = System.cmd("sync", args)
    :ok
  rescue
    _ -> :error
  catch
    _, _ -> :error
  end

  # Configured (shared) path if set, else the per-host XDG default.
  # Multi-replica deployments must configure a shared path explicitly;
  # the per-host default cannot recall signatures consumed elsewhere.
  defp seen_path do
    configured =
      Application.get_env(:swarm_control, :control_mutation_seen_path) ||
        System.get_env("SWARM_CONTROL_MUTATION_SEEN_PATH")

    case configured do
      path when is_binary(path) and path != "" -> path
      _other -> default_seen_path()
    end
  end

  # Default: service-owned state dir ($XDG_STATE_HOME or
  # ~/.local/state), created 0700 by ensure_dir -- never the shared
  # tmpdir, whose predictable path any local user could plant/symlink.
  defp default_seen_path do
    xdg = System.get_env("XDG_STATE_HOME")

    base =
      cond do
        is_binary(xdg) and xdg != "" and Path.type(xdg) == :absolute ->
          xdg

        is_binary(System.get_env("HOME")) and System.get_env("HOME") != "" ->
          Path.join(System.get_env("HOME"), ".local/state")

        true ->
          nil
      end

    case base do
      path when is_binary(path) ->
        Path.join([path, "swarm_control", "swarm_control_mutation_seen.tsv"])

      _other ->
        Path.join(Application.app_dir(:swarm_control, "priv"), "swarm_control_mutation_seen.tsv")
    end
  end
end

defmodule SwarmControl.ControlMutation do
  @moduledoc """
  Server-side verification of signed control mutations (pause/resume/stop/circuit-reset).
  The router runs this plug, with `action:`, on exactly the mutation routes.

  Fail-closed: a request to a mutation route must carry the HMAC-signed
  entry (`action`, `target`, `approver`, `issued_at`, `key_id`, `sig`)
  produced by the Python `control_mutation_guard`, verified here with
  `SWARM_CONTROL_MUTATION_KEY` (or `config :swarm_control,
  :control_mutation_key`). Bearer auth alone is not sufficient. The entry
  must bind the expected action/target, be fresh (300s window, 60s future
  skew, mirroring the Python guard), and its signature is single-use via
  the file-backed consumed-signature store (`ControlMutationSeen`):
  a consumed signature is rejected as replayed, surviving restarts on
  the same filesystem and across replicas sharing the store path.
  A missing/weak key refuses every mutation route.
  """

  @behaviour Plug

  import Plug.Conn

  @max_age_seconds 300
  @clock_skew_seconds 60
  @signed_fields ["action", "target", "approver", "issued_at"]
  @canonical_fields ["action", "approver", "issued_at", "key_id", "target"]
  @allowed_fields @signed_fields ++ ["key_id", "sig", "approver_proof"]
  @weak_keys ["dev-insecure-key", "test", "secret", "password", "changeme",
              "test-signing-key", "insecure", "default", "example",
              "u40-ephemeral-key-0123456789ab",
              "test-control-mutation-key-0123456789",
              "runtime-signing-key-9f27c1a8b4d64e01",
              "test-signing-key-0123456789abcdef"]

  # Formerly shipped deterministic test keys (hex SHA-256 of public seeds):
  # computable by anyone, so never accepted as deployment keys.
  @weak_key_seeds ["u40-ephemeral-seed-control-mutation", "u40-ephemeral-seed-other",
                   "u40-ephemeral-seed-ledger", "u40-ephemeral-seed-phoenix-test",
                   "swarm-control-test-mutation-seed"]

  @impl true
  def init(opts), do: opts

  @impl true
  # F-70: no release_consumed/1. A signature consumed by this plug is
  # never released on controller failure; retry needs a fresh entry.
  def call(conn, opts) do
    verify(conn, conn.path_params["project"], Keyword.fetch!(opts, :action))
  end

  @doc """
  Whether `proof` is the HMAC, under `approver`'s own registered key, of the
  canonical JSON of `fields` (sorted) taken from `entry`. A missing or
  non-string field, unknown approver or malformed proof is false.
  """
  @spec approver_proof?(String.t(), term(), map(), [String.t()]) :: boolean()
  def approver_proof?(approver, proof, entry, fields) do
    with true <- Enum.all?(fields, &is_binary(entry[&1])),
         key when is_binary(key) <- approver_key(String.trim(approver)),
         true <- is_binary(proof) and Regex.match?(~r/\A[0-9a-f]{64}\z/, String.trim(proof)) do
      expected =
        :crypto.mac(:hmac, :sha256, key, canonical_bytes(entry, fields))
        |> Base.encode16(case: :lower)

      Plug.Crypto.secure_compare(String.trim(proof), expected)
    else
      _other -> false
    end
  end

  defp verify(conn, project, expected_action) do
    with {:ok, key} <- mutation_key(),
         {:ok, body} <- body_params(conn),
         :ok <- validate_fields(body, project, expected_action),
         :ok <- verify_signature(body, key),
         :ok <- check_approver(body),
         {:ok, issued_at} <- verify_freshness(body),
         :ok <- consume(body["sig"], issued_at) do
      assign(conn, :control_mutation_sig, body["sig"])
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
      action not in ["pause", "resume", "stop", "circuit-reset"] -> {:error, "unknown-action"}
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

  # The approver name inside the shared-key HMAC is self-asserted, so
  # execution additionally requires approver_proof: HMAC of the same
  # canonical entry under the approver's own key, verified against the
  # server-registered key for that approver (`:control_mutation_approver_keys`
  # config map, or env SWARM_CONTROL_MUTATION_APPROVER_KEYS="name:key,...").
  # A holder of only SWARM_CONTROL_MUTATION_KEY cannot mint it for a victim.
  defp check_approver(body) do
    approver = if is_binary(body["approver"]), do: String.trim(body["approver"]), else: ""

    cond do
      approver_key(approver) == nil -> {:error, "missing-approver-key"}
      approver_proof?(approver, body["approver_proof"], body, @canonical_fields) -> :ok
      true -> {:error, "bad-approver-proof"}
    end
  end

  defp approver_key(approver) do
    configured = Application.get_env(:swarm_control, :control_mutation_approver_keys)

    from_map =
      case configured do
        %{} = map -> map[approver]
        _other -> nil
      end

    key =
      from_map ||
        parse_approver_keys_env(System.get_env("SWARM_CONTROL_MUTATION_APPROVER_KEYS"))[approver]

    case key do
      key when is_binary(key) ->
        trimmed = String.trim(key)
        if trimmed != "", do: trimmed, else: nil

      _other ->
        nil
    end
  end

  defp parse_approver_keys_env(nil), do: %{}

  defp parse_approver_keys_env(raw) do
    raw
    |> String.split(",")
    |> Enum.reduce(%{}, fn entry, acc ->
      case String.split(entry, ":", parts: 2) do
        [name, key] ->
          name = String.trim(name)
          if name != "", do: Map.put(acc, name, String.trim(key)), else: acc

        _other ->
          acc
      end
    end)
  end

  defp expected_sig(body, key) do
    :crypto.mac(:hmac, :sha256, key, canonical_bytes(body, @canonical_fields))
    |> Base.encode16(case: :lower)
  end

  defp key_fingerprint(key) do
    :crypto.hash(:sha256, key)
    |> Base.encode16(case: :lower)
    |> String.slice(0, 16)
  end

  # Canonical JSON mirroring the Python guard: alphabetical keys, no
  # spaces, stripped string values, `sig` excluded. Jason's default
  # html_safe escaping (<, >, & as <, >, &) plus raw UTF-8 for
  # non-ASCII is the shared wire spec; the Python guard mirrors it
  # byte-for-byte, so both sides agree for unicode/special approvers.
  # Trimming is Unicode White_Space only (String.trim; U+001C-U+001F are
  # preserved) and control escapes are normalised to \u00XX lowercase
  # (\b/\f included), matching the Python guard's explicit trim set and
  # escape mirroring exactly.
  defp canonical_bytes(body, fields) do
    inner =
      Enum.map_join(fields, ",", fn field ->
        Jason.encode!(field) <> ":" <> canonical_string(body[field])
      end)

    "{" <> inner <> "}"
  end

  defp canonical_string(value) do
    value |> String.trim() |> Jason.encode!() |> normalize_jason_escapes()
  end

  defp normalize_jason_escapes(<<>>), do: ""

  defp normalize_jason_escapes(<<?\\, ?b, rest::binary>>),
    do: "\\u0008" <> normalize_jason_escapes(rest)

  defp normalize_jason_escapes(<<?\\, ?f, rest::binary>>),
    do: "\\u000c" <> normalize_jason_escapes(rest)

  defp normalize_jason_escapes(<<?\\, ?u, hex::binary-size(4), rest::binary>>),
    do: "\\u" <> String.downcase(hex) <> normalize_jason_escapes(rest)

  defp normalize_jason_escapes(<<0x7F, rest::binary>>),
    do: "\\u007f" <> normalize_jason_escapes(rest)

  defp normalize_jason_escapes(<<?\\, char, rest::binary>>),
    do: "\\" <> <<char>> <> normalize_jason_escapes(rest)

  defp normalize_jason_escapes(<<char::utf8, rest::binary>>),
    do: <<char::utf8>> <> normalize_jason_escapes(rest)

  defp normalize_jason_escapes(<<byte, rest::binary>>),
    do: <<byte>> <> normalize_jason_escapes(rest)

  @doc "Parses the entry's ISO 8601 `issued_at`: `{:ok, unix_microseconds}` inside the freshness window, else `{:error, reason}`."
  def verify_freshness(body) do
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

  @doc """
  Records `sig` in the single-use store until `issued_at` (unix microseconds)
  leaves the freshness window: `:ok` on first use, `{:error, "replayed"}` on
  reuse, `{:error, "replay-store-unavailable"}` when the store cannot persist.
  """
  @spec consume(String.t(), integer()) :: :ok | {:error, String.t()}
  def consume(sig, issued_at) do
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
