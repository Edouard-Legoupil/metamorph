"""Read structured XML-derived outlines into the graph the selected ontology defines.

Why this exists
---------------
``xml_to_markdown`` converts an XML file into Markdown: one ``##`` section per
record, every element as a bullet, nesting by indentation. A Markdown table
reader cannot read that shape, and a hand-written reader for one schema (the
IATI activity export) is both narrow and stale the moment the ontology changes.

This module is the generic reader. It takes the converted outline and the
ontology the knowledge base has selected, and matches XML elements and
attributes to ontology classes, relationships and datatype properties. Two
matching layers cooperate:

* **Explicit bindings.** An ontology term may carry an ``:xmlBinding``
  annotation. On a property it is a small path relative to the class's element
  (``sector/@code``, ``activity-date[type=1,2]/@iso-date``, ``value/@currency``,
  ``period-start/@iso-date || @iso-date``); on a class it lists the element
  tags that instantiate that class (``baseline || target || actual || period``).
  This is how the UNHCR ontology registers IATI without any IATI code here.
* **Name matching.** Without an annotation, a child element is tried against
  the ontology by normalized name: its tag against class names, its tag against
  a relationship name with ``has``/``is`` removed, and its tag plus attributes
  against property names. An ontology that never heard of XML bindings still
  works for the common case.

What it produces
----------------
For each record: one node of the matched class (named by its identifier, title
or key attribute), its datatype properties, and typed edges to the child
entities the ontology declares. Child elements that map to no term are treated
as wrappers and searched for typed descendants (an IATI ``result`` wraps its
``indicator`` children without being a class itself).

The reader invents no term: every entity type, relationship and property it
emits is declared in the selected ontology, and the boundary validation still
runs after it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.services.kb.extraction import ExtractionResult, OntologyIndex

# ``- **tag** (attr: value, attr: value): text`` with its indentation.
_BULLET = re.compile(
    r"^(?P<indent>[ \t]*)- \*\*(?P<tag>[A-Za-z0-9:_-]+)\*\*"
    r"(?: \((?P<attrs>[^)]*)\))?(?::[ \t]*(?P<text>.*))?$"
)
_ATTR = re.compile(r"([A-Za-z0-9:_-]+):[ \t]*([^,]*?)(?=,\s[A-Za-z0-9:_-]+:|$)")
_SELECTOR = re.compile(r"^([A-Za-z0-9:_-]+)(?:\[([^\]]+)\])?$")
_CONDITION = re.compile(r"^([A-Za-z0-9:_-]+)=(.+)$")
_STOP_PREFIX = {"has", "is", "the", "a"}


class _Node:
    __slots__ = ("indent", "tag", "attrs", "text", "children", "parent")

    def __init__(self, indent: int, tag: str, attrs: Dict[str, str], text: str) -> None:
        self.indent = indent
        self.tag = tag
        self.attrs = attrs
        self.text = text
        self.children: List["_Node"] = []
        self.parent: Optional["_Node"] = None


# ----------------------------------------------------------------------
# Identifiers and outline parsing
# ----------------------------------------------------------------------
def _ident_tokens(name: str) -> List[str]:
    """`IATIActivity`, `activity-status`, `defaultCurrency` → lower-case words."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    return [token.lower() for token in re.findall(r"[A-Za-z0-9]+", spaced) if token]


def _attrs(text: str) -> Dict[str, str]:
    return {key: (value or "").strip() for key, value in _ATTR.findall(text or "")}


def _parse_nodes(body: str) -> List[_Node]:
    """Bullets of one record section, nested by indentation.

    Group headings (``### tag (n)``) are rendering devices, not content: the
    items that follow are still direct children of the enclosing record, at
    their own indentation. Nested repeated groups are written as nested bullets
    by ``xml_to_markdown``, so indentation carries the tree.
    """
    roots: List[_Node] = []
    stack: List[_Node] = []
    for raw in (body or "").splitlines():
        if raw.lstrip().startswith("### "):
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
            node.parent = stack[-1]
            stack[-1].children.append(node)
        else:
            roots.append(node)
        stack.append(node)
    return roots


def _split_sections(markdown: str) -> List[Tuple[str, str]]:
    """The ``##`` record sections and the text under each heading."""
    sections: List[Tuple[str, List[str]]] = []
    label: Optional[str] = None
    body: List[str] = []
    for line in (markdown or "").splitlines():
        if line.startswith("## ") and not line.startswith("### "):
            if label is not None:
                sections.append((label, "\n".join(body)))
            label, body = line[3:].strip(), []
            continue
        if label is not None:
            body.append(line)
    if label is not None:
        sections.append((label, "\n".join(body)))
    return sections


