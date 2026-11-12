"""
This module provides a simple API for querying an XBRL taxonomy including
concept details and presentation networks.
"""

from __future__ import annotations

import logging
import re
import warnings
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto
from functools import cache, cached_property
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple, overload

from mireport.data import registries, taxonomies
from mireport.entrypoints import (
    EntryPointSet,
    describeEntryPointSet,
    entryPointSetOf,
)
from mireport.exceptions import (
    AmbiguousComponentException,
    BrokenQNameException,
    TaxonomyException,
    UnknownTaxonomyException,
    UnsupportedTaxonomyFeatureException,
)
from mireport.json import getJsonFiles, getObject, getResource
from mireport.localise import getBestSupportedLanguage
from mireport.stringutil import normalizeLabelText, stripLabelSuffix
from mireport.typealiases import LabelsByLang
from mireport.utr import UTR
from mireport.xml import (
    ENUM2_NS,
    NCNAME_RE,
    QNAME_RE,
    XBRLI_NS,
    QName,
    QNameMaker,
    getBootstrapQNameMaker,
)

if TYPE_CHECKING:
    from typing import Any, Self

L = logging.getLogger(__name__)

MEASUREMENT_GUIDANCE_LABEL_ROLE = "http://www.xbrl.org/2003/role/measurementGuidance"
STANDARD_LABEL_ROLE = "http://www.xbrl.org/2003/role/label"
DOCUMENTATION_LABEL_ROLE = "http://www.xbrl.org/2003/role/documentation"
TERSE_LABEL_ROLE = "http://www.xbrl.org/2003/role/terseLabel"
VERBOSE_LABEL_ROLE = "http://www.xbrl.org/2003/role/verboseLabel"

TOTAL_LABEL_ROLE = "http://www.xbrl.org/2003/role/totalLabel"
PERIOD_START_LABEL_ROLE = "http://www.xbrl.org/2003/role/periodStartLabel"
PERIOD_END_LABEL_ROLE = "http://www.xbrl.org/2003/role/periodEndLabel"

DEFINITION_GUIDANCE_LABEL_ROLE = "http://www.xbrl.org/2003/role/definitionGuidance"
DISCLOSURE_GUIDANCE_LABEL_ROLE = "http://www.xbrl.org/2003/role/disclosureGuidance"
PRESENTATION_GUIDANCE_LABEL_ROLE = "http://www.xbrl.org/2003/role/presentationGuidance"
MEASUREMENT_GUIDANCE_LABEL_ROLE = "http://www.xbrl.org/2003/role/measurementGuidance"


LABEL_SUFFIX_PATTERN = re.compile(r"\s*\[[A-Z]?[a-z ]+\]\s*$")

ConceptPredicate = Callable[["Concept"], bool]


@cache  # keyed on utr/qnameMaker, not a Concept, since Concept equality is qname-only and would collide across taxonomies.
def _resolveMeasurementGuidanceUnit(
    measurementLabel: str,
    dataType: QName,
    utr: UTR,
    qnameMaker: QNameMaker,
) -> frozenset[QName] | None:
    """If there is a valid UTR unitId or a valid unit QName in
    measurementLabel, return the first one found. Otherwise return None."""
    allValidUnitQNames = frozenset({u for u in utr.getUnitsForDataType(dataType)})
    if not allValidUnitQNames:
        return None

    # Perhaps the label is just a unitId
    if (
        qname := utr.getQNameForUnitId(measurementLabel)
    ) is not None and qname in allValidUnitQNames:
        return frozenset({qname})

    # Perhaps the label is just a unit QNAME
    if qnameMaker.isValidQName(measurementLabel):
        qname = qnameMaker.fromString(measurementLabel)
        if qname in allValidUnitQNames:
            return frozenset({qname})

    valid: list[QName] = []

    # We might have a measurement label that is a mixture of human readable text and units in []
    between_square_bracket_pattern = re.compile(r"\[([^\]]+)\]")
    content = between_square_bracket_pattern.finditer(measurementLabel)

    for m1 in content:
        for m2 in QNAME_RE.finditer(m1.group(1)):
            s = m2.group(0)
            if qnameMaker.isValidQName(s):
                q = qnameMaker.fromString(s)
                if q in allValidUnitQNames:
                    valid.append(q)

    if not valid:
        # If we're still empty, then let's see if someone has used bare unitIds
        delimiters = [" ", ",", "*", "/"]
        if any(c in delimiters for c in measurementLabel):
            desired = {x for x in NCNAME_RE.findall(measurementLabel)}
            allValidUnitIds = {u.localName: u for u in allValidUnitQNames}
            for d in desired:
                q2 = allValidUnitIds.get(d)
                if q2 is not None:
                    valid.append(q2)

    match len(valid):
        case 0:
            return None
        case _:
            return frozenset(valid)


class PeriodType(StrEnum):
    Duration = "duration"
    Instant = "instant"


class Balance(StrEnum):
    """A monetary concept's xbrli:balance (XBRL 2.1 section 5.1.1.2)."""

    Debit = "debit"
    Credit = "credit"


class DimensionContainerType(StrEnum):
    Segment = "segment"
    Scenario = "scenario"


class HypercubeType(StrEnum):
    """Which of the two xbrldt hypercube arcroles declared this cube."""

    Positive = "positive"  # "all": these dimension combinations are valid
    Negative = "negative"  # "notAll": these dimension combinations are excluded


class CalculationArcrole(StrEnum):
    """Which summation-item arcrole a taxonomy's calculation relationships
    use. Both have the same shape (source is the total, target the
    contributing item, with a weight and an order), so are extracted
    identically; they differ in how a processor checks a report against
    them."""

    Xbrl21 = "http://www.xbrl.org/2003/arcrole/summation-item"
    """XBRL 2.1 section 5.2.5.2."""
    Calculations11 = "https://xbrl.org/2023/arcrole/summation-item"
    """Calculations 1.1."""


class PresentationStyle(Enum):
    """The style of a particular presentation group (ELR)."""

    Empty = auto()
    """Empty means there are
    no reportable concepts in the group.
    """

    List = auto()
    """List means there are no dimensionally
    qualified concepts in the group."""

    Table = auto()
    """Table means there are dimensionally
    qualified reportable concepts."""

    Hybrid = auto()
    """Hybrid means there is a mixture of
    dimensionally unqualified reportable concepts and dimensionally qualified
    reportable concepts."""


