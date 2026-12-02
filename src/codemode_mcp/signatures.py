TYPES = dict(
    string="str",
    integer="int",
    number="float",
    boolean="bool",
    object="dict",
    array="list",
    null="None",
)


def typename(schema, root=None, seen=()):
    if not isinstance(schema, dict):
        return "Any" if schema else "Never"
    root = schema if root is None else root
    ref = schema.get("$ref", "")
    if ref.startswith("#/") and ref not in seen:
        target = root
        for segment in ref[2:].split("/"):
            target = target.get(segment.replace("~1", "/").replace("~0", "~"), {})
        return typename(target, root, (*seen, ref))
    for key in ("oneOf", "anyOf"):
        if key in schema:
            return "|".join(sorted({typename(s, root, seen) for s in schema[key]}))
    kind = schema.get("type")
    if isinstance(kind, list):
        return "|".join(sorted(TYPES.get(k, "Any") for k in kind))
    if kind == "array" and "items" in schema:
        return f"list[{typename(schema['items'], root, seen)}]"
    if not kind and ("const" in schema or schema.get("enum")):
        values = [schema["const"]] if "const" in schema else schema["enum"]
        return "|".join(
            sorted({"None" if v is None else type(v).__name__ for v in values})
        )
    return TYPES.get(kind, "Any")


def signature(name, schema):
    required = schema.get("required", [])
    parts = [
        f"{k}{'' if k in required else '?'}:{typename(v, schema)}"
        for k, v in sorted(
            schema.get("properties", {}).items(),
            key=lambda item: (item[0] not in required, item[0]),
        )
    ]
    return f"{name}({', '.join(parts)})"
