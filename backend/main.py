"""FastAPI backend for ModelDesk."""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .workbench import router as workbench_router, manager as workbench_manager
from .projects import router as projects_router
from .super_platform import router as platform_router
from .original_apps import router as original_apps_router
from .harness.router import router as harness_router
from .harness.manager import manager as harness_manager
from .groups import router as groups_router
from .muse_bridge import router as muse_router, manager as muse_manager
from .group_tasks import router as group_tasks_router, manager as group_tasks_manager
from .group_approvals import router as group_approvals_router
from .remote_access import router as remote_router, controller as remote_controller
from .model_connections import router as model_connections_router, runtime_router as model_runtime_router
from .delivery_media import router as delivery_media_router
from .autonomy import router as autonomy_router, supervisor as autonomy_supervisor
from .routines import router as routines_router, worker as routines_worker
from .feishu import router as feishu_router, controller as feishu_controller

from .skill_library import router as skills_router
from .execution_store import WorkerOwnership
from .readiness import router as readiness_router
from .mcp_observation import router as mcp_observation_router
from .todo_board import router as todo_router
from .fleet import router as fleet_router

worker_ownership = WorkerOwnership(workbench_manager.directory)

app = FastAPI(title="ModelDesk API")
app.include_router(skills_router)
app.include_router(workbench_router)
app.include_router(projects_router)
app.include_router(original_apps_router)
app.include_router(platform_router)
app.include_router(harness_router)
app.include_router(groups_router)
app.include_router(muse_router)
app.include_router(group_tasks_router)
app.include_router(group_approvals_router)
app.include_router(remote_router)
app.include_router(model_connections_router)
app.include_router(model_runtime_router)
app.include_router(delivery_media_router)
app.include_router(autonomy_router)
app.include_router(routines_router)
app.include_router(readiness_router)
app.include_router(mcp_observation_router)
app.include_router(feishu_router)
app.include_router(todo_router)
app.include_router(fleet_router)
app.add_event_handler("startup", worker_ownership.acquire)
app.add_event_handler("startup", group_tasks_manager.recover)
app.add_event_handler("startup", workbench_manager.recover)
app.add_event_handler("startup", harness_manager.recover)
app.add_event_handler("startup", muse_manager.recover)
app.add_event_handler("startup", remote_controller.recover)
app.add_event_handler("startup", autonomy_supervisor.start)
app.add_event_handler("startup", routines_worker.start)
app.add_event_handler("startup", feishu_controller.start)
app.add_event_handler("shutdown", feishu_controller.shutdown)
app.add_event_handler("shutdown", routines_worker.shutdown)
app.add_event_handler("shutdown", autonomy_supervisor.shutdown)
app.add_event_handler("shutdown", remote_controller.shutdown)
app.add_event_handler("shutdown", group_tasks_manager.shutdown)
app.add_event_handler("shutdown", muse_manager.shutdown)
app.add_event_handler("shutdown", harness_manager.shutdown)
app.add_event_handler("shutdown", workbench_manager.shutdown)
app.add_event_handler("shutdown", worker_ownership.release)

# Enable CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-ModelDesk-Document-URL"],
)


@app.get("/")
async def root():
    """Health check endpoint."""
    return {"status": "ok", "service": "ModelDesk API"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