class Concept:
    """
    Represents a concept in an XBRL taxonomy.
    """

    __slots__ = (
        "_eeDomainMemberStrings",
        "_eeDomainMembers",
        "_eeDomainTree",
        "_eeDomainTreeJSON",
        "_isAbstract",
        "_isDimension",
        "_isHypercube",
        "_isNillable",
        "_isNumeric",
        "_labels",
        "_qnameMaker",
        "_taxonomy",
        "_typedElementQName",
        "balance",
        "baseDataType",
        "dataType",
        "periodType",
        "qname",
        "typedElement",
    )

    def __init__(self, qnameMaker: QNameMaker, s_qname: str, details: dict):
        self.qname: QName = qnameMaker.fromString(s_qname)
        self._qnameMaker = qnameMaker

        self._labels: LabelsByLang = details["labels"]
        self._isAbstract: bool = details.get("abstract", False)
        self._isDimension: bool = details.get("dimension", False)
        self._isHypercube: bool = details.get("hypercube", False)
        self._isNillable: bool = details.get("nillable", False)
        self._isNumeric: bool = details.get("numeric", False)
        self._taxonomy: Taxonomy

        if (period_type := details.get("periodType")) is not None:
            self.periodType = PeriodType(period_type)
        else:
            raise TaxonomyException(
                f"Concept {self.qname} does not specify a period type."
            )

        # Optional, unlike periodType: absent for every non-monetary concept
        # and for any monetary one that declares no xbrli:balance.
        self.balance: Balance | None = None
        if (balance := details.get("balance")) is not None:
            self.balance = Balance(balance)

        if (data_type := details.get("dataType")) is not None:
            self.dataType = self._qnameMaker.fromString(data_type)
        else:
            raise TaxonomyException(
                f"Concept {self.qname} does not specify a data type."
            )

        if (baseDataType := details.get("baseDataType")) is not None:
            self.baseDataType = self._qnameMaker.fromString(baseDataType)
        else:
            raise TaxonomyException(
                f"Concept {self.qname} does not specify a base data type."
            )

        other = details.get("other", {})

        self.typedElement: TypedDomainWrapperElement | None = None
        self._typedElementQName: QName | None = None
        if (tElem := other.get("typedElement")) is not None:
            self._typedElementQName = self._qnameMaker.fromString(tElem)

        self._eeDomainMembers: tuple[Concept, ...] | None = None
        self._eeDomainMemberStrings: list[str] | None = None
        if (eeDom := other.get("ee20DomainMembers")) is not None:
            self._eeDomainMemberStrings = eeDom
        self._eeDomainTree: EnumerationDomainTree | None = None
        self._eeDomainTreeJSON: Mapping[str, Any] | None = other.get("ee20Domain")

    def __repr__(self) -> str:
        return f"Concept(qname={self.qname})"

    def __str__(self) -> str:
        return str(self.qname)

    def __lt__(self, other: object) -> bool:
        if isinstance(other, Concept):
            return str(self.qname) < str(other.qname)
        return NotImplemented

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if isinstance(other, Concept):
            return self.qname == other.qname
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.qname)

    def _reifyUsingTaxonomy(self, taxonomy: Taxonomy) -> None:
        """Reify any bits of the concept that need the rest of the taxonomy."""
        if getattr(self, "_taxonomy", None) is not None:
            raise TaxonomyException(
                f"Already reified with {self._taxonomy=}. New attempt using {taxonomy=}."
            )
        self._taxonomy = taxonomy
        if self._eeDomainMemberStrings is not None:
            self._eeDomainMembers = tuple(
                taxonomy.getConcept(member) for member in self._eeDomainMemberStrings
            )
            self._eeDomainMemberStrings = None
        if self._eeDomainTreeJSON is not None:
            self._eeDomainTree = self._eeDomainTreeFromJSON(
                taxonomy, self._eeDomainTreeJSON
            )
            self._eeDomainTreeJSON = None
        if self._typedElementQName is not None:
            try:
                self.typedElement = taxonomy.getTypedDomainWrapperElement(
                    self._typedElementQName
                )
            except KeyError:
                raise TaxonomyException(
                    f"Concept {self.qname} declares typed dimension domain "
                    f"element {self._typedElementQName}, but the taxonomy has "
                    "no xs_elements entry for it."
                ) from None
            self._typedElementQName = None

    def getLabelForRole(
        self,
        roleUri: str,
        requestedLanguage: str | None = None,
        fallbackLabel: str | None = None,
        fallbackToAnyLang: bool = False,
        fallbackToQName: bool = False,
        removeSuffix: bool = False,
    ) -> str | None:
        """Return the label for *roleUri* in the requested language."""
        if (defaultLanguage := self._taxonomy.defaultLanguage) is None:
            return None

        if not requestedLanguage:
            requestedLanguage = defaultLanguage

        requestedLanguage = requestedLanguage.lower()
        labels_for_lang: Mapping[str, str]
        desired_label = None

        if requestedLanguage in self._labels:
            labels_for_lang = self._labels[requestedLanguage]
            desired_label = labels_for_lang.get(roleUri)
        else:
            label_langs = self._labels.keys()
            wanted_lang = requestedLanguage.partition("-")[0]
            for p in label_langs:
                if p.partition("-")[0] == wanted_lang:
                    labels_for_lang = self._labels[p]
                    desired_label = labels_for_lang.get(roleUri)
                    if desired_label:
                        break

        if not desired_label and fallbackToAnyLang:
            langBuckets = list(self._labels.values())
            if (
                requestedLanguage != defaultLanguage
                and (defaultBucket := self._labels.get(defaultLanguage)) is not None
            ):
                # prioritise default language
                langBuckets.insert(0, defaultBucket)
            # first hit wins
            for d in langBuckets:
                if wrongLangRightRole := d.get(roleUri):
                    desired_label = wrongLangRightRole
                    break

        if desired_label is None and fallbackLabel is not None:
            desired_label = fallbackLabel

        if desired_label is None and fallbackToQName:
            desired_label = str(self.qname)

        if not desired_label or not removeSuffix:
            return desired_label

        return LABEL_SUFFIX_PATTERN.sub("", desired_label)

    @overload
    def getStandardLabel(
        self,
        lang: str | None = None,
        *,
        fallbackIfMissing: str,
        removeSuffix: bool = ...,
        fallbackToAnyLang: bool = ...,
        fallbackToQName: bool = ...,
    ) -> str: ...

    @overload
    def getStandardLabel(
        self,
        lang: str | None = None,
        *,
        fallbackIfMissing: None = None,
        removeSuffix: bool = ...,
        fallbackToAnyLang: bool = ...,
        fallbackToQName: bool = ...,
    ) -> str | None: ...

    def getStandardLabel(
        self,
        lang: str | None = None,
        *,
        fallbackIfMissing: str | None = None,
        removeSuffix: bool = False,
        fallbackToAnyLang: bool = False,
        fallbackToQName: bool = False,
    ) -> str | None:
        return self.getLabelForRole(
            STANDARD_LABEL_ROLE,
            requestedLanguage=lang,
            fallbackLabel=fallbackIfMissing,
            fallbackToAnyLang=fallbackToAnyLang,
            removeSuffix=removeSuffix,
            fallbackToQName=fallbackToQName,
        )

    def getDocumentationLabel(
        self,
        lang: str | None = None,
        *,
        fallbackIfMissing: str | None = None,
        removeSuffix: bool = False,
        fallbackToAnyLang: bool = False,
        fallbackToQName: bool = False,
    ) -> str | None:
        return self.getLabelForRole(
            DOCUMENTATION_LABEL_ROLE,
            requestedLanguage=lang,
            fallbackLabel=fallbackIfMissing,
            removeSuffix=removeSuffix,
            fallbackToAnyLang=fallbackToAnyLang,
            fallbackToQName=fallbackToQName,
        )

    def _getLabelIterable(
        self,
        labelRole: str | None = None,
        lang: str | None = None,
    ) -> Iterable[str]:
        """
        Yield labels for this concept, optionally filtered by role and/or language.

        Args:
            labelRole: Only yield labels with this role.
            lang: Only consider labels in this language.
        """

        # If a specific language is requested, restrict to that mapping
        if lang is not None:
            labelsByRole = self._labels.get(lang)
            if not labelsByRole:
                return  # no labels for this language
            if labelRole is None:
                yield from labelsByRole.values()
            elif (label := labelsByRole.get(labelRole)) is not None:
                yield label
            return

        # No language filter → iterate all languages
        if labelRole is None:
            # Fast path: yield all labels across all languages
            for labelsByRole in self._labels.values():
                yield from labelsByRole.values()
        else:
            # Filter by role across all languages
            for labelsByRole in self._labels.values():
                if (label := labelsByRole.get(labelRole)) is not None:
                    yield label

    def getAllStandardLabels(self) -> tuple[str, ...]:
        """Return a tuple of all standard labels for this concept."""
        return tuple(self._getLabelIterable(STANDARD_LABEL_ROLE))

    @property
    def labelRoles(self) -> frozenset[str]:
        """All label role URIs for which this concept has at least one label."""
        return frozenset(
            role_uri
            for lang_labels in self._labels.values()
            for role_uri in lang_labels
        )

    def getRequiredUnitQNames(self) -> frozenset[QName] | None:
        """If there is a valid UTR unitId or a valid unit QName in the
        measurement guidance label of the concept, return the first one found.
        Otherwise return None.
        """
        if not self.isNumeric:
            return None

        measurementLabel = self.getLabelForRole(
            MEASUREMENT_GUIDANCE_LABEL_ROLE,
            fallbackToAnyLang=True,
        )
        if not measurementLabel:
            # N.B. Deals with None or empty string
            return None

        return _resolveMeasurementGuidanceUnit(
            measurementLabel, self.dataType, self._taxonomy.UTR, self._qnameMaker
        )

    @property
    def isAbstract(self) -> bool:
        return self._isAbstract

    @property
    def isDimension(self) -> bool:
        return self._isDimension

    @property
    def isHypercube(self) -> bool:
        return self._isHypercube

    @property
    def isTypedDimension(self) -> bool:
        return self.isDimension and self.typedElement is not None

    @property
    def isExplicitDimension(self) -> bool:
        return self.isDimension and not self.isTypedDimension

    @property
    def isReportable(self) -> bool:
        return not self.isAbstract

    @property
    def isMonetary(self) -> bool:
        return self.baseDataType == self._qnameMaker.fromNamespaceAndLocalName(
            XBRLI_NS, "monetaryItemType"
        )

    @property
    def isTextblock(self) -> bool:
        return self.dataType.localName == "textBlockItemType"

    @property
    def isDate(self) -> bool:
        return self.baseDataType == self._qnameMaker.fromNamespaceAndLocalName(
            XBRLI_NS, "dateItemType"
        )

    @property
    def isNumeric(self) -> bool:
        return self._isNumeric

    @property
    def isNillable(self) -> bool:
        return self._isNillable

    @property
    def isBoolean(self) -> bool:
        return self.baseDataType == self._qnameMaker.fromNamespaceAndLocalName(
            XBRLI_NS, "booleanItemType"
        )

    @property
    def isEnumerationSingle(self) -> bool:
        return self.dataType == self._qnameMaker.fromNamespaceAndLocalName(
            ENUM2_NS, "enumerationItemType"
        )

    @property
    def isEnumerationSet(self) -> bool:
        return self.dataType == self._qnameMaker.fromNamespaceAndLocalName(
            ENUM2_NS, "enumerationSetItemType"
        )

    @property
    def expandedName(self) -> str:
        return f"{self.qname.namespace}#{self.qname.localName}"

    def getEEDomain(self) -> tuple[Concept, ...]:
        return tuple(self._eeDomainMembers) if self._eeDomainMembers is not None else ()

    def getEEDomainTree(self) -> EnumerationDomainTree | None:
        """The declared domain tree getEEDomain() is flattened from: the
        enum2:domain head, the enum2:linkrole it is declared under, and every
        domain-member arc beneath the head.

        None if this is not an enum2 concept, or the taxonomy JSON predates
        enumeration domain trees being extracted."""
        return self._eeDomainTree

    def getEEDomainHead(self) -> Concept | None:
        """The enum2:domain head of this concept's allowed values. See
        getEEDomainTree() for the tree beneath it, and when this is None."""
        return self._eeDomainTree.domainHead if self._eeDomainTree else None

    def _eeDomainTreeFromJSON(
        self, taxonomy: Taxonomy, jtree: Mapping[str, Any]
    ) -> EnumerationDomainTree:
        """A concept's "other"."ee20Domain", as written by
        TaxonomyInfoExtractor.getDomainTreeForEnumeration()."""
        return EnumerationDomainTree(
            enumeration=self,
            roleUri=jtree["elr"],
            domainHead=taxonomy.getConcept(jtree["domain"]),
            usable=bool(jtree["usable"]),
            relationships=tuple(
                DomainMemberRelationship(
                    roleUri=jrel["elr"],
                    parent=taxonomy.getConcept(jrel["parent"]),
                    member=taxonomy.getConcept(jrel["member"]),
                    order=float(jrel["order"]),
                    usable=bool(jrel["usable"]),
                )
                for jrel in jtree["members"]
            ),
        )

    @property
    def references(self) -> tuple[Reference, ...]:
        """This concept's references, in the same order the reference
        linkbase would present them for this concept (own arc order, then
        role, then parts) -- see Reference and Taxonomy.getReferencesForConcept."""
        return self._taxonomy.getReferencesForConcept(self)

    @property
    def presentationGroups(self) -> frozenset[PresentationGroup]:
        """The presentation groups this concept is a row of -- see
        Taxonomy.getPresentationGroupsForConcept."""
        return self._taxonomy.getPresentationGroupsForConcept(self)


class TypedDomainWrapperElement:
    """
    The typed domain element of a typed dimension: a plain xs:element, not an
    XBRL concept -- XBRL Dimensions 1.0 section 3.1.9.2 requires it NOT be a
    member of the xbrli:item substitution group, so it has no periodType, is
    never a fact's reported concept, and cannot itself be the source or
    target of a linkbase arc the way a Concept can. Loaded from its own
    "xs_elements" section of the taxonomy JSON rather than "concepts", to
    avoid misrepresenting it as one. No labels: unlike a concept, it is
    never presented to a user by name.
    """

    __slots__ = ("baseDataType", "dataType", "isNillable", "qname")

    def __init__(self, qnameMaker: QNameMaker, s_qname: str, details: dict) -> None:
        self.qname: QName = qnameMaker.fromString(s_qname)
        self.isNillable: bool = details.get("nillable", False)

        if (data_type := details.get("dataType")) is None:
            raise TaxonomyException(
                f"Typed domain wrapper element {self.qname} does not specify "
                "a data type."
            )
        self.dataType = qnameMaker.fromString(data_type)

        if (baseDataType := details.get("baseDataType")) is None:
            raise TaxonomyException(
                f"Typed domain wrapper element {self.qname} does not specify "
                "a base data type."
            )
        self.baseDataType = qnameMaker.fromString(baseDataType)

    def __repr__(self) -> str:
        return f"TypedDomainWrapperElement(qname={self.qname})"

    def __str__(self) -> str:
        return str(self.qname)

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if isinstance(other, TypedDomainWrapperElement):
            return self.qname == other.qname
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.qname)


