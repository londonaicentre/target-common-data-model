# /// script
# requires-python = ">=3.10"
# dependencies = ["linkml-runtime==1.11.1"]
# ///
"""Generate SQLMesh Python-model data definitions from the LinkML CDM spec.

For each cdm/<resource>.yaml, resolve the import closure (core slots + enums)
via LinkML SchemaView and emit sqlmesh_metadata/models/gold/<resource>.py.
Each file is the contract a consumer spreads into a Python model's @model
decorator; the model kind and execute function stay in the consumer project.

Per model:
  * columns, in table order, typed as DuckDB structured types (§5) -
    STRUCT(...) and T[] spelt out in full, never untyped JSON
  * column_descriptions
  * grain on the identifier
  * audits: unique_values on the identifier, not_null on identifier and
    required columns, accepted_values on enum columns. Arguments are sqlglot
    expressions, which a Python model requires
  * COLUMN_META for FHIR lineage (fhir_path / fhir_type / value_set /
    replaces_value_set / object_class / key_fields). SQLMesh has no
    per-column meta argument, so this sits beside the decorator payload
  * REFERENCES for foreign keys (§10). SQLMesh has no built-in
    relationships audit, so these are not audits

Usage:  uv run scripts/generate_sqlmesh.py [OUTPUT_ROOT]   (default: sqlmesh_metadata/)
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

from linkml_runtime import SchemaView

REPO = Path(__file__).parent.parent
CDM = REPO / "cdm"
NON_RESOURCE = {"core", "enums", "datatypes"}   # shared slots/types, enums, Coding classes - not resource tables
SCHEMA = "gold"
DIALECT = "duckdb"

# LinkML range -> DuckDB scalar type for SQLMesh column contracts.
TYPE_MAP = {
    "string": "VARCHAR", "uri": "VARCHAR",
    "boolean": "BOOLEAN", "date": "DATE",
    "datetime": "TIMESTAMP", "TimestampNtz": "TIMESTAMP",
    "integer": "BIGINT", "decimal": "DOUBLE",
}


def ann(el, key):
    """Read an annotation value off a slot/class, or None."""
    a = getattr(el, "annotations", None) or {}
    try:
        if key in a:
            return getattr(a[key], "value", a[key])
    except TypeError:
        pass
    return None


def spec_paths() -> list[Path]:
    """Every resource schema: generated ones in cdm/, then hand-authored
    extension tables in cdm/extensions/ (CONVENTIONS.md "Extension tables")."""
    generated = sorted(p for p in CDM.glob("*.yaml") if p.stem.lower() not in NON_RESOURCE)
    return generated + sorted((CDM / "extensions").glob("*.yaml"))


def table_name(sv: SchemaView, cls_name: str) -> str:
    """The table a class becomes: its `table_name` annotation, else its name lowercased."""
    name = ann(sv.get_class(cls_name), "table_name")
    return str(name) if name else cls_name.lower()


def one_line(text):
    return " ".join((text or "").split())


def column_order(sv: SchemaView, cls_name: str) -> list[str]:
    """Own attributes first, referenced (shared) slots such as meta_* last."""
    cls = sv.get_class(cls_name)
    return list(cls.attributes or {}) + list(cls.slots or [])


def physical_type(sv: SchemaView, slot, enums, classes) -> str:
    """The declared DuckDB type of a slot, spelt out in full (§5).

    An inlined class is `STRUCT(field TYPE, ...)` and a repeating slot is
    `TYPE[]`, recursively, so a column's shape is fixed by the schema rather
    than discovered from the data.
    """
    rng = slot.range or "string"
    if rng in classes and slot.inlined is False:
        inner = "VARCHAR"              # a reference holds the target id (§2)
    elif rng in classes:
        fields = [f for f in sv.class_induced_slots(rng) if not f.identifier]
        inner = "STRUCT(" + ", ".join(
            f"{f.name} {physical_type(sv, f, enums, classes)}" for f in fields
        ) + ")"
    elif rng in enums:
        inner = "VARCHAR"              # coded value
    else:
        inner = TYPE_MAP.get(rng, "VARCHAR")
    return f"{inner}[]" if slot.multivalued else inner


def nested_classes(sv: SchemaView, defined: list[str]) -> set[str]:
    """Classes reached as the range of a slot - i.e. structure, not a table.

    Covers both arrays of objects (multivalued, §5) and inlined 0..1 structs
    such as `period {start, end}`: each is a column on its parent, so neither
    is a model in its own right. What remains is the resource table.

    A reference (§10) is excluded: its range is the target class, but it holds
    that class's identifier rather than nesting it, so the target is a table in
    its own right and not structure belonging to this one.
    """
    classes = set(sv.all_classes())
    out = set()
    for cn in defined:
        for slot in sv.class_induced_slots(cn):
            if slot.range in classes and slot.inlined is not False:
                out.add(slot.range)
    return out


def build_column(sv: SchemaView, cls_name: str, slot_name: str, enums, classes) -> dict:
    slot = sv.induced_slot(slot_name, cls_name)
    rng = slot.range or "string"
    # A reference (CONVENTIONS.md §10) is a class-ranged slot that is NOT
    # inlined: it holds the target's identifier. An inlined class-ranged slot
    # is a nested object living in this table, and points at nothing.
    is_reference = rng in classes and slot.inlined is False
    is_object = rng in classes and not is_reference

    meta = {}
    for key in ("fhir_path", "fhir_type", "value_set", "replaces_value_set", "key_fields"):
        val = ann(slot, key)
        if val is not None:
            meta[key] = str(val)
    if is_object:
        meta["object_class"] = rng

    reference = None
    if is_reference:
        target = ann(slot, "fk_target") or rng
        ident = sv.get_identifier_slot(target)
        reference = {
            "to": f"{SCHEMA}.{target.lower()}",
            "field": ident.name if ident else "id",
        }

    enum_values = list(sv.get_enum(rng).permissible_values) if rng in enums else None

    return {
        "name": slot.name,
        "data_type": physical_type(sv, slot, enums, classes),
        "description": one_line(slot.description) if slot.description else "",
        "identifier": bool(slot.identifier),
        "required": bool(slot.required),
        "enum_values": enum_values,
        "meta": meta,
        "reference": reference,
    }


def build_model(sv: SchemaView, cls_name: str) -> dict:
    enums = set(sv.all_enums())
    classes = set(sv.all_classes())
    cls = sv.get_class(cls_name)
    columns = [build_column(sv, cls_name, name, enums, classes) for name in column_order(sv, cls_name)]
    grain = [c["name"] for c in columns if c["identifier"]]
    return {
        "name": f"{SCHEMA}.{table_name(sv, cls_name)}",
        "description": one_line(cls.description),
        "grain": grain,
        "columns": columns,
    }


def render_str_dict(name: str, anno: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return f"{name}: {anno} = {{}}"
    lines = [f"{name}: {anno} = {{"]
    for key, value in mapping.items():
        lines.append(f"    {key!r}: {value!r},")
    lines.append("}")
    return "\n".join(lines)


def render_nested_dict(name: str, anno: str, mapping: dict[str, dict[str, str]]) -> str:
    if not mapping:
        return f"{name}: {anno} = {{}}"
    lines = [f"{name}: {anno} = {{"]
    for key, inner in mapping.items():
        body = ", ".join(f"{k!r}: {v!r}" for k, v in inner.items())
        lines.append(f"    {key!r}: {{{body}}},")
    lines.append("}")
    return "\n".join(lines)


def render_audit_value(value) -> str:
    """Column names become to_column() calls; accepted codes stay string literals.

    A Python model converts bare strings into SQL literals, so a column has to
    be an expression or the audit compares against the name rather than the column.
    """
    if isinstance(value, str):
        return f"exp.to_column({value!r})"
    if isinstance(value, list):
        calls = [f"exp.to_column({name!r})" for name in value]
        if len(calls) == 1:
            return f"[{calls[0]}]"
        inner = ",\n            ".join(calls)
        return "[\n            " + inner + ",\n        ]"
    codes = [repr(code) for code in value]
    if len(codes) == 1:
        return f"({codes[0]},)"
    inner = ",\n            ".join(codes)
    return "(\n            " + inner + ",\n        )"


def render_audits(audits: list[tuple[str, dict]]) -> str:
    if not audits:
        return "AUDITS: list = []"
    lines = ["AUDITS: list = ["]
    for kind, args in audits:
        lines.append(f"    ({kind!r}, {{")
        for arg, value in args.items():
            lines.append(f"        {arg!r}: {render_audit_value(value)},")
        lines.append("    }),")
    lines.append("]")
    return "\n".join(lines)


def audits_for(columns: list[dict]) -> list[tuple[str, dict]]:
    """unique_values, not_null, and accepted_values, in column order."""
    audits = []
    identifiers = [c["name"] for c in columns if c["identifier"]]
    for name in identifiers:
        audits.append(("unique_values", {"columns": [name]}))
    required = [c["name"] for c in columns if c["identifier"] or c["required"]]
    if required:
        audits.append(("not_null", {"columns": required}))
    for col in columns:
        if col["enum_values"]:
            audits.append(("accepted_values", {
                "column": col["name"],
                "is_in": tuple(col["enum_values"]),
            }))
    return audits


def render_model(model: dict, source_name: str) -> str:
    columns = model["columns"]
    grain = model["grain"]
    descriptions = {c["name"]: c["description"] for c in columns if c["description"]}
    meta = {c["name"]: c["meta"] for c in columns if c["meta"]}
    references = {c["name"]: c["reference"] for c in columns if c["reference"]}
    audits = audits_for(columns)

    grain_literal = "None" if not grain else (repr(grain[0]) if len(grain) == 1 else repr(grain))
    model_keys = [
        ('"name"', "NAME"),
        ('"dialect"', "DIALECT"),
    ]
    if model["description"]:
        model_keys.append(('"description"', "DESCRIPTION"))
    if grain:
        model_keys.append(('"grain"', "GRAIN"))
    model_keys.append(('"columns"', "COLUMNS"))
    if descriptions:
        model_keys.append(('"column_descriptions"', "COLUMN_DESCRIPTIONS"))
    if audits:
        model_keys.append(('"audits"', "AUDITS"))
    model_body = ",\n".join(f"    {key}: {value}" for key, value in model_keys)

    imports = "from __future__ import annotations\n"
    if audits:
        imports += "\nfrom sqlglot import exp\n"

    return f"""# AUTO-GENERATED by scripts/generate_sqlmesh.py - DO NOT EDIT.
