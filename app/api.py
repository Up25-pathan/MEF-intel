import os
import time
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .database import SessionLocal, get_db
from .models import (AcceptanceCriteria, AgentVersion, Asset, AuditEvent, EvalRun, EvalSuite, Grade,
    GraderSpec, Organization, Project, ReleaseDecision, SuiteVersion, TaskCase, TraceEvent, Trial,
    UseCase, UseCaseRevision, User, uid)
from .security import current_user, hash_password, make_token, require_roles, verify_password

router = APIRouter()
WRITERS = ("Administrator", "FDE Engineer")
REVIEWERS = ("Administrator", "SME Reviewer")
APPROVERS = ("Administrator", "Release Approver")


class Login(BaseModel):
    organization: str = Field(min_length=1, max_length=180)
    email: EmailStr
    password: str


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    client_name: str | None = None
    description: str | None = None


class UseCaseIn(BaseModel):
    project_id: str
    title: str = Field(min_length=1, max_length=220)
    problem: str = Field(min_length=1)
    business_owner: str | None = None
    priority: str = "medium"
    current_state: dict = Field(default_factory=dict)
    target_state: dict = Field(default_factory=dict)
    readiness: dict = Field(default_factory=dict)


class ReadinessIn(BaseModel):
    decision: str
    solution_type: Literal["deterministic", "single_model_call", "hybrid_workflow", "multi_step_agent"] = "multi_step_agent"
    business_owner: str = Field(min_length=1)
    current_workflow: str = Field(min_length=1)
    target_outcome: str = Field(min_length=1)
    systems_and_data: str = Field(min_length=1)
    permissions_and_security: str = Field(min_length=1)
    evaluation_plan: str = Field(min_length=1)
    technical_fit: dict[str, str] = Field(default_factory=dict)
    commercial_case: dict[str, str] = Field(default_factory=dict)
    delivery_readiness: dict[str, str] = Field(default_factory=dict)
    blockers: list[str] = Field(default_factory=list)


class AgentIn(BaseModel):
    name: str
    provider: str
    model: str
    instructions: str
    settings: dict = Field(default_factory=dict)
    tools: list[dict] = Field(default_factory=list)


class SuiteIn(BaseModel):
    project_id: str
    use_case_id: str
    name: str
    kind: str = "capability"


class CaseIn(BaseModel):
    case_key: str
    title: str
    category: str = "normal"
    task_input: dict = Field(default_factory=dict)
    expected_output: dict | None = None
    rationale: str | None = None
    tool_fixtures: dict = Field(default_factory=dict)


class GraderIn(BaseModel):
    name: str
    grader_type: str
    required: bool = True
    weight: float = Field(default=1, ge=0)
    config: dict = Field(default_factory=dict)


class RunIn(BaseModel):
    suite_version_id: str
    agent_version_id: str
    repetitions: int = Field(default=1, ge=1, le=20)


class ReviewIn(BaseModel):
    score: float = Field(ge=0, le=1)
    explanation: str = Field(min_length=1)


class ReleaseIn(BaseModel):
    criteria_version_id: str
    decision: str
    rationale: str = Field(min_length=1)
    evidence: dict = Field(default_factory=dict)


class AssetIn(BaseModel):
    name: str
    category: str
    version: str = "0.1.0"
    maturity: str = "experimental"
    description: str | None = None
    known_limitations: list[str] = Field(default_factory=list)
    validation: dict = Field(default_factory=dict)
    ip_classification: str = "company_owned"


class UserIn(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=180)
    password: str = Field(min_length=12, max_length=128)
    role: str


def dump(row):
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def scoped(db: Session, model, identity: str, org_id: str):
    row = db.scalar(select(model).where(model.id == identity, model.organization_id == org_id)) if hasattr(model, "organization_id") else db.get(model, identity)
    if row is None:
        raise HTTPException(404, "Record not found")
    if not hasattr(model, "organization_id"):
        parent_org = getattr(row, "organization_id", None)
        if parent_org and parent_org != org_id:
            raise HTTPException(404, "Record not found")
    return row


def audit(db, user, entity, identity, event, details=None):
    db.add(AuditEvent(organization_id=user.organization_id, actor_id=user.id, entity_type=entity,
                      entity_id=identity, event=event, details=details or {}))