class Reference:
    """
    A reference from the reference linkbase: a role plus an ordered set of
    parts (e.g. Name, Number, Publisher). Reference resources are commonly
    reused across many concepts -- the same standard or paragraph backs
    several disclosures -- so, unlike a label, a Reference is first class
    and shared rather than duplicated per concept: content identity (role +
    parts) is what makes two arcs "the same reference", regardless of how
    many link:reference resources the taxonomy actually declares or how many
    concepts arc to them. Concept.references and
    Taxonomy.getReferencesForConcept() are the read side; this class holds
    the reference's own data plus which concepts cite it and, where it
    differs from the default of 1, the arc order each of those concepts used
    (only relevant for ordering several references on the same concept).

    Concept qnames are resolved lazily via _reifyUsingTaxonomy(), the same
    two-step construction Concept itself uses for its enumeration domain --
    a Reference has no dependency ordering versus the concepts it cites, so
    all concepts must already exist.
    """

    __slots__ = (
        "_conceptQNameStrings",
        "_ordersByConcept",
        "_ordersByQNameString",
        "_qnameMaker",
        "concepts",
        "parts",
        "role",
    )

    def __init__(self, qnameMaker: QNameMaker, details: Mapping) -> None:
        self._qnameMaker = qnameMaker

        if (role := details.get("role")) is None:
            raise TaxonomyException("Reference does not specify a role.")
        self.role: str = role

        if not (parts := details.get("parts")):
            raise TaxonomyException(f"Reference (role={self.role!r}) has no parts.")
        self.parts: tuple[tuple[QName, str], ...] = tuple(
            (qnameMaker.fromString(name), value) for name, value in parts
        )

        self._conceptQNameStrings: tuple[str, ...] = tuple(details.get("concepts", ()))
        self._ordersByQNameString: Mapping[str, float] = details.get("orders", {})
        self.concepts: frozenset[Concept] = frozenset()
        self._ordersByConcept: dict[Concept, float] = {}

    def _reifyUsingTaxonomy(self, taxonomy: Taxonomy) -> None:
        """Resolve concept qname strings to Concepts, now that every concept
        in the taxonomy exists."""
        concepts: list[Concept] = []
        orders: dict[Concept, float] = {}
        for s_qname in self._conceptQNameStrings:
            try:
                concept = taxonomy.getConcept(s_qname)
            except KeyError:
                raise TaxonomyException(
                    f"Reference (role={self.role!r}) cites unknown concept {s_qname!r}."
                ) from None
            concepts.append(concept)
            if (order := self._ordersByQNameString.get(s_qname)) is not None:
                orders[concept] = order
        self.concepts = frozenset(concepts)
        self._ordersByConcept = orders

    def getOrder(self, concept: Concept) -> float:
        """The arc order this concept's reference-linkbase arc to this
        reference used. Defaults to 1, the XBRL default and by far the
        common case."""
        return self._ordersByConcept.get(concept, 1.0)

    def getPart(self, name: QName | str, *, fallback: str | None = None) -> str | None:
        """The value of this reference's first part named `name`, or
        `fallback` if there is none. A part name can legally repeat (e.g.
        several ref:Section parts); see partValues() to get them all."""
        if isinstance(name, str):
            name = self._qnameMaker.fromString(name)
        for part_name, value in self.parts:
            if part_name == name:
                return value
        return fallback

    def partValues(self, name: QName | str) -> tuple[str, ...]:
        """Every value of this reference's parts named `name`, in document
        order."""
        if isinstance(name, str):
            name = self._qnameMaker.fromString(name)
        return tuple(value for part_name, value in self.parts if part_name == name)

    def __repr__(self) -> str:
        return f"Reference(role={self.role!r}, parts={self.parts!r})"

    def __str__(self) -> str:
        return f"{self.role} {self.parts}"

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if isinstance(other, Reference):
            return self.role == other.role and self.parts == other.parts
        return NotImplemented

    def __hash__(self) -> int:
        return hash((self.role, self.parts))


def _pickRoleLabel(
    labels: Mapping[str, str],
    definition: str | None,
    requestedLanguage: str | None,
    defaultLanguage: str | None,
    fallbackToDefaultLanguage: bool,
    fallbackToDefinition: bool,
) -> str | None:
    """The label-selection rule shared by PresentationGroup, ReferenceRole and
    RoleInfo: the requested language, then the taxonomy's default language,
    then the role's definition (each fallback optional), else None."""
    if requestedLanguage and (label := labels.get(requestedLanguage)):
        return label
    if (
        fallbackToDefaultLanguage
        and defaultLanguage
        and (label := labels.get(defaultLanguage))
    ):
        return label
    if fallbackToDefinition:
        return definition
    return None


class ReferenceRole(NamedTuple):
    """The roleType a taxonomy declares for a role its references use: its
    definition and generic labels, exactly as a PresentationGroup carries them
    for its own ELR (and extracted the same way). Only roles with a declared
    roleType have one -- XBRL 2.1's predefined reference roles need none -- so
    see Taxonomy.getReferenceRole(), which returns None for those. This is
    metadata about a role, not a container of references: Reference.role is
    the key, and Taxonomy.references holds the references themselves."""

    taxonomy: Taxonomy
    roleUri: str
    definition: str | None
    labels: Mapping[str, str]

    def getLabel(
        self,
        requestedLanguage: str | None = None,
        *,
        fallbackToDefaultLanguage: bool = True,
        fallbackToDefinition: bool = True,
    ) -> str | None:
        """As PresentationGroup.getLabel(), except that there may be no
        definition to fall back to, hence None rather than ""."""
        return _pickRoleLabel(
            self.labels,
            self.definition,
            requestedLanguage,
            self.taxonomy.defaultLanguage,
            fallbackToDefaultLanguage,
            fallbackToDefinition,
        )

    @classmethod
    def fromJSON(cls, taxonomy: Taxonomy, roleUri: str, metaData: Mapping) -> Self:
        definition = metaData.get("definition")
        return cls(
            taxonomy,
            roleUri,
            None if definition is None else str(definition).strip(),
            metaData.get("labels", {}),
        )


class Relationship(NamedTuple):
    roleUri: str
    depth: int
    concept: Concept
    preferredLabel: str | None = None

    def getLabel(
        self,
        requestedLanguage: str | None = None,
        *,
        removeSuffix: bool = True,
        fallbackLabel: str | None = None,
        fallbackToAnyLang: bool = False,
        fallbackToQName: bool = False,
    ) -> str | None:
        """Get the label for this relationship's concept: in its preferred label role, else (as
        XBRL does for a concept with no label in that role) its standard label."""
        for labelRole in dict.fromkeys(
            (self.preferredLabel or STANDARD_LABEL_ROLE, STANDARD_LABEL_ROLE)
        ):
            if (
                label := self.concept.getLabelForRole(
                    labelRole,
                    requestedLanguage,
                    removeSuffix=removeSuffix,
                    fallbackToAnyLang=fallbackToAnyLang,
                )
            ) is not None:
                return label
        return self.concept.getLabelForRole(
            STANDARD_LABEL_ROLE,
            requestedLanguage,
            removeSuffix=removeSuffix,
            fallbackLabel=fallbackLabel,
            fallbackToAnyLang=fallbackToAnyLang,
            fallbackToQName=fallbackToQName,
        )

    @property
    def isPeriodStart(self) -> bool:
        return self.preferredLabel is not None and "periodStart" in self.preferredLabel

    @property
    def isPeriodEnd(self) -> bool:
        return (
            self.preferredLabel is not None
            and "periodEnd" in self.preferredLabel
            and self.concept.isNumeric
        )

    @property
    def isNegated(self) -> bool:
        return (
            self.concept.isNumeric
            and self.preferredLabel is not None
            and "negated" in self.preferredLabel
            and self.concept.isNumeric
        )


class BlockKind(Enum):
    """What a block of a presentation group is shown as."""

    LINE_ITEMS = auto()
    """Reportable concepts that no hypercube of the role claims: a list."""

    CUBE = auto()
    """The reportable concepts one hypercube declares as primary items in this role, with the
    hypercube's own structure (itself, its axes and their members): a table."""


@dataclass(frozen=True, slots=True)
class PresentationBlock:
    """One part of a presentation group, in presentation order: a run of line items, or one
    hypercube's table. A group is a sequence of these ("line items, table, line items")."""

    kind: BlockKind
    relationships: tuple[Relationship, ...]
    """Every relationship of the block, in presentation order: its rows, its hypercube
    structure, and the abstract headings that lead into it."""
    rows: tuple[Relationship, ...]
    """The reportable relationships of the block, in presentation order."""
    hypercube: HypercubeDeclaration | None = None
    """The declaration this block is the table of; None for line items."""
    heading: Relationship | None = None
    """The first abstract relationship leading into the block, if any."""


class _BlockRun:
    """A block being collected while a group's relationships are walked in order."""

    __slots__ = ("declaration", "prefix", "relationships", "rows")

    def __init__(
        self, declaration: HypercubeDeclaration | None, prefix: list[Relationship]
    ) -> None:
        self.declaration = declaration
        self.prefix = tuple(prefix)
        self.relationships: list[Relationship] = list(prefix)
        self.rows: list[Relationship] = []


class PresentationGroup(NamedTuple):
    taxonomy: Taxonomy
    style: PresentationStyle
    roleUri: str
    definition: str
    labels: Mapping[str, str]
    relationships: tuple[Relationship, ...]
    blocks: tuple[PresentationBlock, ...] = ()

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if isinstance(other, PresentationGroup):
            return self.roleUri == other.roleUri
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.roleUri)

    def __lt__(self, other: object) -> bool:
        if isinstance(other, PresentationGroup):
            return (self.definition, self.roleUri) < (other.definition, other.roleUri)
        return NotImplemented

    def getLabel(
        self,
        requestedLanguage: str | None = None,
        *,
        fallbackToDefaultLanguage: bool = True,
        fallbackToDefinition: bool = True,
    ) -> str:
        return (
            _pickRoleLabel(
                self.labels,
                self.definition,
                requestedLanguage,
                self.taxonomy.defaultLanguage,
                fallbackToDefaultLanguage,
                fallbackToDefinition,
            )
            or ""
        )

    @classmethod
    def fromJSON(cls, taxonomy: Taxonomy, roleUri: str, metaData: Mapping) -> Self:
        relationships: list[Relationship] = []
        for row in metaData["rows"]:
            if len(row) == 2:
                indent, concept_qname = row
                preferredLabel = None
            else:
                indent, concept_qname, preferredLabel = row
            relationships.append(
                Relationship(
                    roleUri, indent, taxonomy.getConcept(concept_qname), preferredLabel
                )
            )
        # A cube is a table of this group only if the group presents its hypercube. One the
        # definition linkbase declares but the presentation never shows is left to the facts to
        # lay out (see layout.organiser).
        presented = {rel.concept for rel in relationships}
        blocks = cls._identifyBlocks(
            relationships,
            [
                d
                for d in taxonomy.getDeclarationsForRole(roleUri)
                if d.hypercube in presented
            ],
        )
        return cls(
            taxonomy,
            cls._identifyPresentationStyle(blocks),
            roleUri,
            str(metaData.get("definition", "")).strip(),
            metaData.get("labels", {}),
            tuple(relationships),
            blocks,
        )

    @classmethod
    def _identifyBlocks(
        cls,
        rels: Sequence[Relationship],
        declarations: Sequence[HypercubeDeclaration],
    ) -> tuple[PresentationBlock, ...]:
        """Cut a group's relationships into blocks, in presentation order.

        Which concepts are a table's rows is the definition linkbase's to say, not the
        presentation's: for a hypercube the group presents, a reportable concept is a row of it
        if the group's role declares it a primary item of that hypercube, wherever it sits in
        the tree (a table's line items are commonly siblings of the table, or a branch of their
        own); otherwise it is a line item. A hypercube's own structure (itself, its axes, their members) goes with
        it. The presentation supplies the order, and the abstract headings that lead into a block.

        A new block starts whenever the claiming hypercube changes (none, or another one)."""
        claimedBy: dict[Concept, HypercubeDeclaration] = {}
        structureOf: dict[Concept, list[HypercubeDeclaration]] = defaultdict(list)
        for declaration in declarations:
            for item in declaration.primaryItems:
                claimedBy.setdefault(item, declaration)
            own = {declaration.hypercube, *declaration.typedDimensions}
            for signature in declaration.explicitDimensions:
                own.add(signature.dimension)
                own.update(signature.domain)
            for concept in own:
                structureOf[concept].append(declaration)

        runs: list[_BlockRun] = []
        current: _BlockRun | None = None
        # Abstract headings seen since the last row or cube structure: they lead into whatever
        # block comes next, unless that is the block already open.
        leading: list[Relationship] = []

        def attach(rel: Relationship, owner: HypercubeDeclaration | None) -> _BlockRun:
            nonlocal current, leading
            if current is None or current.declaration is not owner:
                current = _BlockRun(owner, leading)
                runs.append(current)
            else:
                current.relationships.extend(leading)
            leading = []
            current.relationships.append(rel)
            return current

        for rel in rels:
            concept = rel.concept
            if concept.isReportable:
                attach(rel, claimedBy.get(concept)).rows.append(rel)
            elif concept in structureOf:
                owners = structureOf[concept]
                owner = (
                    current.declaration
                    if current is not None and current.declaration in owners
                    else owners[0]
                )
                attach(rel, owner)
            else:
                leading.append(rel)
        if current is not None:
            current.relationships.extend(leading)

        return tuple(
            PresentationBlock(
                BlockKind.LINE_ITEMS if run.declaration is None else BlockKind.CUBE,
                tuple(run.relationships),
                tuple(run.rows),
                run.declaration,
                run.prefix[0] if run.prefix else None,
            )
            for run in runs
        )

    @classmethod
    def _identifyPresentationStyle(
        cls, blocks: Iterable[PresentationBlock]
    ) -> PresentationStyle:
        """Empty (nothing reportable), List (every reportable is a line item), Table (every
        one is a row of a hypercube) or Hybrid (both)."""
        blocks = tuple(blocks)
        hasTable = any(b.kind is BlockKind.CUBE and b.rows for b in blocks)
        hasList = any(b.kind is BlockKind.LINE_ITEMS for b in blocks)
        match (hasTable, hasList):
            case (True, True):
                return PresentationStyle.Hybrid
            case (True, False):
                return PresentationStyle.Table
            case (False, True):
                return PresentationStyle.List
            case _:
                return PresentationStyle.Empty