# Source of truth: {source_name}. Regenerate with: uv run scripts/generate_sqlmesh.py
\"\"\"Data definition for the SQLMesh Python model {model["name"]}.

Spread MODEL into ``@model``. The model kind and ``execute`` function belong
to the consumer: this file is the contract, not the transformation.

    from sqlmesh import model
    from sqlmesh.core.model.kind import ModelKindName

    @model(**MODEL, kind=dict(name=ModelKindName.FULL))
    def execute(context, start, end, execution_time, **kwargs):
        ...

COLUMN_META is the FHIR lineage. SQLMesh has no per-column meta argument.
REFERENCES is the foreign keys. SQLMesh has no built-in relationships audit.
Audit arguments are sqlglot expressions, which a Python model requires.
\"\"\"
{imports}
NAME = {model["name"]!r}
DESCRIPTION = {model["description"]!r}
DIALECT = {DIALECT!r}
GRAIN = {grain_literal}

{render_str_dict("COLUMNS", "dict[str, str]", {c["name"]: c["data_type"] for c in columns})}

{render_str_dict("COLUMN_DESCRIPTIONS", "dict[str, str]", descriptions)}

{render_audits(audits)}

{render_nested_dict("COLUMN_META", "dict[str, dict[str, str]]", meta)}

{render_nested_dict("REFERENCES", "dict[str, dict[str, str]]", references)}

MODEL: dict = {{
{model_body},
}}
"""


def main(outroot: Path) -> None:
    models_dir = outroot / "models" / SCHEMA
    models_dir.mkdir(parents=True, exist_ok=True)
    written = 0

    for spec_path in spec_paths():
        sv = SchemaView(str(spec_path))
        defined = list(sv.all_classes(imports=False))
        nested = nested_classes(sv, defined)
        mains = [c for c in defined if c not in nested]

        for cls_name in mains:
            model = build_model(sv, cls_name)
            text = render_model(model, spec_path.relative_to(REPO).as_posix())
            ast.parse(text)
            path = models_dir / f"{model['name'].split('.')[-1]}.py"
            path.write_text(text, encoding="utf-8", newline="\n")
            n = len(model["columns"])
            n_audits = len(audits_for(model["columns"]))
            print(f"  wrote models/{SCHEMA}/{path.name}  ({n} columns, {n_audits} audits)")
            written += 1

    print(f"\n{written} models")


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "sqlmesh_metadata"
    main(out)
