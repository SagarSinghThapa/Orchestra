from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.documents import get_user_project
from app.auth.dependencies import get_current_user
from app.core.logging import scrub_secrets
from app.database.connection import get_db
from app.developer.errors import DependencyError, TimeoutError, ValidationError
from app.developer.services.repository_ingestion_service import (
    RepositoryConflictError,
    RepositoryIngestionService,
)
from app.models.user import User, UserRole
from app.schemas.repository import (
    RepositoryConnectRequest,
    RepositoryResponse,
    RepositorySyncRequest,
)

router = APIRouter(
    prefix="/projects/{project_id}/repository",
    tags=["Repository"],
)


def _to_response(project_id: int, repo) -> RepositoryResponse:
    if repo is None:
        return RepositoryResponse(project_id=project_id, status="not_connected", is_ready=False)
    return RepositoryResponse.model_validate(repo)


@router.get("", response_model=RepositoryResponse)
def get_project_repository(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = get_user_project(project_id, current_user, db)
    svc = RepositoryIngestionService(db=db)
    return _to_response(project.id, svc.get_repository(project.id))


@router.post("", response_model=RepositoryResponse)
async def connect_project_repository(
    project_id: int,
    request: RepositoryConnectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = get_user_project(project_id, current_user, db)
    if current_user.role == UserRole.VIEWER.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Viewers cannot connect or modify project repositories.",
        )
    svc = RepositoryIngestionService(db=db)
    try:
        repo = await svc.connect_or_sync(
            project_id=project.id,
            repo_url=request.repo_url,
            branch=request.branch,
        )
        return _to_response(project.id, repo)
    except RepositoryConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.message) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=exc.message) from exc
    except DependencyError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=scrub_secrets(exc.message)) from exc


@router.post("/sync", response_model=RepositoryResponse)
async def sync_project_repository(
    project_id: int,
    request: RepositorySyncRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = get_user_project(project_id, current_user, db)
    if current_user.role == UserRole.VIEWER.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Viewers cannot synchronize project repositories.",
        )
    svc = RepositoryIngestionService(db=db)
    existing = svc.get_repository(project.id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No repository is connected to this project.",
        )
    branch = request.branch if request and request.branch is not None else existing.selected_ref
    try:
        repo = await svc.connect_or_sync(
            project_id=project.id,
            repo_url=existing.repo_url,
            branch=branch,
        )
        return _to_response(project.id, repo)
    except RepositoryConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.message) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=exc.message) from exc
    except DependencyError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=scrub_secrets(exc.message)) from exc


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def disconnect_project_repository(
    project_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    project = get_user_project(project_id, current_user, db)
    if current_user.role == UserRole.VIEWER.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Viewers cannot disconnect project repositories.",
        )
    svc = RepositoryIngestionService(db=db)
    try:
        deleted = svc.disconnect_repository(project.id)
        if not deleted:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No repository connected.")
    except RepositoryConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
