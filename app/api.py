import csv
import hashlib
import io
import math
import os
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from .audit import record
from .calculations import calculate, FORMULA_VERSION, validate_formula
from .database import get_db
from .models import (Approval, Attachment, AuditEvent, Defect, Evaluation, Facility, ImprovementAction, Inspection,
                     KPIDefinition, Machine, Measurement, Organization, Process, Product, Template, User)
from .schemas import (ActionIn, ActionPatch, ApprovalIn, ComparisonIn, DefectIn, EvaluationIn, InspectionIn, KPIIn, Login,
                      MeasurementIn, RegistryCreate, TemplateIn, UserCreate, UserOut)
from .security import current_user, hash_password, make_token, require_roles, verify_password
from .starter import install_starter_library

router = APIRouter()
ADMIN = "Administrator"
MANAGERS = ("Administrator", "Manufacturing Manager")
ENGINEERS = ("Administrator", "Manufacturing Manager", "Process Engineer", "Quality Engineer")
CONFIGURATORS = ("Administrator", "Manufacturing Manager", "Process Engineer")
DATA_ENTRY = (*ENGINEERS, "Operator")
ROLES = {"Administrator", "Manufacturing Manager", "Process Engineer", "Quality Engineer", "Operator", "Viewer"}


def scoped(db: Session, model, identity: str, organization_id: str):
    row = db.scalar(select(model).where(model.id == identity, model.organization_id == organization_id))
    if row is None:
        raise HTTPException(404, "Record not found")
    return row


@router.post("/auth/login")
def login(payload: Login, db: Session = Depends(get_db)):
    org = db.scalar(select(Organization).where(func.lower(Organization.name) == payload.organization.strip().lower()))
    if not org:
        raise HTTPException(401, "Invalid organization, email, or password")
    user = db.scalar(select(User).where(User.organization_id == org.id, func.lower(User.email) == payload.email.lower()))
    if not user or not user.active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(401, "Invalid organization, email, or password")
    return {"access_token": make_token(user), "token_type": "bearer", "user": UserOut.model_validate(user)}


@router.get("/auth/me")
def me(user: User = Depends(current_user)):
    return UserOut.model_validate(user)


@router.get("/users")
def list_users(db: Session = Depends(get_db), user: User = Depends(require_roles(ADMIN))):
    return db.scalars(select(User).where(User.organization_id == user.organization_id).order_by(User.name)).all()


@router.post("/users", status_code=201)
def create_user(payload: UserCreate, db: Session = Depends(get_db), user: User = Depends(require_roles(ADMIN))):
    if payload.role not in ROLES:
        raise HTTPException(422, "Unknown role")
    if db.scalar(select(User).where(User.organization_id == user.organization_id, func.lower(User.email) == payload.email.lower())):
        raise HTTPException(409, "A user with this email already exists in the organization")
    new = User(organization_id=user.organization_id, email=payload.email.lower(), name=payload.name.strip(),
               password_hash=hash_password(payload.password), role=payload.role)
    db.add(new)
    db.flush()
    record(db, user, "user", new.id, "created", {"role": new.role})
    db.commit()
    return UserOut.model_validate(new)


def simple_list(model, db, organization_id):
    return db.scalars(select(model).where(model.organization_id == organization_id).order_by(model.name)).all()


@router.get("/registry/{kind}")
def registry_list(kind: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    model = {"facilities": Facility, "processes": Process, "machines": Machine, "products": Product}.get(kind)
    if not model:
        raise HTTPException(404, "Unknown registry category")
    return simple_list(model, db, user.organization_id)


@router.post("/registry/{kind}", status_code=201)
def registry_create(kind: str, payload: RegistryCreate, db: Session = Depends(get_db), user: User = Depends(require_roles(*CONFIGURATORS))):
    data = payload.model_dump(exclude_unset=True)
    if kind == "facilities":
        row = Facility(organization_id=user.organization_id, name=payload.name, address=payload.address)
    elif kind == "processes":
        row = Process(organization_id=user.organization_id, name=payload.name, description=payload.description, parameters=payload.parameters)
    elif kind == "machines":
        if payload.facility_id:
            scoped(db, Facility, payload.facility_id, user.organization_id)
        row = Machine(organization_id=user.organization_id, name=payload.name, manufacturer=payload.manufacturer,
                      model=payload.model, category=payload.category, machine_type=payload.machine_type,
                      installed_power_kw=payload.installed_power_kw, capacity=payload.capacity,
                      facility_id=payload.facility_id, status=payload.status)
    elif kind == "products":
        row = Product(organization_id=user.organization_id, name=payload.name, code=payload.code, description=payload.description)
    else:
        raise HTTPException(404, "Unknown registry category")
    db.add(row)
    db.flush()
    record(db, user, kind, row.id, "created", data)
    db.commit()
    db.refresh(row)
    return row


@router.get("/kpis")
def list_kpis(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return db.scalars(select(KPIDefinition).where(KPIDefinition.organization_id == user.organization_id, KPIDefinition.active.is_(True)).order_by(KPIDefinition.category, KPIDefinition.name)).all()


@router.post("/setup/starter-library")
def install_starters(db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    installed = install_starter_library(db, user.organization_id, user.id)
    if installed:
        record(db, user, "starter_library", user.organization_id, "installed", {"templates": 10, "kpis": 22, "processes": 6})
        db.commit()
        return {"installed": True, "templates": 10, "kpis": 22, "processes": 6}
    db.rollback()
    return {"installed": False, "detail": "Templates already exist; starter catalog was not duplicated."}


@router.post("/kpis", status_code=201)
def create_kpi(payload: KPIIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*CONFIGURATORS))):
    try:
        validate_formula(payload.formula)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if payload.direction not in {"higher", "lower", "range", "pass_fail"}:
        raise HTTPException(422, "Direction must be higher, lower, range, or pass_fail")
    if payload.direction == "range" and (payload.minimum is None or payload.maximum is None or payload.minimum > payload.maximum):
        raise HTTPException(422, "Range KPIs require a valid minimum and maximum")
    if payload.minimum is not None and payload.maximum is not None and payload.minimum > payload.maximum:
        raise HTTPException(422, "Minimum cannot exceed maximum")
    if payload.direction in {"higher", "lower", "pass_fail"} and payload.target is None:
        raise HTTPException(422, "This KPI direction requires a target")
    if db.scalar(select(KPIDefinition.id).where(KPIDefinition.organization_id == user.organization_id,
                                                KPIDefinition.active.is_(True), func.lower(KPIDefinition.name) == payload.name.lower())):
        raise HTTPException(409, "An active KPI with this name already exists; create a new version instead")
    row = KPIDefinition(organization_id=user.organization_id, kpi_key=str(uuid4()), **payload.model_dump())
    db.add(row)
    db.flush()
    record(db, user, "kpi", row.id, "created", {"version": row.version})
    db.commit()
    db.refresh(row)
    return row


@router.post("/kpis/{kpi_id}/versions", status_code=201)
def version_kpi(kpi_id: str, payload: KPIIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*CONFIGURATORS))):
    old = scoped(db, KPIDefinition, kpi_id, user.organization_id)
    try:
        validate_formula(payload.formula)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if payload.direction not in {"higher", "lower", "range", "pass_fail"}:
        raise HTTPException(422, "Direction must be higher, lower, range, or pass_fail")
    if payload.direction == "range" and (payload.minimum is None or payload.maximum is None or payload.minimum > payload.maximum):
        raise HTTPException(422, "Range KPIs require a valid minimum and maximum")
    if payload.minimum is not None and payload.maximum is not None and payload.minimum > payload.maximum:
        raise HTTPException(422, "Minimum cannot exceed maximum")
    if payload.direction in {"higher", "lower", "pass_fail"} and payload.target is None:
        raise HTTPException(422, "This KPI direction requires a target")
    if payload.name.lower() != old.name.lower() and db.scalar(select(KPIDefinition.id).where(
            KPIDefinition.organization_id == user.organization_id, KPIDefinition.active.is_(True),
            func.lower(KPIDefinition.name) == payload.name.lower(), KPIDefinition.kpi_key != old.kpi_key)):
        raise HTTPException(409, "Another active KPI already uses this name")
    prior_versions = db.scalars(select(KPIDefinition).where(KPIDefinition.organization_id == user.organization_id,
                                                        KPIDefinition.kpi_key == old.kpi_key)).all()
    next_version = max(item.version for item in prior_versions) + 1
    for item in prior_versions:
        item.active = False
    row = KPIDefinition(organization_id=user.organization_id, kpi_key=old.kpi_key, version=next_version, **payload.model_dump())
    db.add(row)
    db.flush()
    record(db, user, "kpi", row.id, "version_created", {"previous_id": old.id, "version": row.version})
    db.commit()
    db.refresh(row)
    return row


