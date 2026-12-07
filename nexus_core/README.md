# nexus_core

The revised modelling language core, as a compiler in three stages. It lives beside
`nexinfosys`, which stays untouched as reference. Design notes: `docs/nexus_core/DESIGN.md`.

| Stage | Module | In | Out |
|---|---|---|---|
| Front end | `language.py`, `grammar/nexus_core.tx` | model text | parsed model, issues with line and column |
| Build | `build.py`, `store.py` | parsed model, tables | a directory of Arrow files |
| Solve | `solve.py` | that directory | result tables beside it |
| Browse | `catalogue.py` | a provider | its datasets, their dimensions and codes |
| Service | `api.py` | requests of the user interface | queries over the same directory |

## Run

    uv venv ~/.venvs/nis && uv pip install --python ~/.venvs/nis/bin/python -r nexus_core/requirements.txt

    python -m nexus_core build nexus_core/examples/dairy_region.nxm --solve
    python -m nexus_core serve          # port 8087; the user interface (nis-gui) proxies /api to it
    python -m pytest nexus_core_tests

Builds go to `~/.cache/nis/builds/<hash>` (`NIS_CACHE` changes it). Keep that on a local disk:
the files are memory-mapped. The service works on the files of `~/nis-workspace`
(`NIS_WORKSPACE` or `--workspace` changes it), filled with the examples the first time.

## What the first slice covers

Built and solved: parameters, scenarios, carriers, processors and their nesting, interfaces,
quantities (absolute and `per`), `instance`, `population` and `feed` (new: one processor per row
of a table, and columns of a table as quantities), `exchange` with `share` or `origin`, `scale`,
observations of one interface, indicators, unit conversion, imports, queries over local tables
and over tables fetched from Eurostat, exchanges that state an `amount` or the `rest`.

Parsed and checked, not yet used: facets, frames, reprojectors, readings, allocations,
taxonomies, benchmarks, requests, remainders, named hierarchies, `any` selectors.
Each build says so in its issues.

The solver is accounting by propagation. Loops between interfaces stay undetermined; they need
a simultaneous solution, which is a second back end over the same tables.

## What a solver is given, and what it gives back

The store is the contract between the builder and any solver. The builder writes facts and
takes no decision that belongs to a solver:

* `definitions` and `feeds`: every way an interface gets a value, each with its `origin`
  (`observed` or `computed`), the `rule` of a computed one (`local`, `scale`, `exchange`,
  `part_sum`) and its `observer`, which is the source the value is taken `from`, when said.
* `processors` and `populations`: `system`, `side` (`local`, `environment`, `external`,
  `externalenvironment`; a `boundary` processor is `external` unless it says otherwise), `level`
  and `function`, each as stated or as in the processor it is part of.
* `carriers`: unit, `sphere` and the broader carrier.

A solver writes `results/<scenario>.arrow`, one row per value, with the keys `period`, `scope`
(`total`, later `internal` and `external`), `resolution` and `var`. When two definitions give an
interface values that disagree, one row is `taken` and the others `dismissed`; with no
disagreement the resolution is `none`. Which one is taken is the solver's policy.

Names against the old solver: Conflict is `resolution`, Computed is `origin`,
ComputationSource is `rule`, InterfaceType is `carrier`, Orientation is `direction`,
RoegenType is `role`, Subsystem is `side`.

## The reference solver: policy and size

    python -m nexus_core.solve BUILD_DIR [--scenario NAME ...] [--observers Census,Survey]
        [--rules local,scale,part_sum,exchange] [--aggregation upper|lower]
        [--missing zero|invalidate] [--chunk VARIABLES]

**Policy.** It belongs to a run, not to the model: the same build can be solved under another
one. `POST /api/builds/{id}/solve` takes the same options, and the summary of a result says
under which policy it was made.

* Of several definitions of one interface, the best ranked one that can be computed is taken.
  The others wait for it, so nothing is computed from a value that is then dismissed; they are
  let go only when the better one cannot be computed.
* Rank: observed values first, by the order of `--observers` (the most trusted first; those not
  listed after, as written); then computed ones by the order of `--rules`.
  `--aggregation lower` puts the sum of the parts before everything, also before an observation
  of the whole.
* `--missing zero` (the default, as in the old solver) makes a sum of parts out of the parts
  that have a value, once nothing else can be computed; the result marks such values (`partial`)
  and the summary counts them. `--missing invalidate` leaves them undetermined.

**Size.** The members of a population are worked a chunk at a time (`--chunk`, in variables;
4 million by default), by strides over the state, so what is held at once is one chunk. The
state (value, status, definition per variable) is in arrays that are files mapped into memory
from 20 million variables on (`NIS_MAP_FROM`), fed values are read from the store by slices,
and the result is written a chunk at a time. Definitions between explicit interfaces are the
rows of one sparse matrix. Two million members with three interfaces each solve in about a
second.

## Loops

A variable may depend on itself through others: treated water goes to the fields and part of
it comes back to the works.

    processor Works  { flow in used : Water  flow out clean : Water  clean = 0.6 * used }
    processor Fields { flow in clean : Water flow out back : Water   back = 0.25 * clean }
    exchange Homes.used -> Works.used
    exchange Works.clean -> Fields.clean
    exchange Fields.back -> Works.used

Propagation cannot enter the loop. When nothing else moves, the variables that depend on one
another are found and each such set, once all it needs from outside is known, is solved at
once as linear equations (with 80 from the homes, the works take 80 / 0.85 = 94.1). The
summary of a scenario says how many sets were solved and how many variables they had
(`loops`). A set whose equations give no single solution is left undetermined and counted as
open. Loops among members of a population, or through a definition that is not linear, are not
solved.

## What is said in words

