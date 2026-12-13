"""Read IATI activity data out of the outline the XML converter produces.

Why this exists
---------------
The ontology has carried IATI types (``IATIActivity``, ``IATITransaction``,
``IATILocation``) and, after the vocabulary was derived from UNHCR's published
export, the properties an activity actually states. None of it produced a fact.
The deterministic extractor reads Markdown tables and typed headings; the IATI
export is rendered as a nested bullet outline, so 124 activities, 4,552
transactions and 2,509 sector shares reached the graph as nothing at all.

This pass closes that gap without a model. ``xml_to_markdown`` writes one
``##`` section per record and one bullet per element, ``- **tag** (attr: value):
text``, with nesting by indentation. That outline is the schema the converter
already understood; reading it back is deterministic and testable, and it works
for any record-oriented XML, not only IATI.

What it produces
----------------
Per activity: one ``IATIActivity`` node keyed by its ``iati-identifier``, the
activity-level attributes as properties, and child nodes for the records it
contains — transactions, indicators, budgets, documents, locations and
recipient countries — each attached by a typed relationship.

What it does not
----------------
It does not invent a node for a value that cannot be one. A sector code is a
share of an activity, not an entity, so it becomes a property of the activity.
A transaction's reference is not a name, so the transaction node is named
"Transaction <ref>". Where a name still cannot stand as a node of its type, the
fact is kept as a property of the activity rather than dropped, and the index
boundary reports whatever survives as rejected.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from app.services.kb.extraction import ExtractionResult, OntologyIndex

# ``- **tag** (attr: value, attr: value): text`` with its indentation.
_BULLET = re.compile(
    r"^(?P<indent>[ \t]*)- \*\*(?P<tag>[A-Za-z0-9:_-]+)\*\*"
    r"(?: \((?P<attrs>[^)]*)\))?(?::[ \t]*(?P<text>.*))?$"
)
_ATTR = re.compile(r"([A-Za-z0-9:_-]+):[ \t]*([^,]*?)(?=,\s[A-Za-z0-9:_-]+:|$)")
_GROUP = re.compile(r"^###\s+(?P<tag>[A-Za-z0-9:_-]+)\s+\(\d+\)")

# Direct activity attributes: tag → (property, attribute).
_ACTIVITY_ATTRS: Dict[str, Tuple[str, str]] = {
    "activity-status": ("activityStatus", "code"),
    "activity-scope": ("activityScopeCode", "code"),
    "collaboration-type": ("collaborationTypeCode", "code"),
    "default-flow-type": ("defaultFlowTypeCode", "code"),
    "default-finance-type": ("defaultFinanceTypeCode", "code"),
    "default-aid-type": ("defaultAidTypeCode", "code"),
    "default-tied-status": ("defaultTiedStatus", "code"),
    "capital-spend": ("capitalSpendPercentage", "percentage"),
    "conditions": ("conditionAttached", "attached"),
    "policy-marker": ("policyMarkerCode", "code"),
    "humanitarian-scope": ("humanitarianScopeCode", "code"),
    "tag": ("tagCode", "code"),
}
# Attributes carried by the iati-activity element itself.
_ROOT_ATTRS: Dict[str, str] = {
    "default-currency": "defaultCurrency",
    "hierarchy": "hierarchyLevel",
    "humanitarian": "isHumanitarian",
    "last-updated-datetime": "lastUpdatedDatetime",
}
# Attributes of a transaction, in the order the ontology names them.
_TRANSACTION_ATTRS = {
    "transaction-type": ("transactionTypeCode", "code"),
    "transaction-date": ("transactionDate", "iso-date"),
    "value": ("transactionValue", "value"),
}
_INDICATOR_ATTRS = {
    "measure": "indicatorMeasure",
    "ascending": "indicatorAscending",
    "aggregation-status": "indicatorAggregationStatus",
}
_BUDGET_PROPS = {
    "period-start": ("budgetPeriodStart", "iso-date"),
    "period-end": ("budgetPeriodEnd", "iso-date"),
    "value": ("budgetValue", "value"),
}
_DOCUMENT_PROPS = {
    "category": ("documentCategoryCode", "code"),
    "language": ("documentLanguageCode", "code"),
    "document-date": ("documentDate", "iso-date"),
}


class _Node:
    __slots__ = ("indent", "tag", "attrs", "text", "children")

    def __init__(self, indent: int, tag: str, attrs: Dict[str, str], text: str) -> None:
        self.indent = indent
        self.tag = tag
        self.attrs = attrs
        self.text = text
        self.children: List["_Node"] = []

    def child(self, tag: str) -> Optional["_Node"]:
        for item in self.children:
            if item.tag == tag:
                return item
        return None

    def narrative(self) -> str:
        """The English narrative under this element, else its first one."""
        narratives = [item for item in self.children if item.tag == "narrative"]
        english = [item for item in narratives if item.attrs.get("lang", "en").startswith("en")]
        for candidate in english + narratives:
            if candidate.text:
                return candidate.text
        return ""


def _attrs(text: str) -> Dict[str, str]:
    return {key: (value or "").strip() for key, value in _ATTR.findall(text or "")}


def _parse_tree(text: str) -> List[_Node]:
    """Bullets of one activity, nested by indentation."""
    roots: List[_Node] = []
    stack: List[_Node] = []
    for raw in (text or "").splitlines():
        if raw.startswith("### "):
            # A repeated group starts a new context. Without this reset, the
            # first bullet of a `### indicator` group was attached to whichever
            # node preceded the heading, so 2,873 indicators were parsed as
            # children of a result and never became nodes.
            stack.clear()
            continue
        match = _BULLET.match(raw)
        if not match:
            continue
        indent = len(match.group("indent").replace("\t", "  "))
        node = _Node(
            indent,
            match.group("tag"),
            _attrs(match.group("attrs") or ""),
            (match.group("text") or "").strip(),
        )
        while stack and stack[-1].indent >= indent:
            stack.pop()
        if stack:
            stack[-1].children.append(node)
        else:
            roots.append(node)
        stack.append(node)
    return roots


def _split_activities(markdown: str) -> List[Tuple[str, List[str]]]:
    """The ``##`` record sections, and any preamble before the first one."""
    activities: List[Tuple[str, List[str]]] = []
    label: Optional[str] = None
    body: List[str] = []
    for line in (markdown or "").splitlines():
        if line.startswith("## ") and not line.startswith("### "):
            if label is not None:
                activities.append((label, body))
            label, body = line[3:].strip(), []
            continue
        if label is not None:
            body.append(line)
    if label is not None:
        activities.append((label, body))
    return activities


