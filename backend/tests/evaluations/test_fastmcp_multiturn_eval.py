import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.evaluations.schemas import EvaluationRunCreate
from app.evaluations.service import EvaluationService
from app.models.user import User, UserRole


@pytest.mark.asyncio
async def test_fastmcp_multiturn_evaluation_suite_all_13_cases_pass():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    admin = User(email="admin@eval.com", password_hash="x", role=UserRole.ADMIN.value)
    db.add(admin)
    db.commit()
    db.refresh(admin)

    svc = EvaluationService(db)
    run = await svc.execute_run(
        EvaluationRunCreate(suite_id="fastmcp_multiturn", scope="system"),
        admin,
    )
    assert run.status == "completed"
    assert run.total_cases == 13
    assert run.passed_cases == 13, [r for r in run.case_results if r.status != "passed"]
    assert run.failed_cases == 0
    assert run.summary_metrics["fastmcp_protocol_pass_rate"] == 1.0