@dataclass(frozen=True, slots=True)
class RoleInfo:
    """The roleType a taxonomy declares for an extended link role (ELR) that
    any of its base sets uses, whether or not the ELR has a presentation
    network: definition and generic labels. See Taxonomy.getRole() and
    Taxonomy.roles. defaultLanguage is the taxonomy's, for getLabel()."""

    roleUri: str
    definition: str | None
    labels: Mapping[str, str]
    defaultLanguage: str | None = field(default=None, compare=False, repr=False)

    def getLabel(
        self,
        requestedLanguage: str | None = None,
        *,
        fallbackToDefaultLanguage: bool = True,
        fallbackToDefinition: bool = True,
    ) -> str | None:
        """As PresentationGroup.getLabel(), except that there may be no
        definition to fall back to, hence None rather than ""."""
        return _pickRoleLabel(
            self.labels,
            self.definition,
            requestedLanguage,
            self.defaultLanguage,
            fallbackToDefaultLanguage,
            fallbackToDefinition,
        )

    @classmethod
    def fromJSON(
        cls, roleUri: str, metaData: Mapping, defaultLanguage: str | None
    ) -> Self:
        definition = metaData.get("definition")
        return cls(
            roleUri,
            None if definition is None else str(definition).strip(),
            metaData.get("labels", {}),
            defaultLanguage,
        )


@dataclass(frozen=True, slots=True)
class CalculationRelationship:
    """One summation-item arc, under either arcrole (see
    Taxonomy.calculationArcrole): target contributes to source's total,
    multiplied by weight (XBRL 2.1 section 5.2.5.2). Named for the arc's own
    direction, so source is the total and target the contributing item."""

    roleUri: str
    source: Concept
    target: Concept
    weight: float
    """Nonzero; almost always 1.0 or -1.0, but any other value is allowed."""
    order: float


@dataclass(frozen=True, slots=True)
class CalculationGroup:
    """One ELR's calculation network: its summation-item arcs exactly as
    declared, one relationship per arc, each source's arcs together and in
    arc order.

    Deliberately not a tree: a network may have several totals, a concept
    may be both a total and a contributing item (in this ELR or another),
    and summation-item allows cycles. getItems() follows it one level at a
    time instead."""

    roleUri: str
    relationships: tuple[CalculationRelationship, ...]

    def getItems(self, total: Concept) -> tuple[CalculationRelationship, ...]:
        """total's own summation-item relationships in this ELR, in arc
        order. () if it is not a total here."""
        return tuple(rel for rel in self.relationships if rel.source == total)

    @property
    def totals(self) -> frozenset[Concept]:
        """Every concept that is a total (an arc source) in this ELR."""
        return frozenset(rel.source for rel in self.relationships)


@dataclass(frozen=True, slots=True)
class DomainMemberRelationship:
    """One domain-member arc within a DimensionDomainTree: member is a child of
    parent, at this arc order, in the ELR the arc is declared in (which differs
    from the tree's own ELR only where an xbrldt:targetRole was followed).

    usable is the arc's xbrldt:usable, so it applies to member, not parent."""

    roleUri: str
    parent: Concept
    member: Concept
    order: float
    usable: bool


@dataclass(frozen=True, slots=True)
class DimensionDomainTree:
    """One dimension-domain arc of an explicit dimension and the domain-member
    tree beneath its target, exactly as declared: domainHead is the arc's
    target (the root of the domain), and relationships are every domain-member
    arc reachable from it, depth-first with siblings in arc order -- so each
    parent's arc comes before its own children's.

    Unlike ExplicitDimensionSignature.domain (the flat set of usable members,
    which is all dimensional validity needs), this keeps the shape: nesting,
    arc order and unusable members. A member with several parents in the same
    tree has one relationship per parent; its own children appear once.
    """

    dimension: Concept
    roleUri: str
    """The ELR of the dimension-domain arc."""
    domainHead: Concept
    order: float
    """The dimension-domain arc's order, among the dimension's other
    dimension-domain arcs in the same ELR (almost always there is just one)."""
    usable: bool
    """The dimension-domain arc's xbrldt:usable, i.e. whether domainHead is
    itself a valid value for the dimension."""
    relationships: tuple[DomainMemberRelationship, ...]

    def getChildren(self, parent: Concept) -> tuple[DomainMemberRelationship, ...]:
        """parent's own domain-member relationships in this tree, in arc
        order. Pass domainHead for the top level; a leaf gives ()."""
        return tuple(rel for rel in self.relationships if rel.parent == parent)

    @property
    def members(self) -> frozenset[Concept]:
        """The usable members of this tree, domainHead included if usable --
        this tree's contribution to ExplicitDimensionSignature.domain."""
        usable = {rel.member for rel in self.relationships if rel.usable}
        if self.usable:
            usable.add(self.domainHead)
        return frozenset(usable)


@dataclass(frozen=True, slots=True)
class EnumerationDomainTree:
    """An enum2 concept's declared domain: domainHead is its enum2:domain,
    roleUri its enum2:linkrole, usable its enum2:headUsable, and relationships
    every domain-member arc reachable from domainHead in that linkrole,
    depth-first with siblings in arc order -- the same walk, and the same
    relationships, as a DimensionDomainTree's.

    Unlike Concept.getEEDomain() (the flat tuple of allowed values), this
    keeps the shape: the real head (which need not itself be allowed), its
    linkrole, nesting, arc order and unusable members."""

    enumeration: Concept
    roleUri: str
    """The enum2:linkrole the domain-member network is declared under."""
    domainHead: Concept
    usable: bool
    """enum2:headUsable, i.e. whether domainHead is itself an allowed value."""
    relationships: tuple[DomainMemberRelationship, ...]

    def getChildren(self, parent: Concept) -> tuple[DomainMemberRelationship, ...]:
        """parent's own domain-member relationships in this tree, in arc
        order. Pass domainHead for the top level; a leaf gives ()."""
        return tuple(rel for rel in self.relationships if rel.parent == parent)

    @property
    def members(self) -> frozenset[Concept]:
        """The usable members of this tree, domainHead included if usable --
        the same set as Concept.getEEDomain()."""
        usable = {rel.member for rel in self.relationships if rel.usable}
        if self.usable:
            usable.add(self.domainHead)
        return frozenset(usable)


@dataclass(frozen=True)
class ExplicitDimensionSignature:
    """One explicit dimension and the domain members valid for it within a single
    HypercubeDeclaration."""

    dimension: Concept
    domain: frozenset[Concept]
    domainTrees: tuple[DimensionDomainTree, ...] = field(default=(), compare=False)
    """The declared tree(s) domain was flattened from, one per dimension-domain
    arc, in arc order. Empty for JSON baked before these were extracted.
    Excluded from equality, so a signature still compares by what it makes
    valid, not by how that was declared."""


@dataclass(frozen=True)
class HypercubeDeclaration:
    """One hypercube exactly as declared in one base set. Almost every
    declared cube is modelled now -- open, closed, positive and negative
    alike; see modelled's docstring for the one remaining exception.

    Doubles as the per-hypercube validity predicate (dimensionsAreValid()):
    EffectiveHypercube combines several of these per XBRL Dimensions 1.0
    section 3.1.2, so there is no need for a separate hypercube-scoped type
    that doesn't also know how to test a candidate against itself.
    """

    roleUri: str
    hypercube: Concept
    type: HypercubeType
    closed: bool
    contextElement: DimensionContainerType
    primaryItems: frozenset[Concept]
    explicitDimensions: frozenset[ExplicitDimensionSignature]
    typedDimensions: frozenset[Concept]
    modelled: bool
    """False only for a cube whose declared context element does not match
    this taxonomy's chosen one (see Taxonomy._unsupportedCubeReason()). Not
    the same as usable: a modelled cube's concepts can still be rejected by
    _rejectUnsupported() for another cube sharing this base set."""
    _taxonomy: Taxonomy = field(repr=False, compare=False)

    @cached_property
    def _explicitDimensionsByDimension(self) -> Mapping[Concept, frozenset[Concept]]:
        return {ed.dimension: ed.domain for ed in self.explicitDimensions}

    def dimensionsAreValid(
        self,
        explicitDims: Mapping[Concept, Concept],
        typedDims: Mapping[Concept, str] | Iterable[Concept],
    ) -> bool:
        """True if the candidate has a valid value for every one of THIS
        hypercube's own declared dimensions: an explicit dimension is valid
        if its chosen member is in-domain, or it is omitted and has a
        taxonomy-wide default; a typed dimension is valid if it is present
        (its content is not itself validated here).

        Deliberately does not check for dimensions this hypercube does not
        declare -- a dimension it knows nothing about is not its concern.
        "Extra dimension" rejection (closedness) is EffectiveHypercube's
        concern, evaluated once across every conjunct's own declarations,
        not per hypercube in isolation (see EffectiveHypercube.matches())."""
        typedKeys = (
            frozenset(typedDims.keys())
            if isinstance(typedDims, Mapping)
            else frozenset(typedDims)
        )
        if not self.typedDimensions <= typedKeys:
            return False  # a declared typed dimension is missing

        for dimension, domain in self._explicitDimensionsByDimension.items():
            chosen = explicitDims.get(dimension)
            if chosen is None:
                if self._taxonomy.getDimensionDefault(dimension) is None:
                    return False  # required and not defaulted, but omitted
            elif chosen not in domain:
                return False
        return True


