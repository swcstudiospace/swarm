defmodule Kinetic.Sandbox do
  @moduledoc false

  @default_pool_size 10

  def swarm_replica_pool_opts do
    pool_size =
      case System.get_env("SWARM_REPLICA_POOL_SIZE") do
        nil ->
          @default_pool_size

        raw ->
          case Integer.parse(String.trim(raw)) do
            {n, ""} when n > 0 -> n
            _ -> @default_pool_size
          end
      end

    [name: :kinetic_replica_pool, pool_size: pool_size]
  end
end