Numbers do not carry everything a judgement rests on. Four things are written beside them and go
with the results:

    framing "Can the town have its water without more energy than it can pay?" by "Water board staff"
        for WaterBoard, Residents leaves out "Tourism" because "No data", "Leaks in the network"
    stakeholder Fishers "Those who live off the lagoon" absent "Not invited to the workshops"
    benchmark Effort stakeholders "WaterBoard" because "Above 5 the tariff has to rise" from "Board meeting, March" { ... }
    claim Cheap by WaterBoard : energy_per_m3 <= 3 because "The budget of 2027" from "Budget"
    objection NoPlant by Residents to Plant "It would stand next to the school" from "Assembly of May"

`framing` says, once in each file, the question the model was made to answer, who made it, for
whom and what was left out on purpose; with `after "wells.nxm" because "Reuse was missing"` it
also says which model it was written from and why, so that the path of models is kept. `because` and `from` on a benchmark or a claim say why
the threshold is where it is and where that was said; they travel with every judgement. A
stakeholder who is `absent` has a stake and was not heard: where "who accepts which way" is told
they have a row of their own that says so, and a way all others accept is still marked "not
heard" for them. An `objection` is said in words, of the model or of something in it, and needs
no number: who objects to a way does not accept it. Kept runs have the datasets "framing",
"not heard" and "objections", and "judgements" and "claims" gain "because" and "said in".

## What an exchange can be counted on for

An exchange between two parties is a promise, not a law of nature. A `commitment` says what its
ends can count on: a floor (taken or paid for all the same), a ceiling (what the provider can be
asked for), and the scenarios in which it is cut. With neither it follows demand; the same
number for both is a fixed delivery.

    commitment Grid.energy -> Plant.energy most 400000 [MJ] cut in NoCable "The cable contract"
    commitment Plant.water -> Town.water least 50000 "The town pays for this much"

Like a limit it is soft. Everything is computed as if each exchange carried what is asked of it,
and the summary tells, as `unmet` (dataset "commitments not met" of a kept run), what is asked
beyond the ceiling ("short"), under the floor ("idle"), or of an exchange cut in that scenario.
What the rest of the system would then do is not worked out: this says what fails first, not
what follows.

## What a judgement rests on

A light is not the truth of a value: it is where the value falls among thresholds someone set.
Every judgement of an indicator carries its `edge`: the nearest threshold of its benchmark, how
far the value is from it as a share of the value, and the category on the other side. A claim
carries the `change` that would turn it. In a kept run these are the columns "nearest
threshold", "change to cross it (%)" and "would turn" of "judgements", and "change to turn (%)"
of "claims". Where who accepts which way is told, a judgement that 10% or less would turn is
marked "close", with what it would become. Together with "outside scope" this says how much a
verdict can bear.

## Where a description holds

