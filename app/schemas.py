from datetime import datetime
from pydantic import BaseModel, ConfigDict, EmailStr, Field


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Login(BaseModel):
    organization: str = Field(min_length=1, max_length=180)
    email: EmailStr
    password: str


class UserCreate(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=180)
    password: str = Field(min_length=12, max_length=128)
    role: str


class UserOut(ORMModel):
    id: str
    email: EmailStr
    name: str
    role: str
    active: bool


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class RegistryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    description: str | None = None
    address: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    category: str | None = None
    machine_type: str | None = None
    installed_power_kw: float | None = Field(default=None, ge=0)
    capacity: str | None = None
    facility_id: str | None = None
    status: str = "Operational"
    code: str | None = None
    parameters: list = Field(default_factory=list)


class KPIIn(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    description: str | None = None
    category: str
    unit: str
    input_type: str = "number"
    minimum: float | None = None
    maximum: float | None = None
    target: float | None = None
    direction: str = "higher"
    weight: float = Field(default=1, ge=0)
    mandatory: bool = False
    processes: list[str] = Field(default_factory=list)
    formula: dict | None = None


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    category: str
    process_id: str | None = None
    evaluation_type: str = "Complete"
    sections: list[dict]
    scoring_method: str = "weighted"
    approval_required: bool = False


class EvaluationIn(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    company: str | None = None
    facility_id: str | None = None
    department: str | None = None
    product_id: str | None = None
    process_id: str | None = None
    machine_id: str | None = None
    evaluation_date: datetime | None = None
    evaluation_type: str = "Complete"
    template_id: str


class MeasurementIn(BaseModel):
    kpi_key: str
    value: float | None
    unit: str
    measured_at: datetime | None = None
    sample_count: int = Field(default=1, ge=1)
    source: str = "manual"
    metadata_json: dict = Field(default_factory=dict)


class InspectionIn(BaseModel):
    characteristic: str
    nominal: float | None = None
    lower_spec: float | None = None
    upper_spec: float | None = None
    unit: str
    values: list[float] = Field(default_factory=list)


class DefectIn(BaseModel):
    category: str
    quantity: int = Field(default=1, ge=1)
    disposition: str = "unreviewed"
    notes: str | None = None


class ActionIn(BaseModel):
    evaluation_id: str
    finding: str
    evidence: dict = Field(default_factory=dict)
    root_cause: str | None = None
    recommended_action: str
    assignee_id: str | None = None
    priority: str = "medium"
    due_date: datetime | None = None
    status: str = "open"
    verification: str | None = None


class ActionPatch(BaseModel):
    finding: str | None = None
    evidence: dict | None = None
    root_cause: str | None = None
    recommended_action: str | None = None
    assignee_id: str | None = None
    priority: str | None = None
    due_date: datetime | None = None
    status: str | None = None
    verification: str | None = None


class ApprovalIn(BaseModel):
    decision: str
    comments: str | None = None


class ComparisonIn(BaseModel):
    evaluation_ids: list[str] = Field(min_length=2, max_length=10)
