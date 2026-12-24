"""Pool headline evidence across scored rows."""

from phai_eval.contracts.scoring.headline import (
    finite_number,
    validate_headline,
    validate_headline_evidence,
)


def _unavailable(item, reason):
    return {
        **item,
        "value": None,
        "numerator": None,
        "denominator": None,
        "unavailable_reason": reason,
    }


def _pool(rows, definition, *, reason=None):
    item = {"kind": "pooled_ratio", "name": definition["name"]}
    numerator = denominator = 0
    if reason:
        return _unavailable(item, reason)
    try:
        for row in rows:
            if row.get("category") != "scored" or not finite_number(row.get("reward")):
                continue
            pair = validate_headline_evidence(
                row.get("headline_metrics"), [definition], row.get("subset")
            )
            numerator += pair[definition["numerator"]]
            denominator += pair[definition["denominator"]]
        if not finite_number(numerator) or not finite_number(denominator):
            return _unavailable(item, "headline count totals overflow")
    except (ValueError, OverflowError) as error:
        return _unavailable(item, str(error))
    item.update(
        value=numerator / denominator if denominator else None,
        numerator=numerator,
        denominator=denominator,
    )
    if not denominator:
        item["unavailable_reason"] = "no scored evidence"
    return item


def project_headline(aggregate, rows, headline):
    """Pool exactly the effective rows selected by the aggregate caller."""
    if headline is None:
        return aggregate
    aggregate["headline_declared"] = True
    try:
        headline = validate_headline(headline)
    except ValueError as error:
        aggregate["overall"]["headline"] = [
            _unavailable(
                {"kind": "pooled_ratio", "name": "headline"},
                f"invalid headline declaration: {error}",
            )
        ]
        return aggregate
    rows = list(rows)
    scopes = {}
    for row in rows:
        scopes.setdefault(row.get("subset"), []).append(row)
    if "subset" not in headline[0]:
        definition = headline[0]
        aggregate["overall"]["headline"] = [_pool(rows, definition)]
        for subset, selected in scopes.items():
            scope = aggregate["unassigned"] if subset is None else aggregate["subsets"][subset]
            scope["headline"] = [_pool(selected, definition)]
    else:
        declared = {entry["subset"] for entry in headline}
        unmatched = any(
            row.get("category") == "scored"
            and finite_number(row.get("reward"))
            and row.get("subset") not in declared
            for row in rows
        )
        overall = []
        for definition in headline:
            subset = definition["subset"]
            if subset not in scopes and not unmatched:
                continue
            item = _pool(
                scopes.get(subset, []),
                definition,
                reason="headline scored row has no matching declared subset" if unmatched else None,
            )
            overall.append({**item, "subset": subset})
            if subset in aggregate["subsets"]:
                aggregate["subsets"][subset]["headline"] = [item]
        aggregate["overall"]["headline"] = overall
    return aggregate
