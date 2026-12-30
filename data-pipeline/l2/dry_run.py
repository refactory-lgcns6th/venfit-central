"""Read-only candidate binding for one Engine snapshot. No inferred flags."""

import re
from collections import defaultdict
from dataclasses import dataclass

from .engine import EXCLUSIONS, Sale, key, pack
from .records import Ref

# Primary observations retain separate locations, even for equal raw values.
PRIMARY = {
    "daara": ("model_row",),
    "daedanhae": ("form_option", "model_label"),
    "devicemart": ("option_row",),
    "komachine": ("stock_entry",),
    "gobizkorea": ("model_name",),
    "tradekorea": ("part_display",),
    "ssangyongtms": ("variant_sku", "registered_code_1", "registered_code_2", "registered_code_3"),
}
TITLES = {
    "daara": ("title_raw",),
    "tradekorea": ("input_name", "title_raw", "document_title"),
    "gobizkorea": ("goods_name", "english_name"),
    "komachine": ("localized_name",),
}


@dataclass(frozen=True)
class Binding:
    """Audit roles include evidence withheld from attribution, e.g. commercial fields."""

    sale: Sale
    context: tuple[tuple[str, Ref], ...]


@dataclass(frozen=True)
class DryRunInput:
    bindings: tuple[Binding, ...]
    unsupported_reason: str | None
    # Unexpanded maps and pre-existing holds remain visible even without a sale.
    combination_maps: tuple[Ref, ...]
    holds: tuple[Ref, ...]

    def count_input(self, counts):
        """Exactly one bucket per valid listing. Holds are a subset, not a bucket."""
        if self.bindings:
            counts["run"] += 1
        else:
            counts["unsupported"] += 1
            counts[self.unsupported_reason] += 1
            if self.holds:
                counts["unsupported_with_holds"] += 1


def _unsupported(source, maps, holds):
    if maps:
        return "combination_map_without_code"
    if holds:
        return "no_candidate_with_l1_holds"
    return {
        "daedanhae": "no_form_option_or_model",
        "devicemart": "no_option_row",
        "ssangyongtms": "no_variant_or_registration",
    }.get(source, "no_candidate_evidence")