@dataclass(frozen=True)
class EffectiveHypercube:
    """XBRL Dimensions 1.0 section 3.1.2: one base set's combined constraint
    for one primary item -- every hypercube it is declared in for that base
    set, ANDed (dimensionsAreValid(), notAll conjuncts negated per section
    2.3.1). A fact is dimensionally valid for its primary item if it matches
    at least one EffectiveHypercube (section 3.1.1: OR across base sets).

    Closedness is evaluated here, not per hypercube: if any *positive*
    conjunct is closed, the candidate may carry no dimension outside the
    union of every positive conjunct's own declared dimensions. A negative
    conjunct's dimensions never grant permission to appear -- notAll only
    ever subtracts validity from the space positive hypercubes define. With
    no positive conjunct at all, there is no closedness restriction (WGN
    "Guidance on the use of dimensions" section 3.3: "any combination of
    dimension values which is not explicitly excluded will be considered
    valid").
    """

    roleUri: str
    primaryItem: Concept
    hypercubes: tuple[HypercubeDeclaration, ...]

    def matches(
        self,
        explicitDims: Mapping[Concept, Concept],
        typedDims: Mapping[Concept, str] | Iterable[Concept],
    ) -> bool:
        for hc in self.hypercubes:
            if hc.dimensionsAreValid(explicitDims, typedDims) != (
                hc.type is HypercubeType.Positive
            ):
                return False

        positives = [hc for hc in self.hypercubes if hc.type is HypercubeType.Positive]
        if any(hc.closed for hc in positives):
            permittedExplicit = frozenset(
                ed.dimension for hc in positives for ed in hc.explicitDimensions
            )
            permittedTyped = frozenset(
                td for hc in positives for td in hc.typedDimensions
            )
            chosenExplicitKeys = frozenset(explicitDims.keys())
            chosenTypedKeys = (
                frozenset(typedDims.keys())
                if isinstance(typedDims, Mapping)
                else frozenset(typedDims)
            )
            if chosenExplicitKeys - permittedExplicit:
                return False
            if chosenTypedKeys - permittedTyped:
                return False
        return True


@cache
def _getAllDimensionsForHypercube(
    taxonomy: Taxonomy, hypercube: Concept
) -> frozenset[Concept]:
    """The union, across every base-set this hypercube participates in, of all
    its dimensions (explicit and typed). This is not a valid dimensional
    signature by itself -- see getDeclarationsForHypercube()."""
    return taxonomy.getAllExplicitDimensionsForHypercube(
        hypercube
    ) | taxonomy.getAllTypedDimensionsForHypercube(hypercube)


@cache
def _getExplicitDimensionForDomainMember(
    taxonomy: Taxonomy, primaryItem: Concept, dimensionValue: Concept
) -> Concept | None:
    possible: set[Concept] = {
        ed.dimension
        for effective in taxonomy.getEffectiveHypercubesForPrimaryItem(primaryItem)
        for hc in effective.hypercubes
        for ed in hc.explicitDimensions
        if dimensionValue in ed.domain
    }
    match len(possible):
        case 0:
            return None
        case 1:
            return next(iter(possible))
        case _:
            ordered = sorted(possible)
            raise AmbiguousComponentException(
                f"Ambiguous domain member specified. Candidate dimensions: "
                f"{', '.join(str(concept.qname) for concept in ordered)}",
                candidates=ordered,
            )


@dataclass(frozen=True, slots=True)
class AnchoringRelationship:
    """One ESEF wider-narrower (anchoring) arc, in the direction declared:
    source is the wider concept and target the narrower. Either end may be the
    extension concept."""

    source: Concept
    target: Concept
    order: float


@dataclass(frozen=True, slots=True)
class AnchoringGroup:
    """One ELR's anchoring arcs, in file order."""

    roleUri: str
    relationships: tuple[AnchoringRelationship, ...]