def _collapse(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


# ----------------------------------------------------------------------
# Ontology lookups
# ----------------------------------------------------------------------
def _available_properties(index: OntologyIndex, entity_type: str) -> Dict[str, Dict[str, Any]]:
    """Properties usable on a class, including those inherited from ancestors."""
    out: Dict[str, Dict[str, Any]] = {}
    for name in [entity_type] + list(index.ancestors.get(entity_type) or []):
        for prop in (index.props_by_type.get(name) or {}).values():
            out.setdefault(prop.get("name"), prop)
    return out


def _all_relations(index: OntologyIndex) -> List[Dict[str, Any]]:
    return [
        relation
        for relation in (index.relation_by_name or {}).values()
        if relation.get("name") and relation.get("from") and relation.get("to")
    ]


def _relation_name_tokens(name: Any) -> List[str]:
    tokens = _ident_tokens(str(name or ""))
    if tokens and tokens[0] in ("has", "is"):
        tokens = tokens[1:]
    return tokens


def _relations_from(index: OntologyIndex, entity_type: str) -> List[Dict[str, Any]]:
    return [
        relation
        for relation in _all_relations(index)
        if index.type_is_a(entity_type, relation.get("from"))
    ]


def _target_accepts(index: OntologyIndex, actual: str, declared: Optional[str]) -> bool:
    if not actual or not declared:
        return False
    return index.type_is_a(actual, declared)


def _class_bindings(index: OntologyIndex) -> Dict[str, List[str]]:
    """Element tag (lower-case) → classes whose ``:xmlBinding`` claims it."""
    mapping: Dict[str, List[str]] = {}
    for name, doc in (index.types or {}).items():
        binding = str((doc or {}).get("xml_binding") or "").strip()
        if not binding:
            continue
        for alternative in binding.split("||"):
            tag = alternative.strip().lower()
            if tag:
                mapping.setdefault(tag, []).append(name)
    return mapping


class _BindingCache:
    """Per-extraction lookup tables, built once from the ontology index."""

    def __init__(self, index: OntologyIndex) -> None:
        self.index = index
        self.class_bindings = _class_bindings(index)
        self.relations = _all_relations(index)

    def relations_from(self, entity_type: str) -> List[Dict[str, Any]]:
        return [
            relation
            for relation in self.relations
            if self.index.type_is_a(entity_type, relation.get("from"))
        ]


def _class_for_root(index: OntologyIndex, tag: str) -> Optional[str]:
    exact = index.type_name(tag)
    if exact:
        return exact
    tag_tokens = set(_ident_tokens(tag))
    if not tag_tokens:
        return None
    candidates = []
    for name in index.types:
        class_tokens = set(_ident_tokens(name))
        if tag_tokens <= class_tokens or class_tokens <= tag_tokens:
            candidates.append((abs(len(class_tokens) - len(tag_tokens)), name))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


def _class_for_target(
    index: OntologyIndex, tag: str, range_type: Optional[str]
) -> Optional[str]:
    """The most specific declared class a relationship's range and tag imply."""
    if not range_type:
        return None
    exact = index.type_name(tag)
    if exact and index.type_is_a(exact, range_type):
        return exact
    tag_tokens = set(_ident_tokens(tag))
    best: Tuple[int, str] = (10**6, "")
    for name in index.types:
        if not index.type_is_a(name, range_type):
            continue
        class_tokens = set(_ident_tokens(name))
        if not class_tokens or not tag_tokens:
            continue
        if class_tokens <= tag_tokens or tag_tokens <= class_tokens:
            distance = abs(len(class_tokens) - len(tag_tokens))
            if distance < best[0]:
                best = (distance, name)
    if best[1]:
        return best[1]
    return range_type


def _best_relation_for_class(
    index: OntologyIndex,
    relations: Iterable[Dict[str, Any]],
    target_class: str,
    tag: str,
) -> Optional[Dict[str, Any]]:
    tag_tokens = _ident_tokens(tag)
    target_tokens = set(_ident_tokens(target_class))
    scored = []
    for relation in relations:
        if not _target_accepts(index, target_class, relation.get("to")):
            continue
        rel_tokens = _relation_name_tokens(relation.get("name"))
        score = 0
        if rel_tokens == tag_tokens:
            score += 100
        if relation.get("to") == target_class:
            score += 30
        score += 10 * len(set(rel_tokens) & target_tokens)
        scored.append((score, str(relation.get("name") or ""), relation))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    if scored[0][0] <= 0:
        return None
    return scored[0][2]


def _child_entity_target(
    index: OntologyIndex,
    node: _Node,
    entity_type: str,
    stack: List[Dict[str, str]],
    class_bindings: Dict[str, List[str]],
) -> Optional[Tuple[str, Dict[str, Any], Dict[str, str]]]:
    """(target class, relation, owning entity) for a child element, or None."""
    tag_tokens = _ident_tokens(node.tag)

    # 1. An explicit class binding names the target class; find the relation
    #    from the current entity (or, for nested measurements, from the
    #    nearest ancestor that declares one).
    bound = class_bindings.get(node.tag.lower()) or []
    if bound:
        for candidate in bound:
            relations = _relations_from_cache(index, entity_type)
            found = _best_relation_for_class(index, relations, candidate, node.tag)
            if found is not None:
                return candidate, found, stack[-1]
            for ancestor in reversed(stack[:-1]):
                relations = _relations_from_cache(index, ancestor["type"])
                found = _best_relation_for_class(index, relations, candidate, node.tag)
                if found is not None:
                    return candidate, found, ancestor

    # 2. A relationship whose own name, minus has/is, is the element tag.
    for relation in _relations_from_cache(index, entity_type):
        if _relation_name_tokens(relation.get("name")) != tag_tokens:
            continue
        target = _class_for_target(index, node.tag, relation.get("to"))
        if target:
            return target, relation, stack[-1]

    # 3. A class whose normalized name is exactly the element tag, reachable
    #    through a declared relationship from the current entity.
    exact = index.type_name(node.tag)
    if exact:
        relations = [
            relation
            for relation in _relations_from_cache(index, entity_type)
            if _target_accepts(index, exact, relation.get("to"))
        ]
        found = _best_relation_for_class(index, relations, exact, node.tag)
        if found is not None:
            return exact, found, stack[-1]

    return None


# Relations do not change during one extraction: cache by (from type) on a
# module-level dict keyed by the index instance would leak between ontologies,
# so the cache is attached to the index object itself.
def _relations_from_cache(index: OntologyIndex, entity_type: str) -> List[Dict[str, Any]]:
    cache = getattr(index, "_xml_relation_cache", None)
    if cache is None:
        cache = {}
        try:
            setattr(index, "_xml_relation_cache", cache)
        except Exception:
            return _relations_from(index, entity_type)
    if entity_type not in cache:
        cache[entity_type] = _relations_from(index, entity_type)
    return cache[entity_type]


# ----------------------------------------------------------------------
# Path evaluation (explicit :xmlBinding annotations)
# ----------------------------------------------------------------------
def _scalar_values(node: _Node) -> List[str]:
    """Text content of one element: own leaf text, else its narrative(s)."""
    if node.text and not node.children:
        return [_collapse(node.text)]
    narratives = [child for child in node.children if child.tag == "narrative" and child.text]
    if narratives:
        preferred = [
            child
            for child in narratives
            if not child.attrs.get("lang") or child.attrs.get("lang", "").lower().startswith("en")
        ]
        chosen = preferred or narratives
        values: List[str] = []
        for child in chosen:
            text = _collapse(child.text)
            if text and text not in values:
                values.append(text)
        return values
    return []


def _eval_path(node: _Node, path: str) -> List[str]:
    current: List[_Node] = [node]
    segments = [segment.strip() for segment in path.split("/") if segment.strip()]
    if not segments:
        return []
    for index, segment in enumerate(segments):
        if segment == "@tag":
            tags = [item.tag for item in current]
            if index == len(segments) - 1:
                return tags
            continue
        if segment.startswith("@"):
            attr = segment[1:]
            return [
                _collapse(item.attrs.get(attr))
                for item in current
                if _collapse(item.attrs.get(attr))
            ]
        match = _SELECTOR.match(segment)
        if not match:
            return []
        tag, condition = match.group(1), match.group(2)
        allowed: Optional[set] = None
        attr_name = ""
        if condition:
            cond = _CONDITION.match(condition)
            if not cond:
                return []
            attr_name = cond.group(1)
            allowed = {part.strip() for part in cond.group(2).split(",") if part.strip()}
        next_nodes: List[_Node] = []
        for item in current:
            for child in item.children:
                if child.tag != tag:
                    continue
                if allowed is not None and child.attrs.get(attr_name) not in allowed:
                    continue
                next_nodes.append(child)
        current = next_nodes
        if not current:
            return []
    values: List[str] = []
    for item in current:
        for value in _scalar_values(item):
            if value and value not in values:
                values.append(value)
    return values


def _eval_binding(node: _Node, binding: str) -> List[str]:
    values: List[str] = []
    for alternative in connecting_alternatives(binding):
        for value in _eval_path(node, alternative):
            if value and value not in values:
                values.append(value)
    return values


def connecting_alternatives(binding: str) -> List[str]:
    text = (binding or "").strip()
    if not text:
        return []
    parts = [part.strip() for part in text.split("||") if part.strip()]
    return parts or [text]


# ----------------------------------------------------------------------
# Name matching fallback (ontology without explicit bindings)
# ----------------------------------------------------------------------
def _prefix_matches_context(prefix: List[str], context: List[str]) -> bool:
    for token in prefix:
        if not any(
            ctx == token or (len(token) >= 3 and ctx.startswith(token)) for ctx in context
        ):
            return False
    return True


def _property_score(property_tokens: List[str], source_tokens: List[str], context: List[str]) -> int:
    p = list(property_tokens)
    if p and p[0] in _STOP_PREFIX:
        p = p[1:]
    s = list(source_tokens)
    if not p or not s:
        return 0
    if p == s:
        return 100
    if p == s + ["code"]:
        return 90
    if len(p) > len(s) and p[-len(s):] == s:
        prefix = p[:-len(s)]
        if _prefix_matches_context(prefix, context):
            return 80
    if len(p) > len(s) + 1 and p[-len(s) - 1:] == s + ["code"]:
        prefix = p[:-len(s) - 1]
        if _prefix_matches_context(prefix, context):
            return 70
    return 0


def _fallback_property_matches(
    index: OntologyIndex,
    entity_type: str,
    properties: Dict[str, Dict[str, Any]],
    child: _Node,
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Match a child element to unbound properties by normalized name tokens."""
    context = _ident_tokens(entity_type)
    tag_tokens = _ident_tokens(child.tag)
    values = _scalar_values(child)
    sources: List[Tuple[List[str], str]] = []
    for value in values:
        sources.append((tag_tokens, value))
        for suffix in ("label", "name", "title"):
            # Only a narrative-derived value can be a label/name/title.
            if child.children:
                sources.append((tag_tokens + [suffix], value))
    for attr_key, attr_value in child.attrs.items():
        if not attr_value:
            continue
        attr_tokens = _ident_tokens(attr_key)
        sources.append((tag_tokens + attr_tokens, attr_value))
        sources.append((attr_tokens, attr_value))
        sources.append((tag_tokens + attr_tokens + ["code"], attr_value))
        sources.append((attr_tokens + ["code"], attr_value))
    best: Dict[Tuple[str, str], Tuple[int, str, str, Dict[str, Any]]] = {}
    for prop_name, prop in properties.items():
        if prop.get("xml_binding"):
            continue  # the explicit binding is authoritative
        prop_tokens = _ident_tokens(prop_name)
        for source_tokens, value in sources:
            if not value:
                continue
            score = _property_score(prop_tokens, source_tokens, context)
            if score < 90:
                continue
            key = (prop_name, value)
            if key not in best or score > best[key][0]:
                best[key] = (score, prop_name, value, prop)
    return [(entry[1], entry[2], entry[3]) for entry in best.values()]


# ----------------------------------------------------------------------
# Naming helpers
# ----------------------------------------------------------------------
def _humanize_tag(tag: str) -> str:
    words = _ident_tokens(tag)
    if not words:
        return tag
    return (" ".join(words)).capitalize()


def _narrative_text(node: _Node) -> str:
    """A record's title/name/label text, preferring English."""
    label_tags = ("title", "name", "label", "headline", "summary")
    for child in node.children:
        if child.tag in label_tags:
            values = _scalar_values(child)
            if values:
                return values[0]
    narratives = [child for child in node.children if child.tag == "narrative" and child.text]
    if narratives:
        values = _scalar_values(node)
        if values:
            return values[0]
    return ""


def _key_attribute(node: _Node) -> Tuple[str, str]:
    for key in ("ref", "id", "code", "identifier"):
        value = _collapse(node.attrs.get(key))
        if value:
            return key, value
    return "", ""


def _scoped_ref(name: str) -> str:
    """The owning record reference for a generated child node name.

    A reference-shaped name (identifier with digits, slashes or separators) is
    kept in full: an abbreviation that drops leading segments (the year, the
    donor) is unique inside one document and collides across related records
    such as annual re-reports. Prose names keep the compact form.
    """
    text = _collapse(name)
    if not text:
        return ""
    if re.fullmatch(r"[A-Za-z0-9._:/#-]{1,80}", text):
        return text
    return _short_ref(text)


def _short_ref(name: str) -> str:
    """A compact, stable reference for generated node names."""
    text = _collapse(name)
    if not text:
        return ""
    if re.fullmatch(r"[A-Za-z0-9._-]+", text) and len(text) <= 60:
        parts = [part for part in re.split(r"[-_/]", text) if part]
        return "-".join(parts[-2:]) if len(parts) > 2 else text
    match = re.match(r"^\s*(\d+(?:\.\d+)*)", text)
    if match:
        return match.group(1)
    words = [word for word in re.findall(r"[A-Za-z0-9]+", text) if word][:3]
    return "-".join(words).lower()[:30] or text[:30]


def _indicator_key(name: str) -> str:
    text = _collapse(name)
    match = re.match(r"^\s*(\d+(?:\.\d+)*)", text)
    if match:
        return match.group(1)
    words = [word for word in re.findall(r"[A-Za-z0-9]+", text) if word][:3]
    return "-".join(words).lower()[:30]


def _child_entity_name(
    index: OntologyIndex,
    node: _Node,
    target_class: str,
    entity: Dict[str, str],
    stack: List[Dict[str, str]],
    state: Dict[str, Any],
) -> str:
    from app.services.kb import gazetteers

    target_tokens = set(_ident_tokens(target_class))
    # Country code → country name, so a graph node says "Kenya", not "KE".
    if "country" in target_tokens:
        code = _collapse(node.attrs.get("code"))
        if code:
            name = gazetteers.country_name_for_iso2(code)
            if name:
                return name

    if target_class == "DisaggregationDimension":
        axis = _collapse(node.attrs.get("name"))
        category = _collapse(node.attrs.get("value"))
        if axis or category:
            return " ".join(part for part in (axis, category) if part)[:120]

    label = _narrative_text(node)
    if label:
        return label[:300 if target_class == "Indicator" else 120]

    key_name, key_value = _key_attribute(node)
    if key_value:
        # A transaction reference is local to its activity (IATI reuses the same
        # ref across activities: 309 refs do in the reference file, up to 142
        # times). Naming the node "Transaction <ref>" collapsed every activity's
        # transaction with that ref into one node — 283 nodes ended up with
        # stacked single-valued properties. Scope the identity to the activity.
        if "transaction" in target_tokens and stack:
            # Use the record's full reference, not a shortened form: a short
            # reference that drops its leading segments ("2024-ASO-PHL" and
            # "2025-ASO-PHL" both becoming "ASO-PHL") is stable within one
            # document but collides across reporting years.
            activity_ref = _collapse(stack[0].get("name") or "")
            if activity_ref:
                # The same ref also repeats within one activity (up to 26 times
                # in the reference file), so the occurrence index is the last
                # distinguisher. Only repeated refs get a suffix: unique ones
                # keep the readable "Transaction <activity> <ref>" name.
                ref_counters = state.setdefault("transaction_refs", {})
                ref_key = (stack[0].get("name"), key_value)
                ref_counters[ref_key] = ref_counters.get(ref_key, 0) + 1
                occurrence = ref_counters[ref_key]
                suffix = f" ({occurrence})" if occurrence > 1 else ""
                return f"{_humanize_tag(node.tag)} {activity_ref} {key_value}{suffix}"[:120]
        return f"{_humanize_tag(node.tag)} {key_value}"[:120]

    # Observation-like classes (declared xml binding does not equal the class
    # name) get a deterministic, unique name from the record's context.
    observation_like = bool((index.types.get(target_class) or {}).get("xml_binding")) and (
        "observation" in target_tokens
    )
    if observation_like:
        counter = state.setdefault("observation_counter", {})
        root_key = stack[0]["name"] if stack else entity.get("name", "")
        counter[root_key] = counter.get(root_key, 0) + 1
        sequence = counter[root_key]
        root_name = stack[0]["name"] if stack else ""
        root_short = _scoped_ref(root_name)
        indicator_entity = ""
        for item in reversed(stack):
            if item["type"] != target_class and item["type"] != (stack[0]["type"] if stack else ""):
                indicator_entity = item["name"]
                break
        indicator_key = _indicator_key(indicator_entity) if indicator_entity else ""
        parts = ["Observation", root_short, indicator_key, f"{sequence:02d}", node.tag.lower()]
        return " ".join(part for part in parts if part)[:120]

    parent_ref = _scoped_ref(entity.get("name") or "")
    ordinal_key = (entity.get("name") or "", node.tag.lower())
    counters = state.setdefault("ordinals", {})
    counters[ordinal_key] = counters.get(ordinal_key, 0) + 1
    ordinal = counters[ordinal_key]
    parts = [_humanize_tag(node.tag), parent_ref, str(ordinal)]
    return " ".join(part for part in parts if part)[:120]


# ----------------------------------------------------------------------
# Extraction
# ----------------------------------------------------------------------
def looks_like_outline(markdown: str, index: OntologyIndex) -> bool:
    """Whether the Markdown is a converted XML record whose root matches the ontology.

    The check is ontology-driven: a ``##`` record section whose top-level bullet
    names a class in the selected ontology (``iati-activity`` → ``IATIActivity``)
    is a structured record file this reader understands.
    """
    if not markdown or "## " not in markdown:
        return False
    sections = _split_sections(markdown)
    for _label, body in sections[:2]:
        roots = _parse_nodes(body)
        for node in roots[:5]:
            if _class_for_root(index, node.tag):
                return True
    return False


def _root_node_for_section(index: OntologyIndex, label: str, body: str) -> Optional[Tuple[_Node, str]]:
    roots = _parse_nodes(body)
    if not roots:
        return None
    marker_index = None
    root_type = None
    for position, node in enumerate(roots[:6]):
        candidate = _class_for_root(index, node.tag)
        if candidate:
            marker_index = position
            root_type = candidate
            break
    if marker_index is None or root_type is None:
        return None
    marker = roots[marker_index]
    synthetic = _Node(marker.indent, marker.tag, dict(marker.attrs), marker.text)
    synthetic.children = list(marker.children)
    for position, node in enumerate(roots):
        if position != marker_index:
            synthetic.children.append(node)
    return synthetic, root_type


def _root_entity_name(node: _Node, root_type: str, section_label: str) -> str:
    for child in node.children:
        child_tokens = _ident_tokens(child.tag)
        if "identifier" in child_tokens or child_tokens == ["id"]:
            values = _scalar_values(child)
            if values:
                return values[0][:200]
    if section_label:
        return section_label[:200]
    label = _narrative_text(node)
    if label:
        return label[:200]
    _key_name, key_value = _key_attribute(node)
    if key_value:
        return f"{_humanize_tag(node.tag)} {key_value}"[:120]
    return f"{root_type} 1"


def _node_evidence(node: _Node, limit: int = 500) -> str:
    """The element this fact was read from, rendered compactly as its snippet.

    A structured source has no prose to quote, but a fact with no snippet at all
    cannot be checked: the reader used to drop the element it read a value from,
    so 98k facts carried no evidence. The rendered element is the smallest thing
    a reader (or an agent) can compare the value against.
    """
    bits: List[str] = []

    def walk(item: _Node, depth: int) -> None:
        if depth > 3 or len(bits) > 24:
            return
        attrs = " ".join(f'{key}="{value}"' for key, value in item.attrs.items() if value)
        own = _collapse(item.text)
        part = item.tag
        if attrs:
            part += f" [{attrs}]"
        if own:
            part += f": {own}"
        bits.append(part)
        for child in item.children[:8]:
            walk(child, depth + 1)

    walk(node, 0)
    return _collapse(" | ".join(bits))[:limit]


_DATE_ATTRS = ("iso-date", "date")


def _node_date(node: _Node, *, _depth: int = 0) -> Optional[str]:
    """The element's date: an attribute, a ``*-date`` child, a start — or the
    nearest enclosing period.

    In IATI a ``<target>``/``<actual>`` is a bare element whose dates live on
    the enclosing ``<period>`` (``period-start``/``period-end``), not on the
    element itself. Walking up gives those facts their period instead of
    leaving them dateless.
    """
    for key in _DATE_ATTRS:
        if node.attrs.get(key):
            return _collapse(node.attrs[key])[:40]
    for child in node.children:
        tokens = _ident_tokens(child.tag)
        if "date" not in tokens and not child.tag.endswith("date"):
            continue
        for key in _DATE_ATTRS:
            if child.attrs.get(key):
                return _collapse(child.attrs[key])[:40]
        if child.text:
            return _collapse(child.text)[:40]
    if node.attrs.get("year"):
        return _collapse(node.attrs["year"])[:40]
    for child in node.children:
        if child.tag == "period-start":
            value = child.attrs.get("iso-date") or _collapse(child.text)
            if value:
                return _collapse(value)[:40]
    if node.parent is not None and _depth < 4:
        return _node_date(node.parent, _depth=_depth + 1)
    return None


def _node_validity(node: _Node, *, _depth: int = 0) -> Tuple[Optional[str], Optional[str]]:
    """(valid_from, valid_until) from a period element on this node or its parent."""
    start = end = None
    for child in node.children:
        if child.tag == "period-start":
            start = _collapse(child.attrs.get("iso-date") or child.text) or None
        elif child.tag == "period-end":
            end = _collapse(child.attrs.get("iso-date") or child.text) or None
    if start is None and end is None and node.parent is not None and _depth < 4:
        return _node_validity(node.parent, _depth=_depth + 1)
    return start, end


def _fact(
    entity: str,
    entity_type: str,
    prop: str,
    value: Any,
    datatype: Optional[str] = None,
    *,
    source_node: Optional[_Node] = None,
    fact_date: Optional[str] = None,
    valid_from: Optional[str] = None,
    valid_until: Optional[str] = None,
) -> Dict[str, Any]:
    from app.services.kb.extraction import _datatype_for

    text = "" if value is None else str(value)
    fact: Dict[str, Any] = {
        "entity": entity,
        "entity_type": entity_type,
        "property": prop,
        "value": text,
        "datatype": _datatype_for(text, datatype),
        "fact_date": fact_date or (_node_date(source_node) if source_node is not None else None),
        "confidence": 0.85,
    }
    if source_node is not None:
        fact["evidence"] = _node_evidence(source_node)
        fact["evidence_status"] = "unchecked"
        fact["evidence_method"] = "xml"
        if valid_from is None and valid_until is None:
            valid_from, valid_until = _node_validity(source_node)
    if valid_from:
        fact["valid_from"] = valid_from
    if valid_until:
        fact["valid_until"] = valid_until
    return fact


def _edge(subject: str, subject_type: str, predicate: str, obj: str, obj_type: str) -> Dict[str, Any]:
    return {
        "subject": subject,
        "subject_type": subject_type,
        "predicate": predicate,
        "object": obj,
        "object_type": obj_type,
        "confidence": 0.85,
    }


def _emit_binding_properties(
    node: _Node,
    entity: Dict[str, str],
    properties: Dict[str, Dict[str, Any]],
    result: ExtractionResult,
) -> Dict[str, List[Tuple[str, Optional[str]]]]:
    """Evaluate explicit bindings on ``node`` for the entity; return by property."""
    emitted: Dict[str, List[Tuple[str, Optional[str]]]] = {}
    for prop_name, prop in properties.items():
        binding = prop.get("xml_binding")
        if not binding:
            continue
        datatype = prop.get("datatype")
        for value in _eval_binding(node, str(binding)):
            result.properties.append(
                _fact(entity["name"], entity["type"], prop_name, value, datatype, source_node=node)
            )
            emitted.setdefault(prop_name, []).append((value, datatype))
    return emitted


def _process_entity(
    binding_cache: _BindingCache,
    node: _Node,
    entity: Dict[str, str],
    result: ExtractionResult,
    state: Dict[str, Any],
    stack: List[Dict[str, str]] | None = None,
    inherited: Optional[Dict[str, List[Tuple[str, Optional[str]]]]] = None,
) -> None:
    index = binding_cache.index
    if stack is None:
        stack = [entity]
    properties = _available_properties(index, entity["type"])

    emitted = _emit_binding_properties(node, entity, properties, result)
    if inherited:
        for prop_name, values in inherited.items():
            if prop_name in emitted or prop_name not in properties:
                continue
            datatype = (properties.get(prop_name) or {}).get("datatype")
            for value, _ in values:
                result.properties.append(
                    _fact(entity["name"], entity["type"], prop_name, value, datatype, source_node=node)
                )
                emitted.setdefault(prop_name, []).append((value, datatype))

    child_targets: Dict[int, Tuple[str, Dict[str, Any], Dict[str, str]]] = {}
    for child in node.children:
        target = _child_entity_target(
            index, child, entity["type"], stack, binding_cache.class_bindings
        )
        if target is not None:
            child_targets[id(child)] = target

    # Fallback name matching for properties the ontology did not bind: only
    # direct children that are not themselves a typed entity.
    for child in node.children:
        if id(child) in child_targets:
            continue
        for prop_name, value, prop in _fallback_property_matches(
            index, entity["type"], properties, child
        ):
            result.properties.append(
                _fact(
                    entity["name"],
                    entity["type"],
                    prop_name,
                    value,
                    prop.get("datatype"),
                    source_node=child,
                )
            )

    for child in node.children:
        target = child_targets.get(id(child))
        if target is not None:
            _emit_child_entity(
                binding_cache, child, target, entity, result, state, stack, emitted
            )
            continue
        if child.children:
            # Wrapper element (an unknown container like IATI's `result`):
            # search its children for typed entities in the same owning context.
            _process_wrapper(binding_cache, child, entity, result, state, stack)


def _process_wrapper(
    binding_cache: _BindingCache,
    wrapper: _Node,
    entity: Dict[str, str],
    result: ExtractionResult,
    state: Dict[str, Any],
    stack: List[Dict[str, str]],
) -> None:
    index = binding_cache.index
    for child in wrapper.children:
        target = _child_entity_target(
            index, child, entity["type"], stack, binding_cache.class_bindings
        )
        if target is not None:
            _emit_child_entity(
                binding_cache, child, target, entity, result, state, stack, {}
            )
        elif child.children:
            _process_wrapper(binding_cache, child, entity, result, state, stack)


def _emit_child_entity(
    binding_cache: _BindingCache,
    node: _Node,
    target: Tuple[str, Dict[str, Any], Dict[str, str]],
    owner: Dict[str, str],
    result: ExtractionResult,
    state: Dict[str, Any],
    stack: List[Dict[str, str]],
    parent_properties: Dict[str, List[Tuple[str, Optional[str]]]],
) -> None:
    index = binding_cache.index
    target_class, relation, subject = target
    child_name = _child_entity_name(index, node, target_class, owner, stack, state)
    if not child_name:
        return
    result.entities.append({"name": child_name, "entity_type": target_class, "confidence": 0.85})
    result.triples.append(
        _edge(subject["name"], subject["type"], str(relation["name"]), child_name, target_class)
    )

    # A child entity discovered under a nested subject (an observation under an
    # indicator) is also attached to the record root when the ontology declares
    # a relation from the root type to the child class.
    root = stack[0]
    if subject["name"] != root["name"]:
        target_tokens = set(_ident_tokens(target_class))
        tag_tokens = _ident_tokens(node.tag)
        root_relations = []
        for rel in binding_cache.relations_from(root["type"]):
            if not _target_accepts(index, target_class, rel.get("to")):
                continue
            rel_tokens = _relation_name_tokens(rel.get("name"))
            # Only a relation that specifically names the class or the element
            # — not a generic `affects`/`affectedBy` inherited from Entity.
            if rel_tokens == tag_tokens or set(rel_tokens) & target_tokens:
                root_relations.append(rel)
        root_relation = _best_relation_for_class(index, root_relations, target_class, node.tag)
        if root_relation is not None and root_relation.get("name") != relation.get("name"):
            result.triples.append(
                _edge(
                    root["name"],
                    root["type"],
                    str(root_relation["name"]),
                    child_name,
                    target_class,
                )
            )

    if target_class == owner["type"]:
        inherited = parent_properties
    else:
        inherited = None
    _process_entity(
        binding_cache,
        node,
        {"name": child_name, "type": target_class},
        result,
        state,
        stack=stack + [{"name": child_name, "type": target_class}],
        inherited=inherited,
    )


def _dedupe(items: List[Dict[str, Any]], keys: Tuple[str, ...]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        key = tuple(item.get(k) for k in keys)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _tokens_of(name: str) -> set:
    return set(_ident_tokens(name or ""))


def extract_outline(
    markdown: str,
    index: OntologyIndex,
    *,
    document_title: str = "",
    ontology_version: int = 0,
) -> ExtractionResult:
    """Facts from a converted XML outline, matched against the selected ontology."""
    result = ExtractionResult(method="xml-outline", ontology_version=ontology_version)
    if not index.types:
        result.degraded = "ontology has no entity types"
        return result
    binding_cache = _BindingCache(index)
    state: Dict[str, Any] = {}
    matched_sections = 0
    for label, body in _split_sections(markdown):
        section = _root_node_for_section(index, label, body)
        if section is None:
            continue
        root_node, root_type = section
        matched_sections += 1
        root_name = _root_entity_name(root_node, root_type, label)
        if not root_name:
            continue
        entity = {"name": root_name, "type": root_type}
        result.entities.append({"name": root_name, "entity_type": root_type, "confidence": 0.9})
        _process_entity(binding_cache, root_node, entity, result, state, stack=[entity])

    if not matched_sections:
        result.degraded = "no record root matched an ontology class"

    result.entities = _dedupe(result.entities, ("name", "entity_type"))
    result.triples = _dedupe(result.triples, ("subject", "predicate", "object"))
    result.properties = _dedupe(result.properties, ("entity", "property", "value"))
    return result
