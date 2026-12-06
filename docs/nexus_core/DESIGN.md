# Design of the modelling language core

Condensed from the working draft "Modelling language core: draft of
primitives". Where this file and the full draft differ, the draft wins.

## Purpose

The core is six entities and six relations, independent of surface syntax.
The statement language (textX), tables, and diagrams are all surfaces over
one model repository. The core covers what a model can state. How
information is expanded belongs to solvers.

Decisions already taken:

- Time is a label on a case, not a dimension the language reasons about.
- Overlap between modelled structure and boundary data is a solver concern.
- Reconciliation of multiply determined values is a solver concern.
- A system feeding itself is an ordinary exchange.

## Principles

1. A processor is an embodied function: something that performs a function,
   holds funds to do so, and may serve several functions.
2. State once, read many ways. A quantity is stated once by the end that
   owns it. Every other end gets its own reading through reprojection.
3. A split is exclusive, a reading is not.
4. Nothing is converted outside the model. External data enter as
   published, with a declared binding.
5. Structure is separate from expansion. Solvers decide how information
   travels (bottom-up, top-down, or both).
6. An incomplete model is legitimate. Missing data produce reports.

## Entities

| Entity | What it is | What it declares |
| --- | --- | --- |
| Carrier | A type of thing held or moved: cow, beans, electricity, land, human time | Place in a taxonomy, anchor unit, its facets |
| Facet | A measurable aspect: mass, protein, energy, embodied land, value | Unit, additive or not, kind (intrinsic, embodied, valuation) |
| Frame | The terms in which one end sees a quantity | Classification, facet and unit, extensive or intensive basis, gross or net, scope, time label |
| Processor | Something that performs one or more functions | Archetype or instance, functions, interfaces, boundary or not |
| Interface | Where a carrier meets a processor | Carrier, role (fund, flow, stock), direction for flows, frame |
| Observation | A quantity from a source, as published | Value, published frame, source, uncertainty, binding |

- A carrier is not a fund or a flow in itself. The role is set at the
  interface. A cow is a fund as the herd and a flow as culled animals.
- An archetype holds an intensive profile. An instance is an archetype
  given a size.
- A processor interface, an external source, an analysis, and an export
  are all "ends". Each has a frame.
- Each interface quantity stands for an identified portion of physical
  reality, called an item.
- In the grammar, facets are declared once and shared by carriers.

## Relations

| Relation | Connects | Counting rule |
| --- | --- | --- |
| Part-of | Processor to parent, in a named hierarchy | Gross = sum of children. Net = gross minus internal exchanges. |
| Type aggregation | Carrier to broader carrier | Sums along the taxonomy, in one additive facet |
| Exchange | Output interface to input interface | Conserved in the provider's frame |
| Sizing | Archetype to instance, through a fund or flow | Extensive = intensive profile x size |
| Reprojection | Frame to frame, for one receiving end | Never added to the reading it came from |
| Fund maintenance | A fund to the flows that build and deplete it | A balance within one time label |

### Splits and joins

An exchange is one edge. A split or join arises when edges share an end.

| Aspect | Split | Join |
| --- | --- | --- |
| Where | One output, several receivers | One input, several providers |
| Declared in | The provider's frame | The receiver's frame |
| What sums | Parts sum to the output | Contributions sum to the input, each after its own reprojection |
| Shares | Destination shares, at most one in total | Origin shares, at most one in total (the origin mix) |
| Remainder | Unassigned, stock, or loss | Marked open |

- A join may state contributions (total derived) or the total with origin
  shares (contributions derived).
- Contributions may be different carriers that aggregate to the receiver's
  carrier.
- Across a join, an intensive facet is the weighted mean and an embodied
  facet is the sum.
- Providers into one join are candidates to replace each other. Inputs all
  needed together are separate interfaces.

### Reprojectors

A reprojector is the rule behind a reprojection. Named, parameterised,
kept in libraries, and composable into chains.

Kinds: intrinsic (composition, a local factor), embodied (depends on the
upstream path), valuation (can differ at each end of an exchange),
reclassification (weighted mapping between taxonomies).

Each declares four properties:

1. Local or path-dependent.
2. Conserved across an exchange or not.
3. Commutes with aggregation or not.
4. Invertible or not.

The receiving end selects the reprojector. Most specific wins: one for
that receiver, then for its processor type, then the carrier default. Two
receivers may read the same facet with different factors.

