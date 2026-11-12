"""Typed access layer over the Arelle DTS model.

Arelle's model is honest about its types: `rel.toModelObject` is
`ModelObject | None`, `concept.qname` is `QName | None`,
`relSet.rootConcepts` is `list[ModelObject]`, and so on. Our taxonomy
extraction code relies on much stronger guarantees (concept-to-concept arcs,
concepts that always have QNames, ...). This module is where those guarantees
are checked, exactly once, so that everything downstream can work with clean
types instead of scattering asserts and isinstance checks at every call site.

The layering rule:

- This module answers "did Arelle give us the *shape* we expect?" (type
  narrowing, None checks, cardinality). Violations raise
  :class:`ArelleModelInconsistency`.
- Callers (e.g. ``taxonomy_info.py``) answer "does the taxonomy *content*
  make sense?" (duplicate dimension defaults, empty presentations, ...) and
  handle their own logging policy.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Self, TypeGuard, get_args

from arelle import XbrlConst
from arelle.ModelDtsObject import (
    ModelConcept,
    ModelRelationship,
    ModelResource,
    ModelRoleType,
)
from arelle.ModelFormulaObject import (
    ModelConsistencyAssertion,
    ModelExistenceAssertion,
    ModelFormula,
    ModelValueAssertion,
)
from arelle.ModelValue import QName
from arelle.ModelXbrl import ModelXbrl

from mireport.arelle.diagnostics import ArelleDiagnostic
from mireport.arelle.support import ArelleModelInconsistency, unique_list

_NO_NAMESPACE_HINT = (
    'check that the taxonomy schemas have elementFormDefault="qualified" set '
    "(without it, locally declared elements end up in no namespace)"
)

# XML Schema's implicit type for an element with no type attribute and no
# inline type -- see typeQNamesOfTypedDomainElement(). Prefix-less:
# canonicalisation assigns one per namespace, same as any other QName
# without a source prefix.
_QNAME_XSD_ANY_TYPE = QName(None, XbrlConst.xsd, "anyType")

Balance = Literal["debit", "credit"]
"""The two values XBRL 2.1 section 5.1.1.2 allows for xbrli:balance."""

_BALANCE_VALUES: frozenset[str] = frozenset(get_args(Balance))


def _isBalance(value: str) -> TypeGuard[Balance]:
    return value in _BALANCE_VALUES


def _requireNamespaced(qname: QName, context: Callable[[], str]) -> QName:
    """All QNames we extract must have a namespace, otherwise they cannot be
    canonicalised (see ArelleQNameCanonicaliser). A missing *prefix* is fine:
    it just means the source document used a default namespace declaration,
    and canonicalisation assigns a prefix per namespace anyway.

    `context` is a callable so the (comparatively expensive) diagnostic text
    is only built on failure — this runs on every extracted QName."""
    if qname.namespaceURI is None:
        raise ArelleModelInconsistency(
            ArelleDiagnostic.error(
                "QName has no namespace defined",
                qname=repr(qname),
                context=context(),
                hint=_NO_NAMESPACE_HINT,
            )
        )
    return qname


def qnameOf(concept: ModelConcept) -> QName:
    """Return the concept's QName, which our extraction requires to exist and
    have a namespace."""
    if (qname := concept.qname) is None:
        raise ArelleModelInconsistency(
            ArelleDiagnostic.error("Concept has no QName", concept=repr(concept))
        )
    return _requireNamespaced(qname, lambda: f"of concept {concept!r}")


def _asConcept(obj: object, context: Callable[[], str]) -> ModelConcept:
    """`context` is a callable so the diagnostic text is only built on
    failure — this runs on every extracted relationship target."""
    if not isinstance(obj, ModelConcept):
        raise ArelleModelInconsistency(
            ArelleDiagnostic.error(
                "Expected a ModelConcept", context=context(), got=repr(obj)
            )
        )
    return obj


@dataclass(frozen=True)
class ConceptRelationship:
    """A validated concept-to-concept arc. target/targetQName are never None."""

    target: ModelConcept
    targetQName: QName
    arcrole: str
    consecutiveLinkrole: str
    isUsable: bool
    preferredLabel: str | None
    contextElement: str | None
    isClosed: bool
    order: float
    weight: float | None
    """The arc's @weight: None on any arc that does not carry one (i.e. all
    but calculation arcs), NaN if present but not a number."""

    @classmethod
    def fromArelle(cls, rel: ModelRelationship) -> Self:
        target = _asConcept(
            rel.toModelObject,
            lambda: f"as target of {rel.arcrole} relationship in {rel.linkrole}",
        )
        if (consecutiveLinkrole := rel.consecutiveLinkrole) is None:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Relationship has no linkrole",
                    elr=rel.linkrole,
                    concepts=(qnameOf(target),),
                )
            )
        if (arcrole := rel.arcrole) is None:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Relationship has no arcrole",
                    elr=rel.linkrole,
                    concepts=(qnameOf(target),),
                )
            )
        return cls(
            target=target,
            targetQName=qnameOf(target),
            arcrole=arcrole,
            consecutiveLinkrole=consecutiveLinkrole,
            isUsable=rel.isUsable,
            preferredLabel=rel.preferredLabel,
            contextElement=rel.contextElement,
            isClosed=rel.isClosed,
            order=rel.order,
            weight=rel.weight,
        )


class ResourceRelationship(NamedTuple):
    """A validated concept/roleType-to-resource arc (labels, references)."""

    resource: ModelResource
    role: str | None
    order: float


class ConceptRelationshipSet:
    """Typed wrapper around an Arelle relationship set whose arcs are
    concept-to-concept (presentation, definition arcroles)."""

    def __init__(
        self,
        modelXbrl: ModelXbrl,
        arcroles: str | tuple[str, ...],
        linkrole: str | None = None,
    ) -> None:
        self._modelXbrl = modelXbrl
        self._arcroles = arcroles
        self._relSet = modelXbrl.relationshipSet(arcroles, linkrole)

    @property
    def linkrole(self) -> str:
        linkrole = self._relSet.linkrole
        if not isinstance(linkrole, str):
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Relationship set has no single linkrole",
                    arcroles=self._arcroles,
                    got=repr(linkrole),
                )
            )
        return linkrole

    def rootConcepts(self) -> list[ModelConcept]:
        return [
            _asConcept(root, lambda: f"as root of {self.linkrole}")
            for root in self._relSet.rootConcepts
        ]

    def relationshipsFrom(self, concept: ModelConcept) -> list[ConceptRelationship]:
        return [
            ConceptRelationship.fromArelle(rel)
            for rel in self._relSet.fromModelObject(concept)
        ]

    def relationshipsBySource(
        self,
    ) -> list[tuple[ModelConcept, list[ConceptRelationship]]]:
        """Every arc in the set, grouped by source concept, each group in arc
        order, sources in the order of their first arc. Unlike walking down
        from rootConcepts(), this reaches every arc even where the set has no
        root -- as a calculation network may not, summation-item allowing
        cycles of any kind."""
        return [
            (
                _asConcept(source, lambda: f"as source in {self.linkrole}"),
                [ConceptRelationship.fromArelle(rel) for rel in rels],
            )
            for source, rels in self._relSet.fromModelObjects().items()
        ]

    def hasRelationshipsFrom(self, concept: ModelConcept) -> bool:
        return bool(self._relSet.fromModelObject(concept))

    def hasRelationshipsTo(self, concept: ModelConcept) -> bool:
        return bool(self._relSet.toModelObject(concept))

    def consecutiveSet(self, rel: ConceptRelationship) -> ConceptRelationshipSet:
        """The relationship set to continue tree-walking from `rel`'s target:
        this set, or a new one if the arc has a different consecutive
        linkrole (xbrldt:targetRole)."""
        if rel.consecutiveLinkrole == self.linkrole:
            return self
        return ConceptRelationshipSet(
            self._modelXbrl, self._arcroles, rel.consecutiveLinkrole
        )


class ValidatedModel:
    """Facade over ModelXbrl: everything returned is narrowed or it raises."""

    def __init__(self, modelXbrl: ModelXbrl) -> None:
        self._modelXbrl = modelXbrl
        self._warnedDuplicateRoles: set[str] = set()

    @property
    def conceptCount(self) -> int:
        return len(self._modelXbrl.qnameConcepts)

    def conceptRelationshipSet(
        self,
        arcroles: str | tuple[str, ...],
        linkrole: str | None = None,
    ) -> ConceptRelationshipSet:
        return ConceptRelationshipSet(self._modelXbrl, arcroles, linkrole)

    def resourceRelationshipsFrom(
        self,
        source: ModelConcept | ModelRoleType,
        arcrole: str,
    ) -> Iterator[ResourceRelationship]:
        """Yield validated arcs from `source` to resources (labels, references)."""
        for rel in self._modelXbrl.relationshipSet(arcrole).fromModelObject(source):
            resource = rel.toModelObject
            if not isinstance(resource, ModelResource):
                raise ArelleModelInconsistency(
                    ArelleDiagnostic.error(
                        "Expected a ModelResource as relationship target",
                        arcrole=arcrole,
                        source=repr(source),
                        got=repr(resource),
                    )
                )
            yield ResourceRelationship(
                resource=resource,
                role=resource.role,
                order=rel.order,
            )

    def _baseSets(self) -> Iterator[tuple[str, str]]:
        """(arcrole, linkrole) for every real base set. Arelle's baseSets is
        also keyed by roll-up entries with a None linkrole or link/arc qname,
        which are summaries rather than base sets in their own right."""
        for arcroleUri, linkrole, linkqname, arcqname in self._modelXbrl.baseSets:
            if linkqname is None or arcqname is None or linkrole is None:
                continue
            yield arcroleUri, linkrole

    def linkrolesFor(self, *arcroles: str) -> list[str]:
        """Extended link roles that have a base set for any of `arcroles`.
        Deduplicated, in base-set insertion order."""
        wanted = frozenset(arcroles)
        return unique_list(
            linkrole for arcrole, linkrole in self._baseSets() if arcrole in wanted
        )

    def baseSetsInDTS(self) -> list[tuple[str, str]]:
        """Every (arcrole, linkrole) pair with a real base set in the DTS,
        deduplicated, in base-set insertion order. Unlike linkrolesFor(), this
        does not require the caller to already know which arcroles to look
        for -- it is the primitive for "is this concept referenced by any
        relationship anywhere"."""
        return unique_list(self._baseSets())

    def itemConcepts(self) -> Iterator[tuple[QName, ModelConcept]]:
        """Yield (qname, concept) for item concepts, skipping the xbrli/xbrldt
        infrastructure items (xbrli:item, xbrldt:hypercubeItem, ...)."""
        for concept in self._modelXbrl.qnameConcepts.values():
            if not concept.isItem:
                continue
            qname = qnameOf(concept)
            if qname.namespaceURI in (XbrlConst.xbrli, XbrlConst.xbrldt):
                continue
            yield qname, concept

    def tupleConcepts(self) -> Iterator[QName]:
        """Yield the qname of each tuple concept (not the xbrli infrastructure)."""
        for concept in self._modelXbrl.qnameConcepts.values():
            if not concept.isTuple:
                continue
            qname = qnameOf(concept)
            if qname.namespaceURI != XbrlConst.xbrli:
                yield qname

    def formulaContent(self) -> dict[str, Any]:
        """What XBRL Formula content the DTS loads: the number of each of formula,
        value, existence and consistency assertions that is present, and the
        documents they are in ("linkbases", sorted). Empty if there is none.

        Formula is not executed (the DTS is loaded with formulaAction "none"), but
        its linkbases are parsed into model objects all the same."""
        kinds: tuple[tuple[str, type], ...] = (
            ("formula", ModelFormula),
            ("valueAssertion", ModelValueAssertion),
            ("existenceAssertion", ModelExistenceAssertion),
            ("consistencyAssertion", ModelConsistencyAssertion),
        )
        counts: dict[str, int] = {}
        linkbases: set[str] = set()
        for obj in self._modelXbrl.modelObjects:
            for key, cls in kinds:
                if isinstance(obj, cls):
                    counts[key] = counts.get(key, 0) + 1
                    document = getattr(obj, "modelDocument", None)
                    if document is not None:
                        linkbases.add(document.uri)
                    break
        if not counts:
            return {}
        return {**counts, "linkbases": sorted(linkbases)}

    def concept(self, qname: QName) -> ModelConcept:
        try:
            return self._modelXbrl.qnameConcepts[qname]
        except KeyError:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error("No concept found for QName", concepts=(qname,))
            ) from None

    def typeQNamesOf(self, concept: ModelConcept) -> tuple[QName, QName]:
        """(type QName, base xbrli type QName) for an XBRL item concept.

        For a typed dimension's typed domain element, use
        typeQNamesOfTypedDomainElement() instead, never this one: XBRL
        Dimensions 1.0 section 3.1.9.2 requires that element NOT be a
        member of the xbrli:item substitution group, so it can never have
        an xbrli item type for this method to resolve in the first place.

        N.B. concept.type.qname is used rather than concept.typeQname as it
        gets the namespace prefix right, i.e. something defined in
        modelXbrl.prefixedNamespaces. concept.typeQname works almost the same
        but prefers a prefix from ?the defining schema? which can be one that
        is not defined in modelXbrl.prefixedNamespaces, making it impossible
        to find the namespace.
        """
        if (conceptType := concept.type) is None or conceptType.qname is None:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Concept has no named type", concepts=(qnameOf(concept),)
                )
            )
        if (baseQName := concept.baseXbrliTypeQname) is None:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Concept has no base xbrli type", concepts=(qnameOf(concept),)
                )
            )
        return (
            _requireNamespaced(
                conceptType.qname, lambda: f"of type of {qnameOf(concept)}"
            ),
            _requireNamespaced(
                baseQName, lambda: f"of base type of {qnameOf(concept)}"
            ),
        )

    def balanceOf(self, concept: ModelConcept) -> Balance | None:
        """The concept's xbrli:balance, or None when it declares none.

        XBRL 2.1 section 5.1.1.2 only permits the attribute on monetary items,
        and most monetary items in practice omit it too, so None is the
        common case rather than an error. Arelle hands back the attribute's
        raw text (concept.balance is a plain str | None), so anything other
        than the two schema-permitted values -- which Arelle's own schema
        validation would also have reported -- is treated as a model
        inconsistency here rather than carried into the extracted JSON.
        """
        if (balance := concept.balance) is None:
            return None
        if not _isBalance(balance):
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Concept has an xbrli:balance that is neither debit nor credit",
                    concepts=(qnameOf(concept),),
                    balance=balance,
                )
            )
        return balance

    def typeQNamesOfTypedDomainElement(
        self, element: ModelConcept
    ) -> tuple[QName, QName]:
        """(declared type QName, base XML Schema type QName) for a typed
        dimension's typed domain element.

        This is entirely separate from typeQNamesOf(), not a variant of it:
        that method resolves an XBRL item's xbrli item type, and a typed
        domain element can never have one (XBRL Dimensions 1.0 section
        3.1.9.2 requires it NOT be in the xbrli:item substitution group in
        the first place) -- so there is no xbrli type here to resolve, ever,
        and this method never calls typeQNamesOf() or touches anything
        xbrli-flavoured.

        element.typeQname is the type="" attribute's raw parsed QName --
        populated whenever a type is declared at all, however it's
        declared, regardless of whether Arelle also modeled a ModelType for
        it (which it never does for a bare XML Schema Part 2 primitive like
        xs:string, only for an actual <xs:simpleType>/<xs:complexType>
        *declaration* -- both ESRS's and VSME's own typed dimensions declare
        their domain element as plain type="xs:string", confirmed against
        real data). None means no type attribute and no inline type at all.

        element.baseXsdType is Arelle's own accessor for "the XML Schema
        primitive localName this type is ultimately derived from" -- used
        here rather than reimplementing that walk, and rather than
        baseXbrliTypeQname (which is the wrong tool: it exists to find an
        xbrli type specifically, something this element can never have).
        """
        typeQname = element.typeQname
        declaredType = (
            _QNAME_XSD_ANY_TYPE
            if typeQname is None
            # Drop the source document's prefix, which need not be one
            # modelXbrl.prefixedNamespaces knows -- same reasoning as
            # _QNAME_XSD_ANY_TYPE.
            else _requireNamespaced(
                QName(None, typeQname.namespaceURI, typeQname.localName),
                lambda: f"of type of {qnameOf(element)}",
            )
        )
        baseType = QName(None, XbrlConst.xsd, element.baseXsdType)
        return declaredType, baseType

    def typedDomainElementOf(self, concept: ModelConcept) -> ModelConcept:
        """The typed domain element of a typed dimension concept.

        This is a plain xs:element, not an XBRL item: XBRL Dimensions 1.0
        section 3.1.9.2 requires it NOT be a member of the xbrli:item
        substitution group -- see typeQNamesOfTypedDomainElement() for how
        its type is resolved, which is not the same way an item's is.
        """
        element = concept.typedDomainElement
        if element is None:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Typed dimension has no typed domain element",
                    concepts=(qnameOf(concept),),
                )
            )
        return element

    def roleDefinition(self, roleUri: str) -> str | None:
        """The role type's definition, or None when the role declares none --
        or has no roleType at all, as with the standard link role."""
        matching = self._modelXbrl.roleTypes.get(roleUri)
        if not matching:
            return None
        # Agreeing duplicates (see roleType()) give the first's definition,
        # without the warning: roleType() warns once where the role is used.
        if all(self._roleTypesAgree(matching[0], other) for other in matching[1:]):
            return matching[0].definition or None
        return self.roleType(roleUri).definition or None

    def roleType(
        self,
        roleUri: str,
        onDuplicate: Callable[[ArelleDiagnostic], None] | None = None,
    ) -> ModelRoleType:
        """The one roleType declared for roleUri.

        A DTS that declares the same role twice (a company schema repeating
        ESMA's esef_role-999999) is accepted only when `onDuplicate` is given
        and every declaration agrees on definition and usedOn: the first is
        returned and one warning per role goes to `onDuplicate`. Labels are
        not compared. Disagreeing duplicates still raise."""
        matching = self._modelXbrl.roleTypes.get(roleUri, [])
        if len(matching) > 1 and onDuplicate is not None:
            first = matching[0]
            if all(self._roleTypesAgree(first, other) for other in matching[1:]):
                if roleUri not in self._warnedDuplicateRoles:
                    self._warnedDuplicateRoles.add(roleUri)
                    onDuplicate(
                        ArelleDiagnostic.warning(
                            "Role declared more than once with the same definition"
                            " and usedOn; using the first declaration",
                            elr=roleUri,
                            declarations=len(matching),
                        )
                    )
                return first
        if (num := len(matching)) != 1:
            raise ArelleModelInconsistency(
                ArelleDiagnostic.error(
                    "Wrong number of role type objects found (expected 1)",
                    elr=roleUri,
                    found=num,
                )
            )
        return matching[0]

    @staticmethod
    def _roleTypesAgree(a: Any, b: Any) -> bool:
        return getattr(a, "definition", None) == getattr(b, "definition", None) and (
            getattr(a, "usedOns", None) == getattr(b, "usedOns", None)
        )

    def declaredRoleType(
        self,
        roleUri: str,
        onDuplicate: Callable[[ArelleDiagnostic], None] | None = None,
    ) -> ModelRoleType | None:
        """The roleType the DTS declares for roleUri, or None if it declares
        none -- the normal case for a role XBRL 2.1 itself predefines (e.g.
        http://www.xbrl.org/2003/role/reference), which needs no roleType.
        Unlike roleType(), which every extended link role must have, a missing
        declaration is not an inconsistency here; more than one still is."""
        if not self._modelXbrl.roleTypes.get(roleUri):
            return None
        return self.roleType(roleUri, onDuplicate)