A model is an approximation that is good near where it was made. `valid` says where: inside a
processor, the sizes, the years and the place its numbers were described for; at the top of a
file, the years and the place of everything the file writes (a processor that says its own is
not given the file's).

    archetype processor Greenhouse {
        fund land : Land [ha]
        flow in water : Water [m3]
        water = 4580 * land
        valid land [10, 500] [ha] "The farms of the survey"
        valid at 2015..2018
        valid in "Almeria"
    }

Nothing is held back. Building warns when an archetype is used in years other than its own.
Solving says, as `outside_scope` in the summary and as the dataset "outside scope" of a kept
run, which members of a population or which instance have a size out of the range, and which
periods fall out of the years. `(10, 500]` leaves 10 itself out. A place is recorded and shown,
not checked. The table `validity` of a build holds them all.

## The states that are possible, and the statements that clash

The reference solver says what follows from what is stated. `nexus_core/possible.py` asks the
other question of the same model, as compiled: of all the values its variables could take,
which satisfy every relation and every limit at once? A solver of linear programs (HiGHS,
through SciPy) is used to search, not to pick a best: whether a state exists, and for a
variable how low and how high it can go while the rest holds, with the limit that stops it at
each end.

    limit Town.water <= 180 [m3]            Town.Fields.water   30 .. 80
    limit Town.Fields.water >= 30 [m3]        held low by its own limit, high by the town's
    Town.Homes.water = 100                  Town.Works.water     0 .. 50

When no state exists, the smallest sets of statements that cannot hold together are looked for:
leave any one of a set out and the rest of it can hold. Each statement comes with its line.

What is assumed can be changed when asking: that amounts are not negative, and how far an
observed value may be from what is written (0 by default). For ranges, statements the reference
solver dismissed are left out; for clashes, all are kept. Relations that are not linear are left
out and counted. Both are questions (`states`, `clashes` among the engines), asked under
Analysis, Questions.

## A limit shared among those who claim it

When what adds into a limited amount (the parts of a whole, the kinds of a carrier, what
exchanges bring) needs more than the limit allows, `nexus_core/sharing.py` shows what each would
get by four rules side by side: proportional, equal awards, equal losses, and the rule of the
Talmud. None is chosen: each is fair in its own sense. The claims are the amounts of a solved
scenario. It is the question "How can a limit be shared among those who claim it?" (`share`).

## The account of a loop, and what is taken up

A loop is a set of processors each reached again from itself by exchanges (an exchange between
a whole and its parts does not count). Its account is bookkeeping on a solved scenario, carrier
by carrier: what enters, what goes between its processors, what comes back and as which share
of all they take (the cycling index of Finn), the share of what they take that is met inside,
what is used up or kept, what leaves, what goes nowhere, and the funds held. A carrier that
only enters (the energy that runs the loop) says what closing it takes. Nothing in it says the
loop is good.

Every saved run carries it as the dataset "loop account", and "outflows taken up": for every
flow a processor gives, how much others take and how much goes nowhere in the model. Both are
also questions of a part of the model (`account`, `taken` among the engines).

## Exchanges: share, origin, amount, rest

    exchange Farm.milk -> Shop.milk share 0.1         # a share of what the farm gives
    exchange Farm.milk -> Shop.milk origin 1          # a share of what the shop takes
    exchange Farm.milk -> Shop.milk amount 8400 [L]   # an amount
    exchange Farm.milk -> Plant.milk rest             # what the other exchanges of the farm leave

The arrow is the way the flow goes, always. What is known of it may sit at either end: `share`
computes the receiver from the provider, `origin` the provider's exchange from the receiver.
So when the sales of a shop are known and the share is not, the shop states its value (or the
exchange its `amount`) and the plant takes the `rest` (`examples/dairy_sales.nxm`).

A solver writes `results/<scenario>.exchanges.arrow`: per period and exchange, the `amount`
carried (in the unit of the receiver), and the share it is of what the provider gives (`share`)
and of what the receiver takes (`origin`), worked out from the values whatever the exchange
states. `GET /api/builds/{id}/exchanges` gives them; nis-gui shows them under the results.

## Sums: parts with a weight, kinds of a carrier; exchanges that change carrier

An interface of a whole is the sum of that of its parts (rule `part_sum`). A processor is a
part of the one it is written in; `part Farm of Region weight 0.5` makes it a part of another
too, adding there half of what it has. A part adds its interface of the same name; without
one, its interfaces of that carrier or of a kind of it, with the same role and direction,
provided the whole has only one interface they could go to. A part of itself, through others
or not, is an error.

`carrier Vegetables in Food` makes vegetables a kind of food. In one processor, an interface
of a carrier is the sum of the interfaces of the nearest kinds of that carrier, same role and
direction (rule `carrier_sum`). Both sums are made of what is known when "missing" is zero.

An exchange may change carrier: `exchange Farm.vegetables -> Diet.energy share 0.5 by mj_per_kg`
says what arrives for each unit that leaves, in the units of the two interfaces. Every form of
exchange works across it, also backwards (`origin`, `amount`: what leaves is what arrives,
divided). `back Farm.delivered` names an interface of the provider's processor that accounts
what its exchanges delivered, in the terms of who received it (rule `back`): the "pay back" of
the old Relationships command, its BackInterface with ChangeOfTypeScale. The rules in their
default order: `local, scale, part_sum, carrier_sum, back, exchange`. See
`examples/food_energy.nxm`.

## What it is for: needs against limits, and what is moved outside

The evaluation is of sustainability. A system has a demand; its processors say what that demand
needs in flows and funds, all the way down; what is needed is set against what there is. A need
that is bought is not gone: it sits in the processors of somebody else. `examples/diet_land.nxm`
is the smallest case: a diet, the land of the food grown at home and of the food bought.

Nature is where the account ends: it gives what is asked of it and takes what it is given,
without saying what it needs or does with it. Whether it is a source, a sink or both is not
said: it is in the interfaces it has, what it gives (funds, outputs) and what it takes (inputs).
Accounts are kept by scope, as in the old NIS: a system has an internal scope (what the old one
called local, with its environment) and an external scope (what is `boundary` or of `scope
external`, with its own environment). Every scope has one nature, always. Processors that name
no system are of the system of the model:

- The model writes it as `nature processor Name { ... }` (`boundary nature processor` for the
  external scope), with the inputs and outputs the modeller gives it. A second one in the same
  scope is an error. The `environment` scopes of the old NIS are read as this.
- Where the model writes none, the build makes it, called `Nature`, the name of the system and
  `External` for the external scope: `Nature`, `NatureExternal`, `NatureDairy`,
  `NatureDairyExternal`.
- A carrier said to be of the `biosphere` has its interface in nature without being written.
- No exchange is written for it. Each interface of nature is the sum of the interfaces of its
  carrier, in the processors of its scope, that nothing else provides (for what nature gives)
  or takes away (for what it is given). An interface that is one end of a written exchange is
  left as written, and a sum of others is not counted beside them.

The limit of what there is belongs there: `limit land <= land_available` in the nature that
is written.

Three things in the results serve that reading:

- **Internal and external of each value**, as the old solver kept them. What a processor states
  or computes of its own is internal to it. Of a sum of parts, a part of the same scope as the
  whole (same system, both internal or both external) adds what is internal and external to
  it; a part of another scope is external whole. The result table has, for every
  variable written one by one, a row of scope `internal` and one of scope `external` beside
  the `total`; `GET .../results` gives the external part of each value.
- **What is moved outside.** The summary of a solve has `where`: by carrier, role, direction and
  unit, what sits in the internal scope and in the external one (seen from the model, whatever
  the whole) over the processors that are not sums of others, and the
  share outside. What sits at sources and sinks is apart (`at`): what is taken from nature and
  given to it, here and elsewhere. The Results page lists those and the carriers with
  something outside.
- **Limits on funds and flows.** `limit land <= land_available "The arable land"` in a processor,
  or `limit Society.land <= 500 [ha]` outside it (`>=` for the least there must be). A limit is
  soft: it defines nothing and holds nothing back. Everything is solved as if it were not there,
  and then each limit is looked at: a value beyond one is an alarm in the summary of the solve
  (`alarms`, with the value, the limit and their ratio; `limits` counts those stated, checked
  and gone beyond). In an archetype it is a limit of every member: the alarm says how many
  members are beyond it and the furthest of them.
- **Scales for indicators.** A `benchmark` is a scale of ranges, each a category (`[0, 1] within`,
  `(1, 100] beyond`); an `indicator ... benchmarks LandLimit` is judged against it, and the
  category it falls in comes with its value, per scenario and period.

Not there yet: the externalised needs of what the
outside processors themselves buy (only what the model writes is followed), and the members of
a population one by one (a population is inside or outside as a whole).

## Values not known exactly: spread and samples

A number of a model is seldom known exactly. A value may say how far the true one may be from
it (the spread of NUSAP), and what is thought of it (its assessment, kept as text):

    parameter demand      : number = 1000 spread 5 [%]
    parameter land_abroad : number = 0.8 spread uniform 0.3
    herd = 120 [head] at 2020 from FarmTables spread 6 [head] assessment "census, good"

The amount is one standard deviation of a normal (the default), or half the width of a
`uniform` or a `triangular`. With `[%]` it is a share of the value; otherwise it is in the
unit written, or in that of the value. A spread goes after a quantity of a processor or the
value of a parameter; a scenario that sets the parameter keeps its spread.

The solver takes `--samples N` (and `--seed`). The result is still the model as written; then
the model is solved N times more, each with every such value drawn from its spread, and:

- `results/<scenario>.spread.arrow` gives, for every variable written one by one and every
  period: samples, mean, sd, low (5th percentile), median, high (95th);
- each indicator of the summary gains `spread`: the same figures, and the share of the samples
  that fell in each category of its benchmarks;
- each alarm gains `chance`, the share of the samples beyond the limit; `risks` lists the limits
  the model keeps as written and goes beyond in some samples. A limit kept by a value that is
  poorly known is not a limit kept.

One statement is one draw, in every period, every member of a population and every scenario;
two statements are drawn apart. What must move together is written once, as a parameter. The
same seed gives the same draws, so scenarios are compared under the same luck.

Not built: spreads on fed columns and on the weights of exchanges written as numbers (use a
parameter), ranges for the members of populations, pedigree.

## Variations: many cases of one model

A scenario is one named set of values for the parameters. A variation is many: target
productions, inputs, yields, each combination a case.

    variation DietAndShare "What is eaten, and the share grown at home" {
        demand from 600 to 1400 step 200
        own_share in 0.1, 0.25, 0.4, 0.6, 1
    }
    variation Plans from PlansTable key "plan" { demand = column "eaten"  own_share = column "grown" }

The first form makes every combination of the values written (25 cases here); the second,
one case per row of a table or a query, named by its key column; a cell left empty leaves
the parameter as declared. A case changes parameters only, so a thousand cases are one build
(table `cases` of the store). A case keeps the spread its parameters were written with.

`python -m nexus_core.solve BUILD --variation NAME` solves every case on top of each
scenario asked and writes `results/<scenario>@<variation>.json` (per case: parameters,
indicators with their categories, limits gone beyond) and `results/<scenario>@<variation>.arrow`
(case, period, variable, value, for the variables written one by one). The Variations page
shows the cases against the limits; with two parameters, as a grid.

Not built: cases that change which data a query asks for (that is by scenario only), cases
whose structure differs, samples within a case.

## Workbooks of the old NIS

    python -m nexus_core convert WORKBOOK.xlsx -o MODEL.nxm
    python -m nexus_core coverage DIRECTORY OUT_DIRECTORY

A workbook of version 2 commands becomes the text of a model. The workbook is run as the old
NIS ran it, command after command, and what comes out is written in full: a processor cloned
by ProcessorScalings is a processor of its own, a whole has an interface for each of its
parts', a processor with kinds of a carrier has one of the carrier. Workbooks with commands of
version 1 are not read. Not converted yet: DatasetQry of outside datasets, ImportCommands,
BehaveAs, LCIAMethods. `workbook.against(csv, build)` sets the `flow_graph_solution.csv` of the
old NIS against the results of the converted model, value by value.

What the analysis commands said is in the model, and the solver gives what they ask:

    solving { observers obs1, obs2  missing zero  aggregation upper }   # for all the model
    scenario S { p = 2  solving { observers obs2, obs1 } }               # what S does otherwise
    indicator yield local = Food_out / land        # one value for each processor that has both
    matrix use "End use" of Region.* scope internal { food, land, yield }

A run may still say otherwise (`--observers`, `--missing` ...). Local indicators go to
`results/<scenario>.local.arrow`, matrices to `results/<scenario>.matrices.json`.

An exchange is a relation between its two ends: when nothing else gives its provider, the
provider is what its receiver gets, back across the exchange (rule `reverse`, the last).
`part A.B of A weight w` says what a processor written inside its whole adds to it. With
`as Other` (`part Spain.Canarias of Macaronesia weight 0.3 as Island`) a processor of several
functions counts in that whole as the other one does: only the interfaces the other has are
added up, and it may count differently in each whole it is a part of. The other is best an
`archetype processor`, which is in no system and only says what counts: `archetype processor
Island { flow in dam : Dam }`, to which both Canarias and Baleares may refer. Several `scale`
statements into one interface add up there.

## Indicators over many processors, and whose judgement a benchmark is

An indicator of the whole model may put an interface together over many processors:

    indicator land_inside = total("land", "Region.*") [ha]
    indicator mean_yield  = total("Food_out", "Region.*") / total("land", "Region.*")

`total`, `average`, `least`, `greatest` and `count` take the name of an interface (or of a
carrier with `_in` or `_out`) and a selector of processors; without the selector, every
processor that has it. The processors are those written one by one: the members of a
population are not among them. A selector with `..` takes wholes and their parts alike, and
then a `total` counts twice what the wholes add up.

A benchmark says whose judgement it is, and a range the colour of its category:

    benchmark Pressure feasibility stakeholders "Farmers", "Water board" {
        [0, 2.5] [t/ha] Light "Light use" color green
        (2.5, inf) [t/ha] Heavy color red
    }

Both go with every judged value to the results (`color`, `stakeholders`).

## Selections: a part of the model, by name

A selection names a part of the model: the processors some paths take, and of them those of
which a condition holds. It may be seen as one carrier only.

    selection Fields "Where there is land" of Region..* where holds("Land") and level == "n-1"
    selection Thirsty of ..* where takes("Water") and within("Region") carrier Water

The condition is read once for each processor. It may use what is stated of it (`level`,
`system`, `scope`, `kind`, `group`, `name`, `path`, `depth`), its attributes (`attr("soil")`),
and what it has: `has("interface")`, `takes("Carrier")`, `gives("Carrier")`, `holds("Carrier")`
(a kind of the carrier counts), `within("Region")`, `startswith`, `contains`; joined by `and`,
`or`, `not` and compared with `==`, `!=`, `<`, `>`. This is what the expressions of the old NIS
were used for in indicators, said as a statement of its own, so that the same part can be used
in several places.

A selection may be of interfaces or of exchanges instead of processors:

    selection Thirst interfaces of Region..* where direction == "in" and of("Water")
    selection Trade exchanges of Region..* where crossing and of("Food")

Of interfaces, the condition is read once for each interface of the processors named: its
`interface` (name), `carrier`, `role`, `direction`, `unit`, `of("Carrier")` (a kind counts), and
all that is said of its processor. Of exchanges, once for each exchange that touches them:
`carrier`, `provider`, `receiver`, `kind`, whether it is `inside` (both ends among them),
`crossing`, `entering` or `leaving`, `of("Carrier")`, `leaves("Region")`, `enters("Region")`.
`total(Thirst)` adds up the interfaces of a selection of interfaces.

An indicator puts an interface together over a selection by its name:

    indicator land_fields = total("land", Fields) [ha]

A selection has an inside and an edge, so it is itself a black box: `selections.resolve` gives
its processors, what goes between them, what crosses its edge, and the part as one processor.
Selections made by result (what is not determined, what is in conflict), by text or by hand
are kept with the case study instead, in `selections.json`.

## Engines: asking about a part, and what is done with the answer

NIS does not repeat what mature methods do. A part of the model is handed to an engine, and
the analyst decides what to do with the answer. Each engine states six things before it is
asked: what it accepts, how NIS is mapped to it, what it gives, how sure the answer is, how it
runs, and what it needs (`GET /api/engines`).

The engine is chosen first. `GET /api/builds/{id}/engines/{engine}` says, processor by
processor, what it accepts and why not where not; a diagram then shows the rest faint and lets
only the accepted be picked. `POST` to the same address with a selection asks. Nothing is
changed by asking: the answer comes back with its provenance (engine and version, when, of
which part, on which build, with which options, what was left out).

| Engine | Kind | Accepts | Gives |
|---|---|---|---|
| `box` | native | any part | the part as one processor, a surrogate |
| `loops` | native | two or more processors without parts that both take and give | the loops, each as a named selection |
| `brightway` | outside | one processor without parts | the activities that match it by words, and what the one chosen takes |

An answer is taken into the model literally (its text goes to the end of the model under a
comment that says where it came from) or kept by reference (a file in `contributions/` of the
case study). Brightway runs in its own environment as a separate process
(`NIS_BRIGHTWAY_PYTHON`, `NIS_BRIGHTWAY_DIR`); it is there to try what an outside engine asks
of the mechanism, not as the engine NIS depends on.

## Questions, and the whole model as a problem other tools read

Engines are reached through questions (`GET /api/questions`). A question is said in plain
words, has a scope and a shape of answer; several engines may answer one question, and their
answers can then be set side by side. Questions no engine answers yet are listed too.

| Scope | What is worked on |
|---|---|
| `part` | a part of the model, cut out |
| `focus` | the whole model; a selection says what the answer is read of |
| `whole` | the whole model |

Methods that look for the states a model can be in need the model said as everything that
holds at once. `nexus_core/problem.py` says it so, for a whole model in one scenario and
period: a variable per interface, a relation per definition (`target = const + sum of coef *
variable`), the limits as bounds, each with the line of the model it comes from.

    python -m nexus_core problem MODEL.nxm --scenario base --json view.json --lp view.lp --check

`GET /api/builds/{id}/problem` gives the same (`format=lp` for the LP file, which HiGHS, CBC,
glpsol and others read). The LP file has no objective: what is asked is whether a state exists.

In the reference solver, several definitions of one variable are alternatives ranked by a
policy. In the view they are all relations meant to hold; where two disagree there is no state,
which is a finding. Relations marked `implied` repeat another backwards and are left out of the
LP file.

The view is of the model as compiled, not as specified. One processor tied to a table is what
the model says; the members the table makes of it are what is solved, and they are written out
here one by one (`dairy_region`: 13 variables specified, 1 013 compiled). What a table feeds a
member is an observed relation, traced to the `feed` line. Above 500 000 variables the members
are counted and left out, and the view says so.

`--check` sets the reference solution against the view. Over the 44 models of the workspace
that solve: 23 542 relations hold and 1 310 are ones the solver dismissed as conflicts. None is
unexplained. (The check first found a whole made of the parts known before one of its parts,
itself to come from its own parts, had been worked out; the solver now makes such sums from the
bottom up.)

## Who accepts which way; local indicators and matrices

Stakeholders frame indicators with traffic lights: a benchmark belongs to its stakeholders, and
its colour for a value is their word on it. `saved.accepted` (part of what the comparison of runs
gives) says, for each stakeholder and each way compared, whether they accept it (green), tolerate
it (amber) or reject it (red, or a claim of theirs that does not hold), and whether a way is
acceptable to all. Nothing is weighed or added up. When no way is acceptable to all, it says who
stands in the way of whom. Every judgement is kept with a run as the dataset "judgements".

A local indicator is worked out in every processor that has what it reads: its interfaces,
other local indicators of the same processor, and what is said of it with `@key = value` when
that is a number. A matrix has a row for each processor and a column for each thing named of
it: a local indicator, something said of the processor (a number or words), or an interface.

    indicator yield local = food / land [t/ha]
    indicator yield_gap local = 5 - yield
    matrix Farms of Region.* { yield, yield_gap, soil, land }

## Tables side by side, shapes, and a change of scale said once

A query may put other tables beside its own, by a column that says which rows are of the same
thing: `query Farms from Census left join Survey on farm = farm_code`. With nothing said only
what is in both is kept; `left`, `right` and `full` keep the rows of one, the other or both. A
column both tables have comes from the other under its name and that of its table
(`herd_Survey`). A population made from such a query has a processor for each row that is left.

A GeoJSON file or a GeoPackage (`{ @layer = "name" }` for one of its layers) is a table like any
other, with the shape of each row in the column `geometry`: it can be joined, and a population
can be made from it. `geolayer WaterMap from Shapes key "island" { water }` asks for the results
on those shapes; a saved run then has `WaterMap.geojson`, a shape for each processor (or member
of a population) the key names, per scenario and period, with its values.

A `reprojector` from a carrier to another with a factor is a change of scale said once:
`reprojector SoyProtein intrinsic { from Soy [t] to Protein [kg] factor 360 }`. An exchange
between interfaces of the two carriers (or of kinds of them) that says no `by` takes it. With
`provider` or `receiver` it holds only between those processors, and wins over one said for all.

## Several models in a case study, compared by what they share

A case study may hold several models: every text of it that no other text imports is one.
They are different ways to the same end, and may differ in their processors, not only in their
numbers. What lets them be compared is a text they all import, with:

    measure energy_used [MJ] "Energy it takes in a year"          # a number with an agreed name
    indicator energy_per_m3 = energy_used / water_delivered [MJ/m3] benchmarks Effort
    claim RightToWater "Everyone has 100 litres a day" by Residents : per_person >= 36.5 [m3]

and in each model how that model gets each measure from its own processors:

    measure energy_used = total("Energy_in")

A measure a model does not give is told in a warning, and what reads it has no value. A `claim`
is said of a measure or an indicator; every run tells whether it holds, does not hold, or
cannot be told. Runs are kept per model (`POST /api/cases/{case}/runs` with `model`), and
`GET /api/cases/{case}/compare` sets them side by side: a column for each run and scenario, a
row for each claim, measure and indicator, with the category and colour of its benchmark.

## Case studies and results that are kept

A case study is a folder of the workspace with a `case.json`: one model (a main text and what it
imports), its tables and its diagrams. Results are kept with it, run by run, in
`results/<run>/`: a `run.json` and one file per dataset (`values`, `exchanges`, `indicators`,
`local indicators`, `matrix <name>`, and `comparison` against a run of the old NIS when there is
one). A run stays as it was saved whatever happens to the text afterwards. The service lists,
makes and reads them under `/api/cases/{case}/runs`.

    python -m nexus_core cases WORKBOOKS_DIRECTORY WORKSPACE [OLD_RUNS_DIRECTORY]

makes a case study of every workbook that converts, keeps what the old NIS gave for it (a
folder per workbook with its `flow_graph_solution.csv`) as the run `old NIS`, solves the
converted model and keeps that as the run `nexus_core`.

## Periods

    herd = 100 at 2020 from Census
    herd = 120 at 2021..2022 from Census
    exchange Farm.milk -> Shop.milk share 0.1 at 2022
    feed Farms from Survey key "farm" at 2021 { herd = column "herd" }

A quantity, an observation, a feed or an exchange may say `at` a year, a month (`2020-03`) or a
range of either. The periods of a model are the years, or the months, that its statements
name; they cannot be mixed. What says no period, or `at Year` or `at Month`, holds in every
period (`examples/dairy_years.nxm`).

* The builder writes one definition per period a statement names (`period` in `definitions`,
  `feeds` and `exchanges`; empty for every period) and lists the periods in `meta.json`.
* The solver solves each period as a problem of its own, with what holds always and what
  holds in it, and writes the rows of all periods in one result table. Indicators are given
  per period.
* Two feeds may give the same interface in the same period when they come from different
  sources: they are two observations, and the solver takes one and keeps the other as
  dismissed. The same source twice is an error.
* A model that names no period has one, unnamed.

Not there yet: a value carried from one period to the next (stocks), and parameters by period.

## Imports and libraries

    import "libraries/dairy.nxm"

The statements of an imported file join the model under their own names, as if written in it;
so a library is a file like any other, usually of carriers, archetypes and parameters
(`examples/libraries/dairy.nxm`, used by `examples/dairy_with_library.nxm`).

* The file is looked for beside the file that imports it, then in the folders of the
  environment variable `NIS_LIBRARIES` (separated like `PATH`).
* An imported file may import others. A file reached twice is read once; a circle is an error.
* A name declared in two files is an error: nothing is silently replaced.
* A table named by a library is found from the folder of the library.
* The content of every imported file is part of the hash of the build, and `meta.json` lists
  them in `imports`.
* Rows of the store that carry a `line` also carry a `file`: empty for the model itself, else
  the imported file, relative to the model. Issues carry it too.

## Tables and queries

A `source` of kind `table` names a local file, read by its extension: `.csv`, `.tsv`, `.txt`,
`.parquet`, `.xlsx`, `.xlsm` (`tables.py`). A workbook gives its first sheet, or the one named:

    source Farms table "tables/farms.xlsx" { @sheet = "2020" }

Reading a workbook needs the package `openpyxl`; the build says so when it is missing.

A `query` is a request for data written once and used by name: the rows of a source that pass
a filter, and the columns wanted, maybe under other names. It can be asked of another query,
and a `population` or a `feed` takes a query wherever it takes a source.

    query Large from FarmData where herd >= 200 and kind == "dairy"
          columns farm, herd, "land ha" as land

* In the filter a name is a column (one with blanks cannot be named there yet), or else a
  parameter. Comparisons, arithmetic, `and`, `or`, `not`, and the functions
  `oneof(column, value, ...)`, `startswith`, `contains`, `lower`, `upper`, `length`, `abs`, `round`.
* A filter that reads a parameter gives other rows in other scenarios. The build answers such a
  query once per scenario (`query_<id>@<scenario>.arrow`) and a feed from it gives one table of
  fed values per scenario (`fed_<population>@<scenario>.arrow`), which the solver takes for that
  scenario. A population cannot take its members from such a query yet: the variables of a
  build are the same in all its scenarios.
* Every query is answered at build time by DuckDB, used or not, and what it gave is kept in the
  store (`queries.arrow`, `query_<id>.arrow`). The service lists queries beside the sources and
  shows their rows.
* The files read are part of the hash of the build, so a build is pinned to the data it saw.

`aggregate count(farm) as farms, mean(herd) columns size` makes one row of those alike in the
columns kept, with a column's `sum`, `count` (rows), `available` (rows with a value), `mean`,
`min` or `max`; it is not used with `classify` or `sum` in the same query.
`order herd desc, farm` at the end puts the rows in order. The service says what a query would
give before it is written (`POST /api/preview`), and the Datasets page of the GUI makes one
step by step: choose a table, tick codes and ranges, add up, order, look, name.

## Hierarchical code lists, and adding a cube up along them

A `taxonomy` is a hierarchical code list: a code holds those written inside it, with a label
and, when a code is not all of the one above (or is in another unit), a `weight`.

    taxonomy Regions {
        ES "Spain" { ES7 "Canarias" { ES705 ES709 }  ES1 }
        PT
    }
    reclassify ToBlocks from Regions to Blocks { ES -> Iberia   PT -> Iberia weight 0.5 }

`taxonomy Regions from Codes { }` reads the list from a table with the columns `code` and, when
it has them, `label`, `parent` and `weight`; a `reclassify ... source Table` reads `origin`,
`destination` and `weight`. A source that is not a table only says where a list comes from. Both
go to the store (`codes`, `code_maps`) and to `GET /api/builds/{id}/classifications`.

A query adds a cube up along them:

    query ByCountry from Milk classify geo by Regions level 1 sum value columns geo, time, value
    query Blocks from ByCountry classify geo by ToBlocks sum value

First the filter, then each classified column takes the codes of the level asked (1 is the top)
or those the mapping gives, the columns named by `sum` are added up times the weights, and the
rows go together by the other columns kept. Rows whose code is not classified, or is above the
level asked, are left out and counted in a warning.

In a hierarchy a row is counted once. Statistics come with totals and their parts in the same
table: where the table has, for the same other columns, a row for ES7 and rows for ES705 and
ES709, the one nearest the level asked (ES7) is taken, since it is the total already, and the
parts under it are not added again; where the total is missing, the parts are added. The old
NIS summed every row that mapped, which counted such tables twice. A reclassification is a
plain weighted mapping, many to many, and adds every row it maps.

The lists of the providers keep the code each code is under, where the provider says it (SDMX
`Parent`, the hierarchies of INE), and the External datasets page shows them indented.

## Sources outside the machine

    source Milk dataset "eurostat:apro_mk_farm" { @geo = "ES,PT"  @time = "2020,2021" }

The location names a provider and what is wanted from it; the attributes narrow it down on the
side of the provider (`providers.py`). For Eurostat they are the dimensions of the table with
the codes wanted, and the answer is a long table: one column per dimension, then `value` and
`flag`. A `query` then takes the rows and columns the model needs
(`examples/eurostat_milk.nxm`).

A build never asks a provider. Data is fetched when the user says so:

    python -m nexus_core fetch MODEL.nxm [--refresh] [--source NAME ...]

or `POST /api/fetch {path, text, refresh, sources}`, behind the "Fetch data" and "Refresh"
buttons of nis-gui. What the provider answers is kept as a snapshot, a Parquet file in
`<cache>/data` named by the hash of its content, and `<model>.lock.json` beside the model says
which snapshot answers each source, for which request, and when (`gather.py`). The build reads
lock and snapshot, so the same lock gives the same build with or without a network.

* A source that was never fetched, or that now asks something else, is an error of the build
  that says to fetch; the result of a failed build lists such sources in `unfetched`.
* `--refresh` asks again. If the data is the same, the snapshot and the build are the same.
* The lock belongs with the model (commit it); the snapshots stay in the cache of the machine.
  On another machine the lock says what is missing and a fetch brings it, which may differ if
  the provider has changed its data since.
* One provider so far: `eurostat`. A provider is a function from (code, filters) to a table.

## Datasets of a provider, and mapping them onto the model

Providers: `eurostat`, `comext`, `faostat`, `oecd`, `fadn`, `ine`, `istac`, `europa`, and, read by
one reader of SDMX, `ilostat` (labour), `imf` (trade in goods by partner under `IMF.STA,IMTS`,
among others) and `undata` (energy balances, environmental accounts). `comtrade` is UN Comtrade,
world trade in goods by product and partner, in US dollars and kilograms; it is asked through
the door that needs no key, one period at a time and 500 rows to a question.

    source Jobs dataset "ilostat:DF_EMP_TEMP_SEX_AGE_NB" { @REF_AREA = "ESP" @SEX = "SEX_T" @startPeriod = "2021" }
    source Milk dataset "comtrade:C/A/HS" { @reporterCode = "724" @cmdCode = "0401" @time = "2022" }

Before a model asks for anything, the user browses (`catalogue.py`, page "External datasets"
of nis-gui):

    GET /api/providers
    GET /api/providers/eurostat/datasets?search=milk farm     its datasets, by words
    GET /api/providers/eurostat/datasets/apro_mk_farm         dimensions, each with its codes

Whatever the provider, a source gets one kind of table, a cube laid flat as the old NIS had it
(there a dataframe per dataset, with its dimensions, measures and attributes):

| Columns | What they hold |
|---|---|
| dimensions | one column each, codes as text |
| `time` | the dimension of time, always under this name: `2021`, `2021-Q4`, `2021-12` |
| measures | numbers; `value` where the provider has one measure |
| attributes | `flag` (status of the observation), `unit`, `<dimension>_label` (name of a code) and what else the provider says |

The role of each column is in its metadata in the snapshot (`providers.cube`, `providers.roles`);
a table that says nothing (a file made by hand, a local CSV) has its roles guessed: numbers are
measures, text is a dimension, a column called year, time or the like is the time.
`GET /api/builds/{id}/mapping` gives the roles of the columns of every table, and the Mapping page
offers dimensions to name processors and measures to feed interfaces. Every provider is narrowed
the same way: an attribute named as a dimension with the codes wanted, `time` with the periods,
or `startPeriod` and `endPeriod`.

The providers are those the old NIS registered, each asked where it answers today:

| Provider | A source names | How it is asked |
|---|---|---|
| `eurostat` | `"eurostat:apro_mk_farm"` | Its JSON interface; attributes are dimensions (`geo`, `time`, ...) |
| `comext` | `"comext:DS-059358"` | Eurostat's trade and sold production, the same interface at another address; a request not narrowed down enough is refused by the provider |
| `oecd` | `"oecd:OECD.TAD.ARP,DSD_AGRI_ENV@DF_AGLAND"` | SDMX: who keeps the dataflow, a comma, its name. `UNIT_MULT` is the power of ten of the values |
| `faostat` | `"faostat:RL"` | Each dataset is one file, downloaded whole the first time into `<cache>/catalogue/faostat` and read from there; its dimensions are its columns of codes (`area`, `item`, `element`) |
| `fadn` | `"fadn:year_country.csv"` | The Commission serves FADN no longer as files, only through a page; tables exported from it by hand go into the folder `NIS_FADN` (default `<cache>/fadn`) and are listed and filtered by their columns |

| `ine` | `"ine:50902"` | The tables of INE (Spain), by number. Its dimensions are its groups, whose codes are the identifiers INE gives the values (`grupos_ecoicop = "304092"`); `time` takes years |
| `istac` | `"istac:C00002A_000001"` | The datasets of ISTAC (Canary Islands) |
| `europa` | `"europa:es-mapa-recan-redcontable"` with `@file = "..."` | data.europa.eu, a catalogue of catalogues: European institutions and agencies and the national portals, the ministries of Spain under datos.gob.es. A dataset there is a set of files; one CSV, XLSX or Parquet file is picked, downloaded (never from an address that is not of the web, at most `NIS_FILE_LIMIT` bytes, 500 MB) and read as a table. Other attributes keep the rows with those values in a column |

What the old code had and never registered (UN Comtrade, SSP, WIOD, GISCO) is not here.

`europa` is not listed and kept as the others are: it is searched at the portal, narrowed with
`facets={"catalog": [...], "publisher": [...], "categories": [...], "country": [...]}`, and the
answer says which of those there are for what was looked for. What comes from it is a file as
its publisher made it: numbers written as text, or a sheet laid out for reading, are for a
`query` of the model, or for the publisher, to mend. Search of the kept lists ignores accents.

The list of datasets (Eurostat: its table of contents) and the structure of each dataset
looked at are kept in `<cache>/catalogue` and asked again only with `refresh=true`. Picking
codes gives a `source` statement, written into the text by the edit operation `add_source`;
its data is then fetched and pinned as above.

Mapping (page "Mapping") is to data what channels of a device are to the attributes of its
twin: a table is the device, a row is one processor, a column gives one interface.
`GET /api/builds/{id}/mapping` says what there is to map (tables with their columns,
populations with the interfaces of their members, archetypes, feeds already written) and the
operations `add_query`, `add_population` and `add_feed` write the mapping into the text. The
text stays the model: nothing is kept anywhere else.

## Edits made in a diagram

The text is the model, also when the user works in the diagram editor of nis-gui. `edit.py`
takes the current text and a list of operations (add a processor, a carrier, an interface or an
exchange; rename a processor or an interface; set the weight of an exchange; delete) and gives
back the new text, changed only where needed: comments and hand-made layout stay. A rename
follows every reference, also inside expressions and in `Name::interface` forms; a deletion
takes the exchanges, quantities and feeds that would be left without an end. The service offers
it as `POST /api/edit {text, operations, path}`; nothing is saved by it. What is not an operation
yet: moving a processor into another one, and editing descriptions and quantities.

An edit changes only the text it is given. What an imported file declares can be used (an
exchange to an imported processor, a population of an imported archetype) but not changed: the
operation is refused, naming the file. `path` is the file of the text, needed to find its
imports.

The look of a diagram is not in the model. The editor keeps it in `<model>.diagram.json`:

    {"format": "nis-diagram", "version": 3, "model": "dairy_region.nxm",
     "view": {"scale": 1},
     "nodes": {"Region": {"x": 20, "y": 20, "w": 680, "h": 294, "fill": "#cfe8d2"}}}

A node is named by the path of its processor, placed relative to the processor it is part of.
The file names processors and does not describe them: names, interfaces and exchanges come from
the model. nis-gui reads and writes it with one pair of functions (`diagram-file.ts`) that
mirror each other, and writes it when the user saves.
