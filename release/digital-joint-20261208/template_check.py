"""Compare a submitted template with the API server's stored representation."""
import copy


def normalized(template):
    result = copy.deepcopy(template)
    for volume in result.get("spec", {}).get("volumes", []):
        if "configMap" in volume:
            volume["configMap"].setdefault("defaultMode", 0o644)
    return result


def same(a, b):
    return normalized(a) == normalized(b)


def differences(a, b, path="template"):
    if type(a) is not type(b):
        yield path
    elif isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            # Annotation names can contain free-form strings. Report only the
            # enclosing field for annotations and never include scalar values.
            if path.endswith(".annotations"):
                if a != b:
                    yield path
                break
            if k not in a or k not in b:
                yield path + "." + k
            else:
                yield from differences(a[k], b[k], path + "." + k)
    elif isinstance(a, list):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from differences(x, y, f"{path}[{i}]")
        if len(a) != len(b):
            yield path + ".length"
    elif a != b:
        yield path


def explain(expected, actual):
    if expected == actual:
        return "TEMPLATE_EXACT"
    if same(expected, actual):
        return "TEMPLATE_DEFAULTS_OK ConfigMap.defaultMode=0644"
    return "TEMPLATE_DIFF " + ", ".join(dict.fromkeys(differences(normalized(expected), normalized(actual))))[:1800]
