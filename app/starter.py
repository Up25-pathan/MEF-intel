from sqlalchemy import select
from sqlalchemy.orm import Session
from uuid import uuid4
from .models import KPIDefinition, Process, Template

PROCESSES = [
    ("Milling", "Feed rate, spindle speed, cutting force and material removal rate"),
    ("Turning", "Cutting speed, depth of cut, tool wear and cycle time"),
    ("Drilling", "Drilling time, hole accuracy, tool life and hole quality"),
    ("Grinding", "Surface finish, grinding time and dimensional accuracy"),
    ("Assembly", "Assembly time, rejection rate and productivity"),
    ("Inspection", "Dimensional accuracy, tolerance compliance and defect rate"),
]

# Reusable definitions only; installing this catalog creates no organization assets,
# users, evaluation records, measurements, or example performance values.
KPIS = [
    ("Cycle time", "Productivity", "sec", None, "lower", 1, False, None, None),
    ("Defect rate", "Quality", "%", None, "lower", 1, True, None, None),
    ("Machine availability", "Machine performance", "%", None, "higher", 1, False, None, None),
    ("Spindle utilization", "Machine performance", "%", None, "higher", 1, False, None, None),
    ("Downtime", "Machine performance", "hr", None, "lower", 1, False, None, None),
    ("Material removal rate", "Process efficiency", "cm3/min", None, "higher", 1, False, None, None),
    ("Cutting force", "Process efficiency", "N", None, "lower", 1, False, None, None),
    ("Surface roughness", "Quality", "µm", None, "lower", 1, False, None, None),
    ("Dimensional error", "Quality", "mm", None, "lower", 1, False, None, None),
    ("Energy per part", "Sustainability", "kWh", None, "lower", .75, False, None, None),
    ("Tool life", "Tool performance", "parts", None, "higher", .75, False, None, None),
    ("Tool wear", "Tool performance", "mm", None, "lower", 1, False, None, None),
    ("Production rate", "Productivity", "parts/hr", None, "higher", 1, False, None, None),
    ("Cost per unit", "Cost", "USD/part", None, "lower", 1, False, None, None),
    ("Labor cost per unit", "Cost", "USD/part", None, "lower", 1, False, None, None),
    ("Material waste", "Sustainability", "%", None, "lower", .75, False, None, None),
    ("Grinding time", "Productivity", "sec", None, "lower", 1, False, None, None),
    ("Drilling time", "Productivity", "sec", None, "lower", 1, False, None, None),
    ("Hole accuracy error", "Quality", "mm", None, "lower", 1, False, None, None),
    ("Assembly time", "Productivity", "sec", None, "lower", 1, False, None, None),
    ("Safety incidents", "Safety", "count", None, "lower", 2, True, None, None),
    ("Replacement frequency", "Tool performance", "replacements/shift", None, "lower", .75, False, None, None),
]

TEMPLATES = [
    ("CNC Milling Evaluation", "Machining", "Milling", [["Machine Performance", ["Machine availability", "Spindle utilization", "Downtime"]], ["Machining Performance", ["Cycle time", "Material removal rate", "Cutting force"]], ["Quality Performance", ["Surface roughness", "Dimensional error", "Defect rate"]], ["Cost & Efficiency", ["Energy per part", "Cost per unit", "Tool life"]]]),
    ("CNC Turning Evaluation", "Machining", "Turning", [["Machine Performance", ["Machine availability", "Downtime"]], ["Turning Performance", ["Cycle time", "Tool wear", "Tool life"]], ["Quality Performance", ["Surface roughness", "Dimensional error", "Defect rate"]]]),
    ("CNC Drilling Evaluation", "Machining", "Drilling", [["Drilling Performance", ["Drilling time", "Tool life"]], ["Quality Performance", ["Hole accuracy error", "Defect rate"]], ["Efficiency", ["Machine availability", "Energy per part"]]]),
    ("Grinding Evaluation", "Machining", "Grinding", [["Grinding Performance", ["Grinding time", "Machine availability"]], ["Quality Performance", ["Surface roughness", "Dimensional error", "Defect rate"]], ["Efficiency", ["Energy per part"]]]),
    ("Machine Performance Evaluation", "Machine", None, [["Availability & Utilization", ["Machine availability", "Spindle utilization"]], ["Losses", ["Downtime", "Energy per part"]], ["Safety", ["Safety incidents"]]]),
    ("Production Efficiency Evaluation", "Productivity", None, [["Production", ["Production rate", "Cycle time"]], ["Machine Performance", ["Machine availability", "Downtime"]], ["Quality", ["Defect rate"]]]),
    ("Product Quality Evaluation", "Quality", "Inspection", [["Inspection Results", ["Dimensional error", "Surface roughness"]], ["Defects", ["Defect rate"]]]),
    ("Manufacturing Cost Evaluation", "Cost", None, [["Unit Economics", ["Cost per unit", "Labor cost per unit"]], ["Resource Use", ["Energy per part", "Material waste"]]]),
    ("Tool Performance Evaluation", "Tooling", None, [["Tool Life & Wear", ["Tool life", "Tool wear"]], ["Production Impact", ["Cycle time", "Replacement frequency"]]]),
    ("General Manufacturing Assessment", "General", None, [["Productivity", ["Production rate", "Cycle time"]], ["Quality", ["Defect rate"]], ["Machine", ["Machine availability"]], ["Cost", ["Cost per unit"]], ["Safety", ["Safety incidents"]]]),
]


def install_starter_library(db: Session, organization_id: str, user_id: str):
    existing = db.scalar(select(Template.id).where(Template.organization_id == organization_id).limit(1))
    existing_kpi = db.scalar(select(KPIDefinition.id).where(KPIDefinition.organization_id == organization_id).limit(1))
    if existing or existing_kpi:
        return False
    process_map = {}
    for name, description in PROCESSES:
        row = Process(organization_id=organization_id, name=name, description=description)
        db.add(row)
        process_map[name] = row
    kpi_map = {}
    for name, category, unit, target, direction, weight, mandatory, minimum, maximum in KPIS:
        row = KPIDefinition(organization_id=organization_id, kpi_key=str(uuid4()), name=name, version=1, category=category, unit=unit,
                            target=target, direction=direction, weight=weight, mandatory=mandatory,
                            minimum=minimum, maximum=maximum, active=True)
        db.add(row)
        kpi_map[name] = row
    db.flush()
    for name, category, process, sections in TEMPLATES:
        normalized = [{"name": section, "instructions": None,
                       "kpis": [{"key": kpi_map[k].id, "definition_key": kpi_map[k].kpi_key, "version": kpi_map[k].version, "name": kpi_map[k].name,
                                  "category": kpi_map[k].category, "unit": kpi_map[k].unit,
                                  "input_type": kpi_map[k].input_type, "minimum": kpi_map[k].minimum,
                                  "maximum": kpi_map[k].maximum, "target": kpi_map[k].target,
                                  "direction": kpi_map[k].direction, "weight": kpi_map[k].weight,
                                  "mandatory": kpi_map[k].mandatory, "formula": kpi_map[k].formula}
                                 for k in names]} for section, names in sections]
        db.add(Template(organization_id=organization_id, template_key=f"starter-{name.lower().replace(' ', '-')}",
                        version=1, name=name, category=category,
                        process_id=process_map[process].id if process else None, evaluation_type="Complete",
                        sections=normalized, scoring_method="weighted", approval_required=False,
                        status="published", created_by=user_id))
    return True