def looks_like_iati(markdown: str) -> bool:
    """Whether this is a converted activity record file rather than prose.

    Deliberately narrow: a document that merely mentions IATI is not one. The
    signature is an ``iati-identifier`` bullet inside a ``##`` record section,
    which the converter only produces for a real activity element.
    """
    if "**iati-identifier**" not in (markdown or ""):
        return False
    return "## " in markdown


def _activity_short(identifier: str) -> str:
    """A compact, stable suffix of an activity identifier.

    "XM-DAC-41121-2025-AME-RB" → "AME-RB". Names that embed the whole identifier
    fail the ontology's six-token limit, because each dash-separated group counts
    as a token; the last two groups identify the office and stay readable.
    """
    parts = [part for part in re.split(r"[-_/]", identifier or "") if part]
    return "-".join(parts[-2:]) if parts else "activity"


def _trim_to_tokens(text: str, limit: int = 6) -> str:
    """Cut a phrase down to the ontology's node-name budget."""
    from app.services.kb.entity_validation import tokens

    words = re.sub(r"\s+", " ", (text or "").strip()).split()
    while words and len(tokens(" ".join(words))) > limit:
        words.pop()
    return " ".join(words)[:120]


def _fact(entity: str, entity_type: str, prop: str, value: Any) -> Dict[str, Any]:
    from app.services.kb.extraction import _datatype_for

    text = "" if value is None else str(value)
    return {
        "entity": entity,
        "entity_type": entity_type,
        "property": prop,
        "value": text,
        "datatype": _datatype_for(text, None),
        "fact_date": None,
        "confidence": 0.85,
    }


def _edge(subject: str, subject_type: str, predicate: str, obj: str, obj_type: str) -> Dict[str, Any]:
    return {
        "subject": subject,
        "subject_type": subject_type,
        "predicate": predicate,
        "object": obj,
        "object_type": obj_type,
        "confidence": 0.85,
    }