Embodied facets are derived by the solver from the exchange graph (as with
a Leontief inverse), not routed by hand. Cycles mean this is a system of
equations, not a traversal.

## Splits and readings: the double accounting rule

Quantities are summed only when they stand for disjoint items, in one
additive facet.

| How two quantities relate | May they be summed? |
| --- | --- |
| Disjoint items | Yes, in an additive facet |
| Parts of one item (a split) | Parts sum to the whole, never beyond |
| Readings of one item | Never with each other |

- The provider's output and the receiver's input are the same item.
- A parent total and its children are the same items.
- Embodied facets are marked as counted at origin.
- Joint production stays unallocated in the model. Allocation is a split
  of inputs and funds among outputs or functions, with shares summing to
  one by a declared key. It is chosen per analysis. Several rules may
  coexist; results under different rules are never combined.

## Boundaries and observations

- A boundary processor stands for a system outside the model. It is
  opaque, has no children or providers, and its intensive profile is bound
  to a dataset record. Embodied facets end there.
- An input with no provider and no boundary processor is marked open.
- An observation is a constraint on internal variables, in the source's
  terms. Its binding is a chain: reclassification, reprojection, sizing,
  gross or net reading.
- An observation's scope may be an expression over several internal
  variables.
- Statuses after binding: determining (chain invertible), bounding (not
  invertible), unassimilated (chain incomplete; kept and reported).
- Structure and observations are stored apart.

## Validity

Three tiers, all checkable without a solver.

### Tier 1: well-formed (errors)

- Every interface names a declared carrier, a role, a frame, and for flows
  a direction. (Direction is enforced by the grammar.)
- Units are dimensionally compatible with the carrier's anchor or a facet.
- Part-of hierarchies and the carrier taxonomy are acyclic; each hierarchy
  is named.
- An exchange connects an output to an input of the same carrier, or of
  carriers linked by a reclassification.
- Funds are never exchanged. They change only through fund maintenance.
- Sizing multiplies an intensive profile by an extensive quantity.
  Archetypes hold no extensive values.
- Every reprojector declares its four properties. (Enforced by the grammar.)
- For each receiving end, exactly one reprojector applies to a pair of
  frames, after the specificity order.
- A boundary processor has a dataset binding and no children or providers.

### Tier 2: consistent

- Sums only over disjoint items, in an additive facet. Intensive values
  are never summed.
- Shares of a split sum to at most one, in the provider's frame.
- Contributions of a join are summed in the receiver's frame; origin
  shares sum to at most one.
- An intensive facet crossing a join is a weighted mean.
- Shares of an allocation sum to one; one allocation rule per processor
  per analysis.
- A reprojector that does not commute with aggregation is applied only at
  leaf level.
- An observation bound to an aggregated interface states gross or net.
- Observations combined in one relation carry the same time label.
- Two chains serving the same end with different numbers are flagged,
  unless a preference is declared.

### Tier 3: analysable (reports per analysis)

| Analysis | What the report states |
| --- | --- |
| Calculation | Which variables are determined, undetermined, or multiply determined |
| Structural risk | Whether every input resolves to a provider, a boundary processor, or an open mark |
| Embodied facets | The share of each result resting on boundary data |
| Any requested frame | Whether a chain of reprojectors reaches it, and which ones |

## Surfaces

- Statements (this repository): structure, in textX.
- Tables: bulk observations and reprojector factors, bound by name.
- Diagrams: views over the repository, UML style. Six authored types
  (carrier, structure, processor, exchange, reading, binding) and one
  generated (analysis view). A diagram may bring in elements detailed in
  other diagrams, drawn collapsed with a link. Processor diagrams name the
  carrier of each interface and can show its quantities.
- JSON: machine interchange only.

## Open questions

- Item identity: should an item be explicit, or stay implicit in the
  exchange graph?
- Provenance depth: how far is the origin mix tracked through exchanges?
- Substitutability: is "providers into one join can replace each other"
  enough for risk analysis?
- Allocation keys: built in (mass, energy, value) or left to libraries?
- Funds built by flows over a lifetime: fund maintenance has a `lifetime`
  clause, but amortisation semantics are not defined.
- Non-additive facets such as energy quality need a declared convention
  before anything is summed.
- Editor defaults (undecided, not crucial to modelling): which interfaces
  a collapsed processor shows, and which quantities a processor diagram
  shows.