class Taxonomy:
    def __init__(
        self,
        concepts: dict[str, Concept],
        entryPointSet: EntryPointSet,
        presentation: Mapping[str, Mapping[str, Any]],
        dimensions: Mapping[str, Mapping[str, Any]],
        qnameMaker: QNameMaker,
        utr: UTR,
        typedDomainWrapperElements: dict[str, TypedDomainWrapperElement] | None = None,
        references: Iterable[Mapping] | None = None,
        calculation: Mapping[str, Mapping[str, Any]] | None = None,
        calculationArcrole: str | None = None,
        anchoring: Mapping[str, Mapping[str, Any]] | None = None,
        referenceRoles: Mapping[str, Mapping[str, Any]] | None = None,
        roles: Mapping[str, Mapping[str, Any]] | None = None,
        tuples: Iterable[str] | None = None,
        domainRoots: Iterable[Mapping[str, Any]] | None = None,
    ) -> None:
        # presentation, dimensions and calculation are only ever read, never
        # modified, so the same parsed JSON can back any number of Taxonomy
        # objects.
        self._entryPointSet = entryPointSet
        entryPoint = describeEntryPointSet(self._entryPointSet)
        self._dimensions = dimensions
        self._qnameMaker = qnameMaker
        self._utr = utr
        # https://www.xbrl.org/Specification/xbrl-xml/REC-2021-10-13/xbrl-xml-REC-2021-10-13.html#sec-dimensions
        # "If the report's DTS does not contain any hypercubes, or if
        # dimensional validity can be achieved using either container,
        # <xbrli:scenario> should be used for all dimensions."
        self._dimensionContainer = DimensionContainerType.Scenario

        self._typedDomainWrapperElements: dict[QName, TypedDomainWrapperElement] = {
            element.qname: element
            for element in (typedDomainWrapperElements or {}).values()
        }

        self._concepts = {concept.qname: concept for concept in concepts.values()}
        for concept in concepts.values():
            concept._reifyUsingTaxonomy(self)

        self._references: tuple[Reference, ...] = tuple(
            Reference(qnameMaker, jref) for jref in references or ()
        )
        referencesByConcept: dict[Concept, list[Reference]] = defaultdict(list)
        for reference in self._references:
            reference._reifyUsingTaxonomy(self)
            for concept in reference.concepts:
                referencesByConcept[concept].append(reference)
        # Sorted per concept the way the reference linkbase would present
        # them for that concept: that concept's own arc order first (most
        # references never override the default of 1), then role, then
        # parts, for a stable order when several references tie on order.
        self._referencesByConcept: Mapping[Concept, tuple[Reference, ...]] = {
            concept: tuple(
                sorted(refs, key=lambda r: (r.getOrder(concept), r.role, r.parts))
            )
            for concept, refs in referencesByConcept.items()
        }
        self._rawRoles: Mapping[str, Mapping[str, Any]] = roles or {}
        self._referenceRoles: Mapping[str, ReferenceRole] = {
            roleUri: ReferenceRole.fromJSON(self, roleUri, bits)
            for roleUri, bits in (referenceRoles or {}).items()
        }

        self._lookupConceptsByName: dict[str, list[Concept]] = defaultdict(list)
        for concept in concepts.values():
            self._lookupConceptsByName[concept.qname.localName].append(concept)

        cByStdLbl: dict[str, list[Concept]] = defaultdict(list)
        cByPretend: dict[str, list[Concept]] = defaultdict(list)
        for concept in concepts.values():
            for actual_label in concept.getAllStandardLabels():
                cByStdLbl[actual_label].append(concept)

                norm_label = normalizeLabelText(actual_label)
                norm_label_no_suffix = stripLabelSuffix(norm_label)
                norm_label_no_suffix_all_lc = norm_label_no_suffix.lower()

                cByPretend[norm_label].append(concept)
                cByPretend[norm_label_no_suffix].append(concept)
                cByPretend[norm_label_no_suffix_all_lc].append(concept)

        self._lookupConceptsByStandardLabel: dict[str, frozenset[Concept]] = {
            k: frozenset(v) for k, v in cByStdLbl.items()
        }
        self._lookupConceptsByPretendLabel: dict[str, frozenset[Concept]] = {
            k: frozenset(v) for k, v in cByPretend.items()
        }

        self._dimensionDefaults: Mapping[Concept, Concept] = {
            self.getConcept(dimension): self.getConcept(domainMember)
            for dimension, domainMember in dimensions.get("_defaults", {}).items()
        }
        # Every other key of "dimensions" is a role; "_defaults" is not.
        cubesByRole: Mapping[str, Mapping[str, Any]] = {
            role: cubes for role, cubes in dimensions.items() if role != "_defaults"
        }

        self._hypercubeDeclarations: list[HypercubeDeclaration] = []
        self._declarationsByHypercube: dict[Concept, list[HypercubeDeclaration]] = (
            defaultdict(list)
        )
        self._declarationsByRole: dict[str, list[HypercubeDeclaration]] = defaultdict(
            list
        )
        self._effectiveHypercubesByPrimaryItem: dict[
            Concept, list[EffectiveHypercube]
        ] = defaultdict(list)
        unsupportedRoles: dict[str, str] = {}
        domainByDimension: dict[Concept, list[Concept]] = defaultdict(list)
        domainTreesByDimensionAcrossRoles: dict[Concept, list[DimensionDomainTree]] = (
            defaultdict(list)
        )
        self._unsupportedRolesByConcept: dict[Concept, dict[str, str]] = defaultdict(
            dict
        )
        # Every cube in the definition linkbase, whether or not we can model it.
        self._hypercubes = frozenset(
            concepts[cubeQname] for cubes in cubesByRole.values() for cubeQname in cubes
        )

        # The taxonomy's dimension container is decided from every declared
        # cube up front (majority, ties toward Scenario per the xbrl-xml REC
        # preference quoted above), before any cube is modelled -- so it no
        # longer depends on which cubes happen to be modellable. A cube
        # requesting a different container is simply unsupported on its own
        # (see _unsupportedCubeReason()), not a reason to fail the whole
        # taxonomy.
        containerCounts: Counter[DimensionContainerType] = Counter(
            DimensionContainerType(cubeDetails["xbrldt:contextElement"])
            for cubes in cubesByRole.values()
            for cubeDetails in cubes.values()
        )
        if containerCounts:
            maxCount = max(containerCounts.values())
            winners = {c for c, n in containerCounts.items() if n == maxCount}
            self._dimensionContainer = (
                DimensionContainerType.Scenario
                if DimensionContainerType.Scenario in winners
                else next(iter(winners))
            )

        for role, cubes in cubesByRole.items():
            defects: list[str] = []
            declarationsByPrimaryItem: dict[Concept, list[HypercubeDeclaration]] = (
                defaultdict(list)
            )

            for cubeQname, cubeDetails in cubes.items():
                hc_concept = concepts[cubeQname]
                closed = bool(cubeDetails["xbrldt:closed"])
                # Older baked JSON (and third-party JSON we have not re-baked)
                # predates the "type" key; its absence means positive.
                cubeType = HypercubeType(
                    cubeDetails.get("type", HypercubeType.Positive)
                )
                container = DimensionContainerType(cubeDetails["xbrldt:contextElement"])

                primaryItemRels = [
                    Relationship(role, depth, concepts[qname])
                    for depth, qname in cubeDetails.get("primaryItems", [])
                ]

                explicitDimensionsByName = {
                    concepts[dimQname]: frozenset(
                        concepts[member] for member in memberQnameList
                    )
                    for dimQname, memberQnameList in cubeDetails.get(
                        "explicitDimensions", {}
                    ).items()
                }
                # Older baked JSON predates "explicitDimensionDomains"; its
                # absence just means no trees, only the flat domains above.
                domainTreesByDimension = {
                    concepts[dimQname]: tuple(
                        self._domainTreeFromJSON(concepts, concepts[dimQname], jtree)
                        for jtree in jtrees
                    )
                    for dimQname, jtrees in cubeDetails.get(
                        "explicitDimensionDomains", {}
                    ).items()
                }
                explicitDimensions = frozenset(
                    ExplicitDimensionSignature(
                        dimension=dimension,
                        domain=domain,
                        domainTrees=domainTreesByDimension.get(dimension, ()),
                    )
                    for dimension, domain in explicitDimensionsByName.items()
                )

                typedDimensions = frozenset(
                    concepts[dimQname]
                    for dimQname in cubeDetails.get("typedDimensions", [])
                )

                declaration = HypercubeDeclaration(
                    roleUri=role,
                    hypercube=hc_concept,
                    type=cubeType,
                    closed=closed,
                    contextElement=container,
                    primaryItems=frozenset(r.concept for r in primaryItemRels),
                    explicitDimensions=explicitDimensions,
                    typedDimensions=typedDimensions,
                    modelled=(
                        unsupportedReason := self._unsupportedCubeReason(
                            cubeQname, container, self._dimensionContainer
                        )
                    )
                    is None,
                    _taxonomy=self,
                )
                self._hypercubeDeclarations.append(declaration)
                self._declarationsByHypercube[hc_concept].append(declaration)
                self._declarationsByRole[role].append(declaration)

                if unsupportedReason is not None:
                    defects.append(unsupportedReason)
                    for concept in (
                        hc_concept,
                        *(r.concept for r in primaryItemRels),
                    ):
                        self._unsupportedRolesByConcept[concept][role] = (
                            unsupportedReason
                        )
                    continue

                for dimension, memberList in explicitDimensionsByName.items():
                    domainByDimension[dimension].extend(memberList)
                for dimension, trees in domainTreesByDimension.items():
                    domainTreesByDimensionAcrossRoles[dimension].extend(trees)
                for r in primaryItemRels:
                    declarationsByPrimaryItem[r.concept].append(declaration)

            # One EffectiveHypercube per (role, primary item) -- every hypercube
            # the item is declared in for this role, ANDed. This is the unit a
            # fact must satisfy at least one of (across every role), never the
            # union of several.
            for primaryItem, declarationsForItem in declarationsByPrimaryItem.items():
                self._effectiveHypercubesByPrimaryItem[primaryItem].append(
                    EffectiveHypercube(
                        roleUri=role,
                        primaryItem=primaryItem,
                        hypercubes=tuple(declarationsForItem),
                    )
                )

            if defects:
                unsupportedRoles[role] = "; ".join(defects)

        self._lookupDomainByDimension: Mapping[Concept, frozenset[Concept]] = {
            dimension: frozenset(domainlist)
            for dimension, domainlist in domainByDimension.items()
        }
        # Two hypercubes of one base set sharing a dimension reach the very
        # same dimension-domain arc, so equal trees are folded into one.
        # Trees differing only in ELR are declared separately and kept apart.
        self._lookupDomainTreesByDimension: Mapping[
            Concept, tuple[DimensionDomainTree, ...]
        ] = {
            dimension: tuple(
                sorted(
                    dict.fromkeys(trees),
                    key=lambda t: (t.roleUri, t.order, str(t.domainHead.qname)),
                )
            )
            for dimension, trees in domainTreesByDimensionAcrossRoles.items()
        }

        # After the declarations: which concepts are a table's rows comes from them.
        self._groups: tuple[PresentationGroup, ...] = tuple(
            PresentationGroup.fromJSON(self, roleUri, bits)
            for roleUri, bits in presentation.items()
        )
        self._calculation: tuple[CalculationGroup, ...] = tuple(
            self._calculationGroupFromJSON(roleUri, bits)
            for roleUri, bits in (calculation or {}).items()
        )
        self._calculationArcrole = self._calculationArcroleFromJSON(calculationArcrole)
        self._anchoring: tuple[AnchoringGroup, ...] = tuple(
            self._anchoringGroupFromJSON(roleUri, bits)
            for roleUri, bits in sorted((anchoring or {}).items())
        )
        self._tupleConcepts: frozenset[QName] = frozenset(
            qnameMaker.fromString(tupleQName) for tupleQName in (tuples or ())
        )
        domainRootMembers: dict[Concept, list[Concept]] = {}
        for tree in domainRoots or ():
            members = domainRootMembers.setdefault(concepts[tree["root"]], [])
            for name in tree["members"]:
                member = concepts[name]
                if member not in members:
                    members.append(member)
        self._domainRoots: Mapping[Concept, tuple[Concept, ...]] = MappingProxyType(
            {root: tuple(members) for root, members in domainRootMembers.items()}
        )

        if unsupportedRoles:
            # Warn rather than raise so the rest of the taxonomy stays usable.
            # Using an affected concept raises -- see _rejectUnsupported().
            te = TaxonomyException(
                f"Unsupported taxonomy [{entryPoint}] contains ({len(unsupportedRoles)}) "
                "base sets with parts that mireport cannot model."
            )
            te.add_note(
                "Unsupported base sets:\n"
                + "\n".join(
                    f"{role}\n\t{reason}"
                    for role, reason in sorted(unsupportedRoles.items())
                )
            )
            warnings.warn(UserWarning(te))

    @classmethod
    def fromJSON(cls, source: Path | dict) -> Self:
        """Build a taxonomy from JSON and return it, without registering it.

        source may be a path to a file written by mireport.arelle.taxonomy_extraction, or
        an already parsed dict, exactly as for loadTaxonomyJSON(). Unlike that,
        getTaxonomy() does not find the result afterwards, and whether some
        taxonomy with the same entry point is already registered is irrelevant:
        each call builds a new, independent Taxonomy, so the same entry point
        (or the same dict) can be built as many times as a caller likes. source
        is only read, never modified.

        Failures are raised, as for loadTaxonomyJSON().
        """
        bits = source if isinstance(source, dict) else getObject(source)
        entryPointSet = _entryPointSetFromJSON(
            bits, source=source.name if isinstance(source, Path) else "dict"
        )
        return cls._fromBits(bits, entryPointSet)

    @classmethod
    def _fromBits(cls, bits: dict, entryPointSet: EntryPointSet) -> Self:
        qnameMaker = getBootstrapQNameMaker()
        for prefix, namespace in bits["namespaces"].items():
            qnameMaker.addNamespacePrefix(prefix, namespace)

        concepts: dict[str, Concept] = {
            str_qname: Concept(qnameMaker, str_qname, jconcept)
            for str_qname, jconcept in bits["concepts"].items()
        }
        typedDomainWrapperElements: dict[str, TypedDomainWrapperElement] = {
            str_qname: TypedDomainWrapperElement(qnameMaker, str_qname, jelement)
            for str_qname, jelement in bits.get("xs_elements", {}).items()
        }
        if (references := bits.get("references")) is None:
            # Predates the top-level "references" section (each concept carried
            # its own "references" list instead): fold those into the same
            # shape so old baked JSON still loads.
            references = _foldLegacyConceptReferences(bits["concepts"])

        return cls(
            concepts,
            entryPointSet=entryPointSet,
            presentation=bits["presentation"],
            dimensions=bits["dimensions"],
            qnameMaker=qnameMaker,
            utr=UTR.fromDict(
                getObject(getResource(registries, "utr.json")), qnameMaker=qnameMaker
            ),
            typedDomainWrapperElements=typedDomainWrapperElements,
            references=references,
            # Absent both when the DTS has no calculation linkbase and in JSON
            # baked before calculations were extracted.
            calculation=bits.get("calculation"),
            calculationArcrole=bits.get("calculationArcrole"),
            # Optional: only when the DTS has ESEF wider-narrower arcs, and
            # absent from JSON baked before they were extracted.
            anchoring=bits.get("anchoring"),
            # Absent when no reference role has a declared roleType (a DTS
            # citing only XBRL 2.1's predefined roles) and in JSON baked
            # before reference roles were extracted.
            referenceRoles=bits.get("referenceRoles"),
            roles=bits.get("roles"),
            # Absent when the DTS has no tuples and in JSON baked before they
            # were named.
            tuples=bits.get("tuples"),
            # Absent when no domain-member tree stands outside a dimension and
            # in JSON baked before they were named.
            domainRoots=bits.get("domainRoots"),
        )

    def _calculationArcroleFromJSON(
        self, arcrole: str | None
    ) -> CalculationArcrole | None:
        """The top-level "calculationArcrole" value, as written by
        TaxonomyInfoExtractor.extractCalculation() alongside "calculation".
        Meaningless without any calculation groups, so None then."""
        if not self._calculation:
            return None
        if arcrole is None:
            # Baked before the arcrole was recorded, when only 2003
            # summation-item arcs were ever extracted.
            return CalculationArcrole.Xbrl21
        try:
            return CalculationArcrole(arcrole)
        except ValueError:
            raise ValueError(
                f"Unknown calculationArcrole {arcrole!r}; expected one of "
                f"{[str(a) for a in CalculationArcrole]}"
            ) from None

    def _calculationGroupFromJSON(
        self, roleUri: str, metaData: Mapping[str, Any]
    ) -> CalculationGroup:
        """One entry of the top-level "calculation" section, as written by
        TaxonomyInfoExtractor.extractCalculation()."""
        return CalculationGroup(
            roleUri=roleUri,
            relationships=tuple(
                CalculationRelationship(
                    roleUri=roleUri,
                    source=self.getConcept(jrel["source"]),
                    target=self.getConcept(jrel["target"]),
                    weight=float(jrel["weight"]),
                    order=float(jrel["order"]),
                )
                for jrel in metaData["relationships"]
            ),
        )

    def _anchoringGroupFromJSON(
        self, roleUri: str, metaData: Mapping[str, Any]
    ) -> AnchoringGroup:
        """One entry of the top-level "anchoring" section, as written by
        TaxonomyInfoExtractor.extractAnchoring()."""

        def concept(qname: str) -> Concept:
            try:
                return self.getConcept(qname)
            except KeyError:
                raise ValueError(
                    f"Anchoring relationship in {roleUri} refers to {qname}, "
                    "which is not a concept of the taxonomy"
                ) from None

        return AnchoringGroup(
            roleUri=roleUri,
            relationships=tuple(
                AnchoringRelationship(
                    source=concept(jrel["source"]),
                    target=concept(jrel["target"]),
                    order=float(jrel["order"]),
                )
                for jrel in metaData["relationships"]
            ),
        )

    @staticmethod
    def _domainTreeFromJSON(
        concepts: Mapping[str, Concept], dimension: Concept, jtree: Mapping[str, Any]
    ) -> DimensionDomainTree:
        """One entry of a cube's "explicitDimensionDomains"[dimension] list, as
        written by TaxonomyInfoExtractor.getDomainTreesForExplicitDimension()."""
        return DimensionDomainTree(
            dimension=dimension,
            roleUri=jtree["elr"],
            domainHead=concepts[jtree["domain"]],
            order=float(jtree["order"]),
            usable=bool(jtree["usable"]),
            relationships=tuple(
                DomainMemberRelationship(
                    roleUri=jrel["elr"],
                    parent=concepts[jrel["parent"]],
                    member=concepts[jrel["member"]],
                    order=float(jrel["order"]),
                    usable=bool(jrel["usable"]),
                )
                for jrel in jtree["members"]
            ),
        )

    @staticmethod
    def _unsupportedCubeReason(
        cubeQname: str,
        cubeContainer: DimensionContainerType,
        chosenContainer: DimensionContainerType,
    ) -> str | None:
        """Why mireport cannot model this cube, or None if it can.

        Open and negative cubes are no longer unsupported --
        HypercubeDeclaration.dimensionsAreValid() and
        EffectiveHypercube.matches() model both directly, and a primary item
        declared in more than one hypercube of one base set is exactly what
        EffectiveHypercube conjoins. The one remaining reason: mireport (and
        aoix) support only a single dimension container per taxonomy, so a
        cube declaring a different one than the taxonomy's chosen container
        cannot be modelled.
        """
        if cubeContainer is not chosenContainer:
            return (
                f"hypercube {cubeQname} declares {cubeContainer.value} but "
                f"this taxonomy uses {chosenContainer.value}"
            )
        return None

    def _rejectUnsupported(self, subject: Concept) -> None:
        if faulty := self._unsupportedRolesByConcept.get(subject):
            raise UnsupportedTaxonomyFeatureException(
                f"{subject.qname} is declared in base set(s) that mireport cannot "
                "model: "
                + "; ".join(
                    f"{role} ({reason})" for role, reason in sorted(faulty.items())
                )
            )

    def getConcept(self, qname: QName | str) -> Concept:
        if isinstance(qname, str):
            qname = self._qnameMaker.fromString(qname)
        return self._concepts[qname]

    def getTypedDomainWrapperElement(
        self, qname: QName | str
    ) -> TypedDomainWrapperElement:
        if isinstance(qname, str):
            qname = self._qnameMaker.fromString(qname)
        return self._typedDomainWrapperElements[qname]

    def getReferencesForConcept(self, concept: Concept) -> tuple[Reference, ...]:
        """This concept's references, or an empty tuple if it has none. See
        Concept.references, which is the usual way to call this."""
        return self._referencesByConcept.get(concept, ())

    def resolveConcept(
        self,
        text: str,
        *,
        by_label: bool = False,
        by_name: bool = False,
        by_qname: bool = False,
        only_reportable: bool = True,
        predicate: ConceptPredicate | None = None,
    ) -> Concept | None:
        """Resolve a string to a Concept using one or more strategies.

        Strategies are tried in specificity order: qname → name → label.
        Candidates are filtered before ambiguity checking, so filters
        participate in disambiguation: when only_reportable=True (the default),
        non-reportable (abstract) candidates are dropped — a label shared by
        one reportable and several abstract concepts resolves unambiguously
        rather than raising — and a caller-supplied predicate narrows the
        candidates the same way (both filters compose). Exceptions raised by
        the predicate itself propagate to the caller.
        Returns the first match, or None if all enabled strategies find nothing.
        Raises AmbiguousComponentException if multiple candidates survive filtering.
        Raises ValueError if no strategy is enabled.
        """
        if not (by_label or by_name or by_qname):
            raise ValueError(
                "resolveConcept requires at least one strategy to be enabled"
            )

        def passes(c: Concept) -> bool:
            return (not only_reportable or c.isReportable) and (
                predicate is None or predicate(c)
            )

        if by_qname:
            try:
                concept = self.getConcept(text)
            except (BrokenQNameException, KeyError):
                pass  # not a valid QName format or concept not present
            else:
                if passes(concept):
                    return concept

        candidates: set[Concept] = set()

        if by_name:
            candidates.update(self._lookupConceptsByName.get(text, []))

        if by_label:
            possible: frozenset[Concept] = self._lookupConceptsByStandardLabel.get(
                text, frozenset()
            )
            if not possible:
                normalized = normalizeLabelText(text)
                possible = self._lookupConceptsByPretendLabel.get(
                    normalized, frozenset()
                )
                if not possible:
                    no_suffix = stripLabelSuffix(normalized)
                    if no_suffix != normalized:
                        possible = self._lookupConceptsByPretendLabel.get(
                            no_suffix, frozenset()
                        )
                    if not possible:
                        possible = self._lookupConceptsByPretendLabel.get(
                            no_suffix.lower(), frozenset()
                        )
            candidates.update(possible)

        candidates = {c for c in candidates if passes(c)}

        match len(candidates):
            case 0:
                return None
            case 1:
                return next(iter(candidates))
            case _:
                ordered = sorted(candidates)
                raise AmbiguousComponentException(
                    f"Ambiguous concept specified. Candidate concepts: "
                    f"{', '.join(str(c.qname) for c in ordered)}",
                    candidates=ordered,
                )

    @cached_property
    def concepts(self) -> frozenset[Concept]:
        """All concepts in the taxonomy."""
        return frozenset(self._concepts.values())

    @property
    def references(self) -> tuple[Reference, ...]:
        """Every distinct reference in the taxonomy. See
        getReferencesForConcept() to get the ones for one concept."""
        return self._references

    @property
    def referenceRoles(self) -> Mapping[str, ReferenceRole]:
        """Role URI -> ReferenceRole, for every role a reference uses that the
        DTS declares a roleType for. See getReferenceRole()."""
        return self._referenceRoles

    def getReferenceRole(self, roleUri: str) -> ReferenceRole | None:
        """The declared roleType (definition, labels) of a role references use,
        or None if there is none: a predefined XBRL 2.1 role, a role no
        reference uses, or JSON baked before reference roles were extracted."""
        return self._referenceRoles.get(roleUri)

    @cached_property
    def _rolesByUri(self) -> Mapping[str, RoleInfo]:
        default = self.defaultLanguage
        return {
            roleUri: RoleInfo.fromJSON(roleUri, bits, default)
            for roleUri, bits in sorted(self._rawRoles.items())
        }

    @property
    def roles(self) -> tuple[RoleInfo, ...]:
        """The declared roleType (definition, labels) of every ELR any base
        set in the DTS uses, sorted by roleUri -- including ELRs with no
        presentation network. Empty if the JSON predates roles being
        extracted."""
        return tuple(self._rolesByUri.values())

    def getRole(self, roleUri: str) -> RoleInfo | None:
        """The declared roleType of an ELR the DTS uses, or None if the ELR
        is unused, has no roleType, or the JSON predates roles."""
        return self._rolesByUri.get(roleUri)

    @property
    def presentation(self) -> tuple[PresentationGroup, ...]:
        return self._groups

    def getPresentationGroupsForConcept(
        self, concept: Concept
    ) -> frozenset[PresentationGroup]:
        """The presentation groups this concept is a row of, if any. See
        Concept.presentationGroups, which is the usual way to call this."""
        return self._presentationGroupsByConcept.get(concept, frozenset())

    @cached_property
    def _presentationGroupsByConcept(
        self,
    ) -> Mapping[Concept, frozenset[PresentationGroup]]:
        groups: dict[Concept, set[PresentationGroup]] = defaultdict(set)
        for group in self._groups:
            for block in group.blocks:
                for rel in block.rows:
                    groups[rel.concept].add(group)
        return {concept: frozenset(g) for concept, g in groups.items()}

    @property
    def calculation(self) -> tuple[CalculationGroup, ...]:
        """One CalculationGroup per ELR with summation-item arcs, under
        either arcrole (see calculationArcrole). Empty if the taxonomy has
        no calculation linkbase, or its JSON predates calculations being
        extracted."""
        return self._calculation

    @property
    def anchoring(self) -> tuple[AnchoringGroup, ...]:
        """One AnchoringGroup per ELR with ESEF wider-narrower arcs, sorted
        by roleUri. Empty if the taxonomy has none or its JSON predates them
        being extracted."""
        return self._anchoring

    @property
    def tupleConcepts(self) -> frozenset[QName]:
        """The tuple concepts of the DTS, which are not concepts of this
        taxonomy (tuples are not modelled). Empty if the DTS has none."""
        return self._tupleConcepts

    @property
    def domainRoots(self) -> Mapping[Concept, tuple[Concept, ...]]:
        """The root of each domain-member tree that no dimension of the DTS uses
        (a country list, say), with its descendants depth-first, a root in several
        extended link roles having each one's, without repeats. Empty if there are
        none or the JSON predates them being named."""
        return self._domainRoots

    @property
    def calculationArcrole(self) -> CalculationArcrole | None:
        """The summation-item arcrole the taxonomy's calculation
        relationships use: one fact about the whole taxonomy, not per group.
        None exactly when there are no calculation groups.

        A DTS mixing both arcroles (warned about when extracted) has all its
        arcs in Taxonomy.calculation and this set to Calculations11, since a
        Calculations 1.1 processor is the only one that sees all of them (an
        XBRL 2.1 one ignores the 2023 arcs)."""
        return self._calculationArcrole

    @property
    def hypercubes(self) -> frozenset[Concept]:
        """All the hypercube concepts that participate in the definition linkbase. (Excludes Taxonomy.emptyHypercubes)"""
        return self._hypercubes

    @cached_property
    def emptyHypercubes(self) -> frozenset[Concept]:
        """Hypercube concepts in the DTS that do not feature in the definition linkbase. See also hypercubes."""
        all_hcs = frozenset(c for c in self._concepts.values() if c.isHypercube)
        return all_hcs - self._hypercubes

    @cached_property
    def hypercubeDeclarations(self) -> tuple[HypercubeDeclaration, ...]:
        """Every (base set, hypercube) in the definition linkbase exactly as
        declared, ordered by role then hypercube for stable reporting.

        This does not go through _rejectUnsupported() -- it is for surveying
        the whole taxonomy (e.g. TaxonomyChecker), not for building a fact."""
        return tuple(
            sorted(
                self._hypercubeDeclarations,
                key=lambda d: (d.roleUri, str(d.hypercube.qname)),
            )
        )

    def getDeclarationsForHypercube(
        self, hypercube: Concept
    ) -> frozenset[HypercubeDeclaration]:
        """Every HypercubeDeclaration for this hypercube, one per base set it
        participates in.

        Raises UnsupportedTaxonomyFeatureException if this hypercube declares
        a dimension container other than the taxonomy's chosen one."""
        self._rejectUnsupported(hypercube)
        return frozenset(self._declarationsByHypercube.get(hypercube, ()))

    def getDeclarationsForRole(self, roleUri: str) -> tuple[HypercubeDeclaration, ...]:
        """The positive hypercubes this role declares that mireport can model, in declaration
        order: the cubes whose primary items are table rows in that role's presentation.

        Unlike getDeclarationsForHypercube(), never raises for an unsupported cube; such a cube
        is simply not one of the role's tables."""
        return tuple(
            d
            for d in self._declarationsByRole.get(roleUri, ())
            if d.modelled and d.type is HypercubeType.Positive
        )

    def getEffectiveHypercubesForPrimaryItem(
        self, primaryItem: Concept
    ) -> frozenset[EffectiveHypercube]:
        """Every EffectiveHypercube a primary item can be reported against,
        one per base set it participates in as a primary item. A fact must
        match at least one of these -- not their union (XBRL Dimensions 1.0
        section 3.1.1: OR across base sets).

        Raises UnsupportedTaxonomyFeatureException if this primary item is
        declared in a hypercube whose dimension container does not match the
        taxonomy's chosen one."""
        self._rejectUnsupported(primaryItem)
        return frozenset(self._effectiveHypercubesByPrimaryItem.get(primaryItem, ()))

    def getAllTypedDimensionsForHypercube(
        self, hypercube: Concept
    ) -> frozenset[Concept]:
        """The union, across every base-set this hypercube participates in, of its
        typed dimensions. This is not a valid dimensional signature by itself --
        see getDeclarationsForHypercube()."""
        return frozenset(
            td
            for declaration in self.getDeclarationsForHypercube(hypercube)
            for td in declaration.typedDimensions
        )

    def getAllExplicitDimensionsForHypercube(
        self, hypercube: Concept
    ) -> frozenset[Concept]:
        """The union, across every base-set this hypercube participates in, of its
        explicit dimensions. This is not a valid dimensional signature by itself --
        see getDeclarationsForHypercube()."""
        return frozenset(
            ed.dimension
            for declaration in self.getDeclarationsForHypercube(hypercube)
            for ed in declaration.explicitDimensions
        )

    def getAllDimensionsForHypercube(self, hypercube: Concept) -> frozenset[Concept]:
        """The union, across every base-set this hypercube participates in, of all
        its dimensions (explicit and typed). This is not a valid dimensional
        signature by itself -- see getDeclarationsForHypercube()."""
        return _getAllDimensionsForHypercube(self, hypercube)

    def getAllPrimaryItemsForHypercube(self, hypercube: Concept) -> frozenset[Concept]:
        """This aggregates across all base-sets to give all the primary items specified for the given hypercube."""
        return frozenset(
            primaryItem
            for declaration in self.getDeclarationsForHypercube(hypercube)
            for primaryItem in declaration.primaryItems
        )

    def getAllExplicitDimensionsForPrimaryItem(
        self, primaryItem: Concept
    ) -> frozenset[Concept]:
        """The union, across every applicable hypercube/base-set, of the explicit
        dimensions a primary item can carry. This is not a valid dimensional
        signature by itself -- see getEffectiveHypercubesForPrimaryItem()."""
        return frozenset(
            ed.dimension
            for effective in self.getEffectiveHypercubesForPrimaryItem(primaryItem)
            for hc in effective.hypercubes
            for ed in hc.explicitDimensions
        )

    def getAllTypedDimensionsForPrimaryItem(
        self, primaryItem: Concept
    ) -> frozenset[Concept]:
        """The union, across every applicable hypercube/base-set, of the typed
        dimensions a primary item can carry. This is not a valid dimensional
        signature by itself -- see getEffectiveHypercubesForPrimaryItem()."""
        return frozenset(
            td
            for effective in self.getEffectiveHypercubesForPrimaryItem(primaryItem)
            for hc in effective.hypercubes
            for td in hc.typedDimensions
        )

    def getExplicitDimensionForDomainMember(
        self, primaryItem: Concept, dimensionValue: Concept
    ) -> Concept | None:
        return _getExplicitDimensionForDomainMember(self, primaryItem, dimensionValue)

    def getDomainMembersForExplicitDimension(
        self, dimension: Concept
    ) -> frozenset[Concept]:
        """This aggregates across all base-sets to give all the domain members specified for the given dimension."""
        return self._lookupDomainByDimension.get(dimension, frozenset())

    def getDomainTreesForExplicitDimension(
        self, dimension: Concept
    ) -> tuple[DimensionDomainTree, ...]:
        """Every distinct declared domain tree for the given dimension, across
        the same base-sets getDomainMembersForExplicitDimension() aggregates,
        ordered by ELR then arc order. These are the trees as declared, not
        merged: the same domain declared in two ELRs gives two trees, which
        differ only in their roleUri(s). For the tree(s) behind one hypercube's
        signature, see ExplicitDimensionSignature.domainTrees instead.

        Empty if the dimension has no declared domain, or the taxonomy JSON
        predates domain trees being extracted."""
        return self._lookupDomainTreesByDimension.get(dimension, ())

    def getDomainHeadsForExplicitDimension(
        self, dimension: Concept
    ) -> frozenset[Concept]:
        """This aggregates across all base-sets to give the domain head (the
        dimension-domain arc's target) of every domain declared for the given
        dimension. Almost always a single concept. See
        getDomainTreesForExplicitDimension() for the trees beneath them."""
        return frozenset(
            tree.domainHead
            for tree in self.getDomainTreesForExplicitDimension(dimension)
        )

    def getDimensionDefault(self, dimension: Concept) -> Concept | None:
        return self._dimensionDefaults.get(dimension)

    @cached_property
    def defaultedDimensions(self) -> frozenset[Concept]:
        return frozenset(self._dimensionDefaults.keys())

    @cached_property
    def dimensionContainer(self) -> DimensionContainerType:
        return self._dimensionContainer

    @property
    def entryPointSet(self) -> EntryPointSet:
        """The documents that together form the entry point -- what the
        taxonomy is registered (and so looked up) under."""
        return self._entryPointSet

    @property
    def namespacePrefixesMap(self) -> Mapping[str, str]:
        return self._qnameMaker.namespacePrefixesMap

    @cached_property
    def _labelLanguageCounter(self) -> Counter[str]:
        """Generate a Counter for languages used in the taxonomy.

        The values are based on the total number of labels in the taxonomy for
        each language."""
        counts = Counter(
            lang.lower() for group in self._groups for lang in group.labels
        )
        counts.update(
            lang.lower()
            for concept in self._concepts.values()
            for lang in concept._labels
        )
        return counts

    @cached_property
    def defaultLanguage(self) -> str | None:
        """Return the most used language in the taxonomy."""
        counts = self._labelLanguageCounter
        if not counts:
            # no labels at all
            return None
        return counts.most_common(1)[0][0]

    @property
    def supportedLanguages(self) -> frozenset[str]:
        """Return a frozenset of all languages that are used in the taxonomy."""
        return frozenset(self._labelLanguageCounter)

    def getBestSupportedLanguage(self, requestedLanguage: str) -> str | None:
        """Return the best supported language included with the taxonomy for the given requested language.

        @requestedLanguage: Should be as specified in BCP 47. For example, "fr-CH", "en-us", "de"."""
        return getBestSupportedLanguage(
            requestedLanguage, self.supportedLanguages, self.defaultLanguage
        )

    @property
    def UTR(self) -> UTR:
        return self._utr

    @property
    def QNameMaker(self) -> QNameMaker:
        return self._qnameMaker