def extract_iati(
    markdown: str,
    index: OntologyIndex,
    *,
    document_title: str = "",
    ontology_version: int = 0,
) -> ExtractionResult:
    """Facts from a converted IATI (or any record-oriented XML) outline."""
    from app.services.kb.gazetteers import country_name_for_iso2

    result = ExtractionResult(method="iati", ontology_version=ontology_version)
    types = index.types
    if "IATIActivity" not in types:
        result.degraded = "ontology has no IATIActivity type"
        return result

    for label, body in _split_activities(markdown):
        nodes = _parse_tree("\n".join(body))
        identifier = ""
        for node in nodes:
            if node.tag == "iati-identifier" and node.text:
                identifier = node.text.strip()
                break
        if not identifier:
            continue
        activity = identifier[:120]
        result.entities.append(
            {"name": activity, "entity_type": "IATIActivity", "confidence": 0.9}
        )
        title = label or document_title
        if title:
            result.properties.append(_fact(activity, "IATIActivity", "activityTitle", title))

        unreferenced = 0
        for node in nodes:
            if node.tag == "transaction" and not node.attrs.get("ref"):
                unreferenced += 1
            _activity_node(
                node, activity, result, country_name_for_iso2, types, unreferenced
            )

    result.entities = _unique(result.entities)
    return result