def evaluate_acceptance(criteria: dict, summary: dict):
    thresholds = criteria.get("thresholds") if isinstance(criteria, dict) else None
    if not isinstance(thresholds, list) or not thresholds:
        return {"passed": False, "results": [], "error": "Locked criteria must contain measurable thresholds"}
    allowed = {"pass_at_1", "pass_at_k", "pass_pow_k", "mean_latency_ms", "input_tokens", "output_tokens", "cost", "failed", "ungraded_trials", "human_review_pending", "human_review_failed"}
    results = []
    for threshold in thresholds:
        metric = threshold.get("metric"); operator = threshold.get("operator"); target = threshold.get("value")
        actual = summary.get(metric) if metric in allowed else None
        ok = isinstance(actual, (int, float)) and not isinstance(actual, bool)
        if ok and operator == ">=": ok = actual >= target
        elif ok and operator == "<=": ok = actual <= target
        elif ok and operator == "==": ok = actual == target
        else: ok = False
        results.append({"metric": metric, "operator": operator, "target": target, "actual": actual, "passed": bool(ok), "rationale": threshold.get("rationale")})
    return {"passed": all(x["passed"] for x in results), "results": results}


TECHNICAL_FIT_FIELDS = {"orchestration", "judgment", "steerability", "verifiable_output", "clear_task"}
COMMERCIAL_CASE_FIELDS = {"business_value", "volume_frequency", "error_tolerance", "compensating_controls", "durability"}
DELIVERY_READINESS_FIELDS = {"process_knowledge", "data_access", "people", "security_review"}


def build_readiness_gaps(evidence: dict) -> list[str]:
    gaps = [key for key in ("business_owner", "current_workflow", "target_outcome", "systems_and_data",
                            "permissions_and_security", "evaluation_plan") if not str(evidence.get(key, "")).strip()]
    for section, required in (("technical_fit", TECHNICAL_FIT_FIELDS),
                              ("commercial_case", COMMERCIAL_CASE_FIELDS),
                              ("delivery_readiness", DELIVERY_READINESS_FIELDS)):
        answers = evidence.get(section) or {}
        for field in sorted(required):
            value = str(answers.get(field, "")).strip()
            label = f"{section}.{field}"
            if not value:
                gaps.append(label)
            elif section == "technical_fit" and value not in {"yes", "partly", "no"}:
                gaps.append(label)
    return gaps


@router.post("/auth/login")
def login(payload: Login, db: Session = Depends(get_db)):
    org = db.scalar(select(Organization).where(func.lower(Organization.name) == payload.organization.strip().lower()))
    user = db.scalar(select(User).where(User.organization_id == org.id, func.lower(User.email) == payload.email.lower())) if org else None
    if not user or not user.active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(401, "Invalid organization, email, or password")
    return {"access_token": make_token(user), "token_type": "bearer", "user": {"id": user.id, "name": user.name, "email": user.email, "role": user.role}}


@router.get("/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "name": user.name, "email": user.email, "role": user.role, "organization_id": user.organization_id}


@router.get("/users")
def users(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(User).where(User.organization_id == user.organization_id).order_by(User.name))]


@router.post("/users", status_code=201)
def create_user(data: UserIn, db: Session = Depends(get_db), user: User = Depends(require_roles("Administrator"))):
    if data.role not in {"Administrator", "FDE Engineer", "SME Reviewer", "Release Approver", "Viewer"}:
        raise HTTPException(422, "Role is not supported")
    if db.scalar(select(User.id).where(User.organization_id == user.organization_id, func.lower(User.email) == data.email.lower())):
        raise HTTPException(409, "An account with that email already exists")
    row = User(organization_id=user.organization_id, email=data.email.lower(), name=data.name, role=data.role, password_hash=hash_password(data.password))
    db.add(row); db.flush(); audit(db, user, "user", row.id, "created", {"email": row.email, "role": row.role}); db.commit(); db.refresh(row)
    return {"id": row.id, "email": row.email, "name": row.name, "role": row.role, "active": row.active}