_TAXONOMIES: dict[EntryPointSet, Taxonomy] = {}


def getTaxonomy(entryPoint: str | Iterable[str]) -> Taxonomy:
    """The taxonomy whose entry-point set is exactly entryPoint: its
    documents in any order, or a single document as a str."""
    entryPointSet = entryPointSetOf(entryPoint)
    taxonomy = _TAXONOMIES.get(entryPointSet)
    if taxonomy is None:
        raise UnknownTaxonomyException(
            "No knowledge of taxonomy entry point "
            f'"{describeEntryPointSet(entryPointSet)}"'
        )
    return taxonomy


def listTaxonomies() -> tuple[EntryPointSet, ...]:
    """The entry-point set of every loaded taxonomy, sorted by their
    documents so listings are stable."""
    return tuple(sorted(_TAXONOMIES, key=sorted))


def loadBuiltInTaxonomyJSON() -> None:
    """Loads the taxonomies, unit registry and other models."""
    for f in getJsonFiles(taxonomies):
        try:
            _createTaxonomyFromJSON(getObject(f), source=f.name)
        except Exception as e:  # noqa: BLE001 - one bad file must not lose the rest
            L.error(f"Error loading taxonomy from {f.name}", exc_info=e)


def builtInTaxonomyJsonPaths() -> list[tuple[Path, EntryPointSet]]:
    """The built-in taxonomy JSON files, sorted by name, each with the
    entry-point set it records -- what scripts/update-taxonomy.py --regenerate-builtin
    regenerates in place. Raises rather than logs: a file that cannot be
    regenerated must not be silently skipped."""
    found = []
    for f in getJsonFiles(taxonomies):
        if not isinstance(f, Path):
            raise TaxonomyException(
                f"Built-in taxonomy JSON {f.name} is not a file on disk (is "
                "mireport installed as a zip or non-editable package?) so it "
                "cannot be regenerated in place."
            )
        found.append((f, _entryPointSetFromJSON(getObject(f), source=f.name)))
    return sorted(found, key=lambda pair: pair[0].name)