def template_snapshot(sections: list[dict], db: Session, org_id: str) -> list[dict]:
    result, used_kpis = [], set()
    for section in sections:
        keys = section.get("kpi_ids", [])
        kpis = []
        for key in keys:
            if key in used_kpis:
                raise HTTPException(422, "A KPI may appear only once in a template")
            used_kpis.add(key)
            definition = scoped(db, KPIDefinition, key, org_id)
            kpis.append({"key": definition.id, "definition_key": definition.kpi_key, "version": definition.version, "name": definition.name,
                         "category": definition.category, "unit": definition.unit, "input_type": definition.input_type,
                         "minimum": definition.minimum, "maximum": definition.maximum, "target": definition.target,
                         "direction": definition.direction, "weight": definition.weight, "mandatory": definition.mandatory,
                         "formula": definition.formula})
        result.append({"name": section.get("name", "Section"), "instructions": section.get("instructions"), "kpis": kpis})
    available = {str(kpi["definition_key"]) for section in result for kpi in section["kpis"]}
    for section in result:
        for kpi in section["kpis"]:
            formula = kpi.get("formula")
            if formula:
                try:
                    validate_formula(formula)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                missing = set(formula["inputs"].values()) - available
                if missing:
                    raise HTTPException(422, f"Formula inputs are not selected in this template: {', '.join(sorted(missing))}")
    return result


@router.get("/templates")
def list_templates(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return db.scalars(select(Template).where(Template.organization_id == user.organization_id, Template.status == "published").order_by(Template.name, Template.version)).all()


@router.post("/templates", status_code=201)
def create_template(payload: TemplateIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*CONFIGURATORS))):
    snapshot = template_snapshot(payload.sections, db, user.organization_id)
    if payload.process_id:
        process = scoped(db, Process, payload.process_id, user.organization_id)
        for definition_id in [key for section in payload.sections for key in section.get("kpi_ids", [])]:
            definition = scoped(db, KPIDefinition, definition_id, user.organization_id)
            if definition.processes and process.name not in definition.processes:
                raise HTTPException(422, f"KPI '{definition.name}' is not configured for process '{process.name}'")
    row = Template(organization_id=user.organization_id, template_key=str(uuid4()), version=1, name=payload.name,
                   category=payload.category, process_id=payload.process_id, evaluation_type=payload.evaluation_type,
                   sections=snapshot, scoring_method=payload.scoring_method, approval_required=payload.approval_required,
                   status="draft", created_by=user.id)
    db.add(row)
    db.flush()
    record(db, user, "template", row.id, "created", {"version": 1})
    db.commit()
    db.refresh(row)
    return row


@router.post("/templates/{template_id}/versions", status_code=201)
def create_template_version(template_id: str, payload: TemplateIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*CONFIGURATORS))):
    prior = scoped(db, Template, template_id, user.organization_id)
    sections = template_snapshot(payload.sections, db, user.organization_id)
    if payload.process_id:
        process = scoped(db, Process, payload.process_id, user.organization_id)
        for definition_id in [key for section in payload.sections for key in section.get("kpi_ids", [])]:
            definition = scoped(db, KPIDefinition, definition_id, user.organization_id)
            if definition.processes and process.name not in definition.processes:
                raise HTTPException(422, f"KPI '{definition.name}' is not configured for process '{process.name}'")
    versions = db.scalars(select(Template).where(Template.organization_id == user.organization_id,
                                                 Template.template_key == prior.template_key)).all()
    next_version = max(item.version for item in versions) + 1
    row = Template(organization_id=user.organization_id, template_key=prior.template_key, version=next_version,
                   name=payload.name, category=payload.category, process_id=payload.process_id,
                   evaluation_type=payload.evaluation_type, sections=sections, scoring_method=payload.scoring_method,
                   approval_required=payload.approval_required, status="draft", created_by=user.id)
    db.add(row)
    db.flush()
    record(db, user, "template", row.id, "version_created", {"previous_id": prior.id, "version": row.version})
    db.commit()
    db.refresh(row)
    return row