@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db), user: User = Depends(current_user)):
    org = user.organization_id
    counts = lambda model: db.scalar(select(func.count()).select_from(model).where(model.organization_id == org)) or 0
    return {"projects": counts(Project), "use_cases": counts(UseCase), "runs": counts(EvalRun),
            "pending_reviews": db.scalar(select(func.count()).select_from(Grade).join(Trial).join(EvalRun).where(EvalRun.organization_id == org, Grade.status == "pending")) or 0,
            "recent_runs": [dump(x) for x in db.scalars(select(EvalRun).where(EvalRun.organization_id == org).order_by(EvalRun.created_at.desc()).limit(8))]}


@router.get("/projects")
def projects(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(Project).where(Project.organization_id == user.organization_id).order_by(Project.created_at.desc()))]


@router.post("/projects", status_code=201)
def create_project(data: ProjectIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    row = Project(organization_id=user.organization_id, owner_id=user.id, **data.model_dump())
    db.add(row); db.flush(); audit(db, user, "project", row.id, "created"); db.commit(); db.refresh(row)
    return dump(row)


@router.get("/use-cases")
def use_cases(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(UseCase).where(UseCase.organization_id == user.organization_id).order_by(UseCase.updated_at.desc()))]


@router.post("/use-cases", status_code=201)
def create_use_case(data: UseCaseIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    scoped(db, Project, data.project_id, user.organization_id)
    row = UseCase(organization_id=user.organization_id, created_by=user.id, **data.model_dump())
    db.add(row); db.flush(); db.add(UseCaseRevision(use_case_id=row.id, version=1, requirements=data.model_dump(), created_by=user.id))
    audit(db, user, "use_case", row.id, "created"); db.commit(); db.refresh(row); return dump(row)


@router.patch("/use-cases/{identity}")
def update_use_case(identity: str, data: dict[str, Any], db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    row = scoped(db, UseCase, identity, user.organization_id)
    allowed = {"title", "problem", "business_owner", "priority", "current_state", "target_state", "readiness", "status"}
    if set(data) - allowed: raise HTTPException(422, "Unsupported use-case fields")
    for key, value in data.items(): setattr(row, key, value)
    row.updated_at = datetime.now(timezone.utc)
    version = (db.scalar(select(func.max(UseCaseRevision.version)).where(UseCaseRevision.use_case_id == row.id)) or 0) + 1
    db.add(UseCaseRevision(use_case_id=row.id, version=version, requirements={k: getattr(row, k) for k in allowed}, created_by=user.id))
    audit(db, user, "use_case", row.id, "updated", {"fields": sorted(data)}); db.commit(); db.refresh(row); return dump(row)


@router.get("/use-cases/{identity}/criteria")
def criteria(identity: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    scoped(db, UseCase, identity, user.organization_id)
    return [dump(x) for x in db.scalars(select(AcceptanceCriteria).where(AcceptanceCriteria.use_case_id == identity).order_by(AcceptanceCriteria.version.desc()))]


@router.post("/use-cases/{identity}/readiness")
def readiness_decision(identity: str, data: ReadinessIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*REVIEWERS))):
    row = scoped(db, UseCase, identity, user.organization_id)
    allowed = {"build", "delay", "redirect", "backlog"}
    if data.decision not in allowed: raise HTTPException(422, "Decision must be build, delay, redirect, or backlog")
    evidence = data.model_dump()
    if data.decision == "build":
        if data.solution_type == "deterministic":
            raise HTTPException(409, "This workflow is marked deterministic; choose Redirect or document why it needs an AI solution")
        missing = build_readiness_gaps(evidence)
        if missing: raise HTTPException(409, "Build decision is missing required evidence: " + ", ".join(missing))
        if data.blockers: raise HTTPException(409, "Resolve readiness blockers before a Build decision")
    row.readiness = evidence; row.status = data.decision; row.business_owner = data.business_owner
    row.updated_at = datetime.now(timezone.utc)
    audit(db, user, "use_case", row.id, "readiness_decided", evidence); db.commit(); db.refresh(row); return dump(row)


@router.post("/use-cases/{identity}/criteria", status_code=201)
def create_criteria(identity: str, payload: dict, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    scoped(db, UseCase, identity, user.organization_id)
    version = (db.scalar(select(func.max(AcceptanceCriteria.version)).where(AcceptanceCriteria.use_case_id == identity)) or 0) + 1
    row = AcceptanceCriteria(use_case_id=identity, version=version, criteria=payload, created_by=user.id)
    db.add(row); db.flush(); audit(db, user, "acceptance_criteria", row.id, "drafted"); db.commit(); db.refresh(row); return dump(row)


@router.post("/criteria/{identity}/lock")
def lock_criteria(identity: str, db: Session = Depends(get_db), user: User = Depends(require_roles(*REVIEWERS))):
    row = db.get(AcceptanceCriteria, identity)
    if not row: raise HTTPException(404, "Criteria not found")
    scoped(db, UseCase, row.use_case_id, user.organization_id)
    thresholds = row.criteria.get("thresholds") if isinstance(row.criteria, dict) else None
    if not isinstance(thresholds, list) or not thresholds: raise HTTPException(409, "Criteria needs a non-empty thresholds list before locking")
    allowed_metrics = {"pass_at_1", "pass_at_k", "pass_pow_k", "mean_latency_ms", "input_tokens", "output_tokens", "cost", "failed", "ungraded_trials", "human_review_pending", "human_review_failed"}
    for item in thresholds:
        if item.get("metric") not in allowed_metrics or item.get("operator") not in {">=", "<=", "=="} or not isinstance(item.get("value"), (int, float)):
            raise HTTPException(422, "Each threshold needs a supported metric, operator (>=, <=, ==), numeric value and optional rationale")
    row.locked = True; row.locked_by = user.id; row.locked_at = datetime.now(timezone.utc)
    audit(db, user, "acceptance_criteria", row.id, "locked"); db.commit(); db.refresh(row); return dump(row)


@router.get("/use-cases/{identity}/agents")
def agents(identity: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    scoped(db, UseCase, identity, user.organization_id)
    return [dump(x) for x in db.scalars(select(AgentVersion).where(AgentVersion.use_case_id == identity).order_by(AgentVersion.version.desc()))]


@router.post("/use-cases/{identity}/agents", status_code=201)
def create_agent(identity: str, data: AgentIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    scoped(db, UseCase, identity, user.organization_id)
    if data.provider not in ("openai", "anthropic"): raise HTTPException(422, "Provider must be openai or anthropic")
    version = (db.scalar(select(func.max(AgentVersion.version)).where(AgentVersion.use_case_id == identity)) or 0) + 1
    row = AgentVersion(organization_id=user.organization_id, use_case_id=identity, version=version, created_by=user.id, **data.model_dump())
    db.add(row); db.flush(); audit(db, user, "agent_version", row.id, "created", {"provider": row.provider, "model": row.model}); db.commit(); db.refresh(row); return dump(row)


@router.get("/suites")
def suites(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(EvalSuite).where(EvalSuite.organization_id == user.organization_id).order_by(EvalSuite.created_at.desc()))]


@router.post("/suites", status_code=201)
def create_suite(data: SuiteIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    scoped(db, Project, data.project_id, user.organization_id); scoped(db, UseCase, data.use_case_id, user.organization_id)
    row = EvalSuite(organization_id=user.organization_id, created_by=user.id, **data.model_dump()); db.add(row); db.flush()
    version = SuiteVersion(suite_id=row.id, version=1, created_by=user.id); db.add(version); db.flush()
    audit(db, user, "eval_suite", row.id, "created"); db.commit(); db.refresh(row); return {**dump(row), "versions": [dump(version)]}


@router.get("/suites/{identity}")
def suite_detail(identity: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    row = scoped(db, EvalSuite, identity, user.organization_id)
    versions = db.scalars(select(SuiteVersion).where(SuiteVersion.suite_id == row.id).order_by(SuiteVersion.version.desc())).all()
    return {**dump(row), "versions": [{**dump(v), "cases": [dump(c) for c in db.scalars(select(TaskCase).where(TaskCase.suite_version_id == v.id))], "graders": [dump(g) for g in db.scalars(select(GraderSpec).where(GraderSpec.suite_version_id == v.id))]} for v in versions]}


def draft_version(db, suite_id, user):
    versions = db.scalars(select(SuiteVersion).where(SuiteVersion.suite_id == suite_id).order_by(SuiteVersion.version.desc())).all()
    if versions and versions[0].status == "draft": return versions[0]
    v = SuiteVersion(suite_id=suite_id, version=(versions[0].version + 1 if versions else 1), created_by=user.id)
    db.add(v); db.flush(); return v


@router.post("/suites/{identity}/cases", status_code=201)
def add_case(identity: str, data: CaseIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    suite = scoped(db, EvalSuite, identity, user.organization_id); version = draft_version(db, suite.id, user)
    row = TaskCase(suite_version_id=version.id, **data.model_dump()); db.add(row); db.commit(); db.refresh(row); return {**dump(row), "suite_version_id": version.id}


@router.post("/suites/{identity}/graders", status_code=201)
def add_grader(identity: str, data: GraderIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    suite = scoped(db, EvalSuite, identity, user.organization_id)
    if data.grader_type not in ("deterministic", "model", "human"): raise HTTPException(422, "Invalid grader type")
    threshold = data.config.get("pass_threshold", 1.0)
    if not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1: raise HTTPException(422, "pass_threshold must be from 0 to 1")
    if data.grader_type == "model" and not data.config.get("rubric"): raise HTTPException(422, "Model graders require an explicit rubric")
    if data.grader_type == "deterministic" and data.config.get("operator") not in {"equals", "contains", "exists", "tool_called", "numeric_tolerance"}:
        raise HTTPException(422, "Unsupported deterministic grader operator")
    version = draft_version(db, suite.id, user); row = GraderSpec(suite_version_id=version.id, **data.model_dump())
    db.add(row); db.commit(); db.refresh(row); return dump(row)


@router.post("/suites/{identity}/freeze")
def freeze_suite(identity: str, db: Session = Depends(get_db), user: User = Depends(require_roles(*REVIEWERS))):
    suite = scoped(db, EvalSuite, identity, user.organization_id); version = db.scalar(select(SuiteVersion).where(SuiteVersion.suite_id == suite.id).order_by(SuiteVersion.version.desc()))
    if not version: raise HTTPException(409, "Suite has no version")
    if not db.scalar(select(func.count()).select_from(TaskCase).where(TaskCase.suite_version_id == version.id)): raise HTTPException(409, "Add test cases before freezing")
    if not db.scalar(select(func.count()).select_from(GraderSpec).where(GraderSpec.suite_version_id == version.id)): raise HTTPException(409, "Add at least one grader before freezing")
    version.status = "frozen"; version.frozen_at = datetime.now(timezone.utc)
    audit(db, user, "suite_version", version.id, "frozen"); db.commit(); db.refresh(version); return dump(version)


def grade_deterministic(grader, output, trace):
    cfg = grader.config or {}; path = cfg.get("path", "")
    actual: Any = output
    for part in path.split(".") if path else []:
        actual = actual.get(part) if isinstance(actual, dict) else None
    op, expected = cfg.get("operator", "equals"), cfg.get("expected")
    if op == "equals": passed = actual == expected
    elif op == "contains": passed = str(expected).casefold() in str(actual).casefold()
    elif op == "exists": passed = actual is not None
    elif op == "tool_called": passed = any(e.event_type == "tool_call" and e.payload.get("name") == cfg.get("tool") for e in trace)
    elif op == "numeric_tolerance": passed = isinstance(actual, (int, float)) and abs(actual - float(expected)) <= float(cfg.get("tolerance", 0))
    else: return None, "Unsupported deterministic grader operator"
    return (1.0 if passed else 0.0), f"{path or 'output'} {op} {'passed' if passed else 'failed'}"


@router.post("/runs", status_code=202)
def create_run(data: RunIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    version = db.get(SuiteVersion, data.suite_version_id); agent = db.get(AgentVersion, data.agent_version_id)
    if not version or not agent: raise HTTPException(404, "Suite version or agent not found")
    suite = db.get(EvalSuite, version.suite_id); scoped(db, EvalSuite, suite.id, user.organization_id)
    if version.status != "frozen": raise HTTPException(409, "Freeze the suite version before running it")
    if agent.use_case_id != suite.use_case_id: raise HTTPException(409, "Agent and suite must belong to the same use case")
    locked = db.scalar(select(AcceptanceCriteria).where(AcceptanceCriteria.use_case_id == suite.use_case_id, AcceptanceCriteria.locked.is_(True)).order_by(AcceptanceCriteria.version.desc()))
    if not locked: raise HTTPException(409, "Lock acceptance criteria before running an evaluation")
    row = EvalRun(organization_id=user.organization_id, suite_version_id=version.id, agent_version_id=agent.id, criteria_version_id=locked.id if locked else None, requested_by=user.id, repetitions=data.repetitions)
    db.add(row); db.flush()
    for case in db.scalars(select(TaskCase).where(TaskCase.suite_version_id == version.id)):
        for n in range(1, data.repetitions + 1): db.add(Trial(run_id=row.id, case_id=case.id, repetition=n))
    audit(db, user, "eval_run", row.id, "queued", {"suite_version": version.version, "agent_version": agent.version})
    db.commit(); return {"id": row.id, "status": "queued"}


@router.get("/runs")
def runs(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(EvalRun).where(EvalRun.organization_id == user.organization_id).order_by(EvalRun.created_at.desc()))]


@router.get("/runs/compare")
def compare_runs(run_ids: list[str] = Query(min_length=2, max_length=4), db: Session = Depends(get_db), user: User = Depends(current_user)):
    if len(set(run_ids)) != len(run_ids):
        raise HTTPException(422, "Choose each evaluation run only once")
    selected = db.scalars(select(EvalRun).where(EvalRun.id.in_(run_ids), EvalRun.organization_id == user.organization_id)).all()
    if len(selected) != len(run_ids):
        raise HTTPException(404, "One or more evaluation runs were not found")
    if len({run.suite_version_id for run in selected}) != 1:
        raise HTTPException(409, "Compare runs from the same frozen evaluation suite version")

    by_id = {run.id: run for run in selected}
    ordered_runs = [by_id[identity] for identity in run_ids]
    agents = {run.id: db.get(AgentVersion, run.agent_version_id) for run in ordered_runs}
    cases = db.scalars(select(TaskCase).where(TaskCase.suite_version_id == ordered_runs[0].suite_version_id).order_by(TaskCase.case_key)).all()
    trials = db.scalars(select(Trial).where(Trial.run_id.in_(run_ids)).order_by(Trial.repetition)).all()
    trial_groups = {}
    for trial in trials:
        trial_groups.setdefault((trial.run_id, trial.case_id), []).append(trial)

    case_comparison = []
    for case in cases:
        results = []
        for run in ordered_runs:
            case_trials = trial_groups.get((run.id, case.id), [])
            passed = sum(trial.outcome.get("passed") is True for trial in case_trials)
            latency = [trial.metrics.get("latency_ms") for trial in case_trials if isinstance(trial.metrics.get("latency_ms"), (int, float))]
            results.append({"run_id": run.id, "passed_trials": passed, "trial_count": len(case_trials),
                            "pass_rate": passed / len(case_trials) if case_trials else None,
                            "mean_latency_ms": sum(latency) / len(latency) if latency else None})
        case_comparison.append({"case_key": case.case_key, "title": case.title, "category": case.category, "runs": results})

    return {
        "suite_version_id": ordered_runs[0].suite_version_id,
        "runs": [{"id": run.id, "status": run.status, "created_at": run.created_at,
                  "agent_version": dump(agents[run.id]) if agents[run.id] else None,
                  "summary": run.summary or {}} for run in ordered_runs],
        "cases": case_comparison,
    }


@router.get("/runs/{identity}")
def run_detail(identity: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    run = scoped(db, EvalRun, identity, user.organization_id); trials = db.scalars(select(Trial).where(Trial.run_id == run.id).order_by(Trial.case_id, Trial.repetition)).all()
    return {**dump(run), "trials": [{**dump(t), "case": dump(db.get(TaskCase, t.case_id)), "grades": [dump(g) for g in db.scalars(select(Grade).where(Grade.trial_id == t.id))], "trace": [dump(e) for e in db.scalars(select(TraceEvent).where(TraceEvent.trial_id == t.id).order_by(TraceEvent.sequence))]} for t in trials]}


@router.post("/trials/{identity}/review")
def review_trial(identity: str, data: ReviewIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*REVIEWERS))):
    trial = db.get(Trial, identity)
    if not trial: raise HTTPException(404, "Trial not found")
    run = scoped(db, EvalRun, trial.run_id, user.organization_id)
    grades = db.scalars(select(Grade).where(Grade.trial_id == trial.id, Grade.grader_type == "human", Grade.status == "pending")).all()
    if len(grades) > 1: raise HTTPException(409, "Trial has multiple pending human graders; select a grader before review")
    if not grades:
        raise HTTPException(409, "This trial has no pending human grader to review")
    return submit_human_review(grades[0], trial, run, data, db, user)


@router.post("/grades/{identity}/review")
def review_grade(identity: str, data: ReviewIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*REVIEWERS))):
    grade = db.get(Grade, identity)
    if not grade or grade.grader_type != "human": raise HTTPException(404, "Human review not found")
    if grade.status != "pending": raise HTTPException(409, "This human review has already been completed")
    trial = db.get(Trial, grade.trial_id)
    if not trial or trial.status != "completed": raise HTTPException(409, "Only completed trials can be reviewed")
    run = scoped(db, EvalRun, trial.run_id, user.organization_id)
    return submit_human_review(grade, trial, run, data, db, user)


def submit_human_review(grade, trial, run, data, db, user):
    if trial.status != "completed": raise HTTPException(409, "Only completed trials can be reviewed")
    spec = db.get(GraderSpec, grade.grader_id) if grade.grader_id else None
    pass_threshold = float((spec.config or {}).get("pass_threshold", 1.0)) if spec else 1.0
    grade.score = data.score
    grade.status = "passed" if data.score >= pass_threshold else "failed"
    grade.explanation = data.explanation
    grade.reviewer_id = user.id
    grade.reviewed_at = datetime.now(timezone.utc)
    db.flush()

    run_version = db.get(SuiteVersion, run.suite_version_id)
    graders = db.scalars(select(GraderSpec).where(GraderSpec.suite_version_id == run_version.id)).all()
    grades_by_trial = {}
    for item in db.scalars(select(Grade).join(Trial).where(Trial.run_id == run.id)):
        grades_by_trial.setdefault(item.trial_id, []).append(item)
    all_trials = db.scalars(select(Trial).where(Trial.run_id == run.id).order_by(Trial.case_id, Trial.repetition)).all()
    for item in all_trials:
        item_grades = grades_by_trial.get(item.id, [])
        by_grader = {g.grader_id: g for g in item_grades if g.grader_id is not None}
        required = [g for g in graders if g.required]
        statuses = [by_grader[g.id].status if g.id in by_grader else "pending" for g in required]
        failed = any(status == "failed" for status in statuses)
        pending = any(status not in {"passed", "failed"} for status in statuses)
        passed = False if failed else (None if pending or not required else True)
        scored = [g for g in item_grades if g.score is not None]
        weight_total = sum((db.get(GraderSpec, g.grader_id).weight if g.grader_id else 1.0) for g in scored)
        weighted = (sum(g.score * (db.get(GraderSpec, g.grader_id).weight if g.grader_id else 1.0) for g in scored) / weight_total) if weight_total else None
        item.outcome = {**(item.outcome or {}), "passed": passed, "graded": not pending and bool(required), "weighted_score": weighted}

    matrix = []
    grouped = {}
    for item in all_trials:
        grouped.setdefault(item.case_id, []).append(item.outcome.get("passed") is True)
    matrix = list(grouped.values())
    summary = {**(run.summary or {}),
        "pass_at_1": sum(values[0] for values in matrix) / len(matrix) if matrix else None,
        "pass_at_k": sum(any(values) for values in matrix) / len(matrix) if matrix else None,
        "pass_pow_k": sum(all(values) for values in matrix) / len(matrix) if matrix else None,
        "ungraded_trials": sum(item.outcome.get("passed") is None for item in all_trials),
        "human_review_pending": sum(g.grader_type == "human" and g.status == "pending" for rows in grades_by_trial.values() for g in rows),
        "human_review_failed": sum(g.grader_type == "human" and g.status == "failed" for rows in grades_by_trial.values() for g in rows),
    }
    criteria_row = db.get(AcceptanceCriteria, run.criteria_version_id) if run.criteria_version_id else None
    if criteria_row:
        summary["acceptance"] = evaluate_acceptance(criteria_row.criteria, summary)
    run.summary = summary
    audit(db, user, "trial", trial.id, "human_reviewed", {"grade_id": grade.id, "score": data.score})
    db.commit()
    db.refresh(grade)
    return {**dump(grade), "run_id": run.id}


@router.get("/review-queue")
def review_queue(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [{**dump(g), "trial": dump(t), "run_id": r.id, "case": dump(c)} for g, t, r, c in db.execute(select(Grade, Trial, EvalRun, TaskCase).join(Trial, Grade.trial_id == Trial.id).join(EvalRun, Trial.run_id == EvalRun.id).join(TaskCase, Trial.case_id == TaskCase.id).where(EvalRun.organization_id == user.organization_id, Grade.status == "pending", Grade.grader_type == "human").order_by(EvalRun.created_at.desc()))]


@router.post("/use-cases/{identity}/release-decisions", status_code=201)
def release(identity: str, data: ReleaseIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*APPROVERS))):
    case = scoped(db, UseCase, identity, user.organization_id); criteria = db.get(AcceptanceCriteria, data.criteria_version_id)
    if not criteria or criteria.use_case_id != identity or not criteria.locked: raise HTTPException(409, "Release requires locked acceptance criteria")
    if data.decision not in ("go", "hold", "rollback"): raise HTTPException(422, "Decision must be go, hold, or rollback")
    if data.decision == "go":
        run_id = data.evidence.get("run_id")
        run = db.get(EvalRun, run_id) if run_id else None
        if not run or run.organization_id != user.organization_id or run.criteria_version_id != criteria.id or run.status != "completed":
            raise HTTPException(409, "Go-live requires a completed evaluation run tied to these locked criteria")
        assessment = evaluate_acceptance(criteria.criteria, run.summary or {})
        if not assessment["passed"]: raise HTTPException(409, "Evaluation does not meet every locked acceptance threshold: " + str(assessment["results"]))
        version = db.get(SuiteVersion, run.suite_version_id)
        suite = db.get(EvalSuite, version.suite_id) if version else None
        if not suite or suite.use_case_id != identity: raise HTTPException(409, "Evaluation evidence belongs to a different use case")
        trials = db.scalars(select(Trial).where(Trial.run_id == run.id)).all()
        if not trials or any(t.status != "completed" or t.outcome.get("passed") is not True for t in trials):
            raise HTTPException(409, "Every trial and required grader must pass before Go approval")
        if db.scalar(select(func.count()).select_from(Grade).join(Trial).where(Trial.run_id == run.id, Grade.grader_type == "human", Grade.status == "pending")):
            raise HTTPException(409, "Complete required human review before Go approval")
    row = ReleaseDecision(organization_id=user.organization_id, use_case_id=case.id, approver_id=user.id, **data.model_dump())
    db.add(row); db.flush(); audit(db, user, "release_decision", row.id, data.decision, data.evidence); db.commit(); db.refresh(row); return dump(row)


@router.get("/use-cases/{identity}/release-decisions")
def release_history(identity: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    scoped(db, UseCase, identity, user.organization_id)
    return [dump(x) for x in db.scalars(select(ReleaseDecision).where(ReleaseDecision.use_case_id == identity).order_by(ReleaseDecision.created_at.desc()))]


@router.get("/assets")
def assets(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(Asset).where(Asset.organization_id == user.organization_id).order_by(Asset.updated_at.desc()))]


@router.post("/assets", status_code=201)
def create_asset(data: AssetIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*WRITERS))):
    row = Asset(organization_id=user.organization_id, owner_id=user.id, **data.model_dump()); db.add(row); db.flush(); audit(db, user, "asset", row.id, "registered"); db.commit(); db.refresh(row); return dump(row)


@router.get("/audit")
def audit_log(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [dump(x) for x in db.scalars(select(AuditEvent).where(AuditEvent.organization_id == user.organization_id).order_by(AuditEvent.created_at.desc()).limit(300))]