def bind(engine):
    """Bind only L1 references from this snapshot. Never turn raw context into flags."""
    source = engine.scope.source_id
    rows = defaultdict(lambda: defaultdict(list))
    form_cells = defaultdict(list)
    documents = defaultdict(list)
    maps = []
    holds = tuple(Ref(engine.scope, "hold", hid) for hid in engine.holds)
    titles = defaultdict(list)
    codes = []
    for eid, ev in engine.ev.items():
        ref = engine.refs[eid]
        name = ev["rule_id"]
        value = engine.raw(ref)
        if ev["presence"] == "present":
            documents[ref.location.document_id].append((name, ref))
            if (
                source == "ssangyongtms"
                and name == "registered_combinations"
                and isinstance(value, dict)
                and value
            ):
                maps.append(ref)
        if eid in engine.commercial or ev.get("notation") in ("blank", "missing_symbol"):
            continue
        if name in ("model_row", "model_label") and not re.search(
            r"/(?:td|dd)(?:\[\d+\])?$", ev["locator"]["path"]
        ):
            continue
        rows[engine.row_key(ref)][name].append(ref)
        if name in ("form_goods", "form_option"):
            cell = ev["locator"]["path"].rsplit("/", 2)[0]
            if re.search(r"/td(?:\[\d+\])?$", cell):
                form_cells[ref.location.document_id, cell, name].append(ref)
        if not key(value):
            continue
        if name in PRIMARY.get(source, ()):
            codes.append(ref)
        elif name in TITLES.get(source, ()):
            titles[name].append(ref)

    def context(code):
        doc, _, parent = engine.row_key(code)
        rule = engine.ev[code.key]["rule_id"]
        for role, ref in documents[doc]:
            path = engine.ev[ref.key]["locator"]["path"]
            if role in TITLES.get(source, ()) or role in (
                "description_html",
                "stock_array",
                "query_id",
                "goods_id",
            ):
                # Listing-level context only, not model-specific specifications.
                yield role, ref
            elif (role == "configuration" or role in EXCLUSIONS) and engine.row_key(
                ref
            ) == engine.row_key(code):
                yield role, ref
            elif rule == "variant_sku" and (
                (role == "variant_name" and engine.row_key(ref) == engine.row_key(code))
                or (role == "offer_state_raw" and path == parent + "/offers/availability")
                or (role == "offer_seller_ref" and path == parent + "/offers/seller/@id")
            ):
                yield role, ref
            elif rule.startswith("registered_code_") and ref in maps and path == parent:
                leaf = engine.ev[code.key]["locator"]["path"].rsplit("/", 1)[-1]
                field = leaf.replace("~1", "/").replace("~0", "~")
                if pack(engine.raw(ref).get(field)) != pack(engine.raw(code)):
                    raise ValueError("L1 registration key and map disagree")
                yield role, ref

    fallback = not codes
    if fallback:
        for name in TITLES.get(source, ()):
            if titles[name]:
                codes.append(titles[name][0])
                break
    if not codes:
        return DryRunInput((), _unsupported(source, maps, holds), tuple(maps), holds)

    bindings = []
    for ref in codes:
        name = engine.ev[ref.key]["rule_id"]
        row = rows[engine.row_key(ref)]

        def one(role, *, row=row):
            matches = row.get(role, ())
            return matches[0] if len(matches) == 1 else None

        # Keep support for explicit typed fields, separate from informative
        # offer state, party references and registered order codes.
        unique = sum(len(row.get(role, ())) for role in PRIMARY[source]) == 1
        owner = one(
            {"option_row": "option_goods_ref", "form_option": "form_goods"}.get(name, "owner")
        )
        if name == "form_option" and owner is None:
            # Sibling inputs share a td, not a locator parent. Preserve both
            # paths; the engine still enforces its stricter scope check.
            cell = engine.ev[ref.key]["locator"]["path"].rsplit("/", 2)[0]
            prefix = (ref.location.document_id, cell)
            goods = form_cells[(*prefix, "form_goods")]
            if len(goods) == len(form_cells[(*prefix, name)]) == 1:
                owner = goods[0]
        fields = {}
        if unique and not fallback:
            for role, matches in row.items():
                if len(matches) != 1:
                    continue
                value = engine.raw(matches[0])
                if (role == "registered" and type(value) is bool) or (
                    role == "offer" and value in ("single", "supply", "quote", *EXCLUSIONS)
                ):
                    fields[role] = matches[0]
        label = one(
            {
                "option_row": "option_label",
                "model_name": "goods_name",
                "variant_sku": "variant_color",
            }.get(name, "label")
        )
        evidence = list(context(ref))
        for field in (ref, owner, label):
            if field is not None:
                evidence.append((engine.ev[field.key]["rule_id"], field))
        evidence.extend(fields.items())
        # Only registration dependencies affect identity. Commercial state
        # and seller information are not registration or recommendation inputs.
        dependencies = set()
        if name.startswith("registered_code_"):
            for role, field in evidence:
                if role in (name, "registered_combinations"):
                    dependencies.update(engine.links.get(field.key, ()))
            item = engine.existing.get(engine.raw(ref))
            if item and ref.key in item["registration_refs"]:
                evidence.append(
                    ("listing_item", Ref(engine.scope, "item", item["listing_item_id"]))
                )
        # The engine evaluates immutable evidence references, never a generated
        # offer or registration marker. Availability and seller stay audit-only.
        evaluation = tuple(
            dict.fromkeys(
                r
                for role, r in evidence
                if r.kind == "evidence"
                and r.key not in engine.commercial
                and role not in ("offer_state_raw", "offer_seller_ref", "variant_name")
            )
        )
        sale = Sale(
            ref,
            owner=owner,
            label=label,
            context=evaluation,
            **fields,
            relations=tuple(engine.relation(r) for r in sorted(dependencies)),
        )
        bindings.append(Binding(sale, tuple(dict.fromkeys(evidence))))
    return DryRunInput(tuple(bindings), None, tuple(maps), holds)


def candidates(engine):
    """Compatibility view for callers that only need engine inputs."""
    for binding in bind(engine).bindings:
        yield binding.sale