def _unique(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        key = (item.get("name"), item.get("entity_type"))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _activity_node(
    node: _Node,
    activity: str,
    result: ExtractionResult,
    country_lookup,
    types,
    unreferenced: int = 0,
) -> None:
    """Interpret one direct child of an activity."""
    tag = node.tag
    if tag == "iati-activity":
        # The record's own attributes: default-currency, hierarchy, the
        # humanitarian flag and the update timestamp live here and nowhere else.
        for attr, prop in _ROOT_ATTRS.items():
            if node.attrs.get(attr):
                result.properties.append(_fact(activity, "IATIActivity", prop, node.attrs[attr]))
        return
    if tag in _ACTIVITY_ATTRS:
        prop, attr = _ACTIVITY_ATTRS[tag]
        if node.attrs.get(attr):
            result.properties.append(_fact(activity, "IATIActivity", prop, node.attrs[attr]))
        return
    if tag == "activity-date":
        iso = node.attrs.get("iso-date")
        kind = node.attrs.get("type")
        if iso:
            prop = "activityStartDate" if kind in {"1", "2"} else "activityEndDate"
            result.properties.append(_fact(activity, "IATIActivity", prop, iso))
        return
    if tag == "reporting-org":
        if node.attrs.get("ref"):
            result.properties.append(
                _fact(activity, "IATIActivity", "reportingOrgRef", node.attrs["ref"])
            )
        if node.attrs.get("type"):
            result.properties.append(
                _fact(activity, "IATIActivity", "reportingOrgTypeCode", node.attrs["type"])
            )
        return
    if tag == "sector":
        for attr, prop in (
            ("code", "sectorCode"),
            ("vocabulary", "sectorVocabulary"),
            ("percentage", "sectorPercentage"),
        ):
            if node.attrs.get(attr):
                result.properties.append(_fact(activity, "IATIActivity", prop, node.attrs[attr]))
        label = node.narrative() or node.text
        if label:
            result.properties.append(_fact(activity, "IATIActivity", "sectorLabel", label))
        return
    if tag == "recipient-country":
        name = country_lookup(node.attrs.get("code") or "")
        if name and "Country" in types:
            result.entities.append({"name": name, "entity_type": "Country", "confidence": 0.9})
            result.triples.append(
                _edge(activity, "IATIActivity", "hasRecipientCountry", name, "Country")
            )
        return
    if tag == "location":
        _location(node, activity, result, types)
        return
    if tag == "transaction":
        _transaction(node, activity, result, types, unreferenced)
        return
    if tag == "budget":
        _budget(node, activity, result, types)
        return
    if tag == "document-link":
        _document(node, activity, result, types)
        return
    if tag == "participating-org":
        _participating_org(node, activity, result, types)
        return
    if tag in {"result", "indicator"}:
        _indicator(node, activity, result, types)


def _location(node: _Node, activity: str, result: ExtractionResult, types) -> None:
    name = ""
    name_node = node.child("name")
    if name_node is not None:
        name = name_node.narrative() or name_node.text
    name = name or node.text
    if not name or "IATILocation" not in types:
        return
    result.entities.append({"name": name[:120], "entity_type": "IATILocation", "confidence": 0.9})
    result.triples.append(
        _edge(activity, "IATIActivity", "hasLocation", name[:120], "IATILocation")
    )
    props = {
        "locationRef": node.attrs.get("ref"),
    }
    reach = _child_value(node, "location-reach", "code")
    if reach:
        props["locationReachCode"] = reach
    for prop, value in props.items():
        if value:
            result.properties.append(_fact(name[:120], "IATILocation", prop, value))


def _child_value(node: _Node, tag: str, attr: Optional[str] = None) -> str:
    child = node.child(tag)
    if child is None:
        return ""
    if not attr:
        return child.text or ""
    # ``<value currency="USD">953980</value>``: the attribute is the unit and the
    # element's text is the number. Reading only the attribute lost every amount.
    return child.attrs.get(attr, "") or child.text or ""


def _transaction(
    node: _Node, activity: str, result: ExtractionResult, types, unreferenced: int = 0
) -> None:
    if "IATITransaction" not in types:
        return
    reference = node.attrs.get("ref") or ""
    name = f"Transaction {reference}".strip() if reference else ""
    if not name:
        # No reference: name it by its activity and ordinal. Without the
        # ordinal, 1,242 unreferenced payments collapsed into a handful of
        # nodes that each carried the amount of only the first.
        name = f"Transaction {_activity_short(activity)} unreferenced {unreferenced}"
    name = name[:120]
    result.entities.append({"name": name, "entity_type": "IATITransaction", "confidence": 0.9})
    result.triples.append(
        _edge(activity, "IATIActivity", "hasTransaction", name, "IATITransaction")
    )
    for tag, (prop, attr) in _TRANSACTION_ATTRS.items():
        value = _child_value(node, tag, attr)
        if value:
            result.properties.append(_fact(name, "IATITransaction", prop, value))
    currency = _child_value(node, "value", "currency")
    if currency:
        result.properties.append(_fact(name, "IATITransaction", "transactionCurrency", currency))
    if reference:
        result.properties.append(_fact(name, "IATITransaction", "transactionRef", reference))
    description = _child_value(node, "description")
    if description:
        result.properties.append(
            _fact(name, "IATITransaction", "transactionDescription", description)
        )
    aid = node.child("aid-type")
    if aid is not None:
        if aid.attrs.get("code"):
            result.properties.append(
                _fact(name, "IATITransaction", "transactionAidTypeCode", aid.attrs["code"])
            )
        if aid.attrs.get("vocabulary"):
            result.properties.append(
                _fact(
                    name,
                    "IATITransaction",
                    "transactionAidTypeVocabulary",
                    aid.attrs["vocabulary"],
                )
            )
    provider = node.child("provider-org")
    if provider is not None:
        for attr, prop in (
            ("ref", "providerOrgRef"),
            ("type", "providerOrgTypeCode"),
            ("provider-activity-id", "providerActivityId"),
        ):
            if provider.attrs.get(attr):
                result.properties.append(_fact(name, "IATITransaction", prop, provider.attrs[attr]))
    receiver = node.child("receiver-org")
    if receiver is not None:
        for attr, prop in (("ref", "receiverOrgRef"), ("type", "receiverOrgTypeCode")):
            if receiver.attrs.get(attr):
                result.properties.append(_fact(name, "IATITransaction", prop, receiver.attrs[attr]))


def _indicator(node: _Node, activity: str, result: ExtractionResult, types) -> None:
    if "Indicator" not in types:
        return
    title = _child_value(node, "title") or node.text
    title_node = node.child("title")
    if title_node is not None:
        title = title_node.narrative() or title_node.text or title
    if not title:
        return
    # The ontology's name rules cap a node name at six words: anything longer
    # is a sentence the extractor failed to reduce, not a name. The first six
    # words identify the indicator and keep it a node.
    # Result titles are numbered ("1.1 Proportion of people..."), and a name
    # that starts with a number is rejected: remove the outline number, which
    # is a position in the exporter's list rather than part of the name.
    name = _trim_to_tokens(re.sub(r"^\s*\d+(?:\.\d+)*[.)]?\s*", "", title))
    if not name:
        return
    result.entities.append({"name": name, "entity_type": "Indicator", "confidence": 0.85})
    result.triples.append(_edge(activity, "IATIActivity", "hasIndicator", name, "Indicator"))
    for attr, prop in _INDICATOR_ATTRS.items():
        if node.attrs.get(attr):
            result.properties.append(_fact(name, "Indicator", prop, node.attrs[attr]))
    reference = node.child("reference")
    if reference is not None:
        if reference.attrs.get("code"):
            result.properties.append(
                _fact(name, "Indicator", "indicatorReferenceCode", reference.attrs["code"])
            )
        if reference.attrs.get("vocabulary"):
            result.properties.append(
                _fact(
                    name,
                    "Indicator",
                    "indicatorReferenceVocabulary",
                    reference.attrs["vocabulary"],
                )
            )
        if reference.attrs.get("indicator-uri"):
            result.properties.append(
                _fact(name, "Indicator", "indicatorURI", reference.attrs["indicator-uri"])
            )


def _budget(node: _Node, activity: str, result: ExtractionResult, types) -> None:
    if "Budget" not in types:
        return
    # Every activity in this export reports the same budget period, so the
    # period alone names one node and 115 budgets vanish. The activity owns the
    # budget line, so it belongs in the name.
    name = f"Budget line {_activity_short(activity)}"[:120]
    result.entities.append({"name": name, "entity_type": "Budget", "confidence": 0.85})
    result.triples.append(_edge(activity, "IATIActivity", "hasBudget", name, "Budget"))
    for tag, (prop, attr) in _BUDGET_PROPS.items():
        value = _child_value(node, tag, attr)
        if value:
            result.properties.append(_fact(name, "Budget", prop, value))
    if node.attrs.get("status"):
        result.properties.append(_fact(name, "Budget", "budgetStatus", node.attrs["status"]))
    if node.attrs.get("type"):
        result.properties.append(_fact(name, "Budget", "budgetType", node.attrs["type"]))
    currency = _child_value(node, "value", "currency")
    if currency:
        result.properties.append(_fact(name, "Budget", "budgetCurrency", currency))


def _document(node: _Node, activity: str, result: ExtractionResult, types) -> None:
    if "Document" not in types:
        return
    title_node = node.child("title")
    title = (title_node.narrative() or title_node.text) if title_node is not None else ""
    if not title:
        return
    name = _trim_to_tokens(title)
    if not name:
        return
    result.entities.append({"name": name, "entity_type": "Document", "confidence": 0.85})
    result.triples.append(_edge(activity, "IATIActivity", "hasDocumentLink", name, "Document"))
    if node.attrs.get("url"):
        result.properties.append(_fact(name, "Document", "documentUrl", node.attrs["url"]))
    if node.attrs.get("format"):
        result.properties.append(_fact(name, "Document", "documentFormat", node.attrs["format"]))
    for tag, (prop, attr) in _DOCUMENT_PROPS.items():
        value = _child_value(node, tag, attr)
        if value:
            result.properties.append(_fact(name, "Document", prop, value))


def _participating_org(node: _Node, activity: str, result: ExtractionResult, types) -> None:
    name = node.narrative() or node.text
    if node.attrs.get("ref"):
        result.properties.append(
            _fact(activity, "IATIActivity", "participatingOrgRef", node.attrs["ref"])
        )
    if not name:
        return
    result.properties.append(_fact(activity, "IATIActivity", "participatingOrgName", name))
    # An organisation name is a node only when it can stand as one. A long
    # institutional name fails the ontology's name rules, and the properties
    # above still record it; an entity is created only for names that pass.
    from app.services.kb.entity_validation import validate_name

    if "Organisation" not in types:
        return
    verdict = validate_name(name, "Organisation")
    if not verdict.ok:
        return
    short = re.sub(r"\s+", " ", name).strip()[:120]
    result.entities.append({"name": short, "entity_type": "Organisation", "confidence": 0.85})
    result.triples.append(
        _edge(activity, "IATIActivity", "hasParticipatingOrg", short, "Organisation")
    )
    if node.attrs.get("ref"):
        result.properties.append(_fact(short, "Organisation", "orgRef", node.attrs["ref"]))
    if node.attrs.get("type"):
        result.properties.append(_fact(short, "Organisation", "orgTypeCode", node.attrs["type"]))
    if node.attrs.get("role"):
        result.properties.append(_fact(short, "Organisation", "orgRoleCode", node.attrs["role"]))
