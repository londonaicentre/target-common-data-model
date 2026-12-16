# /// script
# requires-python = ">=3.10"
# dependencies = ["linkml-runtime==1.11.1", "pyyaml==6.0.3"]
# ///
"""Generate dbt model contract YAML from the LinkML CDM spec.

For each cdm/<resource>.yaml, resolve the import closure (core slots + enums)
via LinkML SchemaView and emit dbt_metadata/models/gold/<resource>/<resource>.yml -
mirroring the consumer (lgt_phm) directory layout so delivery is a straight copy.

Per model:
  * data_type on every column
  * not_null / unique expressed as data_tests on identifier/required slots
  * accepted_values with values nested under `arguments:` (binding_strength
    severity is implemented but commented out for now)
  * relationships (foreign-key) tests on class-typed reference columns
  * FHIR lineage in `meta` (fhir_path / fhir_type / value_set /
    replaces_value_set) - the meta block is omitted entirely for CDM-derived
    columns that have none
  * own columns first, shared provenance slots (meta_*) last

Inlined classes - arrays of objects (§5) and 0..1 structs alike - are columns
on their parent, declared with their full Snowflake structured type, e.g.
`array(object(system varchar, code varchar, ...))`, never VARIANT. The LinkML
class behind the column is surfaced as meta.object_class.

Usage:  uv run scripts/generate_dbt_yaml.py [OUTPUT_ROOT]   (default: dbt_metadata/)
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml
from linkml_runtime import SchemaView

REPO = Path(__file__).parent.parent
CDM = REPO / "cdm"
NON_RESOURCE = {"core", "enums", "datatypes"}   # shared slots/types, enums, Coding classes - not resource tables

# LinkML range -> Snowflake/dbt data_type. TimestampNtz -> timestamp_ntz per the spec.
TYPE_MAP = {
    "string": "varchar", "uri": "varchar",
    "boolean": "boolean", "date": "date",
    "datetime": "timestamp_ntz", "TimestampNtz": "timestamp_ntz",
    "integer": "number", "decimal": "number",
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
    """The declared Snowflake type of a slot, spelt out in full (§5).

    Nothing is VARIANT: an inlined class is `object(field type, ...)` and a
    repeating slot is `array(...)`, recursively, so a column's shape is fixed by
    the schema rather than discovered from the data. Mirrors physical_type in
    generate_erd.py.
    """
    rng = slot.range or "string"
    if rng in classes and slot.inlined is False:
        inner = "varchar"              # a reference holds the target id (§2)
    elif rng in classes:
        fields = [f for f in sv.class_induced_slots(rng) if not f.identifier]
        inner = "object(" + ", ".join(
            f"{f.name} {physical_type(sv, f, enums, classes)}" for f in fields
        ) + ")"
    elif rng in enums:
        inner = "varchar"              # coded value
    else:
        inner = TYPE_MAP.get(rng, "varchar")
    return f"array({inner})" if slot.multivalued else inner


def build_column(sv: SchemaView, cls_name: str, slot_name: str, enums, classes) -> dict:
    slot = sv.induced_slot(slot_name, cls_name)
    rng = slot.range or "string"
    # A reference (CONVENTIONS.md §10) is a class-ranged slot that is NOT
    # inlined: it holds the target's identifier. An inlined class-ranged slot
    # is a nested object living in this table, and points at nothing.
    is_reference = rng in classes and slot.inlined is False
    is_object = rng in classes and not is_reference

    data_type = physical_type(sv, slot, enums, classes)

    col = {"name": slot.name, "data_type": data_type}
    if slot.description:
        col["description"] = one_line(slot.description)

    tests = []
    if slot.identifier:
        tests += ["unique", "not_null"]
    elif slot.required:
        tests += ["not_null"]
    if rng in enums:
        codes = list(sv.get_enum(rng).permissible_values)
        av = {"accepted_values": {"arguments": {"values": codes}}}
        # binding_strength -> warn severity: commented out for now.
        # if ann(slot, "binding_strength") in ("extensible", "preferred", "example"):
        #     av["accepted_values"]["config"] = {"severity": "warn"}
        tests.append(av)
    # relationships (foreign-key) test on reference columns (§10). Only a
    # single-valued reference is testable: a repeating one is an array of ids,
    # which dbt's relationships test cannot compare against a target column.
    elif is_reference and not slot.multivalued:
        # foreign key -> referential-integrity test against the target model
        target = sv.get_identifier_slot(rng)
        tests.append({"relationships": {"arguments": {
            "to": f"ref('{rng.lower()}')",
            "field": target.name if target else "id",
        }}})
    if tests:
        col["data_tests"] = tests

    # meta - only emit keys that exist; drop the block entirely if nothing to say
    meta = {}
    for key in ("fhir_path", "fhir_type", "value_set", "replaces_value_set"):
        val = ann(slot, key)
        if val is not None:
            meta[key] = val
    if is_object:
        meta["object_class"] = rng
    if meta:
        col["meta"] = meta

    return col


def build_model(sv: SchemaView, cls_name: str) -> dict:
    enums = set(sv.all_enums())
    classes = set(sv.all_classes())
    cls = sv.get_class(cls_name)
    columns = [build_column(sv, cls_name, name, enums, classes) for name in column_order(sv, cls_name)]
    return {"name": table_name(sv, cls_name), "description": one_line(cls.description), "columns": columns}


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


def main(outroot: Path) -> None:
    for spec_path in spec_paths():
        sv = SchemaView(str(spec_path))
        defined = list(sv.all_classes(imports=False))
        nested = nested_classes(sv, defined)
        mains = [c for c in defined if c not in nested]
        doc = {"models": [build_model(sv, c) for c in mains]}
        # The folder is named after the resource's own table; an extension
        # schema's table comes from its `table_name` annotation.
        res = spec_path.stem.lower()
        if all(m["name"] != res for m in doc["models"]):
            res = doc["models"][0]["name"]

        outdir = outroot / "models" / "gold" / res
        outdir.mkdir(parents=True, exist_ok=True)
        path = outdir / f"{res}.yml"
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(
                "# AUTO-GENERATED by the target-common-data-model (CDM) spec repo - DO NOT EDIT.\n"
                f"# Source of truth: {spec_path.relative_to(REPO)} in that repo. Regenerate there; edits here are overwritten.\n"
            )
            yaml.safe_dump(doc, f, sort_keys=False, default_flow_style=False, allow_unicode=True, width=100)
        # Report the resource's own model, which is not necessarily first.
        main_model = next(
            (m for m in doc["models"] if m["name"] == res), doc["models"][0]
        )
        n = len(main_model["columns"])
        print(
            f"  wrote models/gold/{res}/{res}.yml  "
            f"({n} columns, {len(doc['models'])} models)"
        )


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "dbt_metadata"
    main(out)