@router.post("/templates/{template_id}/publish")
def publish_template(template_id: str, db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    row = scoped(db, Template, template_id, user.organization_id)
    if row.status == "published":
        return row
    row.status = "published"
    record(db, user, "template", row.id, "published", {"version": row.version})
    db.commit()
    return row


def evaluation_snapshot(template: Template) -> dict:
    return {"template_id": template.id, "template_key": template.template_key, "template_name": template.name,
            "template_version": template.version, "category": template.category,
            "process_id": template.process_id, "evaluation_type": template.evaluation_type, "scoring_method": template.scoring_method,
            "approval_required": template.approval_required, "sections": template.sections}


def unconfigured_kpis(snapshot: dict) -> list[str]:
    missing = []
    for section in snapshot.get("sections", []):
        for spec in section.get("kpis", []):
            if spec.get("formula"):
                continue
            if spec.get("direction") == "range":
                configured = spec.get("minimum") is not None and spec.get("maximum") is not None
            else:
                configured = spec.get("target") is not None
            if not configured:
                missing.append(spec.get("name", "Unnamed KPI"))
    return missing


def evaluation_card(row: Evaluation, db: Session) -> dict:
    card = jsonable_encoder(row)
    card["machine_name"] = db.get(Machine, row.machine_id).name if row.machine_id and db.get(Machine, row.machine_id) else None
    card["process_name"] = db.get(Process, row.process_id).name if row.process_id and db.get(Process, row.process_id) else None
    card["product_name"] = db.get(Product, row.product_id).name if row.product_id and db.get(Product, row.product_id) else None
    card["facility_name"] = db.get(Facility, row.facility_id).name if row.facility_id and db.get(Facility, row.facility_id) else None
    card["evaluator_name"] = db.get(User, row.evaluator_id).name if row.evaluator_id and db.get(User, row.evaluator_id) else None
    return card


@router.get("/evaluations")
def list_evaluations(status: str | None = None, db: Session = Depends(get_db), user: User = Depends(current_user)):
    query = select(Evaluation).where(Evaluation.organization_id == user.organization_id)
    if status:
        query = query.where(Evaluation.status == status)
    return [evaluation_card(row, db) for row in db.scalars(query.order_by(Evaluation.created_at.desc())).all()]


@router.post("/evaluations", status_code=201)
def create_evaluation(payload: EvaluationIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    template = scoped(db, Template, payload.template_id, user.organization_id)
    if template.status != "published":
        raise HTTPException(409, "Only published templates can start an evaluation")
    snapshot = evaluation_snapshot(template)
    missing_rules = unconfigured_kpis(snapshot)
    if missing_rules:
        preview = ", ".join(missing_rules[:6]) + ("…" if len(missing_rules) > 6 else "")
        raise HTTPException(409, f"Configure acceptance targets or ranges before using this template: {preview}")
    for model, identity in ((Facility,payload.facility_id),(Product,payload.product_id),(Process,payload.process_id),(Machine,payload.machine_id)):
        if identity:
            scoped(db, model, identity, user.organization_id)
    number = f"ME-{datetime.now(timezone.utc):%Y%m%d}-{uuid4().hex[:8].upper()}"
    evaluation_data = payload.model_dump(exclude={"template_id", "evaluation_date"})
    evaluation_data["process_id"] = payload.process_id or template.process_id
    row = Evaluation(organization_id=user.organization_id, evaluation_number=number,
                     template_key=template.template_key, template_version=template.version,
                      template_snapshot=snapshot, formula_version=FORMULA_VERSION,
                     evaluator_id=user.id, evaluation_date=payload.evaluation_date or datetime.now(timezone.utc),
                     **evaluation_data)
    db.add(row)
    db.flush()
    record(db, user, "evaluation", row.id, "created", {"template_version": template.version, "evaluation_number": number})
    db.commit()
    db.refresh(row)
    return row


@router.get("/evaluations/{evaluation_id}")
def get_evaluation(evaluation_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    row = scoped(db, Evaluation, evaluation_id, user.organization_id)
    return {"evaluation": evaluation_card(row, db), "measurements": db.scalars(select(Measurement).where(Measurement.evaluation_id == row.id).order_by(Measurement.measured_at)).all(),
            "inspections": db.scalars(select(Inspection).where(Inspection.evaluation_id == row.id)).all(),
            "defects": db.scalars(select(Defect).where(Defect.evaluation_id == row.id)).all(),
            "approvals": db.scalars(select(Approval).where(Approval.evaluation_id == row.id)).all(),
            "attachments": db.scalars(select(Attachment).where(Attachment.evaluation_id == row.id)).all()}


@router.post("/evaluations/{evaluation_id}/attachments", status_code=201)
async def upload_attachment(evaluation_id: str, file: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(require_roles(*DATA_ENTRY))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(file.filename or "evidence").name)[:255]
    ext = Path(name).suffix.lower()
    allowed = {".pdf": ("application/pdf", b"%PDF-"), ".png": ("image/png", bytes([137, 80, 78, 71, 13, 10, 26, 10])),
               ".jpg": ("image/jpeg", bytes([255, 216, 255])), ".jpeg": ("image/jpeg", bytes([255, 216, 255]))}
    if ext not in allowed:
        raise HTTPException(415, "Only PDF, PNG, and JPEG evidence files are accepted")
    content = await file.read(15 * 1024 * 1024 + 1)
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(413, "Evidence file exceeds the 15 MB limit")
    media, signature = allowed[ext]
    if not content.startswith(signature):
        raise HTTPException(415, "File content does not match its supported extension")
    storage_key = f"{user.organization_id}/{uuid4().hex}{ext}"
    destination = Path(settings.storage_root) / storage_key
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)
    row = Attachment(organization_id=user.organization_id, evaluation_id=ev.id, uploaded_by=user.id,
                     file_name=name, media_type=media, size_bytes=len(content), storage_key=storage_key,
                     checksum_sha256=hashlib.sha256(content).hexdigest())
    db.add(row)
    db.flush()
    record(db, user, "attachment", row.id, "uploaded", {"evaluation_id": ev.id, "size_bytes": len(content)})
    db.commit()
    db.refresh(row)
    return row


@router.get("/evaluations/{evaluation_id}/attachments/{attachment_id}/download")
def download_attachment(evaluation_id: str, attachment_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    scoped(db, Evaluation, evaluation_id, user.organization_id)
    row = scoped(db, Attachment, attachment_id, user.organization_id)
    if row.evaluation_id != evaluation_id:
        raise HTTPException(404, "Attachment not found")
    path = Path(settings.storage_root) / row.storage_key
    if not path.is_file():
        raise HTTPException(404, "Attachment content is unavailable")
    return FileResponse(path, media_type=row.media_type, filename=row.file_name)


def find_kpi(snapshot: dict, key: str):
    for section in snapshot.get("sections", []):
        for kpi in section.get("kpis", []):
            if kpi["key"] == key:
                return kpi
    raise HTTPException(422, "KPI is not part of this evaluation's template snapshot")


UNIT_FACTORS = {"m": ("length",1), "cm": ("length",.01), "mm": ("length",.001), "µm": ("length",1e-6), "um": ("length",1e-6),
                "sec": ("time",1), "s": ("time",1), "min": ("time",60), "hr": ("time",3600), "h": ("time",3600),
                "Wh": ("energy",.001), "kWh": ("energy",1), "%": ("percent",1), "parts": ("count",1), "parts/hr": ("rate",1)}


def convert(value: float | None, entered: str, target: str):
    if value is None or entered == target:
        return value
    left, right = UNIT_FACTORS.get(entered), UNIT_FACTORS.get(target)
    if not left or not right or left[0] != right[0]:
        raise HTTPException(422, f"Cannot safely convert {entered} to configured unit {target}")
    return value * left[1] / right[1]


@router.post("/evaluations/{evaluation_id}/measurements", status_code=201)
def add_measurement(evaluation_id: str, payload: MeasurementIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*DATA_ENTRY))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    if ev.status not in {"draft", "in_review", "failed"}:
        raise HTTPException(409, "Measurements are locked after approval; create a new evaluation")
    spec = find_kpi(ev.template_snapshot, payload.kpi_key)
    if spec.get("formula"):
        raise HTTPException(409, "This is a derived KPI; record its source KPIs instead")
    if payload.value is not None and not math.isfinite(payload.value):
        raise HTTPException(422, "Measurement must be a finite number")
    if not payload.unit.strip():
        raise HTTPException(422, "Measurement unit is required")
    value = convert(payload.value, payload.unit, spec["unit"])
    row = Measurement(organization_id=user.organization_id, evaluation_id=ev.id, kpi_definition_id=spec["key"],
                      kpi_key=spec["key"], name=spec["name"], value=value, unit=spec["unit"], target=spec.get("target"),
                      direction=spec.get("direction", "higher"), weight=spec.get("weight", 1), mandatory=spec.get("mandatory", False),
                      operator_id=user.id, measured_at=payload.measured_at or datetime.now(timezone.utc),
                      sample_count=payload.sample_count, source=payload.source, metadata_json=payload.metadata_json)
    db.add(row)
    ev.status = "draft"
    ev.result = None
    record(db, user, "measurement", row.id, "recorded", {"evaluation_id": ev.id, "kpi": spec["name"], "unit": spec["unit"]})
    db.commit()
    db.refresh(row)
    return row


@router.post("/evaluations/{evaluation_id}/measurements/import-csv", status_code=201)
async def import_measurements_csv(evaluation_id: str, file: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(require_roles(*DATA_ENTRY))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    if ev.status not in {"draft", "in_review", "failed"}:
        raise HTTPException(409, "Approved evaluations are locked")
    if Path(file.filename or "").suffix.lower() != ".csv":
        raise HTTPException(415, "Upload a CSV file")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "CSV exceeds the 5 MB limit")
    try:
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        required = {"kpi_key", "value", "unit"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError("CSV headers must include kpi_key, value, and unit")
        parsed = list(reader)
        if not parsed or len(parsed) > 5000:
            raise ValueError("CSV must contain between 1 and 5000 measurement rows")
        staged = []
        for index, row in enumerate(parsed, start=2):
            spec = find_kpi(ev.template_snapshot, row.get("kpi_key", "").strip())
            if spec.get("formula"):
                raise ValueError(f"Row {index}: {spec['name']} is a derived KPI; import its source KPIs instead")
            raw_value = row.get("value", "").strip()
            value = float(raw_value) if raw_value else None
            unit = row.get("unit", "").strip()
            if not unit:
                raise ValueError(f"Row {index}: unit is required")
            if value is not None and not math.isfinite(value):
                raise ValueError(f"Row {index}: value must be a finite number")
            value = convert(value, unit, spec["unit"])
            measured_at = datetime.fromisoformat(row["measured_at"].replace("Z", "+00:00")) if row.get("measured_at", "").strip() else datetime.now(timezone.utc)
            if measured_at.tzinfo is None:
                measured_at = measured_at.replace(tzinfo=timezone.utc)
            count = int(row.get("sample_count", "1") or 1)
            if count < 1:
                raise ValueError(f"Row {index}: sample_count must be at least 1")
            staged.append(Measurement(organization_id=user.organization_id, evaluation_id=ev.id,
                          kpi_definition_id=spec["key"], kpi_key=spec["key"], name=spec["name"], value=value,
                          unit=spec["unit"], target=spec.get("target"), direction=spec.get("direction", "higher"),
                          weight=spec.get("weight", 1), mandatory=spec.get("mandatory", False), operator_id=user.id,
                          measured_at=measured_at, sample_count=count, source="csv", metadata_json={"source_file": Path(file.filename or "measurements.csv").name}))
    except (UnicodeDecodeError, csv.Error, KeyError, TypeError, ValueError, HTTPException) as exc:
        db.rollback()
        if isinstance(exc, HTTPException):
            raise exc
        raise HTTPException(422, f"CSV import rejected without saving rows: {exc}")
    db.add_all(staged)
    ev.status = "draft"
    ev.result = None
    record(db, user, "evaluation", ev.id, "measurements_imported", {"source": "csv", "count": len(staged)})
    db.commit()
    return {"imported": len(staged), "evaluation_id": ev.id, "source": "csv"}


@router.post("/evaluations/{evaluation_id}/measurements/import-xlsx", status_code=201)
async def import_measurements_xlsx(evaluation_id: str, file: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(require_roles(*DATA_ENTRY))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    if ev.status not in {"draft", "in_review", "failed"}:
        raise HTTPException(409, "Approved evaluations are locked")
    if Path(file.filename or "").suffix.lower() != ".xlsx":
        raise HTTPException(415, "Upload an .xlsx workbook")
    raw = await file.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "Workbook exceeds the 5 MB limit")
    if not raw.startswith(b"PK"):
        raise HTTPException(415, "File is not a valid XLSX workbook")
    try:
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        sheet = workbook.active
        iterator = sheet.iter_rows(values_only=True)
        headers = next(iterator, None)
        normalized = [str(value).strip().lower() if value is not None else "" for value in (headers or [])]
        required = {"kpi_key", "value", "unit"}
        if not required.issubset(set(normalized)):
            raise ValueError("First worksheet must have kpi_key, value, and unit columns")
        staged = []
        for index, values_row in enumerate(iterator, start=2):
            if not values_row or all(value is None for value in values_row):
                continue
            row = dict(zip(normalized, values_row))
            spec = find_kpi(ev.template_snapshot, str(row.get("kpi_key") or "").strip())
            if spec.get("formula"):
                raise ValueError(f"Row {index}: {spec['name']} is a derived KPI; import its source KPIs instead")
            raw_value = row.get("value")
            value = float(raw_value) if raw_value is not None and str(raw_value).strip() else None
            unit = str(row.get("unit") or "").strip()
            if not unit:
                raise ValueError(f"Row {index}: unit is required")
            if value is not None and not math.isfinite(value):
                raise ValueError(f"Row {index}: value must be a finite number")
            value = convert(value, unit, spec["unit"])
            measured_at = row.get("measured_at")
            if measured_at is None:
                measured_at = datetime.now(timezone.utc)
            elif not isinstance(measured_at, datetime):
                measured_at = datetime.fromisoformat(str(measured_at).replace("Z", "+00:00"))
            if measured_at.tzinfo is None:
                measured_at = measured_at.replace(tzinfo=timezone.utc)
            count = int(row.get("sample_count") or 1)
            if count < 1:
                raise ValueError(f"Row {index}: sample_count must be at least 1")
            staged.append(Measurement(organization_id=user.organization_id, evaluation_id=ev.id,
                          kpi_definition_id=spec["key"], kpi_key=spec["key"], name=spec["name"], value=value,
                          unit=spec["unit"], target=spec.get("target"), direction=spec.get("direction", "higher"),
                          weight=spec.get("weight", 1), mandatory=spec.get("mandatory", False), operator_id=user.id,
                          measured_at=measured_at, sample_count=count, source="xlsx",
                          metadata_json={"source_file": Path(file.filename or "measurements.xlsx").name}))
        workbook.close()
        if not staged or len(staged) > 5000:
            raise ValueError("Workbook must contain between 1 and 5000 measurement rows")
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(422, f"XLSX import rejected without saving rows: {exc}")
    db.add_all(staged)
    ev.status = "draft"
    ev.result = None
    record(db, user, "evaluation", ev.id, "measurements_imported", {"source": "xlsx", "count": len(staged)})
    db.commit()
    return {"imported": len(staged), "evaluation_id": ev.id, "source": "xlsx"}


@router.post("/evaluations/{evaluation_id}/calculate")
def calculate_evaluation(evaluation_id: str, db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    measurements = db.scalars(select(Measurement).where(Measurement.evaluation_id == ev.id).order_by(Measurement.measured_at)).all()
    aggregated = {}
    for m in measurements:
        if m.value is not None:
            aggregated.setdefault(m.kpi_key, []).append((m.value, m.sample_count))
    values = {key: sum(value * count for value, count in samples) / sum(count for _, count in samples)
              for key, samples in aggregated.items()}
    try:
        result = calculate(ev.template_snapshot, values)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    ev.result = result
    ev.formula_version = FORMULA_VERSION
    ev.status = "failed" if result["assessment"] == "failed" else ("in_review" if result["assessment"] == "in_review" or ev.template_snapshot["approval_required"] else "complete")
    record(db, user, "evaluation", ev.id, "calculated", {"result": result, "formula_version": FORMULA_VERSION})
    db.commit()
    return {"evaluation_id": ev.id, **result, "status": ev.status}


@router.post("/evaluations/{evaluation_id}/submit")
def submit_evaluation(evaluation_id: str, db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    if not ev.result:
        raise HTTPException(409, "Calculate and validate this evaluation before submitting")
    if ev.result.get("mandatory_failures"):
        ev.status = "failed"
    else:
        ev.status = "in_review"
    record(db, user, "evaluation", ev.id, "submitted", {"status": ev.status})
    db.commit()
    return ev


@router.post("/evaluations/{evaluation_id}/approvals")
def approve_evaluation(evaluation_id: str, payload: ApprovalIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*MANAGERS))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    if ev.status != "in_review" or not ev.result:
        raise HTTPException(409, "Only validated evaluations in review can be approved")
    if payload.decision not in {"approved", "rejected", "returned"}:
        raise HTTPException(422, "Decision must be approved, rejected, or returned")
    if ev.result.get("mandatory_failures"):
        raise HTTPException(409, "A mandatory condition failed; resolve it in a new evaluation before approval")
    if ev.result.get("coverage", 0) < 1 or ev.result.get("mandatory_missing"):
        raise HTTPException(409, "Required measurement coverage is incomplete; finish data collection and recalculate before approval")
    db.add(Approval(organization_id=user.organization_id, evaluation_id=ev.id, reviewer_id=user.id,
                    decision=payload.decision, comments=payload.comments))
    ev.status = "complete" if payload.decision == "approved" else "draft"
    record(db, user, "evaluation", ev.id, "approval_decision", {"decision": payload.decision})
    db.commit()
    return ev


@router.post("/evaluations/{evaluation_id}/inspections", status_code=201)
def add_inspection(evaluation_id: str, payload: InspectionIn, db: Session = Depends(get_db), user: User = Depends(require_roles("Administrator", "Quality Engineer", "Manufacturing Manager"))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    if payload.lower_spec is not None and payload.upper_spec is not None and payload.lower_spec >= payload.upper_spec:
        raise HTTPException(422, "Lower specification limit must be less than the upper limit")
    if any(not math.isfinite(value) for value in payload.values):
        raise HTTPException(422, "Inspection readings must be finite numbers")
    has_spec = payload.lower_spec is not None or payload.upper_spec is not None
    in_spec = all((payload.lower_spec is None or x >= payload.lower_spec) and (payload.upper_spec is None or x <= payload.upper_spec) for x in payload.values)
    result = ("pass" if in_spec else "fail") if payload.values and has_spec else ("recorded" if payload.values else "pending")
    row = Inspection(organization_id=user.organization_id, evaluation_id=ev.id, result=result, **payload.model_dump())
    db.add(row)
    db.flush()
    record(db, user, "inspection", row.id, "recorded", {"result": result})
    db.commit()
    db.refresh(row)
    return row


@router.get("/evaluations/{evaluation_id}/inspections/{inspection_id}/capability")
def capability(evaluation_id: str, inspection_id: str, db: Session = Depends(get_db), user: User = Depends(require_roles("Administrator", "Quality Engineer", "Manufacturing Manager"))):
    scoped(db, Evaluation, evaluation_id, user.organization_id)
    item = scoped(db, Inspection, inspection_id, user.organization_id)
    if item.evaluation_id != evaluation_id:
        raise HTTPException(404, "Inspection not found")
    vals = item.values
    if len(vals) < 25 or item.lower_spec is None or item.upper_spec is None or item.lower_spec >= item.upper_spec:
        raise HTTPException(422, "Cp/Cpk requires at least 25 valid process values and both ordered specification limits")
    mean = sum(vals) / len(vals)
    stdev = (sum((v-mean)**2 for v in vals)/(len(vals)-1))**.5
    if stdev == 0:
        raise HTTPException(422, "Capability is undefined for zero observed variation")
    cp = (item.upper_spec-item.lower_spec)/(6*stdev)
    cpk = min(item.upper_spec-mean, mean-item.lower_spec)/(3*stdev)
    return {"count":len(vals),"mean":mean,"sample_standard_deviation":stdev,"cp":cp,"cpk":cpk,"unit":item.unit}


@router.post("/evaluations/{evaluation_id}/defects", status_code=201)
def add_defect(evaluation_id: str, payload: DefectIn, db: Session = Depends(get_db), user: User = Depends(require_roles("Administrator", "Quality Engineer", "Manufacturing Manager"))):
    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    row = Defect(organization_id=user.organization_id, evaluation_id=ev.id, **payload.model_dump())
    db.add(row)
    db.flush()
    record(db, user, "defect", row.id, "recorded", {"category": row.category, "quantity": row.quantity})
    db.commit()
    db.refresh(row)
    return row


@router.get("/actions")
def list_actions(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return db.scalars(select(ImprovementAction).where(ImprovementAction.organization_id == user.organization_id).order_by(ImprovementAction.created_at.desc())).all()


@router.post("/actions", status_code=201)
def create_action(payload: ActionIn, db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    scoped(db, Evaluation, payload.evaluation_id, user.organization_id)
    if payload.status not in {"open", "in_progress", "complete"} or payload.priority not in {"low", "medium", "high"}:
        raise HTTPException(422, "Use a supported action status and priority")
    if payload.status == "complete" and not payload.verification:
        raise HTTPException(422, "A verification result is required to complete an improvement action")
    if payload.assignee_id:
        scoped(db, User, payload.assignee_id, user.organization_id)
    row = ImprovementAction(organization_id=user.organization_id, **payload.model_dump())
    db.add(row)
    db.flush()
    record(db, user, "improvement_action", row.id, "created", {"evaluation_id": row.evaluation_id})
    db.commit()
    db.refresh(row)
    return row


@router.patch("/actions/{action_id}")
def update_action(action_id: str, payload: ActionPatch, db: Session = Depends(get_db), user: User = Depends(require_roles(*ENGINEERS))):
    row = scoped(db, ImprovementAction, action_id, user.organization_id)
    data = payload.model_dump(exclude_unset=True)
    if data.get("status") not in {None, "open", "in_progress", "complete"}:
        raise HTTPException(422, "Action status must be open, in_progress, or complete")
    if data.get("priority") not in {None, "low", "medium", "high"}:
        raise HTTPException(422, "Action priority must be low, medium, or high")
    if data.get("status") == "complete" and not data.get("verification", row.verification):
        raise HTTPException(422, "A verification result is required to complete an improvement action")
    if "assignee_id" in data and data["assignee_id"]:
        scoped(db, User, data["assignee_id"], user.organization_id)
    for key, value in data.items():
        setattr(row, key, value)
    record(db, user, "improvement_action", row.id, "updated", data)
    db.commit()
    return row


@router.get("/dashboard")
def dashboard(start_date: date | None = None, end_date: date | None = None,
              facility_id: str | None = None, machine_id: str | None = None,
              product_id: str | None = None, process_id: str | None = None,
              status: str | None = None, db: Session = Depends(get_db),
              user: User = Depends(current_user)):
    query = select(Evaluation).where(Evaluation.organization_id == user.organization_id)
    if start_date:
        query = query.where(Evaluation.evaluation_date >= datetime.combine(start_date, time.min, tzinfo=timezone.utc))
    if end_date:
        query = query.where(Evaluation.evaluation_date < datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=timezone.utc))
    if facility_id:
        query = query.where(Evaluation.facility_id == facility_id)
    if machine_id:
        query = query.where(Evaluation.machine_id == machine_id)
    if product_id:
        query = query.where(Evaluation.product_id == product_id)
    if process_id:
        query = query.where(Evaluation.process_id == process_id)
    if status:
        query = query.where(Evaluation.status == status)
    rows = db.scalars(query).all()
    completed = [r for r in rows if r.result and r.status == "complete"]
    scores = [r.result["overall_score"] for r in completed if r.result.get("overall_score") is not None]
    evaluation_ids = [r.id for r in rows]
    inspections = db.scalars(select(Inspection).where(Inspection.organization_id == user.organization_id,
                                                       Inspection.evaluation_id.in_(evaluation_ids))).all() if evaluation_ids else []
    defects = db.scalars(select(Defect).where(Defect.organization_id == user.organization_id,
                                               Defect.evaluation_id.in_(evaluation_ids))).all() if evaluation_ids else []
    quality_checks = [i for i in inspections if i.result in {"pass", "fail"}]
    productivity_scores = [k["score"] for e in completed for k in (e.result or {}).get("kpis", [])
                           if k.get("score") is not None and "product" in (k.get("category") or "").lower()]
    unit_costs = [k["actual"] for e in completed for k in (e.result or {}).get("kpis", [])
                  if k.get("actual") is not None and "cost" in (k.get("category") or "").lower() and "unit" in k.get("name", "").lower()]
    machine_scores = {}
    for item in completed:
        if item.machine_id:
            machine = db.get(Machine, item.machine_id)
            if machine:
                machine_scores.setdefault(machine.name, []).append(item.result.get("overall_score"))
    machine_comparison = [{"machine": name, "completed_evaluations": len(values),
                           "average_score": round(sum(x for x in values if x is not None) / sum(x is not None for x in values), 2)}
                          for name, values in machine_scores.items() if any(x is not None for x in values)]
    machine_comparison.sort(key=lambda row: row["average_score"], reverse=True)
    return {"filters": {"start_date": start_date, "end_date": end_date, "facility_id": facility_id,
                        "machine_id": machine_id, "product_id": product_id, "process_id": process_id, "status": status},
            "evaluation_count": len(rows), "completed": sum(r.status == "complete" for r in rows),
            "pending": sum(r.status in {"draft", "in_review"} for r in rows), "failed": sum(r.status == "failed" for r in rows),
            "average_score": round(sum(scores)/len(scores), 2) if scores else None,
            "quality_pass_percentage": round(100*sum(i.result == "pass" for i in quality_checks)/len(quality_checks), 2) if quality_checks else None,
            "quality_inspection_count": len(quality_checks),
            "total_defects": sum(d.quantity for d in defects),
            "production_efficiency": round(sum(productivity_scores)/len(productivity_scores), 2) if productivity_scores else None,
            "average_unit_cost": round(sum(unit_costs)/len(unit_costs), 2) if unit_costs else None,
            "machine_comparison": machine_comparison,
            "published_template_count": db.scalar(select(func.count()).select_from(Template).where(Template.organization_id == user.organization_id, Template.status == "published")) or 0,
            "active_kpi_count": db.scalar(select(func.count()).select_from(KPIDefinition).where(KPIDefinition.organization_id == user.organization_id, KPIDefinition.active.is_(True))) or 0,
            "recent": [evaluation_card(r, db) for r in sorted(rows, key=lambda r:r.created_at, reverse=True)[:10]]}


@router.post("/comparisons")
def compare_evaluations(payload: ComparisonIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if len(set(payload.evaluation_ids)) != len(payload.evaluation_ids):
        raise HTTPException(422, "Choose each evaluation only once")
    rows = [scoped(db, Evaluation, identity, user.organization_id) for identity in payload.evaluation_ids]
    if any(row.status != "complete" or not row.result for row in rows):
        raise HTTPException(409, "Only completed evaluations with calculated results can be compared")
    if len({row.formula_version for row in rows}) != 1:
        raise HTTPException(422, "Evaluations use different formula versions and cannot be compared directly")
    if any(not row.process_id or not row.product_id for row in rows):
        raise HTTPException(422, "Comparison requires each evaluation to identify its process and product")
    if len({(row.process_id, row.product_id) for row in rows}) != 1:
        raise HTTPException(422, "Comparison requires the same process and product; compare operating context separately")
    kpi_maps = []
    for row in rows:
        specs = {k["name"]: k for section in row.template_snapshot.get("sections", []) for k in section.get("kpis", [])}
        values = {k["name"]: k for k in row.result.get("kpis", [])}
        kpi_maps.append({name: (values[name], spec) for name, spec in specs.items() if name in values})
    common = set.intersection(*(set(item) for item in kpi_maps)) if kpi_maps else set()
    comparable = []
    for name in sorted(common):
        pairs = [item[name] for item in kpi_maps]
        units = {spec["unit"] for _, spec in pairs}
        rules = {(spec.get("direction"), spec.get("target"), spec.get("minimum"), spec.get("maximum")) for _, spec in pairs}
        if len(units) == 1 and len(rules) == 1 and all(result.get("actual") is not None for result, _ in pairs):
            comparable.append({"kpi": name, "unit": next(iter(units)), "target": pairs[0][1].get("target"),
                               "values": [{"evaluation_id": row.id, "evaluation_number": row.evaluation_number,
                                           "machine_id": row.machine_id, "actual": pair[0].get("actual"), "score": pair[0].get("score")}
                                          for row, pair in zip(rows, pairs)]})
    if not comparable:
        raise HTTPException(422, "No shared KPI has matching units, target rules and recorded values")
    return {"evaluations": [{"id": row.id, "number": row.evaluation_number, "name": row.name,
                              "process_id": row.process_id, "product_id": row.product_id, "machine_id": row.machine_id,
                              "score": row.result.get("overall_score")} for row in rows],
            "basis": "Same process and product; KPI unit and scoring definition must match.", "kpis": comparable}


@router.get("/reports/evaluations.csv")
def report_csv(db: Session = Depends(get_db), user: User = Depends(current_user)):
    evaluations = db.scalars(select(Evaluation).where(Evaluation.organization_id == user.organization_id).order_by(Evaluation.created_at)).all()
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["evaluation_number", "name", "company", "facility_id", "department", "product_id", "process_id", "machine_id",
                     "evaluator_id", "date", "status", "template_name", "template_version", "formula_version", "calculated_at",
                     "score", "coverage", "kpi_key", "kpi", "target", "actual", "unit", "direction", "weight", "mandatory",
                     "measured_at", "sample_count", "source", "operator_id"])
    for ev in evaluations:
        measurements = db.scalars(select(Measurement).where(Measurement.evaluation_id == ev.id).order_by(Measurement.measured_at)).all()
        template_name = ev.template_snapshot.get("template_name")
        for measurement in measurements or [None]:
            writer.writerow([ev.evaluation_number, ev.name, ev.company, ev.facility_id, ev.department, ev.product_id,
                             ev.process_id, ev.machine_id, ev.evaluator_id, ev.evaluation_date.isoformat(), ev.status,
                             template_name, ev.template_version, ev.formula_version, (ev.result or {}).get("calculated_at"),
                             (ev.result or {}).get("overall_score"), (ev.result or {}).get("coverage"),
                             measurement.kpi_key if measurement else None, measurement.name if measurement else None,
                             measurement.target if measurement else None, measurement.value if measurement else None,
                             measurement.unit if measurement else None, measurement.direction if measurement else None,
                             measurement.weight if measurement else None, measurement.mandatory if measurement else None,
                             measurement.measured_at.isoformat() if measurement else None, measurement.sample_count if measurement else None,
                             measurement.source if measurement else None, measurement.operator_id if measurement else None])
    return StreamingResponse(iter(["\ufeff" + stream.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition":"attachment; filename=manufacturing-evaluations.csv"})


@router.get("/reports/evaluations.xlsx")
def report_xlsx(db: Session = Depends(get_db), user: User = Depends(current_user)):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Evaluations"
    summary.append(["Evaluation", "Name", "Company", "Facility", "Machine", "Process", "Product", "Evaluator",
                    "Evaluation date", "Status", "Template", "Template version", "Formula version", "Score", "Coverage", "Calculated at"])
    measurements_sheet = workbook.create_sheet("Measurements")
    measurements_sheet.append(["Evaluation", "KPI key", "KPI", "Actual", "Unit", "Target", "Direction", "Weight",
                               "Mandatory", "Measured at", "Sample count", "Source", "Recorder"])
    quality_sheet = workbook.create_sheet("Quality")
    quality_sheet.append(["Evaluation", "Characteristic", "Nominal", "Lower limit", "Upper limit", "Unit", "Readings", "Result"])
    action_sheet = workbook.create_sheet("Defects and actions")
    action_sheet.append(["Evaluation", "Record type", "Finding / category", "Recommended action / disposition", "Quantity / priority", "Status / verification", "Due date"])
    approvals_sheet = workbook.create_sheet("Approvals")
    approvals_sheet.append(["Evaluation", "Decision", "Reviewer", "Comments", "Decision time"])

    evaluations = db.scalars(select(Evaluation).where(Evaluation.organization_id == user.organization_id).order_by(Evaluation.evaluation_date)).all()
    for ev in evaluations:
        summary.append([ev.evaluation_number, ev.name, ev.company,
                        db.get(Facility, ev.facility_id).name if ev.facility_id and db.get(Facility, ev.facility_id) else None,
                        db.get(Machine, ev.machine_id).name if ev.machine_id and db.get(Machine, ev.machine_id) else None,
                        db.get(Process, ev.process_id).name if ev.process_id and db.get(Process, ev.process_id) else None,
                        db.get(Product, ev.product_id).name if ev.product_id and db.get(Product, ev.product_id) else None,
                        db.get(User, ev.evaluator_id).name if ev.evaluator_id and db.get(User, ev.evaluator_id) else None,
                        ev.evaluation_date.isoformat() if ev.evaluation_date else None, ev.status,
                        ev.template_snapshot.get("template_name"), ev.template_version, ev.formula_version,
                        (ev.result or {}).get("overall_score"), (ev.result or {}).get("coverage"), (ev.result or {}).get("calculated_at")])
        for item in db.scalars(select(Measurement).where(Measurement.evaluation_id == ev.id).order_by(Measurement.measured_at)):
            measurements_sheet.append([ev.evaluation_number, item.kpi_key, item.name, item.value, item.unit, item.target,
                                       item.direction, item.weight, item.mandatory, item.measured_at.isoformat() if item.measured_at else None,
                                       item.sample_count, item.source, db.get(User, item.operator_id).name if item.operator_id and db.get(User, item.operator_id) else None])
        for item in db.scalars(select(Inspection).where(Inspection.evaluation_id == ev.id)):
            quality_sheet.append([ev.evaluation_number, item.characteristic, item.nominal, item.lower_spec, item.upper_spec,
                                  item.unit, ", ".join(str(value) for value in item.values or []), item.result])
        for item in db.scalars(select(Defect).where(Defect.evaluation_id == ev.id)):
            action_sheet.append([ev.evaluation_number, "Defect", item.category, item.notes, item.quantity, item.disposition, None])
        for item in db.scalars(select(ImprovementAction).where(ImprovementAction.evaluation_id == ev.id)):
            action_sheet.append([ev.evaluation_number, "Action", item.finding, item.recommended_action,
                                 item.priority, f"{item.status}: {item.verification or 'unverified'}", item.due_date.isoformat() if item.due_date else None])
        for item in db.scalars(select(Approval).where(Approval.evaluation_id == ev.id)):
            approvals_sheet.append([ev.evaluation_number, item.decision,
                                    db.get(User, item.reviewer_id).name if db.get(User, item.reviewer_id) else item.reviewer_id,
                                    item.comments, item.created_at.isoformat() if item.created_at else None])
    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="202020")
        for column in sheet.columns:
            width = min(42, max(12, max((len(str(cell.value or "")) for cell in list(column)[:150]), default=10) + 2))
            sheet.column_dimensions[column[0].column_letter].width = width
    output = io.BytesIO()
    workbook.save(output)
    return Response(output.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=sinamont-evaluation-report.xlsx"})


@router.get("/evaluations/{evaluation_id}/report.pdf")
def evaluation_report_pdf(evaluation_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ev = scoped(db, Evaluation, evaluation_id, user.organization_id)
    measurements = db.scalars(select(Measurement).where(Measurement.evaluation_id == ev.id).order_by(Measurement.measured_at)).all()
    inspections = db.scalars(select(Inspection).where(Inspection.evaluation_id == ev.id)).all()
    defects = db.scalars(select(Defect).where(Defect.evaluation_id == ev.id)).all()
    actions = db.scalars(select(ImprovementAction).where(ImprovementAction.evaluation_id == ev.id)).all()
    approvals = db.scalars(select(Approval).where(Approval.evaluation_id == ev.id).order_by(Approval.created_at)).all()
    result = ev.result or {}
    styles = getSampleStyleSheet()
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), rightMargin=14*mm, leftMargin=14*mm, topMargin=13*mm, bottomMargin=13*mm)
    story = [Paragraph("SINAMONT Manufacturing Evaluation Report", styles["Title"]),
             Paragraph(f"{escape(ev.evaluation_number)} · {escape(ev.name)}", styles["Heading2"]),
             Paragraph(f"Status: {escape(ev.status)} · Assessment: {escape(str(result.get('assessment', 'Not calculated')))} · "
                       f"Score: {escape(str(result.get('overall_score', '—')))} · Coverage: {escape(str(round(result.get('coverage', 0)*100)))}%", styles["BodyText"]),
             Spacer(1, 7)]
    context = [["Company", ev.company or "—", "Facility", db.get(Facility, ev.facility_id).name if ev.facility_id and db.get(Facility, ev.facility_id) else "—"],
               ["Machine", db.get(Machine, ev.machine_id).name if ev.machine_id and db.get(Machine, ev.machine_id) else "—",
                "Process / Product", f"{db.get(Process, ev.process_id).name if ev.process_id and db.get(Process, ev.process_id) else '—'} / {db.get(Product, ev.product_id).name if ev.product_id and db.get(Product, ev.product_id) else '—'}"],
               ["Evaluation date", ev.evaluation_date.isoformat() if ev.evaluation_date else "—", "Evaluator", db.get(User, ev.evaluator_id).name if ev.evaluator_id and db.get(User, ev.evaluator_id) else "—"],
               ["Template version", f"{ev.template_snapshot.get('template_name', '—')} v{ev.template_version or '—'}", "Formula version", ev.formula_version or "—"],
               ["Calculated at", result.get("calculated_at", "—"), "Mandatory failures", ", ".join(x["name"] for x in result.get("mandatory_failures", [])) or "None"]]
    context_table = Table(context, colWidths=[35*mm, 85*mm, 35*mm, 105*mm])
    context_table.setStyle(TableStyle([("BACKGROUND", (0,0), (0,-1), colors.HexColor("#EEEEEE")),
                                       ("BACKGROUND", (2,0), (2,-1), colors.HexColor("#EEEEEE")),
                                       ("GRID", (0,0), (-1,-1), .3, colors.HexColor("#CCCCCC")),
                                       ("VALIGN", (0,0), (-1,-1), "TOP"), ("FONTSIZE", (0,0), (-1,-1), 8),
                                       ("LEFTPADDING", (0,0), (-1,-1), 5), ("RIGHTPADDING", (0,0), (-1,-1), 5)]))
    story += [context_table, Spacer(1, 10), Paragraph("Performance results", styles["Heading2"])]
    rows = [["KPI", "Actual", "Target", "Deviation", "Unit", "Score", "Mandatory / issues"]]
    for item in result.get("kpis", []):
        rows.append([str(item.get("name", "")), str(item.get("actual", "—")), str(item.get("target", "—")),
                     str(item.get("deviation", "—")), str(item.get("unit", "")), str(item.get("score", "—")),
                     ("Mandatory; " if item.get("mandatory") else "") + "; ".join(item.get("issues", []))])
    table = Table(rows, repeatRows=1, colWidths=[48*mm, 25*mm, 25*mm, 25*mm, 20*mm, 20*mm, 85*mm])
    table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#222222")), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                               ("GRID", (0,0), (-1,-1), .3, colors.HexColor("#BBBBBB")), ("FONTSIZE", (0,0), (-1,-1), 7),
                               ("VALIGN", (0,0), (-1,-1), "TOP"), ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F5F5F5")])]))
    story += [table, Spacer(1, 9)]
    for title, items, headings, build_row in [
        ("Measurement history", measurements, ["KPI", "Actual", "Unit", "Sample count", "Measured at", "Source / recorder"],
         lambda x: [x.name, str(x.value if x.value is not None else "—"), x.unit, str(x.sample_count), x.measured_at.isoformat() if x.measured_at else "—", f"{x.source} / {db.get(User, x.operator_id).name if x.operator_id and db.get(User, x.operator_id) else '—'}"]),
        ("Quality inspections", inspections, ["Characteristic", "Nominal", "Limits", "Readings", "Unit", "Result"],
         lambda x: [x.characteristic, str(x.nominal if x.nominal is not None else "—"), f"{x.lower_spec or '—'} to {x.upper_spec or '—'}", ", ".join(str(v) for v in x.values or []) or "—", x.unit, x.result]),
        ("Defects", defects, ["Category", "Quantity", "Disposition", "Notes"], lambda x: [x.category, str(x.quantity), x.disposition, x.notes or "—"]),
        ("Improvement actions", actions, ["Finding", "Recommended action", "Owner", "Priority", "Due", "Status / verification"],
         lambda x: [x.finding, x.recommended_action, db.get(User, x.assignee_id).name if x.assignee_id and db.get(User, x.assignee_id) else "Unassigned", x.priority, x.due_date.isoformat() if x.due_date else "—", f"{x.status} / {x.verification or 'unverified'}"]),
        ("Approval history", approvals, ["Decision", "Reviewer", "Comments", "Date"],
         lambda x: [x.decision, db.get(User, x.reviewer_id).name if db.get(User, x.reviewer_id) else "—", x.comments or "—", x.created_at.isoformat() if x.created_at else "—"]),
    ]:
        story.append(Paragraph(title, styles["Heading2"]))
        body = [headings] + [build_row(item) for item in items]
        if len(body) == 1:
            body.append(["No records"] + [""] * (len(headings)-1))
        widths = [260*mm/len(headings)] * len(headings)
        section_table = Table(body, repeatRows=1, colWidths=widths)
        section_table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#333333")), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                                           ("GRID", (0,0), (-1,-1), .3, colors.HexColor("#BBBBBB")), ("FONTSIZE", (0,0), (-1,-1), 7),
                                           ("VALIGN", (0,0), (-1,-1), "TOP"), ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F5F5F5")])]))
        story.extend([section_table, Spacer(1, 7)])
    if ev.remarks:
        story.extend([Paragraph("Evaluator remarks", styles["Heading2"]), Paragraph(escape(ev.remarks), styles["BodyText"])])
    doc.build(story)
    return Response(output.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={ev.evaluation_number}-report.pdf"})


@router.get("/audit")
def audit_events(db: Session = Depends(get_db), user: User = Depends(require_roles(ADMIN, "Manufacturing Manager"))):
    return db.scalars(select(AuditEvent).where(AuditEvent.organization_id == user.organization_id).order_by(AuditEvent.created_at.desc()).limit(500)).all()
