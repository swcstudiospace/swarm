defmodule SwarmControl.Router do
  @moduledoc """
  JSON HTTP API for the multi-project Swarm control plane.
  """

  use Phoenix.Router

  pipeline :public do
    plug Plug.Parsers,
      parsers: [:json],
      pass: ["application/json", "*/*"],
      json_decoder: Jason
  end

  pipeline :api do
    plug Plug.Parsers,
      parsers: [:json],
      pass: ["application/json", "*/*"],
      json_decoder: Jason

    plug SwarmControl.Auth
    # NativeGuard first: a degraded-native 503 must refuse before the
    # control-mutation plug consumes the single-use signature.
    plug SwarmControl.NativeGuard
    plug SwarmControl.ControlMutation
  end

  scope "/", SwarmControl do
    pipe_through :public

    get "/health", HealthController, :health
  end

  scope "/api", SwarmControl do
    pipe_through :api

    get "/version", ProjectController, :version
    get "/tasks", ProjectController, :list_tasks
    get "/tasks/:task_id/history", ProjectController, :task_history
    get "/polling-hits", ProjectController, :polling_hits
    get "/hitl/queue", ProjectController, :hitl_queue
    post "/hitl/queue/:item_id/answer", ProjectController, :hitl_answer_queue_item
    get "/projects", ProjectController, :list_projects
    post "/projects", ProjectController, :create_project
    get "/projects/:project/workpool", ProjectController, :project_workpool
    get "/project-runtimes", ProjectController, :list_runtimes
    delete "/projects/:project", ProjectController, :delete_project
    get "/projects/:project/status", ProjectController, :project_status
    post "/projects/:project/pause", ProjectController, :pause_project
    post "/projects/:project/resume", ProjectController, :resume_project
    post "/projects/:project/stop", ProjectController, :stop_project
    post "/projects/:project/threads", ProjectController, :open_thread
    delete "/projects/:project/threads/:thread", ProjectController, :delete_thread

    post "/projects/:project/threads/:thread/messages",
         ProjectController,
         :submit_message

    get "/projects/:project/threads/:thread/messages/:msg_id/result",
        ProjectController,
        :get_result

    # F-35: inside the authenticated :api pipeline (Auth + NativeGuard), never public.
    get "/projects/:project/polling-hits", ProjectController, :polling_hits

    get "/projects/:project/circuit", ProjectController, :circuit_status
    post "/projects/:project/circuit/reset", ProjectController, :circuit_reset
  end
end
