"""Guard text leaves without serializing an entire tool call into a string."""

from ..policy import PrivacyViolation


def protect(client, value, target, destination=None, *, protect_keys=False):
    def visit(item):
        if isinstance(item, str):
            return client.guard(item, target=target, destination=destination).require()
        if type(item) in (int, float):
            # A placeholder cannot replace a numeric field without changing its schema.
            if visit(str(item)) != str(item):
                raise PrivacyViolation("sensitive_numeric_field")
            return item
        if item is None or type(item) is bool:
            return item
        if isinstance(item, list):
            return [visit(v) for v in item]
        if isinstance(item, dict) and all(isinstance(k, str) for k in item):
            return {(visit(k) if protect_keys else k): visit(v) for k, v in item.items()}
        raise PrivacyViolation("unsupported_content")

    return visit(value)


def model_arguments(client, args, name, target, destination):
    # Evaluate explicit tool denials before output masking can hide a match.
    if target == "model.output" and any(
        "tool.input" in r.targets and r.action in ("block", "drop") for r in client.policy.policies
    ):
        protect(client, args, "tool.input", name)
    return protect(client, args, target, destination)
