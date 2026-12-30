"""L2 v0.2. Bind explicit source fields to roles, never supply a verdict.

Sale.code is a candidate identifier. A registration requires a same-row
owner and explicit registration flag. Offer markers describe source facts.
Spec.applies is the row's explicit, exhaustive list of applicable codes.
Product descriptions are evaluated only in their mapped product scope.
"""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from html import unescape

from lxml import html

from .records import Decision, InputRef, Location, NewItem, Ref, filled, require


def pack(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


def identity(*parts):
    return sha256(pack(parts).encode()).hexdigest()


def key(value):
    return filled(value) or type(value) is int


@dataclass(frozen=True)
class Sale:
    code: Ref
    owner: Ref | None = None
    registered: Ref | None = None
    offer: Ref | None = None  # single, supply, quote, comparison, additional
    stock: Ref | None = None
    purchasable: Ref | None = None
    label: Ref | None = None
    relations: tuple[Ref, ...] = ()
    context: tuple[Ref, ...] = ()


@dataclass(frozen=True)
class Spec:
    sale: Sale
    value: Ref
    applies: Ref | None = None
    relations: tuple[Ref, ...] = ()


@dataclass(frozen=True)
class Result:
    decisions: tuple[Decision, ...]
    new_items: tuple[NewItem, ...]


# A negative is a statement about this relation, not the entire listing.
EXCLUSIONS = {
    "additional": "additional_product",
    "comparison": "comparison_model",
    "compatibility": "compatibility_target",
    "component": "component_only",
}
PRODUCT_CONTEXT = {
    ("komachine", "stock_entry"): {"query_id", "stock_array", "localized_name", "description_html"},
    ("gobizkorea", "model_name"): {"goods_id", "goods_name", "english_name", "description_html"},
}
PRIORITY = (
    "inherited_hold",
    "dependency_unconfirmed",
    "conflicting_evidence",
    "listing_mismatch",
    "ambiguous_scope",
    "row_assignment_uncertain",
    "ambiguous_missing_value",
    "item_identity_uncertain",
    "item_count_uncertain",
    "missing_evidence",
    "registration_unconfirmed",
    "ambiguous_model",
)


def _resolve(errors, positive, negative):
    """Choose the primary reason only after collecting dependencies and conflicts."""
    if errors:
        reasons = tuple(r for r in PRIORITY if r in errors)
        require(set(reasons) == set(errors), "unranked reason")
        return "held", reasons
    if negative:
        return "excluded", (negative,)
    return "confirmed", (positive,)


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _body(raw):
    """Read visible text, retaining the original evidence and HTML node paths."""
    if not filled(raw):
        return None
    if raw.lstrip().startswith("&lt;"):
        raw = unescape(raw)
    root = html.fragment_fromstring(
        raw, create_parent="div", parser=html.HTMLParser(no_network=True)
    )
    for node in root.xpath(".//script|.//style|.//template|.//footer|.//nav|.//*[@hidden]"):
        node.drop_tree()
    return root


def _visible(node):
    return _text(" ".join(node.itertext()))


def _citation(ref, node):
    return dict(
        evidence_id=ref.key, xpath=node.getroottree().getpath(node), excerpt=_visible(node)[:180]
    )


def _product_description(engine, obs, context, errors, scope_evidence):
    """Recognize a product-specific model heading or an item-scoped wholesale offer.

    This does not establish an exhaustive count or assign any table cell.
    Partial inputs and other page shapes do not receive positive evidence.
    """
    code = engine.raw(obs.code)
    source = engine.scope.source_id
    if not filled(code):
        return []
    doc = obs.code.location.document_id
    fields = defaultdict(list)
    for ref in context:
        fields[engine.ev[ref.key]["rule_id"]].append(ref)
    descriptions = fields["description_html"]
    product = "/props/pageProps/product"

    def path(r):
        return engine.ev[r.key]["locator"]["path"]

    def values(role, pointer):
        return [engine.raw(r) for r in fields[role] if path(r) == pointer]

    # An array is not a declaration of the number of independent sales.
    if source == "komachine":
        owner_path = product + "/id"
        arrays = values("stock_array", product + "/stockNo")
        if arrays != [[code]] or path(obs.code) != product + "/stockNo/0":
            return []
        if values("query_id", "/query/id") not in ([str(engine.owner)], [engine.owner]):
            errors.append("listing_mismatch" if fields["query_id"] else "missing_evidence")
    elif path(obs.code) != "/data/mdlNm":
        return []
    else:
        owner_path = "/data/gdsCd"
        if values("goods_id", "/data/gdsId") != ["GDS_" + str(engine.owner)]:
            errors.append("listing_mismatch" if fields["goods_id"] else "missing_evidence")
        names = values("english_name", "/data/engGdsNm")
        if any(
            filled(n) and _text(n) not in map(_text, values("goods_name", "/data/gdsNm"))
            for n in names
        ):
            errors.append("ambiguous_scope")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", code):
        errors.append("ambiguous_model")
        return []
    if not any(
        r.location.document_id == doc and path(r) == owner_path for r in engine.listing_refs
    ):
        errors.append("missing_evidence")
    citations = []
    subjects = {}
    # Match the candidate itself in a dedicated role statement, never a
    # substring of another model or an arbitrary mention in product prose.
    token = rf"(?-i:{re.escape(code)})"
    exclusive = re.compile(
        rf"(?:(?:(?:compatibility target|component) only|(?:호환 대상|구성품) 전용)\s*:\s*{token}"
        rf"|{token} is (?:a (?:component|compatibility target) only"
        rf"|only a (?:component|compatibility target)))\.?",
        re.I,
    )
    uncertain = re.compile(
        rf"(?:compatible with\s+|(?:compatibility target|components?|호환 대상|구성품)\s*:\s*)"
        rf"{token}\.?",
        re.I,
    )
    for ref in descriptions:
        root = _body(engine.raw(ref))
        if root is None:
            continue
        text = _visible(root)
        if not text:
            continue
        paragraphs = [p for p in root.iter("p") if _visible(p)]
        # Do not infer a sale from compatibility lists, ancillary tables,
        # comparison prose or a page-wide contact footer.
        if re.search(
            r"\b(?:comparison|reference only|not for sale|sold separately|"
            r"discontinued|alternative models?|available models?|series)\b|비교용|판매중단",
            text,
            re.I,
        ):
            errors.append("ambiguous_scope")
        models = re.findall(r"\bModel\s*[:#]?\s*\b([A-Za-z0-9]+[-.][A-Za-z0-9._-]+)", text, re.I)
        if any(m != code for m in models):
            errors.append("conflicting_evidence")
        if not paragraphs:
            continue
        first = _visible(paragraphs[0])
        if (
            source == "komachine"
            and not re.fullmatch(product + r"/i18n/\d+/description", path(ref))
            or source == "gobizkorea"
            and path(ref) != "/data/dtlExpln"
        ):
            continue
        for p in paragraphs:
            statement = _visible(p)
            if exclusive.fullmatch(statement):
                scope_evidence.append(dict(_citation(ref, p), role="exclusive"))
            elif uncertain.fullmatch(statement):
                scope_evidence.append(dict(_citation(ref, p), role="uncertain"))
        if source == "komachine":
            names = values("localized_name", path(ref).rsplit("/", 1)[0] + "/name")
            if len(names) != 1 or not filled(names[0]):
                continue
            # One heading in the same language entry, followed by a dedicated
            # product specification section. Never use a matching table alone.
            heading = re.fullmatch(re.escape(_text(names[0])) + r"\s+Model\s*:?\s*(\S+)", first)
            if heading and heading[1] != code:
                errors.append("conflicting_evidence")
            # Compare leading product subjects across locales, not model lists,
            # accessory mentions, specification rows or codes from other pages.
            subject = re.match(
                r"([A-Za-z]+-\d+[A-Za-z0-9]*)(?:\s*[은는]\s+|\s+(?:[A-Za-z][^.;:]{0,160},\s+)?is an? )",
                first,
            )
            if subject and re.search(
                r"호환|구성품|부속품|비교|compatib|component|accessory|comparison", first, re.I
            ):
                subject = None
            if text.startswith(first) and (heading or subject):
                model = (heading or subject)[1]
                if model.split("-")[0] == code.split("-")[0]:
                    subjects[path(ref)] = dict(
                        _citation(ref, paragraphs[0]), role="subject", model=model
                    )
            specs = [p for p in paragraphs if _visible(p).casefold() == "specifications"]
            if (
                heading
                and heading[1] == code
                and specs
                and text.startswith(first)
                and specs[0].xpath("following::table[.//tr]")
                and len(paragraphs) > 2
            ):
                table = specs[0].xpath("following::table[.//tr]")[0]
                citations.extend(_citation(ref, p) for p in (paragraphs[0], specs[0], table))
        else:
            titles = values("goods_name", "/data/gdsNm")
            if len(titles) != 1 or not filled(titles[0]):
                continue
            title = _text(titles[0])
            heading = re.split(r"\s+[–—-]\s+", first, maxsplit=1)[0]
            # Require a repeated product subject, matching measures and a
            # first-person supply statement in the description itself.
            measures = set(re.findall(r"\b\d+(?:\.\d+)?(?:W|m|V|A)\b", title))
            body_measures = set(re.findall(r"\b\d+(?:\.\d+)?(?:W|m|V|A)\b", text))
            offers = [
                p
                for p in paragraphs
                if re.search(r"\bwe offer\b[^.!?]{0,80}\bwholesale\b", _visible(p), re.I)
            ]
            inquiries = [p for p in paragraphs if "wholesale inquiries" in _visible(p).lower()]
            subject = [p for p in paragraphs[1:] if heading in _visible(p)]
            if (
                heading
                and (title == heading or title.startswith(heading + " "))
                and text.startswith(first)
                and measures
                and measures == body_measures
                and subject
                and offers
                and inquiries
                and not root.xpath(".//table")
                and all(
                    p.getparent() == paragraphs[0].getparent()
                    for p in (subject[0], offers[0], inquiries[0])
                )
            ):
                citations.extend(
                    _citation(ref, p) for p in (paragraphs[0], subject[0], offers[0], inquiries[0])
                )
            elif measures and body_measures - measures:
                errors.append("ambiguous_scope")
    models = {s["model"] for s in subjects.values()}
    if code in models and len(models) > 1:
        scope_evidence.extend(subjects.values())
    return citations


def index(rows, field):
    result = {}
    for row in rows:
        name = row[field]
        require(
            (key(name) if field == "source_item_key" else filled(name)) and name not in result,
            f"invalid or duplicate {field}",
        )
        result[name] = row
    return result


class Engine:
    def __init__(self, row, revision):
        require(filled(revision), "input revision")
        row = json.loads(pack(row))  # immutable snapshot relative to the caller
        listing = row["listing"]
        self.owner = listing.get("source_listing_key")
        require(key(self.owner) and listing.get("evidence_refs"), "missing listing key")
        self.ev = index(row["evidence"], "evidence_id")
        docs = index(row["documents"], "document_id")
        locations = {}
        for eid, e in self.ev.items():
            require(
                e["document_id"] in docs and e["locator"].get("path") is not None,
                "unresolved document or locator",
            )
            locations[eid] = Location(e["document_id"], pack(e["locator"]))
        self.scope = InputRef(
            row["source"]["source_id"],
            row["schema_version"],
            row["source"]["mapping_version"],
            listing["listing_id"],
            identity(revision, row),
            tuple(locations.values()),
        )
        self.refs = {eid: Ref(self.scope, "evidence", eid, loc) for eid, loc in locations.items()}
        self.listing_refs = tuple(self.refs[i] for i in listing["evidence_refs"])

        # Keep labels as evidence. Only the matched number_row header is
        # non-identifying; other th cells can themselves contain keys.
        def is_label(ref):
            ev = self.ev[ref.key]
            loc = ev["locator"]
            if loc["kind"] != "dom":
                return False
            if re.search(r"/dt(?:\[\d+\])?$", loc["path"]):
                return True
            return (
                ev["rule_id"] == "number_row"
                and self.raw(ref) == "제품 번호"
                and re.search(r"/th(?:\[\d+\])?$", loc["path"])
            )

        values = [r for r in self.listing_refs if not is_label(r)]
        require(
            values and all(pack(self.raw(r)) == pack(self.owner) for r in values),
            "conflicting listing keys",
        )
        require(
            all(c["pre_quote_recommendation_allowed"] is False for c in row["commercial_context"]),
            "commercial restriction",
        )
        self.commercial = {eid for c in row["commercial_context"] for eid in c["evidence_refs"]}
        self.product_context = defaultdict(list)
        self.model_refs = defaultdict(list)
        for eid, ev in self.ev.items():
            if ev["presence"] == "present" and eid not in self.commercial:
                self.product_context[ev["document_id"]].append(self.refs[eid])
                if (self.scope.source_id, ev["rule_id"]) in PRODUCT_CONTEXT and key(
                    self.raw(self.refs[eid])
                ):
                    self.model_refs[ev["rule_id"]].append(self.refs[eid])
        self.existing = index(row["listing_items"], "source_item_key")
        for item in self.existing.values():
            require(
                item["listing_id"] == self.scope.listing_id and item["registration_refs"],
                "invalid existing item",
            )
        self.relations = index(row["relations"], "relation_id")
        self.holds = index(row["holds"], "hold_id")
        self.links = defaultdict(set)
        self.held_codes = defaultdict(set)
        by_path = defaultdict(list)
        for eid, ev in self.ev.items():
            loc = ev["locator"]
            by_path[ev["document_id"], loc["kind"], loc["path"]].append(eid)
        for rid, rel in self.relations.items():
            require(rel["status"] in ("linked", "held"), "relation status")
            if rel["status"] == "held":
                require(
                    rel.get("hold_id") in self.holds
                    and self.holds[rel["hold_id"]]["target_ref"] == rid,
                    "missing L1 hold",
                )
            for eid in rel["evidence_refs"]:
                require(eid in self.ev, "dangling relation")
                self.links[eid].add(rid)
        for hid, hold in self.holds.items():
            rid = hold["target_ref"]
            rel = self.relations.get(rid)
            require(rel and rel["status"] == "held" and rel["hold_id"] == hid, "unlinked L1 hold")
            for eid in rel["evidence_refs"] + hold["evidence_refs"] + hold.get("conflict_refs", []):
                require(eid in self.ev, "dangling hold")
                ev = self.ev[eid]
                loc = ev["locator"]
                # Multiple rules may observe the same physical source field.
                for alias in by_path[ev["document_id"], loc["kind"], loc["path"]]:
                    self.links[alias].add(rid)
                if key(ev.get("raw_value")):
                    self.held_codes[ev["rule_id"], pack(ev["raw_value"])].add(rid)

    def raw(self, ref):
        if ref is None:
            return None
        require(self.refs.get(ref.key) == ref, "foreign or altered evidence")
        e = self.ev[ref.key]
        return e.get("raw_value") if e["presence"] == "present" else None

    def relation(self, rid):
        rel = self.relations[rid]
        holds = (rel["hold_id"],) if rel["status"] == "held" else ()
        return Ref(self.scope, "relation", rid, hold_ids=holds)

    def row_key(self, ref):
        self.raw(ref)
        loc = self.ev[ref.key]["locator"]
        return ref.location.document_id, loc["kind"], loc["parent_ref"]

    def _decision(
        self,
        kind,
        refs,
        links,
        errors,
        positive,
        negative,
        item_id,
        result,
        parent=None,
        availability=None,
    ):
        evidence = dict.fromkeys(refs)
        dependencies, holds, conflicts = {}, {}, {}
        for link in links:
            if kind == "item_cardinality" and link.kind == "decision":
                require(link.input_ref == self.scope, "foreign decision")
            else:
                require(
                    link.key in self.relations and link == self.relation(link.key),
                    "foreign or altered relation",
                )
            dependencies[link] = None
        for ref in refs:
            self.raw(ref)
            require(ref.key not in self.commercial, "commercial field used as attribution input")
            for rid in sorted(self.links[ref.key]):
                # Shared listing keys are background, not dependencies on every
                # option relation that happens to cite the same listing.
                if ref in self.listing_refs and self.relations[rid]["from_ref"] != ref.key:
                    continue
                dependencies[self.relation(rid)] = None
        if parent:
            dependencies[
                Ref(
                    self.scope,
                    "decision",
                    parent.decision_id,
                    hold_ids=tuple(h.key for h in parent.inherited_hold_refs),
                )
            ] = None
            if parent.status != "confirmed":
                errors.append("dependency_unconfirmed")
        for dep in dependencies:
            for hid in dep.hold_ids:
                h = self.holds[hid]
                holds[Ref(self.scope, "hold", hid)] = None
                for eid in h["evidence_refs"]:
                    evidence[self.refs[eid]] = None
                for eid in h.get("conflict_refs", []):
                    conflicts[self.refs[eid]] = None
        if holds:
            errors.append("inherited_hold")
        if "conflicting_evidence" in errors or "listing_mismatch" in errors:
            conflicts.update(dict.fromkeys(refs))
        status, reasons = _resolve(errors, positive, negative)
        if not parent and status != "confirmed" and kind != "item_identity":
            item_id = None
        token = identity(
            self.scope.revision,
            kind,
            sorted(r.key for r in refs),
            sorted(d.key for d in dependencies),
            parent.decision_id if parent else None,
        )
        return Decision(
            "d:" + token,
            self.scope,
            item_id,
            parent.candidate_ref if parent else Ref(self.scope, "candidate", "c:" + token),
            kind,
            tuple(dict.fromkeys(refs)),
            pack(result),
            tuple(evidence),
            status,
            reasons[0],
            reasons,
            tuple(conflicts),
            tuple(holds),
            tuple(dependencies),
            availability,
        )

    def _sale(self, observations, multiple, repeated):
        code = self.raw(observations[0].code)
        existing = self.existing.get(code) if key(code) else None
        refs = list(self.listing_refs)
        links, errors = [], []
        offers, purchase = set(), set()
        citations, exclusions = [], set()
        scope_evidence = []
        registered = mapped_model = False
        if existing:
            refs.extend(self.refs[i] for i in existing["registration_refs"])
        for obs in observations:
            fields = [
                r
                for r in (
                    obs.code,
                    obs.owner,
                    obs.registered,
                    obs.offer,
                    obs.stock,
                    obs.purchasable,
                    obs.label,
                )
                if r is not None
            ]
            refs.extend(fields)
            links.extend(obs.relations)
            # A repeated occurrence of a held identifier cannot create a fresh item.
            rule = self.ev[obs.code.key]["rule_id"]
            roles = PRODUCT_CONTEXT.get((self.scope.source_id, rule))
            context = dict.fromkeys(obs.context)
            if roles:
                # Never allow a caller to omit a contradictory locale or a
                # held description from a mapped product's evidence.
                for ref in self.product_context[obs.code.location.document_id]:
                    if self.ev[ref.key]["rule_id"] in roles:
                        context[ref] = None
            for ref in context:
                value = self.raw(ref)
                require(
                    ref.location.document_id == obs.code.location.document_id,
                    "foreign document context",
                )
                role = self.ev[ref.key]["rule_id"]
                refs.append(ref)
                if (
                    role in EXCLUSIONS
                    and value == code
                    and self.row_key(ref) == self.row_key(obs.code)
                ):
                    exclusions.add(EXCLUSIONS[role])
                if role == "configuration" and filled(value):
                    errors.append("ambiguous_scope")
                if (
                    role == "title_raw"
                    and rule == "model_row"
                    and filled(code)
                    and filled(value)
                    and any(
                        self.ev[r.key]["rule_id"] == "number_row" and self.raw(r) == self.owner
                        for r in self.listing_refs
                    )
                ):
                    if any(
                        t != code and t.replace("-", "") == code.replace("-", "")
                        for t in re.findall(r"\b[A-Za-z]+-?\d+[A-Za-z0-9]*\b", value)
                    ):
                        errors.append("item_identity_uncertain")
            if roles:
                path = self.ev[obs.code.key]["locator"]["path"]
                mapped_model |= len(self.model_refs[rule]) == 1 and path in (
                    "/data/mdlNm",
                    "/props/pageProps/product/stockNo/0",
                )
                proof = _product_description(self, obs, context, errors, scope_evidence)
                if proof and len(self.model_refs[rule]) != 1:
                    errors.append("item_identity_uncertain")
                    refs.extend(self.model_refs[rule])
                citations.extend(proof)
            for rid in sorted(self.held_codes[rule, pack(code)]):
                links.append(self.relation(rid))
            if len({self.row_key(r) for r in fields}) != 1:
                errors.append("ambiguous_scope")
            offer = self.raw(obs.offer)
            if filled(offer):
                offers.add(offer)
            if obs.registered or obs.owner:
                owner = self.raw(obs.owner)
                if not key(owner):
                    errors.append("missing_evidence")
                elif pack(owner) != pack(self.owner) and offer != "additional":
                    errors.append("listing_mismatch")
                if self.raw(obs.registered) is True:
                    registered = True
                elif offer != "additional" and not existing:
                    errors.append("registration_unconfirmed")
            if type(self.raw(obs.purchasable)) is bool:
                purchase.add(self.raw(obs.purchasable))
        exclusions.update(EXCLUSIONS[o] for o in offers if o in EXCLUSIONS)
        if len(exclusions) > 1:
            errors.append("conflicting_evidence")
        negative = min(exclusions, default=None)
        direct = offers & {"supply", "quote", "single"}
        if "single" in direct and multiple:
            errors.append("conflicting_evidence")
        if negative and (
            direct or citations or existing or registered and negative != "additional_product"
        ):
            errors.append("conflicting_evidence")
        if repeated and not existing and not registered and not direct and not negative:
            errors.append("item_identity_uncertain")
        if not key(code) or any(
            self.ev[o.code.key].get("notation") == "missing_symbol" for o in observations
        ):
            errors.append("item_count_uncertain")
        if existing:
            kind, reason = "item_identity", "existing_item_matched"
        elif registered:
            kind, reason = "registered_configuration", "registered_configuration_confirmed"
        elif "single" in direct:
            kind, reason = "sales_target", "single_sales_item_confirmed"
        else:
            kind, reason = "sales_model", "sales_model_confirmed"
            if not direct and not citations and not negative and not errors:
                if any(
                    o.stock or self.ev[o.code.key]["rule_id"].startswith("registered_code_")
                    for o in observations
                ):
                    errors.append("registration_unconfirmed")
                elif mapped_model:
                    errors.append("missing_evidence")
                else:
                    errors.append("ambiguous_model")
        if (
            any(
                self.ev[o.code.key]["rule_id"] in ("option_row", "package_number")
                for o in observations
            )
            and not negative
        ):
            errors.append("item_identity_uncertain")
        item = (
            existing["listing_item_id"]
            if existing
            else "l2:" + identity(self.scope.source_id, self.scope.listing_id, code)
        )
        availability = (
            "available"
            if purchase == {True}
            else ("unavailable" if purchase == {False} else "unknown")
        )
        result = {"code": code, "offers": sorted(offers)}
        if citations:
            result["description_evidence"] = citations
        if scope_evidence:
            result["scope_evidence"] = scope_evidence
            roles = {c["role"] for c in scope_evidence}
            positive = direct or citations or registered or existing
            if "subject" in roles or ("exclusive" in roles and positive):
                errors.append("conflicting_evidence")
            if not negative and ("uncertain" in roles or ("exclusive" in roles and not positive)):
                errors.append("ambiguous_scope")
        return self._decision(
            kind, refs, links, errors, reason, negative, item, result, availability=availability
        )

    def _spec(self, spec, parent):
        refs = [spec.value]
        errors = []
        code, value = self.raw(spec.sale.code), self.raw(spec.value)
        applies = self.raw(spec.applies)
        if spec.applies:
            refs.append(spec.applies)
        if not isinstance(applies, list):
            applies = [applies]
        if (
            not applies
            or not all(map(key, applies))
            or self.row_key(spec.value) != self.row_key(spec.applies)
        ):
            errors.append("row_assignment_uncertain")
        if self.ev[spec.value.key].get("notation") == "missing_symbol":
            errors.append("ambiguous_missing_value")
        elif value is None or isinstance(value, str) and not filled(value):
            errors.append("missing_evidence")
        reason = (
            "shared_spec_confirmed"
            if len(set(map(pack, applies))) > 1
            else "spec_assignment_confirmed"
        )
        negative = None if pack(code) in map(pack, applies) else "not_applicable_to_item"
        return self._decision(
            "spec_assignment",
            refs,
            spec.relations,
            errors,
            reason,
            negative,
            parent.listing_item_id,
            {"code": code, "row": applies, "value": value},
            parent=parent,
        )

    def cardinality(self, result, total_ref=None):
        """Separate optional listing assessment. Never add it to per-sale counts."""
        parents = [d for d in result.decisions if d.decision_type != "spec_assignment"]
        require(
            parents and all(d.input_ref == self.scope for d in parents), "foreign or empty batch"
        )
        ids = sorted({d.listing_item_id for d in parents if d.status == "confirmed"})
        refs = list(self.listing_refs)
        links = []
        for d in parents:
            refs.extend(d.target_refs)
            links.append(
                Ref(
                    self.scope,
                    "decision",
                    d.decision_id,
                    hold_ids=tuple(h.key for h in d.inherited_hold_refs),
                )
            )
        # The caller must provide the complete candidate batch. A deficit
        # cannot be resolved by counting rows, even for a single code.
        total = self.raw(total_ref)
        if total_ref is not None:
            require(
                self.ev[total_ref.key]["rule_id"] == "listing_item_count", "not a listing count"
            )
            refs.append(total_ref)
        uncertain = (
            any(d.status == "held" for d in parents)
            or not ids
            or type(total) is not int
            or total != len(ids)
        )
        return self._decision(
            "item_cardinality",
            refs,
            links,
            ["item_count_uncertain"] if uncertain else [],
            "multiple_sales_items_confirmed" if len(ids) > 1 else "single_sales_item_confirmed",
            None,
            None,
            {"confirmed_items": ids, "total": None if uncertain else len(ids)},
        )

    def run(self, sales, specs=()):
        """Evaluate a complete batch of scoped observations for one listing."""
        groups = defaultdict(list)
        occurrences = defaultdict(set)
        for obs in sales:
            code = self.raw(obs.code)
            if key(code):
                occurrences[pack(code)].add(obs.code.key)
            identified = key(code) and (
                code in self.existing
                or self.raw(obs.registered) is True
                or self.raw(obs.offer) in ("single", "supply", "quote")
            )
            group = ("code", pack(code)) if identified else ("unknown", obs.code.key)
            groups[group].append(obs)
        parents, decisions, items = {}, [], []
        multiple = (
            sum(
                any(
                    self.raw(o.registered) is True
                    or self.raw(o.offer) in ("single", "supply", "quote")
                    for o in group
                )
                for group in groups.values()
            )
            > 1
        )
        for group in sorted(groups):
            observations = sorted(groups[group], key=lambda o: o.code.key)
            repeated = len(occurrences[pack(self.raw(observations[0].code))]) > 1
            d = self._sale(observations, multiple, repeated)
            decisions.append(d)
            parents.update(dict.fromkeys(observations, d))
            if d.status == "confirmed" and d.reason_code != "existing_item_matched":
                items.append(NewItem(d))
        for spec in specs:
            require(spec.sale in parents, "unbound specification")
            decisions.append(self._spec(spec, parents[spec.sale]))
        return Result(tuple(decisions), tuple(items))