def _entryPointSetFromJSON(bits: dict, *, source: str) -> EntryPointSet:
    """The "entryPointSet" list, or for JSON baked before that existed, the
    single legacy "entryPoint"."""
    if "entryPointSet" in bits:
        documents = bits["entryPointSet"]
        if not isinstance(documents, list):
            raise TaxonomyException(
                f"Taxonomy JSON {source} entryPointSet is not a list "
                f"(got {documents!r})."
            )
    else:
        documents = [bits.get("entryPoint")]
    try:
        return entryPointSetOf(documents)
    except TaxonomyException as e:
        raise TaxonomyException(
            f"Taxonomy JSON {source} has no usable entry point: {e}"
        ) from e


def loadTaxonomyJSON(source: Path | dict) -> Taxonomy:
    """Load one taxonomy from JSON that is not built in, and return it.

    source may be a path to a file written by mireport.arelle.taxonomy_extraction, or
    an already parsed dict. This is the counterpart to loadBuiltInTaxonomyJSON()
    for callers that have just baked a taxonomy of their own: it registers the
    taxonomy under its own entry point, so getTaxonomy() finds it afterwards.

    Unlike loadBuiltInTaxonomyJSON(), failures are raised rather than logged --
    there is only one taxonomy here, so there is no rest of the batch to save.

    To build a taxonomy without registering it, use Taxonomy.fromJSON().
    """
    bits = source if isinstance(source, dict) else getObject(source)
    return _createTaxonomyFromJSON(
        bits, source=source.name if isinstance(source, Path) else "dict"
    )


def _createTaxonomyFromJSON(bits: dict, *, source: str) -> Taxonomy:
    entryPointSet = _entryPointSetFromJSON(bits, source=source)
    if entryPointSet in _TAXONOMIES:
        loaded = "; ".join(describeEntryPointSet(eps) for eps in listTaxonomies())
        raise TaxonomyException(
            f"Already loaded taxonomy {describeEntryPointSet(entryPointSet)}. "
            f"Taxonomies loaded: {loaded}"
        )
    taxonomy = _TAXONOMIES[entryPointSet] = Taxonomy._fromBits(bits, entryPointSet)
    return taxonomy


def _foldLegacyConceptReferences(
    concepts_bits: Mapping[str, Mapping],
) -> list[dict]:
    """Fold the per-concept "references" lists that TaxonomyInfoExtractor
    used to write into the current top-level shape, grouped by content (role
    + parts) exactly as extractReferences() now groups them at source. Arc
    order is not recoverable from the old shape -- a concept's position in
    its own references list doesn't survive JSON -- so every reference here
    is reported as order 1 for every concept that cites it; this only
    affects the relative order of several references tying on the same
    concept.
    """
    grouped: dict[tuple[str, tuple[tuple[str, str], ...]], set[str]] = defaultdict(set)
    for str_qname, jconcept in concepts_bits.items():
        for jref in jconcept.get("references", ()):
            key = (jref["role"], tuple((name, value) for name, value in jref["parts"]))
            grouped[key].add(str_qname)
    return [
        {
            "role": role,
            "parts": [list(part) for part in parts],
            "concepts": sorted(qnames),
        }
        for (role, parts), qnames in grouped.items()
    ]
