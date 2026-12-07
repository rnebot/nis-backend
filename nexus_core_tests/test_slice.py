"""The thin slice end to end: text, store, data, solving, service."""
import csv
import shutil
from pathlib import Path

import numpy as np
import pytest

from nexus_core import expressions as ex, store
from nexus_core.build import build
from nexus_core.language import metamodel, parse
from nexus_core.solve import Policy, solve
from textx.exceptions import TextXError

EXAMPLES = Path(__file__).parent.parent / "nexus_core" / "examples"


@pytest.fixture(autouse=True)
def local_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path / "workspace"))


def model(tmp_path, text, tables=None):
    for name, rows in (tables or {}).items():
        with open(tmp_path / name, "w", newline="") as f:
            csv.writer(f).writerows(rows)
    path = tmp_path / "m.nxm"
    path.write_text(text)
    return path


def solved(path, scenario="base", **policy):
    """Build and solve; returns (summary, values by 'Processor.interface', status the same way)."""
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    chunk = policy.pop("chunk", 4_000_000)
    summary = solve(directory, scenario, Policy(**policy), chunk)
    table = store.read_table(directory / "results", scenario)
    names = {}
    processors = {p["id"]: p["path"] for p in store.rows(store.read_table(directory, "processors"))}
    for i in store.rows(store.read_table(directory, "interfaces")):
        if i["var"] >= 0:
            names[f"{processors[i['processor_id']]}.{i['name']}"] = i["var"]
    value, status = store.column(table, "value"), store.column(table, "status")
    return summary, {n: value[v] for n, v in names.items()}, {n: status[v] for n, v in names.items()}


# -- language -----------------------------------------------------------------

MUST_FAIL = {
    "flow without a direction": "carrier Milk [L]  processor P { flow milk : Milk [L] }",
    "exchange to an interface that does not exist": """
        carrier Milk [L]
        processor A { flow out milk : Milk [L] }
        processor B { flow in milk : Milk [L] }
        exchange A.milk -> B.cheese""",
    "interface of an undeclared carrier": "processor A { flow out milk : Milk [L] }",
}


@pytest.mark.parametrize("label", MUST_FAIL)
def test_grammar_rejects(label):
    with pytest.raises(TextXError):
        metamodel().model_from_str(MUST_FAIL[label])


def test_names_that_begin_like_keywords_parse():
    metamodel().model_from_str("""
        carrier Money [EUR]
        processor Bank {
            fund funding : Money [EUR]
            flow in feed : Money [EUR]
            stock stockpile : Money [EUR]
            funding = 10
            feed = funding * 2
        }""")


def test_original_example_parses_and_builds():
    result = build(EXAMPLES / "dairy_farm.nxm")
    assert result["build_id"]
    assert not [i for i in result["issues"] if i["severity"] != "info"]


def test_syntax_error_has_a_position(tmp_path):
    _, issues = parse(model(tmp_path, "carrier Milk [L]\nprocessor P {\n  flow milk : Milk\n}"))
    assert issues[0].severity == "error" and issues[0].line == 3


def test_unknown_name_in_an_expression_is_an_error(tmp_path):
    result = build(model(tmp_path, """
        carrier Cow [head]
        processor P { fund herd : Cow  herd = 2 * missing }"""))
    assert result["build_id"] is None
    assert "missing" in result["issues"][0]["message"] and result["issues"][0]["line"] == 3


@pytest.mark.parametrize("text, expected", [
    ("1 + 2 * 3", 7), ("-(2 ** 3) / 4", -2), ("? 3 > 1 -> 10, 0 ?", 10),
    ("? a > 1 -> 10, a > 0 -> 5, 0 ?", 5), ("min(a, 4) + max(2, 3)", 4),
    ("NOT (a == 1) or a <> 1", False), ("7 % 4", 3),
])
def test_expressions(text, expected):
    parsed = metamodel().model_from_str(f"parameter a = 1 parameter p = {text}")
    tree = ex.resolve(ex.convert(parsed.statements[1].value), lambda n: ["param", n])
    assert ex.evaluate(tree, lambda k, v: 1.0) == expected


def test_linear_expression_becomes_coefficients():
    tree = ["bin", "+", ["bin", "*", ["num", 6.5], ["var", 3]], ["bin", "/", ["var", 4], ["param", "y"]]]
    affine = ex.evaluate(tree, lambda k, v: 2.0 if k == "param" else ex.Affine({v: 1.0}))
    assert affine.terms == {3: 6.5, 4: 0.5} and affine.const == 0
    with pytest.raises(ex.NotAffine):
        ex.evaluate(["bin", "*", ["var", 1], ["var", 2]], lambda k, v: ex.Affine({v: 1.0}))


# -- build and solve ------------------------------------------------------------

def test_dairy_region_matches_the_tables():
    summary, value, status = solved(EXAMPLES / "dairy_region.nxm")
    with open(EXAMPLES / "tables" / "farm_data_2020.csv") as f:
        rows = list(csv.DictReader(f))
    herd = sum(float(r["herd"]) for r in rows)
    milk = sum(float(r["herd"]) * float(r["milk_per_head"]) for r in rows)
    assert summary["status"]["determined"] == summary["variables"] == 13 + 5 * len(rows)      # with the land of nature
    assert value["Region.herd"] == pytest.approx(herd)
    assert value["Region.land"] == pytest.approx(sum(float(r["land_ha"]) for r in rows) + 6.5 * herd * 0.7 / 9)
    assert value["Region.milk"] == pytest.approx(milk)
    assert value["DairyPlant.milk"] == pytest.approx(milk / 1000)          # litres to cubic metres
    assert value["Region.feed"] == pytest.approx(6.5 * herd)
    assert value["SoyImports.feed"] == pytest.approx(0.3 * 6.5 * herd)
    assert value["Region.Fields.manure"] == pytest.approx(0.6 * 12.5 * herd)
    assert value["Digester.biogas"] == pytest.approx(0.4 * 12.5 * herd * 650 / 1000)  # MJ to GJ
    indicators = {i["name"]: i["value"] for i in summary["indicators"]}
    assert indicators["MilkPerCow"] == pytest.approx(milk / herd)


def test_scenarios_change_parameters_without_a_new_build():
    _, base, _ = solved(EXAMPLES / "dairy_region.nxm")
    summary, more_soy, _ = solved(EXAMPLES / "dairy_region.nxm", "MoreSoy")
    assert summary["parameters"]["soy_share"] == 0.5
    assert more_soy["SoyImports.feed"] == pytest.approx(base["SoyImports.feed"] * 0.5 / 0.3)
    assert more_soy["Region.milk"] == base["Region.milk"]


BASE = """
    carrier Cow [head]  carrier Milk [L]
    source Rows table "rows.csv"  source Data table "data.csv"
    archetype processor Unit {
        fund herd : Cow [head]
        flow out milk : Milk [L]
        milk = ? herd > 100 -> 8000, 6000 ? * herd
    }
    processor Whole { fund herd : Cow [head]  flow out milk : Milk [kL]  %s }
    population Units of Unit from Rows key "id" in Whole
    feed Units from Data key "id" { herd = column "herd" }
"""
ROWS = {"rows.csv": [["id"], ["a"], ["b"], ["c"]],
        "data.csv": [["id", "herd"], ["a", 50], ["b", 200], ["zz", 1]]}


def test_conditions_per_member_and_missing_data(tmp_path):
    result = build(model(tmp_path, BASE % "", ROWS))
    messages = [i["message"] for i in result["issues"]]
    assert any("match no member" in m for m in messages) and any("get no data" in m for m in messages)
    summary, value, status = solved(tmp_path / "m.nxm", missing="invalidate")
    # Member c has no herd, so the whole cannot be added up: undetermined, not wrong.
    assert status["Whole.herd"] == 0 and np.isnan(value["Whole.milk"])
    assert summary["status"]["determined"] == 4 and summary["general_definitions"] == 1
    table = store.read_table(store.build_dir(result["build_id"]) / "results", "base")
    assert store.column(table, "value")[2:6].tolist() == [50, 6000 * 50, 200, 8000 * 200]


def test_agreement_and_conflict(tmp_path):
    rows = {"rows.csv": ROWS["rows.csv"][:3], "data.csv": ROWS["data.csv"][:3]}
    _, value, status = solved(model(tmp_path, BASE % "herd = 250  milk = 1", rows))
    assert status["Whole.herd"] == 2                      # stated and added up, agreeing
    assert status["Whole.milk"] == 3                      # stated 1 kL, parts add up to 1900 kL
    summary, _, _ = solved(tmp_path / "m.nxm")
    assert {c["value"] for c in summary["conflicts"]} | {c["kept"] for c in summary["conflicts"]} == {1.0, 1900.0}


def test_instance_sized_by_another_interface(tmp_path):
    _, value, _ = solved(model(tmp_path, """
        carrier Cow [head]  carrier Milk [L]
        parameter growth = 0.25
        archetype processor Unit {
            fund herd : Cow [head]  flow out milk : Milk [L]
            herd = 1  milk = 7000 per herd
        }
        processor Farm { fund herd : Cow [head]  herd = 120 }
        processor Plant { flow in milk : Milk [L] }
        instance Expansion of Unit sized by Farm.herd per herd scale growth
        exchange Expansion::milk -> Plant.milk
        observe Farm.herd = 120"""))
    assert value["Plant.milk"] == pytest.approx(0.25 * 120 * 7000)


def test_same_text_same_build(tmp_path):
    first = build(EXAMPLES / "dairy_region.nxm")
    again = build(EXAMPLES / "dairy_region.nxm")
    assert first["build_id"] == again["build_id"]
    changed = build(EXAMPLES / "dairy_region.nxm",
                    (EXAMPLES / "dairy_region.nxm").read_text().replace("= 0.3", "= 0.4"))
    assert changed["build_id"] != first["build_id"]


# -- service --------------------------------------------------------------------

def test_service_from_text_to_results():
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    client = TestClient(app)
    files = {f["path"]: f["kind"] for f in client.get("/api/files").json()}
    assert files["dairy_region.nxm"] == "model" and files["tables/farms.csv"] == "table"
    text = client.get("/api/files/dairy_region.nxm").json()["text"]
    assert client.get("/api/files/../outside.nxm").status_code in (400, 404)

    broken = client.post("/api/build", json={"path": "dairy_region.nxm", "text": text + "\nexchange"}).json()
    assert broken["build_id"] is None and broken["issues"][0]["line"] > 100

    build_id = client.post("/api/build", json={"path": "dairy_region.nxm"}).json()["build_id"]
    graph = client.get(f"/api/builds/{build_id}/graph").json()
    farms = next(n for n in graph["nodes"] if n["id"] == "Region.Farms")
    assert farms["kind"] == "population" and farms["size"] == 200 and farms["parent"] == "Region"
    assert len(graph["edges"]) == 5

    sources = client.get(f"/api/builds/{build_id}/sources").json()
    assert sources[1]["used_by"] == ["feed Farms.herd", "feed Farms.land", "feed Farms.milk"]
    preview = client.get(f"/api/builds/{build_id}/sources/FarmData/rows?limit=5").json()
    assert preview["total"] == 200 and preview["columns"][1] == "herd" and len(preview["rows"]) == 5

    assert client.get(f"/api/builds/{build_id}/results").status_code == 409
    summaries = client.post(f"/api/builds/{build_id}/solve", json={}).json()
    assert [s["scenario"] for s in summaries] == ["base", "MoreSoy", "BiogasFirst"]

    page = client.get(f"/api/builds/{build_id}/results?search=SoyImports").json()
    assert page["total"] == 1 and page["scenarios"] == ["base", "MoreSoy", "BiogasFirst"]
    values = page["rows"][0]["values"]
    assert values[1] == pytest.approx(values[0] * 0.5 / 0.3) and values[2] == values[0]
    members = client.get(f"/api/builds/{build_id}/results?search=F0002&scenarios=base").json()
    assert members["total"] == 5 and members["rows"][0]["processor"] == "Region.F0002"

    why = client.get(f"/api/builds/{build_id}/explain/{members['rows'][0]['var']}").json()
    assert why["definitions"][0]["kind"] == "feed"


# -- imports ------------------------------------------------------------------

LIBRARY = """
carrier Milk [L]
carrier Cow [head]
parameter yield_per_head = 7000
archetype processor Farm {
    fund herd : Cow [head]
    flow out milk : Milk [L]
    milk = yield_per_head * herd
}
"""

USES_LIBRARY = """
import "lib/dairy.nxm"
processor Plant { flow in milk : Milk [L] }
processor Herds { fund herd : Cow [head]  herd = 10 }
instance Home of Farm sized by Herds.herd per herd
exchange Home::milk -> Plant.milk
"""


def with_library(tmp_path, text=USES_LIBRARY, library=LIBRARY):
    (tmp_path / "lib").mkdir(exist_ok=True)
    (tmp_path / "lib" / "dairy.nxm").write_text(library)
    return model(tmp_path, text)


def test_imported_statements_are_built(tmp_path):
    summary, value, _ = solved(with_library(tmp_path))
    assert summary["status"]["undetermined"] == 0
    assert value["Plant.milk"] == pytest.approx(70000)


def test_library_is_part_of_the_build(tmp_path):
    path = with_library(tmp_path)
    first = build(path)
    assert first["meta"]["imports"] == ["lib/dairy.nxm"]
    assert not [i for i in first["issues"] if i["severity"] != "info"]
    (tmp_path / "lib" / "dairy.nxm").write_text(LIBRARY.replace("7000", "8000"))
    second = build(path)
    assert second["build_id"] and second["build_id"] != first["build_id"]
    processors = store.rows(store.read_table(store.build_dir(second["build_id"]), "processors"))
    assert {p["name"]: p["file"] for p in processors} == {"Farm": "lib/dairy.nxm", "Plant": "", "Herds": "", "Nature": ""}


def test_import_problems_say_where(tmp_path):
    missing = build(model(tmp_path, '\nimport "nowhere.nxm"\nprocessor P {}'))
    assert missing["build_id"] is None
    assert (missing["issues"][0]["line"], "not found" in missing["issues"][0]["message"]) == (2, True)

    broken = build(with_library(tmp_path, library="carrier Milk [L\n"))
    assert (broken["issues"][0]["file"], broken["issues"][0]["line"]) == ("lib/dairy.nxm", 1)

    clash = build(with_library(tmp_path, USES_LIBRARY + "\ncarrier Milk [kg]\n"))
    assert clash["build_id"] is None
    assert any("'Milk' is declared here and in 'lib/dairy.nxm'" in i["message"] for i in clash["issues"])

    (tmp_path / "a.nxm").write_text('import "m.nxm"\nprocessor A {}\n')
    circle = build(model(tmp_path, 'import "a.nxm"\nprocessor P {}\n'))
    assert circle["build_id"] is None and "circle" in circle["issues"][0]["message"]


def test_shared_import_is_read_once(tmp_path):
    with_library(tmp_path)
    (tmp_path / "plants.nxm").write_text('import "lib/dairy.nxm"\nprocessor Plant { flow in milk : Milk [L] }\n')
    path = model(tmp_path, 'import "lib/dairy.nxm"\nimport "plants.nxm"\nprocessor Shop { flow in milk : Milk [L] }\n')
    result = build(path)
    assert result["build_id"], result["issues"]
    assert result["meta"]["imports"] == ["lib/dairy.nxm", "plants.nxm"]
    assert result["meta"]["counts"]["processors"] == 3          # with the nature of the system


def test_library_folder(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    (shared / "lib").mkdir(parents=True)
    (shared / "lib" / "dairy.nxm").write_text(LIBRARY)
    monkeypatch.setenv("NIS_LIBRARIES", str(shared))
    work = tmp_path / "work"
    work.mkdir()
    result = build(model(work, USES_LIBRARY))
    assert result["build_id"], result["issues"]


def test_table_of_a_library_is_found_from_the_library(tmp_path):
    (tmp_path / "lib").mkdir()
    with open(tmp_path / "lib" / "farms.csv", "w", newline="") as f:
        csv.writer(f).writerows([["farm"], ["F1"], ["F2"]])
    path = with_library(tmp_path, 'import "lib/dairy.nxm"\npopulation Farms of Farm from List key "farm"\n',
                        LIBRARY + 'source List table "farms.csv"\n')
    result = build(path)
    assert result["build_id"], result["issues"]
    assert result["meta"]["counts"]["members"] == 2


# -- dataset requests -----------------------------------------------------------

FARMS = [["farm", "herd", "land ha", "kind"], ["F1", 10, 5.5, "dairy"], ["F2", 300, 80, "dairy"],
         ["F3", 250, 60, "beef"], ["F4", 400, 90, "dairy"]]

ASKS = """
carrier Cow [head]
carrier Land [ha]
archetype processor Farm { fund herd : Cow [head]  fund land : Land [ha] }
processor Region { fund herd : Cow [head]  fund land : Land [ha] }
source All table "farms.csv"
query Dairy from All where kind == "dairy"
query Large from Dairy where herd >= 200 columns farm, herd as head, "land ha" as land "Large dairy farms"
population Farms of Farm from Large key "farm" in Region
feed Farms from Large key "farm" { herd = column "head"  land = column "land" }
"""


def test_query_filters_and_renames(tmp_path):
    summary, value, _ = solved(model(tmp_path, ASKS, {"farms.csv": FARMS}))
    assert summary["status"]["undetermined"] == 0
    assert (value["Region.herd"], value["Region.land"]) == (700, 170)


def test_query_is_kept_and_shown_by_the_service(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    path = model(tmp_path, ASKS, {"farms.csv": FARMS})
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path))
    client = TestClient(app)
    build_id = client.post("/api/build", json={"path": path.name}).json()["build_id"]
    listed = {s["name"]: s for s in client.get(f"/api/builds/{build_id}/sources").json()}
    assert listed["All"]["used_by"] == ["query Dairy"]
    assert (listed["Large"]["kind"], listed["Large"]["rows"]) == ("query", 2)
    assert listed["Large"]["location"] == 'from Dairy where herd >= 200 columns farm, herd as head, land ha as land'
    assert listed["Large"]["used_by"] == ["population Farms", "feed Farms.herd", "feed Farms.land"]
    rows = client.get(f"/api/builds/{build_id}/sources/Large/rows").json()
    assert rows == {"columns": ["farm", "head", "land"], "rows": [["F2", 300, 80.0], ["F4", 400, 90.0]], "total": 2}
    assert client.get(f"/api/builds/{build_id}/sources/All/rows?limit=1").json()["total"] == 4


def test_query_problems_are_said(tmp_path):
    def errors(text):
        result = build(model(tmp_path, text, {"farms.csv": FARMS}))
        assert result["build_id"] is None
        return " | ".join(i["message"] for i in result["issues"] if i["severity"] == "error")
    base = 'source All table "farms.csv"\n'
    assert "'cows' is not a column" in errors(base + "query Q from All where cows > 1")
    assert "No column 'cows'" in errors(base + "query Q from All columns cows")
    assert "not a function of filters" in errors(base + "query Q from All where sqrt(herd) > 1")
    assert "asked of itself" in errors(base + "query Q from Q")
    assert "asked of itself" in errors(base + "query Q from R\nquery R from Q")
    assert "names a source or a query already" in errors(base + "query All from All")
    assert "same name" in errors(base + "query Q from All columns herd, kind as herd")


def test_filter_functions(tmp_path):
    text = ('source All table "farms.csv"\n'
            'query Q from All where oneof(kind, "beef", "goat") or (startswith(farm, "F1") and not herd > 50)\n')
    result = build(model(tmp_path, text, {"farms.csv": FARMS}))
    assert result["build_id"], result["issues"]
    kept = store.read_table(store.build_dir(result["build_id"]), "query_0")
    assert kept.column("farm").to_pylist() == ["F1", "F3"]


def test_parquet_and_tab_separated(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    pq.write_table(pa.table({"farm": ["F1", "F2"], "herd": [10, 20]}), tmp_path / "farms.parquet")
    (tmp_path / "land.tsv").write_text("farm\tland\nF1\t5\nF2\t7\n")
    text = """
        carrier Cow [head]  carrier Land [ha]
        archetype processor Farm { fund herd : Cow [head]  fund land : Land [ha] }
        processor Region { fund herd : Cow [head]  fund land : Land [ha] }
        source Herds table "farms.parquet"
        source Lands table "land.tsv"
        population Farms of Farm from Herds key "farm" in Region
        feed Farms from Herds key "farm" { herd = column "herd" }
        feed Farms from Lands key "farm" { land = column "land" }"""
    _, value, _ = solved(model(tmp_path, text))
    assert (value["Region.herd"], value["Region.land"]) == (30, 12)


def test_workbook(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    book.active.title = "notes"
    book.active.append(["nothing here"])
    page = book.create_sheet("2020")
    for row in [["farm", "herd", None, "note"], ["F1", 10, "x", "a"], [None, None, None, None], ["F2", 20.5, "y", 3]]:
        page.append(row)
    book.save(tmp_path / "farms.xlsx")
    text = """
        carrier Cow [head]
        archetype processor Farm { fund herd : Cow [head] }
        processor Region { fund herd : Cow [head] }
        source Herds table "farms.xlsx" { @sheet = "2020" }
        population Farms of Farm from Herds key "farm" in Region
        feed Farms from Herds key "farm" { herd = column "herd" }"""
    _, value, _ = solved(model(tmp_path, text))
    assert value["Region.herd"] == 30.5
    wrong = build(model(tmp_path, text.replace('"2020"', '"1999"')))
    assert "No sheet '1999'; there are: notes, 2020" in wrong["issues"][0]["message"]


def test_unknown_format_is_said(tmp_path):
    (tmp_path / "farms.ods").write_text("x")
    result = build(model(tmp_path, 'source S table "farms.ods"\nquery Q from S'))
    assert "is not a format of table that is read" in result["issues"][0]["message"]


BY_SCENARIO = """
carrier Cow [head]
archetype processor Farm { fund herd : Cow [head] }
processor Region { fund herd : Cow [head] }
parameter least = 100
parameter wanted : string = "dairy"
scenario Strict { least = 350 }
source All table "farms.csv"
query Big from All where herd >= least and kind == wanted
population Farms of Farm from All key "farm" in Region
feed Farms from Big key "farm" { herd = column "herd" }
"""


def test_filter_reads_parameters_of_each_scenario(tmp_path):
    result = build(model(tmp_path, BY_SCENARIO, {"farms.csv": FARMS}))
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    query = store.rows(store.read_table(directory, "queries"))[0]
    assert (query["by_scenario"], query["rows"]) == (True, 2)
    assert store.read_table(directory, "query_0").column("farm").to_pylist() == ["F2", "F4"]
    assert store.read_table(directory, "query_0@Strict").column("farm").to_pylist() == ["F4"]
    herd = lambda name: [None if v != v else v for v in store.column(store.read_table(directory, name), "c0")]
    assert herd("fed_0") == [None, 300, None, 400]
    assert herd("fed_0@Strict") == [None, None, None, 400]
    for scenario, total in (("base", 700), ("Strict", 400)):
        solve(directory, scenario)
        values = [r["value"] for r in store.read_table(directory / "results", scenario).to_pylist()
                  if r["scope"] == "total"]
        assert np.nansum(values[1:]) == total


def test_population_cannot_change_with_the_scenario(tmp_path):
    text = BY_SCENARIO.replace("population Farms of Farm from All", "population Farms of Farm from Big")
    result = build(model(tmp_path, text, {"farms.csv": FARMS}))
    assert result["build_id"] is None
    assert any("members of a population cannot change" in i["message"] for i in result["issues"])


def test_column_wins_over_parameter_of_the_same_name(tmp_path):
    text = 'parameter herd = 1000\nsource All table "farms.csv"\nquery Q from All where herd >= 300\n'
    result = build(model(tmp_path, text, {"farms.csv": FARMS}))
    queries = store.rows(store.read_table(store.build_dir(result["build_id"]), "queries"))
    assert (queries[0]["by_scenario"], queries[0]["rows"]) == (False, 2)


# -- sources outside the machine --------------------------------------------------

JSON_STAT = {
    "id": ["freq", "geo", "time"], "size": [1, 2, 3],
    "dimension": {"freq": {"category": {"index": {"A": 0}}},
                  "geo": {"category": {"index": {"PT": 1, "ES": 0}}},
                  "time": {"category": {"index": ["2019", "2020", "2021"]}}},
    "value": {"0": 10.5, "2": 12, "4": 7}, "status": {"2": "p"}}

OUTSIDE = """
carrier Cow [head]
archetype processor Farm { fund herd : Cow [head] }
processor Region { fund herd : Cow [head] }
source Herds dataset "fake:herds" { @geo = "PT,ES"  @time = 2020 }
population Farms of Farm from Herds key "farm" in Region
feed Farms from Herds key "farm" { herd = column "herd" }
"""


def test_json_stat_becomes_a_long_table():
    from nexus_core.providers import FetchError, long_table
    table = long_table(JSON_STAT)
    assert table.column_names == ["freq", "geo", "time", "value", "flag"]
    assert table.to_pylist() == [
        {"freq": "A", "geo": "ES", "time": "2019", "value": 10.5, "flag": None},
        {"freq": "A", "geo": "ES", "time": "2021", "value": 12.0, "flag": "p"},
        {"freq": "A", "geo": "PT", "time": "2020", "value": 7.0, "flag": None}]
    assert len(long_table({**JSON_STAT, "value": {}})) == 0
    with pytest.raises(FetchError, match="NO_SUCH"):
        long_table({"error": [{"status": 404, "label": "NO_SUCH table"}]})


def test_request_is_the_same_however_written():
    from nexus_core.providers import request
    assert request("eurostat:apro_mk_farm", [("time", "2021, 2020"), ("geo", "PT,ES")]) == \
        request("Eurostat:apro_mk_farm", [("geo", "ES,PT"), ("time", "2020,2021")]) == \
        "eurostat:apro_mk_farm?geo=ES,PT&time=2020,2021"
    assert request("tables/farms.csv", []) == "" and request("unknown:x", []) == ""


@pytest.fixture
def fake_provider(monkeypatch):
    """A provider that answers from memory and counts how often it is asked."""
    import pyarrow as pa
    from nexus_core import providers
    state = {"calls": [], "herds": [10, 20]}

    def fake(code, filters):
        state["calls"].append((code, filters))
        return pa.table({"farm": ["F1", "F2"], "herd": state["herds"]}), f"fake://{code}"
    monkeypatch.setitem(providers.PROVIDERS, "fake", fake)
    return state


def test_build_never_fetches_and_fetch_pins(tmp_path, fake_provider):
    from nexus_core import gather
    path = model(tmp_path, OUTSIDE)
    before = build(path)
    assert before["build_id"] is None and before["unfetched"] == ["Herds"]
    assert "has not been fetched; fetch the data of the model" in before["issues"][0]["message"]
    assert fake_provider["calls"] == []

    report = gather.fetch(path)
    assert [(r["name"], r["status"], r["rows"]) for r in report] == [("Herds", "fetched", 2)]
    assert fake_provider["calls"] == [("herds", {"geo": ["PT", "ES"], "time": ["2020"]})]
    lock = gather.read_lock(path)
    assert lock["Herds"]["request"] == "fake:herds?geo=ES,PT&time=2020"
    assert lock["Herds"]["url"] == "fake://herds"

    _, value, _ = solved(path)
    assert value["Region.herd"] == 30
    first = build(path)
    assert gather.fetch(path)[0]["status"] == "kept" and len(fake_provider["calls"]) == 1

    # The provider now says something else: nothing changes until a refresh is asked for
    fake_provider["herds"] = [10, 25]
    assert build(path)["build_id"] == first["build_id"]
    again = gather.fetch(path, refresh=True)[0]
    assert (again["status"], again["message"]) == ("fetched", "the data has changed")
    second = build(path)
    assert second["build_id"] and second["build_id"] != first["build_id"]
    assert solved(path)[1]["Region.herd"] == 35


def test_changed_request_and_lost_snapshot_ask_for_a_fetch(tmp_path, fake_provider):
    from nexus_core import gather
    path = model(tmp_path, OUTSIDE)
    gather.fetch(path)
    changed = build(path, OUTSIDE.replace("PT,ES", "PT"))
    assert "asks something else than when it was fetched" in changed["issues"][0]["message"]
    gather.snapshot_path(gather.read_lock(path)["Herds"]["snapshot"]).unlink()
    lost = build(path)
    assert "not in the cache of this machine" in lost["issues"][0]["message"] and lost["unfetched"] == ["Herds"]


def test_provider_failure_is_reported_not_raised(tmp_path, monkeypatch):
    from nexus_core import gather, providers

    def down(code, filters):
        raise providers.FetchError("The provider could not be reached: no network")
    monkeypatch.setitem(providers.PROVIDERS, "fake", down)
    path = model(tmp_path, OUTSIDE)
    report = gather.fetch(path)
    assert (report[0]["status"], "no network" in report[0]["message"]) == ("failed", True)
    assert not gather.lock_path(path).exists()


def test_service_fetches_and_previews_a_snapshot(tmp_path, monkeypatch, fake_provider):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    path = model(tmp_path, OUTSIDE)
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path))
    client = TestClient(app)
    assert client.post("/api/build", json={"path": path.name}).json()["unfetched"] == ["Herds"]
    fetched = client.post("/api/fetch", json={"path": path.name}).json()
    assert fetched[0]["status"] == "fetched"
    build_id = client.post("/api/build", json={"path": path.name}).json()["build_id"]
    source = client.get(f"/api/builds/{build_id}/sources").json()[0]
    assert source["request"] == "fake:herds?geo=ES,PT&time=2020" and source["available"]
    assert source["snapshot"] == fetched[0]["snapshot"] and source["fetched"]
    rows = client.get(f"/api/builds/{build_id}/sources/Herds/rows?limit=1&offset=1").json()
    assert rows == {"columns": ["farm", "herd"], "rows": [["F2", 20]], "total": 2}


def test_preview_pages_without_reading_all(tmp_path):
    from nexus_core import tables
    (tmp_path / "big.csv").write_text("n,square\n" + "".join(f"{i},{i * i}\n" for i in range(5000)))
    names, rows, total = tables.page(tmp_path / "big.csv", None, 4000, 2)
    assert (names, rows, total) == (["n", "square"], [[4000, 16000000], [4001, 16008001]], 5000)


# -- result contract --------------------------------------------------------------

CONTRACT = """
carrier Cow [head] technosphere
carrier Land [ha] biosphere
source Census table "census.csv"
processor Region {
    system Dairy
    level n
    fund herd : Cow [head]
    fund land : Land [ha]
    herd = 100 from Census
    land = 2 * herd
    processor Farm {
        level n-1
        fund herd : Cow [head]
        herd = 60
    }
}
boundary processor Abroad { fund herd : Cow [head] }
"""


def test_store_says_where_processors_sit_and_how_values_are_given(tmp_path):
    result = build(model(tmp_path, CONTRACT, {"census.csv": [["x"], [1]]}))
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    sits = {p["path"]: (p["system"], p["side"], p["level"])
            for p in store.rows(store.read_table(directory, "processors"))}
    assert sits == {"Region": ("Dairy", "local", "n"), "Region.Farm": ("Dairy", "local", "n-1"),
                    "Abroad": ("", "external", ""),
                    # Each system has its nature; what is outside and names no system is the external one
                    "NatureDairy": ("Dairy", "local", ""), "NatureExternal": ("", "external", "")}
    carriers = {c["name"]: c["sphere"] for c in store.rows(store.read_table(directory, "carriers"))}
    assert carriers == {"Cow": "technosphere", "Land": "biosphere"}
    given = {d["text"]: (d["origin"], d["rule"], d["observer"])
             for d in store.rows(store.read_table(directory, "definitions"))}
    assert given == {"quantity Region.herd": ("observed", "", "Census"),
                     "quantity Region.land": ("computed", "local", ""),
                     "quantity Region.Farm.herd": ("observed", "", ""),
                     "sum of parts into Region.herd": ("computed", "part_sum", ""),
                     # Land is of the biosphere: nature has it, and gives what the region holds
                     "taken from nature, NatureDairy.land": ("computed", "exchange", "")}


def test_results_keep_the_value_taken_and_the_one_dismissed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    path = model(tmp_path, CONTRACT, {"census.csv": [["x"], [1]]})
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path))
    client = TestClient(app)
    build_id = client.post("/api/build", json={"path": path.name}).json()["build_id"]
    summary = client.post(f"/api/builds/{build_id}/solve", json={}).json()[0]
    assert (summary["status"]["conflict"], summary["dismissed"]) == (1, 1)

    table = store.read_table(store.build_dir(build_id) / "results", "base").to_pylist()
    herd = [r for r in table if r["var"] == 0]
    assert [(r["period"], r["scope"], r["resolution"], r["value"]) for r in herd if r["scope"] == "total"] == \
        [("", "total", "taken", 100.0), ("", "total", "dismissed", 60.0)]
    # ... and where it sits: all of it inside the system
    assert [(r["scope"], r["value"]) for r in herd if r["scope"] != "total"] == [("internal", 100.0), ("external", 0.0)]

    rows = client.get(f"/api/builds/{build_id}/results?search=Region").json()["rows"]
    region = {r["interface"]: r for r in rows if r["processor"] == "Region"}
    assert (region["herd"]["values"], region["herd"]["resolution"]) == ([100.0], ["taken"])
    assert (region["herd"]["origin"], region["herd"]["observer"]) == (["observed"], ["Census"])
    assert (region["land"]["origin"], region["land"]["rule"]) == (["computed"], ["local"])
    assert (region["land"]["system"], region["land"]["level"], region["land"]["sphere"]) == ("Dairy", "n", "biosphere")

    explained = client.get(f"/api/builds/{build_id}/explain/0").json()
    assert explained["dismissed"] == [{"scenario": "base", "period": "", "value": 60.0, "origin": "computed",
                                       "rule": "part_sum", "observer": "",
                                       "text": "sum of parts into Region.herd"}]


# -- periods ------------------------------------------------------------------------

YEARS = """
carrier Cow [head]
carrier Milk [L]
parameter yield_ = 7000
processor Farm {
    fund herd : Cow [head]
    flow out milk : Milk [L]
    herd = 100 at 2020
    herd = 120 at 2021..2022
    milk = yield_ * herd
}
processor Plant { flow in milk : Milk [L] }
processor Shop { flow in milk : Milk [L] }
exchange Farm.milk -> Plant.milk
exchange Farm.milk -> Shop.milk share 0.1 at 2022
indicator PerHead = Plant.milk / Farm.herd
"""


def by_period(directory, scenario="base"):
    """values[period]['Processor.interface'], of the values taken."""
    processors = {p["id"]: p["path"] for p in store.rows(store.read_table(directory, "processors"))}
    names = {i["var"]: f"{processors[i['processor_id']]}.{i['name']}"
             for i in store.rows(store.read_table(directory, "interfaces")) if i["var"] >= 0}
    found = {}
    for row in store.read_table(directory / "results", scenario).to_pylist():
        if row["resolution"] != "dismissed" and row["scope"] == "total":
            found.setdefault(row["period"], {})[names[row["var"]]] = row["value"]
    return found


def test_each_period_is_solved_with_what_holds_in_it(tmp_path):
    result = build(model(tmp_path, YEARS))
    assert result["build_id"], result["issues"]
    assert result["meta"]["periods"] == ["2020", "2021", "2022"]
    directory = store.build_dir(result["build_id"])
    summary = solve(directory)
    values = by_period(directory)
    assert [values[p]["Farm.herd"] for p in ("2020", "2021", "2022")] == [100, 120, 120]
    assert [values[p]["Plant.milk"] for p in ("2020", "2021", "2022")] == [700000, 840000, 840000]
    # The exchange to the shop holds in 2022 only
    assert [values[p]["Shop.milk"] == values[p]["Shop.milk"] for p in ("2020", "2021", "2022")] == [False, False, True]
    assert values["2022"]["Shop.milk"] == 84000
    assert [(i["period"], i["value"]) for i in summary["indicators"]] == \
        [("2020", 7000), ("2021", 7000), ("2022", 7000)]
    assert summary["periods"] == ["2020", "2021", "2022"]


def test_months_ranges_and_bad_labels():
    from nexus_core.build import periods_of
    assert periods_of("2020-11..2021-2") == (["2020-11", "2020-12", "2021-01", "2021-02"], "month")
    assert periods_of("2020-3") == (["2020-03"], "month")
    assert periods_of("Year") == ([""], "") and periods_of("month") == ([""], "")
    for bad in ("2021..2020", "2020-13", "soon"):
        with pytest.raises(ValueError, match="is not a period"):
            periods_of(bad)


def test_years_and_months_do_not_mix(tmp_path):
    text = YEARS.replace("herd = 100 at 2020", "herd = 100 at 2020-01")
    result = build(model(tmp_path, text))
    assert result["build_id"] is None
    assert any("all years or all months" in i["message"] for i in result["issues"])


def test_feeds_by_period_and_two_observers(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    text = """
        carrier Cow [head]
        archetype processor Farm { fund herd : Cow [head] }
        processor Region { fund herd : Cow [head] }
        source List table "list.csv"
        source Census table "census.csv"
        source Survey table "survey.csv"
        population Farms of Farm from List key "farm" in Region
        feed Farms from Census key "farm" at 2020 { herd = column "h20" }
        feed Farms from Census key "farm" at 2021 { herd = column "h21" }
        feed Farms from Survey key "farm" at 2021 { herd = column "herd" }"""
    path = model(tmp_path, text, {"list.csv": [["farm"], ["F1"], ["F2"]],
                                  "census.csv": [["farm", "h20", "h21"], ["F1", 10, 12], ["F2", 20, 22]],
                                  "survey.csv": [["farm", "herd"], ["F1", 12], ["F2", 25]]})
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path))
    client = TestClient(app)
    build_id = client.post("/api/build", json={"path": path.name}).json()["build_id"]
    summary = client.post(f"/api/builds/{build_id}/solve", json={}).json()[0]
    # In 2021 the two sources agree on F1 and disagree on F2: one value is dismissed
    assert (summary["status"]["conflict"], summary["dismissed"]) == (1, 1)
    first = client.get(f"/api/builds/{build_id}/results").json()
    assert (first["periods"], first["period"]) == (["2020", "2021"], "2020")
    region = lambda page: next(r for r in page["rows"] if r["processor"] == "Region")
    assert region(first)["values"] == [30]
    second = client.get(f"/api/builds/{build_id}/results?period=2021").json()
    assert region(second)["values"] == [34]
    f2 = next(r for r in second["rows"] if r["processor"] == "Region.F2")
    assert (f2["values"], f2["resolution"], f2["observer"]) == ([22], ["taken"], ["Census"])
    explained = client.get(f"/api/builds/{build_id}/explain/{f2['var']}").json()
    assert [(d["period"], d["value"], d["observer"]) for d in explained["dismissed"]] == [("2021", 25.0, "Survey")]

    twice = build(path, text + '\nfeed Farms from Census key "farm" at 2020 { herd = column "h21" }')
    assert any("fed twice from the same source for the same period" in i["message"] for i in twice["issues"])


# -- policy of the solver, size, exchanges -------------------------------------------

def test_sum_of_the_parts_known(tmp_path):
    path = model(tmp_path, BASE % "", ROWS)
    summary, value, status = solved(path)
    # Member c has no herd: by default the whole is the sum of the members that have one
    assert (value["Whole.herd"], value["Whole.milk"], summary["partial"]) == (250, 1900, 2)
    table = store.read_table(store.build_dir(build(path)["build_id"]) / "results", "base")
    assert sum(r["partial"] for r in table.to_pylist() if r["scope"] == "total") == 2


TWO_OBSERVERS = """
    carrier Cow [head]
    source Census table "c.csv"  source Survey table "s.csv"
    processor Farm { fund herd : Cow [head]  fund twice : Cow [head]
        herd = 100 from Survey
        twice = 2 * herd }
    observe Farm.herd = 120 [head] from Census
"""


def test_observers_by_priority(tmp_path):
    path = model(tmp_path, TWO_OBSERVERS)
    summary, value, status = solved(path)
    assert (value["Farm.herd"], value["Farm.twice"], status["Farm.herd"]) == (100, 200, 3)   # as written
    summary, value, _ = solved(path, observers=["Census", "Survey"])
    # What follows from the value taken follows from it, not from the one dismissed
    assert (value["Farm.herd"], value["Farm.twice"], summary["dismissed"]) == (120, 240, 1)
    assert summary["policy"]["observers"] == ["Census", "Survey"]
    assert summary["conflicts"][0]["value"] == 100


WHOLE = """
    carrier Cow [head]
    processor Region { fund herd : Cow [head]  fund seen : Cow [head]
        herd = seen * 1
        %s
        processor A { fund herd : Cow [head]  herd = 10 }
        processor B { fund herd : Cow [head]  herd = 20 }
        processor C { fund herd : Cow [head] }
    }
"""


def test_whole_against_its_parts_and_waiting_for_the_better(tmp_path):
    path = model(tmp_path, WHOLE % "seen = 50")
    # The whole is worked out locally (50) and added up (30): the local rule comes first
    _, value, status = solved(path)
    assert (value["Region.herd"], status["Region.herd"]) == (50, 3)
    _, value, _ = solved(path, rules=["part_sum"])
    assert value["Region.herd"] == 30
    _, value, _ = solved(path, aggregation="lower")
    assert value["Region.herd"] == 30
    # The better definition cannot be computed: the variable is let go with the other
    summary, value, status = solved(model(tmp_path, WHOLE % ""))
    assert (value["Region.herd"], status["Region.herd"], summary["released"]) == (30, 1, 0)
    summary, value, status = solved(tmp_path / "m.nxm", missing="invalidate")
    assert status["Region.herd"] == 0


def test_chunks_and_mapped_state_give_the_same(tmp_path, monkeypatch):
    from nexus_core import solve as solver
    n = 1000
    rows = {"rows.csv": [["id"]] + [[f"u{i}"] for i in range(n)],
            "data.csv": [["id", "herd"]] + [[f"u{i}", 50 + i] for i in range(n) if i % 7]}
    path = model(tmp_path, BASE % "herd = 1", rows)
    directory = store.build_dir(build(path)["build_id"])
    whole = solve(directory)
    kept = store.read_table(directory / "results", "base").to_pydict()
    monkeypatch.setattr(solver, "MAP_FROM", 1)
    monkeypatch.setattr(solver, "CHUNK", 64)
    pieces = solve(directory, chunk=64)
    assert pieces["mapped"] and not whole["mapped"] and pieces["status"] == whole["status"]
    table = store.read_table(directory / "results", "base")
    assert table.column("var").num_chunks > 10
    assert str(table.to_pydict()) == str(kept)                 # nan is nan
    assert not [f for f in (directory / "results").iterdir() if f.name.startswith("work")]


SALES = """
    carrier Milk [L]
    processor Farm { flow out milk : Milk [L]  milk = 84000 }
    processor Plant { flow in milk : Milk [L] }
    processor Shop { flow in milk : Milk [kL]  %s }
    exchange Farm.milk -> Plant.milk rest
    exchange Farm.milk -> Shop.milk %s
"""


def test_amount_known_and_share_worked_backwards(tmp_path):
    for inside, edge in (("", "amount 8400 [L]"), ("milk = 8.4", "origin 1")):
        path = model(tmp_path, SALES % (inside, edge))
        summary, value, status = solved(path)
        assert (value["Shop.milk"], value["Plant.milk"]) == (pytest.approx(8.4), pytest.approx(75600))
        assert summary["status"]["conflict"] == 0
        directory = store.build_dir(build(path)["build_id"])
        carried = store.read_table(directory / "results", "base.exchanges").to_pylist()
        plant, shop = carried
        assert (shop["amount"], shop["share"], shop["origin"]) == (pytest.approx(8.4), pytest.approx(0.1), pytest.approx(1))
        assert (plant["amount"], plant["share"]) == (pytest.approx(75600), pytest.approx(0.9))
    twice = build(path, SALES % ("", "rest"))
    assert any("Two exchanges take the rest" in i["message"] for i in twice["issues"])


def test_service_solves_with_a_policy_and_gives_exchanges(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path))
    client = TestClient(app)
    path = model(tmp_path, TWO_OBSERVERS)
    build_id = client.post("/api/build", json={"path": path.name}).json()["build_id"]
    assert client.get(f"/api/builds/{build_id}/observers").json() == ["Survey", "Census"]
    summary = client.post(f"/api/builds/{build_id}/solve", json={"observers": ["Census"]}).json()[0]
    assert summary["policy"]["observers"] == ["Census"]
    herd = client.get(f"/api/builds/{build_id}/results").json()["rows"][0]
    assert (herd["values"], herd["observer"]) == ([120], ["Census"])
    assert client.post(f"/api/builds/{build_id}/solve", json={"missing": "guess"}).status_code == 400

    path = model(tmp_path, SALES % ("", "amount 8400 [L]"))
    build_id = client.post("/api/build", json={"path": path.name}).json()["build_id"]
    client.post(f"/api/builds/{build_id}/solve", json={})
    rows = client.get(f"/api/builds/{build_id}/exchanges").json()["rows"]
    assert [(r["receiver"], r["kind"], round(r["share"][0], 6)) for r in rows] == \
        [("Plant.milk", "rest", 0.9), ("Shop.milk", "amount", 0.1)]


# -- what the providers offer, and data mapped onto the model ---------------------------

CONTENTS = '''"title"\t"code"\t"type"\t"last update of data"\t"last table structure change"\t"data start"\t"data end"\t"values"
"Database by themes"\t"data"\t"folder"\t" "\t" "\t" "\t" "\t
"    Agriculture"\t"agr"\t"folder"\t" "\t" "\t" "\t" "\t
"        Milk"\t"apro_mk"\t"folder"\t" "\t" "\t" "\t" "\t
"            Production of milk on the farm"\t"apro_mk_farm"\t"dataset"\t"07.07.2026"\t"10.09.2025"\t"1960"\t"2024"\t39037
"    Again"\t"again"\t"folder"\t" "\t" "\t" "\t" "\t
"        Production of milk on the farm"\t"apro_mk_farm"\t"dataset"\t"07.07.2026"\t"10.09.2025"\t"1960"\t"2024"\t39037
"        Cows"\t"apro_cows"\t"table"\t"01.01.2026"\t" "\t"2000"\t"2024"\t12
'''
STRUCTURE = '''<m:Structure xmlns:m="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
 xmlns:s="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
 xmlns:c="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"><m:Structures>
 <s:Dataflows><s:Dataflow id="APRO_MK_FARM"><c:Name xml:lang="de">Milch</c:Name><c:Name xml:lang="en">Milk on the farm</c:Name></s:Dataflow></s:Dataflows>
 <s:Codelists><s:Codelist id="GEO"><c:Name xml:lang="en">Geo</c:Name>
   <s:Code id="ES"><c:Name xml:lang="en">Spain</c:Name></s:Code><s:Code id="PT"><c:Name xml:lang="en">Portugal</c:Name></s:Code></s:Codelist></s:Codelists>
 <s:Concepts><s:ConceptScheme id="X"><s:Concept id="geo"><c:Name xml:lang="en">Geopolitical entity</c:Name></s:Concept></s:ConceptScheme></s:Concepts>
 <s:DataStructures><s:DataStructure id="D"><s:DataStructureComponents><s:DimensionList>
   <s:Dimension id="geo" position="1"><s:ConceptIdentity><Ref id="geo"/></s:ConceptIdentity>
     <s:LocalRepresentation><s:Enumeration><Ref id="GEO"/></s:Enumeration></s:LocalRepresentation></s:Dimension>
   <s:TimeDimension id="TIME_PERIOD" position="2"/>
 </s:DimensionList></s:DataStructureComponents></s:DataStructure></s:DataStructures>
</m:Structures></m:Structure>'''


def test_datasets_of_a_provider_and_their_dimensions(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core import providers
    from nexus_core.api import app
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    asked = []

    def answer(url):
        asked.append(url)
        return CONTENTS if "toc" in url else STRUCTURE
    monkeypatch.setattr(providers, "get_text", answer)
    client = TestClient(app)
    assert client.get("/api/providers").json()[0]["datasets"] is None
    page = client.get("/api/providers/eurostat/datasets?search=milk farm").json()
    assert (page["total"], page["rows"][0]["code"], page["rows"][0]["folder"]) == (1, "apro_mk_farm", "Agriculture / Milk")
    assert client.get("/api/providers/eurostat/datasets").json()["total"] == 2 and len(asked) == 1   # kept
    found = client.get("/api/providers/eurostat/datasets/apro_mk_farm").json()
    assert (found["title"], found["start"], found["values"]) == ("Milk on the farm", "1960", 39037)
    assert found["dimensions"][0] == {"name": "geo", "title": "Geopolitical entity", "codes": [
        {"code": "ES", "title": "Spain"}, {"code": "PT", "title": "Portugal"}]}
    assert found["dimensions"][1]["name"] == "time" and found["dimensions"][1]["free"]
    client.get("/api/providers/eurostat/datasets/apro_mk_farm")
    assert len(asked) == 2
    assert client.get("/api/providers/nobody/datasets").status_code == 502


def test_data_written_into_the_model_from_what_was_picked(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    from nexus_core.edit import EditError, apply
    text = """carrier Milk [kt]
archetype processor Sector { flow out milk : Milk [kt] }
processor Area { flow out milk : Milk [kt] }
"""
    text = apply(text, [
        {"op": "add_source", "name": "MilkData", "location": "eurostat:apro_mk_farm",
         "attributes": {"geo": ["ES", "PT"], "time": "2021", "unit": []}},
        {"op": "add_query", "name": "MilkNow", "source": "MilkData", "where": 'time == "2021"',
         "columns": [{"column": "geo"}, {"column": "value", "alias": "milk"}]},
        {"op": "add_population", "name": "Countries", "archetype": "Sector", "source": "MilkNow", "key": "geo",
         "container": "Area"},
        {"op": "add_feed", "population": "Countries", "source": "MilkNow", "key": "geo",
         "bindings": [{"interface": "milk", "column": "milk", "unit": "kt"}]}])
    assert 'source MilkData dataset "eurostat:apro_mk_farm" {\n    @geo = "ES,PT"\n    @time = "2021"\n}' in text
    assert 'query MilkNow from MilkData where time == "2021" columns geo, value as milk' in text
    assert 'population Countries of Sector from MilkNow key "geo" in Area' in text
    assert 'feed Countries from MilkNow key "geo" {\n    milk = column "milk" [kt]\n}' in text
    with pytest.raises(EditError, match="No source or query"):
        apply(text, [{"op": "add_query", "name": "Q", "source": "Nothing"}])
    with pytest.raises(EditError, match="quotes"):
        apply(text, [{"op": "add_source", "name": "S", "location": 'a"b'}])

    # Built with a table in the place of the dataset, the service says what can be mapped
    local = text.replace('dataset "eurostat:apro_mk_farm"', 'table "milk.csv"').replace(
        '{\n    @geo = "ES,PT"\n    @time = "2021"\n}', "")
    path = model(tmp_path, local, {"milk.csv": [["geo", "time", "value"], ["ES", "2021", 7], ["PT", "2021", 2]]})
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path))
    client = TestClient(app)
    built = client.post("/api/build", json={"path": path.name}).json()
    assert built["build_id"], built["issues"]
    found = client.get(f"/api/builds/{built['build_id']}/mapping").json()
    assert [(t["name"], t["columns"]) for t in found["tables"]] == \
        [("MilkData", ["geo", "time", "value"]), ("MilkNow", ["geo", "milk"])]
    # The roles of the columns: of the source as its table says or lets guess, of the query after its source
    assert [t["roles"] for t in found["tables"]] == [
        {"geo": "dimension", "time": "time", "value": "measure"}, {"geo": "dimension", "milk": "measure"}]
    assert found["populations"][0]["interfaces"][0]["name"] == "milk" and found["archetypes"][0]["path"] == "Sector"
    assert found["containers"] == ["Area"] and len(found["feeds"]) == 1
    _, value, _ = solved(path)
    assert value["Area.milk"] == 9


OECD_FLOWS = '''<m:Structure xmlns:m="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
 xmlns:s="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
 xmlns:c="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"><m:Structures><s:Dataflows>
 <s:Dataflow id="DSD_LAND@DF_LAND" agencyID="OECD.TAD" version="1.0">
   <c:Annotations><c:Annotation><c:AnnotationTitle>TIME_PERIOD_START=2012</c:AnnotationTitle></c:Annotation></c:Annotations>
   <c:Name xml:lang="en">Agricultural land</c:Name></s:Dataflow>
 <s:Dataflow id="OTHER" agencyID="ESTAT" version="1.0"><c:Name xml:lang="en">Not of OECD</c:Name></s:Dataflow>
</s:Dataflows></m:Structures></m:Structure>'''

OECD_STRUCTURE = '''<m:Structure xmlns:m="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
 xmlns:s="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
 xmlns:c="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"><m:Structures>
 <s:Dataflows><s:Dataflow id="DSD_LAND@DF_LAND"><c:Name xml:lang="en">Agricultural land</c:Name></s:Dataflow></s:Dataflows>
 <s:Codelists>
   <s:Codelist id="CL_AREA"><s:Code id="ESP"><c:Name xml:lang="en">Spain</c:Name></s:Code>
     <s:Code id="PRT"><c:Name xml:lang="en">Portugal</c:Name></s:Code>
     <s:Code id="XXX"><c:Name xml:lang="en">Not in the data</c:Name></s:Code></s:Codelist>
   <s:Codelist id="CL_MEASURE"><s:Code id="A_LAND"><c:Name xml:lang="en">Land</c:Name></s:Code></s:Codelist>
 </s:Codelists>
 <s:Concepts><s:ConceptScheme id="CS">
   <s:Concept id="REF_AREA"><c:Name xml:lang="en">Reference area</c:Name></s:Concept>
   <s:Concept id="MEASURE"><c:Name xml:lang="en">Measure</c:Name>
     <s:CoreRepresentation><s:Enumeration><Ref id="CL_MEASURE"/></s:Enumeration></s:CoreRepresentation></s:Concept>
 </s:ConceptScheme></s:Concepts>
 <s:DataStructures><s:DataStructure id="DSD_LAND"><s:DataStructureComponents><s:DimensionList>
   <s:Dimension id="REF_AREA" position="1"><s:ConceptIdentity><Ref id="REF_AREA"/></s:ConceptIdentity>
     <s:LocalRepresentation><s:Enumeration><Ref id="CL_AREA"/></s:Enumeration></s:LocalRepresentation></s:Dimension>
   <s:Dimension id="MEASURE" position="2"><s:ConceptIdentity><Ref id="MEASURE"/></s:ConceptIdentity></s:Dimension>
   <s:TimeDimension id="TIME_PERIOD" position="3"/>
 </s:DimensionList></s:DataStructureComponents></s:DataStructure></s:DataStructures>
 <s:Constraints><s:ContentConstraint id="CR_A" type="Actual">
   <c:Annotations><c:Annotation id="obs_count"><c:AnnotationTitle>4</c:AnnotationTitle></c:Annotation></c:Annotations>
   <s:CubeRegion include="true"><c:KeyValue id="REF_AREA"><c:Value>ESP</c:Value><c:Value>PRT</c:Value></c:KeyValue>
   </s:CubeRegion></s:ContentConstraint></s:Constraints>
</m:Structures></m:Structure>'''

OECD_DATA = '''DATAFLOW,REF_AREA,MEASURE,TIME_PERIOD,OBS_VALUE,OBS_STATUS,UNIT_MULT
OECD.TAD:DSD_LAND@DF_LAND(1.0),ESP,A_LAND,2019,12023.57,A,3
OECD.TAD:DSD_LAND@DF_LAND(1.0),ESP,A_LAND,2020,11869.7,A,3
OECD.TAD:DSD_LAND@DF_LAND(1.0),ESP,A_LAND,2021,,M,3
'''

FAO_LIST = '''﻿{"Datasets": {"Dataset": [{"DatasetCode": "RL", "DatasetName": "Land, Inputs and Sustainability: Land Use",
 "DateUpdate": "2026-10-02T00:00:00", "FileSize": "1KB", "FileRows": 3,
 "FileLocation": "https://example.org/Inputs_LandUse_E_All_Data_(Normalized).zip"}]}}'''

FAO_TABLE = '''Area Code,Area Code (M49),Area,Item Code,Item,Element Code,Element,Year Code,Year,Unit,Value,Flag
"203","'724","Spain","6610","Agricultural land","5110","Area","2020","2020","1000 ha","26146.0","A"
"174","'620","Portugal","6610","Agricultural land","5110","Area","2020","2020","1000 ha","3970.4","A"
"174","'620","Portugal","6610","Agricultural land","5110","Area","2021","2021","1000 ha","","M"
'''


def test_the_other_providers_of_the_old_version(tmp_path, monkeypatch):
    """COMEXT, OECD, FAOSTAT and FADN: each lists its datasets, says the dimensions of one and gives a part of it."""
    import zipfile
    from nexus_core import catalogue, providers
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("NIS_FADN", str(tmp_path / "fadn"))
    asked = []

    def text(url, accept=None):
        asked.append(url)
        if "comext" in url:
            return STRUCTURE if "latest" in url else OECD_FLOWS
        if "oecd" in url:
            return OECD_DATA if "/data/" in url else OECD_STRUCTURE if "latest" in url else OECD_FLOWS
        return FAO_LIST

    def json_of(url):
        asked.append(url)
        return {"id": ["reporter", "time"], "size": [1, 1], "value": {"0": 5.0},
                "dimension": {"reporter": {"category": {"index": {"ES": 0}}}, "time": {"category": {"index": {"2022": 0}}}}}

    def file(url, path):
        asked.append(url)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("Inputs_LandUse_E_Flags.csv", "Flag,Description\nA,Official\n")
            archive.writestr("Inputs_LandUse_E_All_Data_(Normalized).csv", FAO_TABLE)
    monkeypatch.setattr(providers, "get_text", text)
    monkeypatch.setattr(providers, "get_json", json_of)
    monkeypatch.setattr(providers, "get_file", file)
    assert [p["name"] for p in catalogue.listed(None)] == ["eurostat", "comext", "faostat", "oecd", "fadn", "ine", "istac", "europa",
                                                         "comtrade", "ilostat", "imf", "undata"]

    # COMEXT is Eurostat at another address
    assert catalogue.datasets("comext")["total"] == 2
    assert catalogue.structure("comext", "DS-059358")["dimensions"][0]["name"] == "geo"
    table, url = providers.fetch("comext:DS-059358", [("reporter", "ES"), ("time", "2022")])
    assert "/comext/" in url and table.to_pylist() == [{"reporter": "ES", "time": "2022", "value": 5.0, "flag": None}]
    assert providers.roles(table.schema) == {"reporter": "dimension", "time": "time", "value": "measure", "flag": "attribute"}

    # OECD: only its own dataflows, the codes that have data, a key in the order of the dimensions
    page = catalogue.datasets("oecd")
    assert [(r["code"], r["folder"], r["start"]) for r in page["rows"]] == [("OECD.TAD,DSD_LAND@DF_LAND", "OECD.TAD", "2012")]
    found = catalogue.structure("oecd", "OECD.TAD,DSD_LAND@DF_LAND")
    assert [(d["name"], d["title"], [c["code"] for c in d["codes"]]) for d in found["dimensions"]] == [
        ("REF_AREA", "Reference area", ["ESP", "PRT"]), ("MEASURE", "Measure", ["A_LAND"]), ("time", "Time", [])]
    assert found["values"] == 4 and found["title"] == "Agricultural land"
    table, url = providers.fetch("oecd:OECD.TAD,DSD_LAND@DF_LAND", [("measure", "A_LAND"), ("time", "2019,2021")])
    assert "/OECD.TAD,DSD_LAND@DF_LAND,/.A_LAND?" in url and "startPeriod=2019" in url and "endPeriod=2021" in url
    assert providers.roles(table.schema) == {"REF_AREA": "dimension", "MEASURE": "dimension", "time": "time",
                                             "value": "measure", "flag": "attribute", "UNIT_MULT": "attribute"}
    assert table["time"].to_pylist() == ["2019", "2021"] and table["value"].to_pylist() == [12023.57, None]
    table, url = providers.fetch("oecd:OECD.TAD,DSD_LAND@DF_LAND", [("startPeriod", "2020"), ("endPeriod", "2020")])
    assert "startPeriod=2020" in url and table["time"].to_pylist() == ["2020"]
    with pytest.raises(providers.FetchError, match="geo: not of this dataflow"):
        providers.fetch("oecd:OECD.TAD,DSD_LAND@DF_LAND", [("geo", "ES")])

    # FAOSTAT: the whole dataset is downloaded once; its columns of codes are the dimensions
    row = catalogue.datasets("faostat", "land")["rows"][0]
    assert (row["code"], row["title"], row["folder"], row["values"]) == ("RL", "Land Use", "Land, Inputs and Sustainability", 3)
    found = catalogue.structure("faostat", "RL")
    assert [d["name"] for d in found["dimensions"]] == ["area", "item", "element", "time"]
    assert found["dimensions"][0]["codes"] == [{"code": "174", "title": "Portugal"}, {"code": "203", "title": "Spain"}]
    table, url = providers.fetch("faostat:RL", [("area", "174"), ("time", "2020,2021")])
    assert table.column_names == ["area", "item", "element", "time", "value", "area_label", "item_label",
                                  "element_label", "area_code_m49", "unit", "flag"]
    assert table["area_label"].to_pylist() == ["Portugal", "Portugal"] and table["time"].to_pylist() == ["2020", "2021"]
    assert table["area_code_m49"].to_pylist() == ["620", "620"] and table["value"].to_pylist() == [3970.4, None]
    assert [r for r in providers.roles(table.schema).values()] == ["dimension"] * 3 + ["time", "measure"] + ["attribute"] * 6
    assert providers.fetch("faostat:RL", [("endPeriod", "2020")])[0].num_rows == 2
    assert sum(u.endswith(".zip") for u in asked) == 1 and url.endswith(".zip")
    assert [p.name for p in (tmp_path / "cache" / "catalogue" / "faostat").glob("RL.*.parquet")] == ["RL.2026-10-02.parquet"]

    # FADN: files put in a folder of this machine, read each time
    assert catalogue.datasets("fadn")["total"] == 0
    (tmp_path / "fadn").mkdir()
    (tmp_path / "fadn" / "year_country.csv").write_text("Year,Country,SE005\n2020,ESP,45.2\n2021,ESP,47.0\n")
    assert [r["code"] for r in catalogue.datasets("fadn")["rows"]] == ["year_country.csv"]
    found = catalogue.structure("fadn", "year_country.csv")
    assert [(d["name"], [c["code"] for c in d["codes"]]) for d in found["dimensions"]] == [
        ("Year", ["2020", "2021"]), ("Country", ["ESP"])]
    table, _ = providers.fetch("fadn:year_country.csv", [("year", "2021")])
    assert table.to_pylist() == [{"Year": 2021, "Country": "ESP", "SE005": 47.0}]
    assert providers.roles(table.schema) == {"Year": "time", "Country": "dimension", "SE005": "measure"}    # guessed
    with pytest.raises(providers.FetchError, match="No file"):
        providers.fetch("fadn:nothing.csv", [])


def test_statistics_of_spain_and_the_canary_islands(tmp_path, monkeypatch):
    """INE and ISTAC: lists gathered from several answers, dimensions, and a part as a table."""
    import json
    from nexus_core import catalogue, providers
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    asked = []

    def text(url, accept=None):
        asked.append(url)
        if "OPERACIONES_DISPONIBLES" in url:
            return json.dumps([{"Id": 25, "Nombre": "Índice de Precios de Consumo"}, {"Id": 30, "Nombre": "Sin tablas"}])
        if "TABLAS_OPERACION/25" in url:
            return json.dumps([{"Id": 50902, "Nombre": "Índices nacionales", "Anyo_Periodo_ini": 2002,
                                "Ultima_Modificacion": "Tue Sep 08 09:00:00 CEST 2026"}])
        if "TABLAS_OPERACION" in url:
            return "[]"
        if "GRUPOS_TABLA" in url:
            return json.dumps([{"Id": 1, "Nombre": "Grupos ECOICOP"}, {"Id": 2, "Nombre": "Tipo de dato"}])
        if "VALORES_GRUPOSTABLA/50902/1" in url:
            return json.dumps([{"Id": 304092, "FK_Variable": 762, "Nombre": "Índice general"}])
        if "VALORES_GRUPOSTABLA" in url:
            return json.dumps([{"Id": 83, "FK_Variable": 3, "Nombre": "Índice"}])
        if "operations" in url:
            return json.dumps({"operation": [{"id": "E30042A", "name": {"text": [{"value": "Censo Agrario", "lang": "es"}]}}]})
        if "fields=-observations" in url:
            return json.dumps({"name": {"text": [{"value": "Explotaciones", "lang": "es"}]}, "metadata": {"dimensions": {
                "dimension": [{"id": "TIME_PERIOD", "type": "TIME_DIMENSION", "name": {"text": [{"value": "Periodo", "lang": "es"}]},
                               "dimensionValues": {"value": [{"id": "2020"}, {"id": "2021"}]}},
                              {"id": "ISLA", "dimensionValues": {"value": [
                                  {"id": "ES705", "name": {"text": [{"value": "Gran Canaria", "lang": "es"}]}}]}}]}}})
        one = {"id": "E30042A_000001", "name": {"text": [{"value": "Explotaciones", "lang": "es"}]}}
        return json.dumps({"total": 2, "dataset": [one, one]})          # two versions of one dataset

    def json_of(url):
        asked.append(url)
        if "DATOS_TABLA" in url:
            return [{"T3_Unidad": "Índice", "MetaData": [
                {"Id": 16473, "T3_Variable": "Totales Territoriales", "Nombre": "Nacional"},
                {"Id": 304092, "T3_Variable": "Grupos ECOICOP", "Nombre": "Índice general"},
                {"Id": 83, "T3_Variable": "Índices y Tasas", "Nombre": "Índice"}],
                "Data": [{"Fecha": "2023-12-01T00:00:00.000+01:00", "T3_TipoDato": "Definitivo", "T3_Periodo": "M12",
                          "Anyo": 2023, "Valor": 113.3},
                         {"Fecha": "2022-12-01T00:00:00.000+01:00", "T3_TipoDato": "Definitivo", "T3_Periodo": "M12",
                          "Anyo": 2022, "Valor": 109.9}]}]
        return {"data": {"observations": "10 | 20 | . | 40", "dimensions": {"dimension": [
            {"dimensionId": "TIME_PERIOD", "representations": {"representation": [{"code": "2021", "index": 1}, {"code": "2020", "index": 0}]}},
            {"dimensionId": "ISLA", "representations": {"representation": [{"code": "ES705", "index": 0}, {"code": "ES709", "index": 1}]}}]}}}
    monkeypatch.setattr(providers, "get_text", text)
    monkeypatch.setattr(providers, "get_json", json_of)

    row = catalogue.datasets("ine", "indices")["rows"][0]
    assert (row["code"], row["folder"], row["updated"], row["start"]) == ("50902", "Índice de Precios de Consumo", "2026-09-08", "2002")
    found = catalogue.structure("ine", "50902")
    assert [(d["name"], d["title"]) for d in found["dimensions"]] == [
        ("grupos_ecoicop", "Grupos ECOICOP"), ("tipo_de_dato", "Tipo de dato"), ("time", "Years")]
    table, url = providers.fetch("ine:50902", [("grupos_ecoicop", "304092"), ("time", "2023")])
    assert "tv=762%3A304092" in url and "date=20230101%3A20231231" in url
    assert table.to_pylist() == [{
        "totales_territoriales": "16473", "grupos_ecoicop": "304092", "tipo_de_dato": "83", "time": "2023-12",
        "value": 113.3, "flag": "Definitivo", "unit": "Índice", "totales_territoriales_label": "Nacional",
        "grupos_ecoicop_label": "Índice general", "tipo_de_dato_label": "Índice"}]
    assert list(providers.roles(table.schema).values()) == ["dimension"] * 3 + ["time", "measure"] + ["attribute"] * 5
    assert providers.fetch("ine:50902", [("startPeriod", "2022"), ("endPeriod", "2022")])[0]["time"].to_pylist() == ["2022-12"]
    assert (providers.ine_period(2023, "T4"), providers.ine_period(2023, "A")) == ("2023-Q4", "2023")
    with pytest.raises(providers.FetchError, match="not a value of grupos_ecoicop"):
        providers.fetch("ine:50902", [("grupos_ecoicop", "00")])

    page = catalogue.datasets("istac")
    assert [(r["code"], r["title"], r["folder"]) for r in page["rows"]] == [("E30042A_000001", "Explotaciones", "Censo Agrario")]
    found = catalogue.structure("istac", "E30042A_000001")
    assert found["dimensions"][1] == {"name": "ISLA", "id": "ISLA", "title": "", "codes": [{"code": "ES705", "title": "Gran Canaria"}]}
    assert (found["dimensions"][0]["name"], found["dimensions"][0]["id"]) == ("time", "TIME_PERIOD")
    table, url = providers.fetch("istac:E30042A_000001", [("isla", "ES705,ES709"), ("time", "2020,2021")])
    assert url.endswith("?dim=ISLA:ES705|ES709:TIME_PERIOD:2020|2021")
    assert table.to_pylist() == [{"ISLA": "ES705", "time": "2020", "value": 10.0},
                                 {"ISLA": "ES709", "time": "2020", "value": 20.0},
                                 {"ISLA": "ES709", "time": "2021", "value": 40.0}]
    assert providers.roles(table.schema) == {"ISLA": "dimension", "time": "time", "value": "measure"}


def test_a_catalogue_of_files_searched_at_its_place(tmp_path, monkeypatch):
    """data.europa.eu: searched there with facets; a dataset is its files; one is fetched and read."""
    import json
    from fastapi.testclient import TestClient
    from nexus_core import catalogue, providers
    from nexus_core.api import app
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    asked = []
    dataset = {"id": "es-mapa-recan", "title": {"es": "RECAN", "en": "Farm accounting network"}, "modified": "2026-05-01T00:00:00Z",
               "catalog": {"id": "datos-gob-es", "title": {"en": "datos.gob.es"}}, "publisher": {"name": "Ministerio de Agricultura"},
               "distributions": [
                   {"id": "f1", "format": {"id": "CSV"}, "title": {"en": "Table"}, "download_url": ["https://example.org/recan.csv"]},
                   {"id": "f2", "format": {"id": "PDF"}, "access_url": ["https://example.org/recan.pdf"]},
                   {"id": "f3", "format": {"id": "CSV"}, "access_url": ["file:///etc/passwd"]}]}

    def text(url, accept=None):
        asked.append(url)
        return json.dumps({"result": {"count": 1, "results": [dataset], "facets": [
            {"id": "publisher", "items": [{"id": "Ministerio de Agricultura", "title": "Ministerio de Agricultura", "count": 1}]},
            {"id": "keywords", "items": [{"id": "x", "title": "x", "count": 1}]}]}})

    def file(url, path, limit=None):
        if not url.startswith("https://"):
            raise providers.FetchError("The address of the file is not one of the web")
        path.write_text("ejercicio;ccaa;valor\n2019;Canarias;10,5\n2020;Canarias;11\n2020;Galicia;7\n")
    monkeypatch.setattr(providers, "get_text", text)
    monkeypatch.setattr(providers, "get_json", lambda url: {"result": dataset})
    monkeypatch.setattr(providers, "get_file", file)
    client = TestClient(app)
    page = client.get("/api/providers/europa/datasets", params={
        "search": "recan", "offset": 50, "limit": 25, "facets": json.dumps({"publisher": ["Ministerio de Agricultura"], "other": ["x"]})}).json()
    assert "page=2" in asked[0] and "PARQUET" in asked[0] and "Ministerio" in asked[0] and "other" not in asked[0]
    assert page["total"] == 1 and page["rows"][0] == {
        "code": "es-mapa-recan", "title": "Farm accounting network", "kind": "CSV",
        "folder": "datos.gob.es / Ministerio de Agricultura", "updated": "2026-05-01", "start": "", "end": "", "values": None}
    assert [(f["name"], f["title"], f["options"][0]["count"]) for f in page["filters"]] == [("publisher", "Publisher", 1)]
    assert client.get("/api/providers/europa/datasets?facets=nothing").status_code == 422
    found = client.get("/api/providers/europa/datasets/es-mapa-recan").json()
    assert found["dimensions"] == [{"name": "file", "title": "File", "one": True, "codes": [
        {"code": "f1", "title": "CSV · Table"}, {"code": "f3", "title": "CSV · passwd"}]}]
    table, url = providers.fetch("europa:es-mapa-recan", [("file", "f1"), ("ejercicio", "2020")])
    assert url == "https://example.org/recan.csv" and table["ccaa"].to_pylist() == ["Canarias", "Galicia"]
    assert not list((tmp_path / "cache" / "catalogue" / "europa").glob("file*"))        # the file is not kept
    with pytest.raises(providers.FetchError, match="Pick one file"):
        providers.fetch("europa:es-mapa-recan", [])
    with pytest.raises(providers.FetchError, match="not one of the web"):
        providers.fetch("europa:es-mapa-recan", [("file", "f3")])


def test_a_file_is_taken_only_from_the_web(tmp_path):
    from nexus_core import providers
    (tmp_path / "secret.csv").write_text("a\n1\n")
    with pytest.raises(providers.FetchError, match="not one of the web"):
        providers.get_file((tmp_path / "secret.csv").as_uri(), tmp_path / "taken.csv")
    assert not (tmp_path / "taken.csv").exists()


def test_kinds_of_a_carrier_weighted_parts_and_an_exchange_that_changes_carrier():
    path = EXAMPLES / "food_energy.nxm"
    result = build(path)
    assert result["build_id"] and not result["issues"]
    summary, value, _ = solved(path)
    assert value["Farm.food"] == 120                    # vegetables and meat are kinds of food
    assert value["Diet.energy"] == 150                  # half of 100 kg, at 3 MJ a kilogram
    assert value["Farm.delivered"] == 150               # the same, accounted back in the farm
    assert value["Region.food"] == 70                   # half of the farm, and the vegetables of the garden
    assert summary["conflicts"] == [] and summary["policy"]["rules"] == [
        "local", "scale", "part_sum", "carrier_sum", "back", "exchange", "reverse"]
    import pyarrow.ipc as ipc
    from nexus_core import store
    carried = ipc.open_file(str(store.build_dir(result["build_id"]) / "results" / "base.exchanges.arrow")).read_all().to_pylist()
    assert [(c["amount"], c["share"], c["origin"]) for c in carried] == [(150.0, 0.5, 1.0)]
    _, value, _ = solved(path, "base", missing="invalidate")
    assert value["Region.food"] == 70


def test_what_leaves_is_worked_back_through_the_scale_of_an_exchange(tmp_path):
    path = model(tmp_path, """
        carrier Vegetables [kg]
        carrier Energy [MJ]
        processor A { flow out x : Vegetables [kg]  flow out sent : Energy [kJ] }
        processor B { flow in e : Energy [MJ]  e = 90 }
        processor C { flow in e : Energy [MJ] }
        exchange A.x -> B.e origin 1 by 3 back A.sent
        exchange A.x -> C.e amount 30 [MJ] by 3 back A.sent""")
    result = build(path)
    assert result["build_id"] and not [i for i in result["issues"] if i["severity"] != "info"]
    _, value, _ = solved(path)
    assert value["A.x"] == 40                           # 90 MJ and 30 MJ, at 3 MJ a kilogram
    assert value["C.e"] == 30 and value["A.sent"] == 120000


def test_parts_declared_apart_and_what_they_may_not_be(tmp_path):
    text = """
        carrier Milk [L]
        carrier Cheese [kg]
        processor Farm { flow out milk : Milk [L]  flow out cheese : Cheese [kg]  milk = 100  cheese = 5 }
        processor Region { flow out milk : Milk [L]  flow out cheese : Cheese [kg] }
        processor Country { flow out milk : Milk [L] }
        part Farm of Region weight 0.25
        part Region of Country
        """
    path = model(tmp_path, text)
    assert not build(path)["issues"]
    _, value, _ = solved(path)
    assert (value["Region.milk"], value["Region.cheese"], value["Country.milk"]) == (25, 1.25, 25)
    circle = build(model(tmp_path, text + "part Country of Farm\n"))
    assert "cannot be a part of 'Farm', which is a part of it" in circle["issues"][0]["message"]
    twice = build(model(tmp_path, text + "part Farm of Region\n"))
    assert twice["build_id"] and "counted once" in twice["issues"][0]["message"]
    elsewhere = build(model(tmp_path, text + "exchange Farm.milk -> Region.milk back Region.cheese\n"))
    assert any("'back' names an interface of the processor that provides" in i["message"] for i in elsewhere["issues"])


def test_a_cube_added_up_along_a_hierarchy_of_codes_and_a_mapping(tmp_path):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    (tmp_path / "milk.csv").write_text(
        "geo,time,value,flag\nES705,2020,10,a\nES709,2020,20,a\nES7,2020,35,a\nES1,2020,5,a\nPT,2020,8,a\n"
        "ES705,2021,1,a\nXX,2020,99,a\n")
    (tmp_path / "codes.csv").write_text("code,label,parent,weight\nT,Total,,\nA,First,T,2\nB,Second,T,\nB1,Deep,B,0.5\n")
    text = """
        parameter half : number = 0.5
        source Milk table "milk.csv"
        source Codes table "codes.csv"
        taxonomy Regions "Where" {
            ES "Spain" { ES7 "Canarias" { ES705 ES709 }  ES1 }
            PT
        }
        taxonomy Read from Codes { }
        reclassify ToBlocks from Regions to Blocks { ES -> Iberia  PT -> Iberia weight half }
        query ByCountry from Milk classify geo by Regions level 1 sum value columns geo, time, value
        query ByRegion from Milk where time == 2020 classify geo by Regions level 2 sum value columns geo, value as milk
        query Blocks from ByCountry classify geo by ToBlocks sum value
        """
    result = build(model(tmp_path, text))
    assert result["build_id"], result["issues"]
    # The row of a code and the rows of the codes under it: the one nearest the level asked is the total
    assert [i["message"] for i in result["issues"]] == [
        "Query 'ByCountry': 1 row(s) left out, their code is not in the classification, or is above the level asked",
        "Query 'ByRegion': 2 row(s) left out, their code is not in the classification, or is above the level asked"]
    directory = store.build_dir(result["build_id"])
    answers = {q["name"]: store.read_table(directory, f"query_{q['id']}").to_pylist()
               for q in store.rows(store.read_table(directory, "queries"))}
    assert answers["ByCountry"] == [{"geo": "ES", "time": 2020, "value": 40.0}, {"geo": "ES", "time": 2021, "value": 1.0},
                                    {"geo": "PT", "time": 2020, "value": 8.0}]
    assert answers["ByRegion"] == [{"geo": "ES1", "milk": 5.0}, {"geo": "ES7", "milk": 35.0}]
    assert answers["Blocks"] == [{"geo": "Iberia", "time": 2020, "value": 44.0}, {"geo": "Iberia", "time": 2021, "value": 1.0}]
    found = TestClient(app).get(f"/api/builds/{result['build_id']}/classifications").json()
    assert [t["name"] for t in found["taxonomies"]] == ["Regions", "Read"]
    assert found["taxonomies"][0]["codes"][2] == {"code": "ES705", "label": "", "parent": "ES7", "level": 3, "weight": 1.0}
    assert [(c["code"], c["level"], c["weight"]) for c in found["taxonomies"][1]["codes"]] == [
        ("T", 1, 1.0), ("A", 2, 2.0), ("B", 2, 1.0), ("B1", 3, 0.5)]
    assert found["reclassifications"] == [{"name": "ToBlocks", "from": "Regions", "to": "Blocks", "maps": [
        {"origin": "ES", "destination": "Iberia", "weight": ""}, {"origin": "PT", "destination": "Iberia", "weight": "half"}]}]


def test_weights_of_codes_and_what_a_hierarchy_may_not_be(tmp_path):
    (tmp_path / "t.csv").write_text("code,value\na,10\nb,3\n")
    text = """
        source T table "t.csv"
        taxonomy W { top { a weight 2  b } }
        query Sum from T classify code by W sum value
        """
    result = build(model(tmp_path, text))
    directory = store.build_dir(result["build_id"])
    assert store.read_table(directory, "query_0").to_pylist() == [{"code": "top", "value": 23.0}]
    twice = build(model(tmp_path, text + "taxonomy Twice { a { b }  b }\n"))
    assert "Code 'b' is twice in taxonomy 'Twice'" in twice["issues"][0]["message"]
    nothing = build(model(tmp_path, text + "query Bad from T classify code by W\n"))
    assert "say with 'sum' which columns" in nothing["issues"][0]["message"]


def test_a_demand_its_needs_all_the_way_down_and_what_is_moved_outside():
    """What the evaluation is for: needs against limits, with what is bought counted where it sits."""
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    path = EXAMPLES / "diet_land.nxm"
    result = build(path)
    assert result["build_id"] and not result["issues"]
    directory = store.build_dir(result["build_id"])
    seen = {}
    for scenario in ("base", "Autarky", "Outsourced"):
        summary = solve(directory, scenario)
        land = next(w for w in summary["where"] if w["carrier"] == "Land")
        seen[scenario] = ({i["name"]: (round(i["value"], 2), i["benchmarks"][0]["category"]) for i in summary["indicators"]},
                          (land["internal"], land["external"], round(land["share"], 3)))
    # Grown at home, the diet takes twice the land there is, and it shows
    assert seen["Autarky"] == ({"land_at_home": (2.0, "beyond"), "land_of_the_diet": (2.0, "beyond")}, (1000, 0, 0))
    # Bought, the country looks within its land; the land of the diet is still beyond it, most of it outside
    assert seen["Outsourced"] == ({"land_at_home": (0.2, "within"), "land_of_the_diet": (1.64, "beyond")}, (100, 720, 0.878))
    assert seen["base"][1] == (400, 480, 0.545)
    # Every value written one by one says how much of it sits inside and outside: a sum, where its parts do
    rows = [r for r in store.read_table(directory / "results", "base").to_pylist()]
    names = {i["var"]: i for i in store.rows(store.read_table(directory, "interfaces")) if i["var"] >= 0}
    processors = {p["id"]: p["path"] for p in store.rows(store.read_table(directory, "processors"))}
    split = {(processors[names[r["var"]]["processor_id"]], r["scope"]): r["value"] for r in rows
             if names[r["var"]]["name"] == "land"}
    assert [split[("Footprint", s)] for s in ("total", "internal", "external")] == [880, 400, 480]
    # What a processor holds of its own is internal to it, whatever its scope: the account is kept by scope
    assert [split[("FarmsAbroad", s)] for s in ("total", "internal", "external")] == [480, 480, 0]
    found = TestClient(app).get(f"/api/builds/{result['build_id']}/results?scenarios=base&search=Footprint").json()
    assert (found["rows"][0]["values"], found["rows"][0]["external"]) == ([880], [480])
    judgement = solve(directory, "base")["indicators"][0]["benchmarks"][0]
    # What the judgement rests on: the value is 0.8, the threshold 1, a quarter higher turns it
    edge = judgement.pop("edge")
    assert (edge["threshold"], round(edge["change"], 6), edge["turns"]) == (1.0, 0.25, "beyond")
    assert judgement == {"benchmark": "LandLimit", "group": "feasibility", "category": "within",
                         "label": "within the land there is", "color": "", "stakeholders": "", "because": "", "origin": ""}


def test_a_limit_is_soft_it_raises_an_alarm_and_holds_nothing_back(tmp_path):
    (tmp_path / "farms.csv").write_text("farm,herd\na,50\nb,150\nc,300\n")
    path = model(tmp_path, """
        carrier Cow [head]
        carrier Milk [L]
        parameter most : number = 100
        source Farms table "farms.csv"
        archetype processor Farm {
            fund herd : Cow [head]
            flow out milk : Milk [L]
            milk = 10 * herd
            limit herd <= most "Animals the land of a farm carries"
        }
        processor Region {
            fund herd : Cow [head]
            flow out milk : Milk [kL]
            limit milk >= 6000 [L] "What the plant needs to run"
        }
        population Herds of Farm from Farms key "farm" in Region
        feed Herds from Farms key "farm" { herd = column "herd" }
        limit Region.herd <= 1000
        scenario Loose { most = 400 }
        """)
    result = build(path)
    assert result["build_id"] and not result["issues"], result["issues"]
    directory = store.build_dir(result["build_id"])
    summary = solve(directory)
    # Two farms carry more than the limit says; all is computed with them all the same
    assert summary["status"]["undetermined"] == 0 and summary["limits"] == {"stated": 3, "checked": 3, "beyond": 2}
    herds, milk = summary["alarms"]
    assert (herds["interface"], herds["members"], herds["value"], herds["limit"], herds["ratio"]) == ("Herds::herd", 2, 300, 100, 3)
    assert (milk["interface"], milk["op"], milk["value"], milk["limit"], milk["unit"]) == ("Region.milk", ">=", 5, 6, "kL")
    assert milk["description"] == "What the plant needs to run" and milk["text"] == "limit Region.milk >= 6000 [L]"
    _, value, _ = solved(path)
    assert value["Region.herd"] == 500 and value["Region.milk"] == 5
    assert [a["interface"] for a in solve(directory, "Loose")["alarms"]] == ["Region.milk"]


def test_nature_is_one_processor_per_scope_always_there(tmp_path):
    text = """
        carrier Water [m3]
        carrier Emission [kg]
        carrier Land [ha] biosphere
        nature processor Valley "The nature of the place" {
            flow out water : Water [m3]
            flow in co2 : Emission [kg]
            limit water <= 40
        }
        processor Farm { flow in water : Water [m3]  flow out co2 : Emission [kg]  fund land : Land [ha]
                         water = 30  co2 = 7  land = 3 }
        processor Shed { flow in water : Water [m3]  flow in piped : Water [m3]  water = 12  piped = 5 }
        processor Works { flow out water : Water [m3] }
        boundary processor Abroad { fund land : Land [ha]  land = 9 }
        exchange Works.water -> Shed.piped
        """
    path = model(tmp_path, text)
    result = build(path)
    assert result["build_id"] and not result["issues"], result["issues"]
    directory = store.build_dir(result["build_id"])
    ends = {p["name"]: p["side"] for p in store.rows(store.read_table(directory, "processors")) if p["nature"]}
    # The one written inside, and one made for what is outside, where the model writes none
    assert ends == {"Valley": "local", "NatureExternal": "external"}
    summary, value, _ = solved(path)
    # No exchange is written: nature gives what is not provided otherwise, and takes what nothing else takes
    assert (value["Valley.water"], value["Valley.co2"]) == (42, 7)
    # A carrier of the biosphere has its interface in nature without being written, here and outside
    assert (value["Valley.land"], value["NatureExternal.land"]) == (3, 9)
    at = {(w["carrier"], w["at"]): (w["internal"], w["external"]) for w in summary["where"]}
    assert at[("Water", "source")] == (42, 0) and at[("Emission", "sink")] == (7, 0) and at[("Land", "source")] == (3, 9)
    assert [(a["interface"], a["value"], a["limit"]) for a in summary["alarms"]] == [("Valley.water", 42, 40)]
    two = build(model(tmp_path, text + "nature processor Air { flow in co2 : Emission [kg] }\n"))
    assert "are both the nature of the system" in two["issues"][0]["message"]
    # A system with a name has its nature like any other
    named = build(model(tmp_path, text + """
        processor Mill { system Coast  fund land : Land [ha]  land = 2 }
        boundary processor Port { system Coast  fund land : Land [ha]  land = 4 }
        """))
    directory = store.build_dir(named["build_id"])
    assert "NatureCoast" in [p["name"] for p in store.rows(store.read_table(directory, "processors"))]
    _, value, _ = solved(model(tmp_path, text + """
        processor Mill { system Coast  fund land : Land [ha]  land = 2 }
        boundary processor Port { system Coast  fund land : Land [ha]  land = 4 }
        """))
    # ... and within a system the internal scope and the external one have each their nature
    assert (value["NatureCoast.land"], value["NatureCoastExternal.land"]) == (2, 4)
    assert (value["Valley.land"], value["NatureExternal.land"]) == (3, 9)
    # A model that says nothing of it has its nature all the same
    plain = build(model(tmp_path, "carrier Milk [L]\nprocessor P { flow out milk : Milk [L]  milk = 1 }\n"))
    names = [p["name"] for p in store.rows(store.read_table(store.build_dir(plain["build_id"]), "processors"))]
    assert names == ["P", "Nature"]


def test_a_spread_and_samples_give_ranges_and_the_chance_of_going_beyond_a_limit(tmp_path):
    path = model(tmp_path, """
        carrier Food [t]
        carrier Land [ha]
        parameter demand : number = 1000 spread 5 [%]
        parameter yield_ : number = 2 spread uniform 0.5
        processor Farm {
            flow out food : Food [t]
            fund land : Land [ha]
            fund sheds : Land [ha]
            food = demand
            land = food / yield_
            sheds = 2 [ha] spread 500 [m**2] assessment "counted from a map"
            limit land <= 550
        }
        benchmark Use { [0, 1] within  (1, 100] beyond }
        indicator use = Farm.land / 550 benchmarks Use
        scenario More { demand = 1200 }
        """)
    result = build(path)
    assert result["build_id"] and not result["issues"], result["issues"]
    directory = store.build_dir(result["build_id"])
    spreads = store.rows(store.read_table(directory, "spreads"))
    assert [(s["of"], s["shape"], s["relative"]) for s in spreads] == [
        ("parameter demand", "normal", True), ("parameter yield_", "uniform", False), ("Farm.sheds", "normal", False)]
    assessed = [d["assessment"] for d in store.rows(store.read_table(directory, "definitions")) if d["assessment"]]
    assert assessed == ["counted from a map"]
    # No samples asked: the model as written, and nothing told of the spread
    plain = solve(directory)
    assert plain["samples"]["taken"] == 0 and plain["samples"]["spreads"] == 3 and not plain["alarms"]
    assert "spread" not in plain["indicators"][0] and store.read_table(directory / "results", "base.spread") is None
    summary = solve(directory, samples=400, seed=7)
    by_var = {r["var"]: r for r in store.rows(store.read_table(directory / "results", "base.spread"))}
    central = {r["var"]: r["value"] for r in store.rows(store.read_table(directory / "results", "base"))
               if r["scope"] == "total"}
    names = {i["name"]: i["var"] for i in store.rows(store.read_table(directory, "interfaces"))}
    food, land, sheds = (by_var[names[n]] for n in ("food", "land", "sheds"))
    # The values are those of the model as written, samples or not
    assert central[names["land"]] == 500 and central[names["sheds"]] == 2 and not summary["alarms"]
    assert food["samples"] == 400 and abs(food["mean"] - 1000) < 10 and abs(food["sd"] - 50) < 8
    # 500 square metres are 0.05 ha: the unit of a spread is brought to that of its value
    assert abs(sheds["mean"] - 2) < 0.01 and abs(sheds["sd"] - 0.05) < 0.01
    # The yield is anywhere from 1.5 to 2.5, so the land is from about 400 to about 670
    assert 380 < land["low"] < 440 and 600 < land["high"] < 700 and land["low"] < land["median"] < land["high"]
    # Kept as written, and gone beyond in a good share of the samples
    (risk,) = summary["risks"]
    assert risk["interface"] == "Farm.land" and 0.2 < risk["chance"] < 0.45
    indicator = summary["indicators"][0]
    shares = {c["category"]: c["share"] for c in indicator["spread"]["categories"]}
    assert indicator["benchmarks"][0]["category"] == "within" and abs(shares["beyond"] - risk["chance"]) < 1e-9
    assert abs(shares["within"] + shares["beyond"] - 1) < 1e-9
    # The same seed, the same draws; another one, others
    again = solve(directory, samples=400, seed=7)
    assert again["risks"][0]["chance"] == risk["chance"]
    assert solve(directory, samples=400, seed=8)["risks"][0]["chance"] != risk["chance"]
    # A scenario that sets the parameter keeps its spread: gone beyond as written, and nearly always
    more = solve(directory, "More", samples=400, seed=7)
    (alarm,) = more["alarms"]
    assert alarm["value"] == 600 and 0.6 < alarm["chance"] < 0.9 and not more["risks"]
    with pytest.raises(Exception):
        parse(path, 'carrier A [t]\nparameter p : number = 1 spread lumpy 2')[0].name


def test_a_variation_is_many_cases_of_one_build_from_a_grid_or_the_rows_of_a_table(tmp_path):
    (tmp_path / "plans.csv").write_text("plan,eaten,grown\nfrugal,600,0.5\nas_now,1000,\nfeast,1500,0.2\n")
    path = model(tmp_path, """
        carrier Food [t]
        carrier Land [ha]
        parameter demand : number = 1000
        parameter own : number = 0.4
        source Plans table "plans.csv"
        processor Farm {
            flow out food : Food [t]
            fund land : Land [ha]
            food = demand * own
            land = food / 2
            limit land <= 180
        }
        benchmark Use { [0, 1] within  (1, 100] beyond }
        indicator use = Farm.land / 180 benchmarks Use
        scenario Half { own = 0.5 }
        variation Plans "Diets thought of" from Plans key "plan" { demand = column "eaten"  own = column "grown" }
        variation Grid { demand from 800 to 1200 step 200  own in 0.2, own, 0.6 }
        """)
    result = build(path)
    assert result["build_id"] and not result["issues"], result["issues"]
    assert [(v["name"], v["cases"], v["parameters"]) for v in result["meta"]["variations"]] == [
        ("Plans", 3, ["demand", "own"]), ("Grid", 9, ["demand", "own"])]
    directory = store.build_dir(result["build_id"])
    from nexus_core.solve import vary
    plans = vary(directory, "Plans")
    assert [c["case"] for c in plans["cases"]] == ["frugal", "as_now", "feast"]
    # A cell left empty leaves the parameter as declared
    assert [c["parameters"] for c in plans["cases"]] == [
        {"demand": 600, "own": 0.5}, {"demand": 1000, "own": 0.4}, {"demand": 1500, "own": 0.2}]
    assert [c["indicators"][0]["benchmarks"][0]["category"] for c in plans["cases"]] == ["within", "beyond", "within"]
    assert [[a["value"] for a in c["alarms"]] for c in plans["cases"]] == [[], [200], []] and plans["beyond"] == 1
    # On a scenario, a case sets what it names and the scenario the rest
    half = vary(directory, "Plans", "Half")
    assert [c["parameters"]["own"] for c in half["cases"]] == [0.5, 0.5, 0.2]
    grid = vary(directory, "Grid")
    assert [c["case"] for c in grid["cases"]][:4] == [
        "demand=800, own=0.2", "demand=800, own=0.4", "demand=800, own=0.6", "demand=1000, own=0.2"]
    table = store.read_table(directory / "results", "base@Grid")
    names = {i["name"]: i["var"] for i in store.rows(store.read_table(directory, "interfaces"))}
    land = {r["case"]: r["value"] for r in store.rows(table) if r["var"] == names["land"]}
    assert len(land) == 9 and land["demand=1200, own=0.6"] == 360 and grid["beyond"] == 5
    with pytest.raises(ValueError):
        vary(directory, "Nothing")
    for text, said in (("variation V { demand in 1, 2  demand in 3 }", "varied twice"),
                       ("variation V { demand from 5 to 1 step 1 }", "a range goes up"),
                       ('variation V from Plans key "plan" { demand = column "none" }', "no column 'none'"),
                       ('variation V from Plans key "eaten" { demand = column "plan" }', "not numeric")):
        bad = build(path, path.read_text() + "\n" + text)
        assert bad["build_id"] is None and any(said in i["message"] for i in bad["issues"]), bad["issues"]


def test_the_things_a_model_is_made_of_by_kind_with_counts_a_list_and_one_in_detail():
    from fastapi.testclient import TestClient
    from nexus_core import items
    from nexus_core.api import app
    result = build(EXAMPLES / "diet_land.nxm")
    directory = store.build_dir(result["build_id"])
    counts = {k["kind"]: k["count"] for k in items.kinds(directory)}
    assert counts["carriers"] == 2 and counts["parameters"] == 5 and counts["scenarios"] == 3
    assert counts["variations"] == 1 and counts["limits"] == 2 and counts["systems"] == 1 and counts["processors"] == 7
    # Every kind lists, and every row of it opens
    for kind, _, _ in items.KINDS:
        page = items.browse(directory, kind)
        for row in page["rows"]:
            assert items.detail(directory, kind, str(row[page["columns"][0]])) is not None, (kind, row)
    farms = items.detail(directory, "processors", "Society.Farms")
    assert {r["title"]: r["total"] for r in farms["related"]} == {"Its interfaces": 2, "Exchanges with others": 1}
    assert farms["line"] > 0 and items.detail(directory, "processors", "Nowhere") is None
    land = items.detail(directory, "carriers", "Land")
    assert [r["title"] for r in land["related"]] == ["Interfaces that carry it"]
    assert items.browse(directory, "interfaces", search="abroad")["total"] == 3
    client = TestClient(app)
    base = f"/api/builds/{result['build_id']}/items"
    assert len(client.get(base).json()) == len(items.KINDS)
    assert client.get(f"{base}/interfaces/Society.Farms.land").json()["related"][0]["title"] == "What gives it a value"
    assert client.get(f"{base}/nothing").status_code == 404 and client.get(f"{base}/carriers/Air").status_code == 404


def test_an_exchange_tells_its_provider_when_nothing_else_does(tmp_path):
    path = tmp_path / "m.nxm"
    path.write_text("""
carrier Food [t]
processor Farm { flow out food : Food }
processor Town { flow in food : Food
    food = 80 }
exchange Farm.food -> Town.food share 0.8
""")
    summary, value, _ = solved(path)
    assert value["Farm.food"] == 100                    # what arrives, back across the exchange
    assert summary["status"]["multiply determined"] == 0 and summary["conflicts"] == []


def test_the_model_states_how_the_solver_chooses_and_a_scenario_says_otherwise(tmp_path):
    from nexus_core import store
    from nexus_core.solve import solve, stated
    path = tmp_path / "m.nxm"
    path.write_text("""
carrier Water [m3]
source a
source b
parameter p : number = 1
processor Farm { flow in water : Water
    water = 10 from a
    water = 20 from b }
solving { observers a, b  missing invalidate }
scenario Other { p = 2  solving { observers b, a } }
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    assert stated(directory, "base").as_dict()["missing"] == "invalidate"
    assert stated(directory, "Other").observers == ("b", "a")
    assert stated(directory, "Other", {"observers": ("a",)}).observers == ("a",)   # a run says otherwise
    for scenario, expected in (("base", 10), ("Other", 20)):
        solve(directory, scenario)
        import pyarrow.ipc as ipc
        table = ipc.open_file(str(directory / "results" / f"{scenario}.arrow")).read_all().to_pylist()
        assert [r["value"] for r in table if r["scope"] == "total" and r["resolution"] == "taken"] == [expected]


def test_local_indicators_and_matrices_are_results_the_model_asks_for(tmp_path):
    import json
    import pyarrow.ipc as ipc
    from nexus_core import store
    from nexus_core.solve import solve
    path = tmp_path / "m.nxm"
    path.write_text("""
carrier Food [t]
carrier Land [ha]
processor Region {
    processor North { flow out food : Food
        fund land : Land
        food = 30
        land = 10 }
    processor South { flow out food : Food
        fund land : Land
        food = 80
        land = 20 }
    processor Town { flow in food : Food
        food = 100 }
}
indicator yield local = Food_out / land "Food for each hectare"
matrix use "What each one has" of Region.* { food, land, yield }
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    summary = solve(directory)
    assert summary["local_indicators"] == 2 and summary["matrices"] == ["use"]
    local = ipc.open_file(str(directory / "results" / "base.local.arrow")).read_all().to_pylist()
    assert {(r["processor"], r["value"]) for r in local} == {("Region.North", 3.0), ("Region.South", 4.0)}
    matrix = json.loads((directory / "results" / "base.matrices.json").read_text())[0]
    assert matrix["columns"] == ["food", "land", "yield"]
    assert {r["processor"]: r["values"] for r in matrix["rows"]} == {
        "Region.North": [30.0, 10.0, 3.0], "Region.South": [80.0, 20.0, 4.0], "Region.Town": [100.0, None, None]}


def test_a_workbook_of_the_old_nis_becomes_a_model_that_builds_and_solves(tmp_path):
    from nexus_core import workbook
    source = Path(__file__).parent.parent / "backend_tests" / "z_input_files" / "v2"
    target = tmp_path / "scalings.nxm"
    text, issues = workbook.convert(source / "14_processor_scalings_example.xlsx", target)
    assert not [i for i in issues if i[0] == "error"]
    assert "# a copy of Aubergine" in text             # a clone is a processor of its own
    summary, value, _ = solved(target)
    assert value["AR1.LU"] == 213 and abs(value["AR1.MCR1.LU"] - 0.06 * 213) < 1e-9
    assert abs(value["AR1.MCR1.Aubergine.K_req"] - 0.06 * 213 * 0.15 * 338.297333333333) < 1e-6
    with pytest.raises(workbook.NotConverted):          # commands of version 1 are not read
        workbook.convert(source.parent / "Soslaires.xlsx")


def test_a_part_counts_as_another_and_scales_add_up(tmp_path):
    path = model(tmp_path, """
carrier Water [m3]
carrier Dam in Water [m3]
carrier Pond in Water [m3]
carrier Oil [t]
processor Spain {
    flow in dam : Dam
    flow in water : Water
    processor Baleares { flow in dam : Dam
        dam = 3000 }
    processor Canarias { flow in dam : Dam
        flow in pond : Pond
        dam = 1000
        pond = 2000 }
}
archetype processor Island { flow in dam : Dam }
part Spain.Canarias of Spain weight 0.5 as Island
part Spain.Baleares of Spain as Island
processor A { flow out oil : Oil
    oil = 100 }
processor B { flow out oil : Oil
    oil = 10 }
processor C { flow out oil : Oil }
scale A.oil -> C.oil by 0.5
scale B.oil -> C.oil by 2
""")
    _, value, _ = solved(path)
    # Canarias counts as an island, which has no pond: half of its dam water and nothing else
    assert value["Spain.dam"] == 3500 and value["Spain.water"] == 3500
    assert value["C.oil"] == 70


def test_benchmarks_have_stakeholders_and_colours_and_indicators_add_up_over_sets(tmp_path):
    import json
    import pyarrow.ipc as ipc
    path = model(tmp_path, """
carrier Land [ha]
carrier Food [t]
processor Region {
    processor North { fund land : Land
        flow out food : Food
        land = 10
        food = 30 }
    processor South { fund land : Land
        flow out food : Food
        land = 30
        food = 60 }
}
processor Abroad { fund land : Land
    land = 100 }
benchmark Pressure feasibility stakeholders "Farmers", "Water board" {
    [0, 2.5] [t/ha] Light "Light use" color green
    (2.5, inf) [t/ha] Heavy color "#c62828"
}
indicator yield local = food / land [t/ha] benchmarks Pressure
indicator land_inside = total("land", "Region.*") [ha]
indicator land_all = total("land")
indicator mean_food = average("Food_out", "Region.*")
indicator most_land = greatest("land", "Region.*") + count("land", "Region.*")
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    summary = solve(directory, "base")
    told = {i["name"]: i["value"] for i in summary["indicators"]}
    assert told == {"land_inside": 40, "land_all": 140, "mean_food": 45, "most_land": 32}
    local = ipc.open_file(str(directory / "results" / "base.local.arrow")).read_all().to_pylist()
    by = {r["processor"]: r for r in local}
    assert (by["Region.North"]["category"], by["Region.North"]["color"]) == ("Heavy", "#c62828")
    assert (by["Region.South"]["category"], by["Region.South"]["color"]) == ("Light", "green")
    assert by["Region.South"]["stakeholders"] == "Farmers, Water board"


def test_joined_tables_shapes_on_a_map_and_a_change_of_scale_said_once(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    root = tmp_path / "workspace"
    case = root / "islands"
    case.mkdir(parents=True)
    monkeypatch.setenv("NIS_WORKSPACE", str(root))
    (case / "census.csv").write_text("island,people\nTenerife,900\nGomera,20\nHierro,10\n")
    (case / "survey.csv").write_text("code,water,people\nTenerife,5000,901\nGomera,100,21\nPalma,700,80\n")
    square = lambda x: {"type": "Polygon", "coordinates": [[[x, 28], [x + 1, 28], [x + 1, 29], [x, 29], [x, 28]]]}
    (case / "shapes.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"name": n, "area": a}, "geometry": square(x)}
        for n, a, x in (("Tenerife", 2034, -17), ("Gomera", 370, -18), ("Atlantis", 1, -30))]}))
    (case / "case.json").write_text(json.dumps({"name": "Islands", "main": "model.nxm"}))
    (case / "model.nxm").write_text("""
source Census table "census.csv"
source Survey table "survey.csv"
source Shapes table "shapes.geojson"
query Both from Census join Survey on island = code
query All from Census left join Survey on island = code order island
query WithShape from Both join Shapes on island = name columns island, people, water, area
carrier Water [m3]
carrier Money [EUR]
archetype processor Island {
    flow in water : Water
}
population Islands of Island from WithShape key "island"
feed Islands from WithShape key "island" { water = column "water" }
processor Utility { flow out water : Water
    flow in paid : Money }
processor Bank { flow out money : Money
    money = 9 }
processor Town { flow in water : Water
    water = 40 }
processor Seller { flow out water : Water
    flow in income : Money }
reprojector WaterPrice valuation { from Water [m3] to Money [EUR] factor 2 }
reprojector TownPrice valuation { from Water [m3] to Money [EUR] factor 3 provider Seller }
exchange Seller.water -> Town.water
exchange Seller.water -> Seller.income
geolayer WaterMap "Water by island" from Shapes key "name" { water }
""")
    client = TestClient(app)
    built = client.post("/api/build", json={"path": "islands/model.nxm"}).json()
    assert built["build_id"], built["issues"]
    directory = store.build_dir(built["build_id"])
    queries = {q["name"]: q for q in store.rows(store.read_table(directory, "queries"))}
    both = store.read_table(directory, f"query_{queries['Both']['id']}").to_pydict()
    # Only what is in both tables; a column both have comes from the other under its table's name
    assert sorted(both["island"]) == ["Gomera", "Tenerife"] and "people_Survey" in both
    every = store.read_table(directory, f"query_{queries['All']['id']}").to_pydict()
    assert every["island"] == ["Gomera", "Hierro", "Tenerife"] and every["water"] == [100, None, 5000]
    run = client.post("/api/cases/islands/runs", json={"name": "first"}).json()
    assert run["layers"] == ["WaterMap"], run
    told = client.get("/api/cases/islands/runs/first/layers/WaterMap").json()
    assert sorted((f["properties"]["processor"], f["properties"]["water"]) for f in told["features"]) == [
        ("Gomera", 100), ("Tenerife", 5000)]
    assert told["features"][0]["geometry"]["type"] == "Polygon"
    values = client.get("/api/cases/islands/runs/first/values/rows", params={"filter": '{"scope": "total"}', "limit": 500}).json()
    at = {c: i for i, c in enumerate(values["columns"])}
    got = {(r[at["processor"]], r[at["interface"]]): r[at["value"]] for r in values["rows"]}
    # The price said for what Seller provides wins over the one said for all
    assert got[("Seller", "water")] == 40 and got[("Seller", "income")] == 120


def test_a_selection_with_a_condition_and_an_indicator_over_it(tmp_path):
    path = model(tmp_path, """
carrier Land [ha]
carrier Water [m3]
processor Region {
    processor Upper { level n-1
        kind functional
        @soil = "good"
        fund land : Land
        flow in water : Water
        land = 10
        water = 100 }
    processor Lower { level n-1
        @soil = "poor"
        fund land : Land
        land = 30 }
    processor Town { level n-1
        flow in water : Water
        water = 500 }
}
processor Abroad { fund land : Land
    land = 1000 }
selection Fields "Where there is land, inside the region" of Region..* where holds("Land")
selection GoodFields of Region.* where holds("Land") and attr("soil") != "poor" and level == "n-1"
selection Thirsty of ..* where takes("Water") and within("Region") carrier Water
indicator land_fields = total("land", Fields) [ha]
indicator land_good = total("land", GoodFields)
indicator water_thirsty = total("water", Thirsty)
indicator how_many = count("land", Fields) + count("water", Thirsty)
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    declared = {s["name"]: s for s in store.rows(store.read_table(directory, "selections"))}
    assert declared["Fields"]["members"] == "Region.Lower, Region.Upper"
    assert declared["GoodFields"]["members"] == "Region.Upper" and declared["Thirsty"]["size"] == 2
    told = {i["name"]: i["value"] for i in solve(directory, "base")["indicators"]}
    assert told == {"land_fields": 40, "land_good": 10, "water_thirsty": 600, "how_many": 4}
    from nexus_core import selections
    part = selections.resolve(directory, {"selection": "Thirsty"})
    assert part["members"] == ["Region.Town", "Region.Upper"] and part["spec"]["carrier"] == "Water"
    # A condition that reads what is not stated of a processor is told
    (tmp_path / "m.nxm").write_text(path.read_text().replace('level == "n-1"', 'colour == "red"'))
    assert any("is not something stated here" in i["message"] for i in build(tmp_path / "m.nxm")["issues"])


def test_engines_say_what_they_accept_and_answer_with_provenance(tmp_path):
    from nexus_core import engines
    path = model(tmp_path, """
carrier Water [m3]
carrier Sludge [kg]
processor Town {
    processor Homes { flow in water : Water
        flow out used : Water
        water = 100
        used = 80 }
    processor Works { flow in used : Water
        flow out clean : Water
        flow out sludge : Sludge
        used = 80
        clean = 60
        sludge = 5 }
    processor Fields { flow in clean : Water
        flow in sludge : Sludge
        flow out back : Water
        clean = 60
        sludge = 5
        back = 10 }
    processor Sea { flow in back : Water }
}
exchange Town.Homes.used -> Town.Works.used
exchange Town.Works.clean -> Town.Fields.clean
exchange Town.Works.sludge -> Town.Fields.sludge
exchange Town.Fields.back -> Town.Works.used
exchange Town.Fields.back -> Town.Sea.back
selection Cycle of Town.*
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    assert [e["id"] for e in engines.listing()] == ["box", "loops", "account", "taken", "states", "clashes", "share", "brightway"]
    assert all(len(e["statement"]) == 6 for e in engines.listing())
    # Engines are reached through questions; a question no engine answers yet is still listed
    asked = {q["id"]: q for q in engines.questions()}
    assert asked["loops"]["engines"] == ["loops"] and asked["loops"]["scope"] == "part"
    assert asked["possible"]["engines"] == ["states"] and asked["possible"]["scope"] == "whole" and asked["preferred"]["engines"] == []
    assert {e["answers"] for e in engines.listing()} <= set(asked)
    # The engine is asked first what it accepts: a loop passes only through what both takes and gives
    can = engines.admitted(directory, "loops")
    assert can["admitted"] == ["Town.Fields", "Town.Works"]
    assert "has parts" in can["refused"]["Town"] and "no loop passes" in can["refused"]["Town.Sea"]
    answer = engines.ask(directory, "loops", {"selection": "Cycle"})
    assert answer["tables"][0]["rows"][0][:2] == ["Loop1", "Town.Fields, Town.Works"]
    assert answer["text"].startswith('selection Loop1 "A loop of 2 processors') and answer["text"].rstrip().endswith("of Town.Fields, Town.Works")
    told = answer["provenance"]
    assert told["question"] == "What loops are there?" and answer["shape"] == "structure"
    assert told["engine"] == "loops" and told["selection"] == {"selection": "Cycle"} and told["build"] == directory.name
    assert told["left_out"] == ["Town", "Town.Homes", "Town.Sea"] or told["left_out"] == ["Town.Homes", "Town.Sea"]
    # Too little for the engine is said, not answered
    import pytest
    with pytest.raises(engines.EngineError, match="at least 2"):
        engines.ask(directory, "loops", {"processors": ["Town.Works"]})
    # Taken literally: text under a comment of where it came from, which builds
    text = engines.literal(answer)
    assert text.startswith("\n# From Loops (native, ")
    (tmp_path / "m.nxm").write_text(path.read_text() + text)
    again = build(tmp_path / "m.nxm")
    assert again["build_id"], again["issues"]
    assert "Loop1" in {s["name"] for s in store.rows(store.read_table(store.build_dir(again["build_id"]), "selections"))}
    # Kept by reference, with the case study
    name = engines.keep(tmp_path, answer, "first look")
    listed = engines.kept(tmp_path)
    assert listed[0]["name"] == name and listed[0]["note"] == "first look" and "Loops (native" in listed[0]["from"]
    assert engines.kept(tmp_path, name)["tables"] == answer["tables"]
    assert engines.drop(tmp_path, name) == []
    # As one processor: the surrogate is a processor that can be written into a model
    box = engines.ask(directory, "box", {"paths": ["Town.Works", "Town.Fields"]}, {"name": "Reuse"})
    assert box["text"].startswith("processor Reuse {") and "flow in Water_in : Water" in box["text"]


def test_the_whole_model_as_a_problem_other_tools_read(tmp_path):
    from nexus_core import problem
    path = model(tmp_path, """
carrier Water [m3]
parameter cap = 120
processor Town {
    flow in water : Water
    processor Homes { flow in water : Water
        water = 100 }
    processor Works { flow in water : Water
        water = 30 }
}
limit Town.water <= cap [m3] "What the aquifer gives"
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    found = problem.view(directory)
    names = {v["id"]: v["name"] for v in found["variables"]}
    assert sorted(names.values()) == ["Town.Homes.water", "Town.Works.water", "Town.water"]
    whole = next(r for r in found["relations"] if r["rule"] == "part_sum")
    assert names[whole["target"]] == "Town.water" and whole["linear"] and whole["line"] > 0
    assert sorted(names[v] for v, c in whole["terms"] if c == 1.0) == ["Town.Homes.water", "Town.Works.water"]
    assert [(names[b["variable"]], b["op"], b["value"]) for b in found["bounds"]] == [("Town.water", "<=", 120.0)]
    assert found["counts"]["observed"] == 2 and found["parameters"] == {"cap": 120.0}
    # As a file other solvers read: equalities, the limit as a bound, each under its line of the model
    lp = problem.as_lp(found)
    assert "Subject To" in lp and " <= 120" in lp and "limit Town.water" in lp
    assert sum(line.startswith(" d") for line in lp.splitlines()) == 3
    # The reference solution is a point of it, and the limit it goes beyond is counted
    solve(directory, "base")
    report = problem.check(directory)
    assert report["holds"] == 3 and report["broken"] == [] and report["partial"] == [] and report["beyond"] == 1


def test_providers_that_speak_sdmx_and_comtrade(tmp_path, monkeypatch):
    """ILOSTAT and IMF are read by one reader of SDMX; Comtrade is asked period by period."""
    from nexus_core import catalogue, providers
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(providers, "COMTRADE_PAUSE", 0)
    asked = []

    def text(url, accept=None, tries=1):
        asked.append((url, accept, tries))
        return (OECD_DATA.replace("2021,,M", "2021,:,M") if "/data/" in url
                else OECD_STRUCTURE if "latest" in url else OECD_FLOWS)

    def json_of(url):
        asked.append((url, None, 1))
        if "reference" in url:
            return {"results": [{"id": "TOTAL", "text": "TOTAL - All", "parent": "#", "reporterCode": 724, "PartnerCode": 0},
                                {"id": "0401", "text": "0401 - Milk", "parent": "TOTAL"}]}
        year = url.rsplit("period=", 1)[1]
        return {"data": [{"reporterCode": 724, "partnerCode": 0, "cmdCode": "0401", "flowCode": "X", "period": year,
                          "primaryValue": 10.0 * int(year), "netWgt": 5.0, "isNetWgtEstimated": year == "2022"}]}
    monkeypatch.setattr(providers, "get_text", text)
    monkeypatch.setattr(providers, "get_json", json_of)

    # ILOSTAT: one keeper, so a dataset is its name alone; it is asked again when it refuses
    assert [r["code"] for r in catalogue.datasets("ilostat")["rows"]] == ["DSD_LAND@DF_LAND", "OTHER"]
    assert asked[-1][0] == "https://sdmx.ilo.org/rest/dataflow/ILO" and asked[-1][2] == 6
    table, url = providers.fetch("ilostat:DSD_LAND@DF_LAND", [("measure", "A_LAND"), ("startPeriod", "2019")])
    assert url.startswith("https://sdmx.ilo.org/rest/data/ILO,DSD_LAND@DF_LAND,/.A_LAND?") and "AllDimensions" in url
    # A value that is not a number is no value; of the columns sent along, only those said are kept
    assert table["value"].to_pylist() == [12023.57, 11869.7, None] and "UNIT_MULT" in table.column_names

    # IMF: several keepers, so "keeper,name"; asked in its own way
    assert catalogue.datasets("imf")["rows"][0]["code"] == "OECD.TAD,DSD_LAND@DF_LAND"
    table, url = providers.fetch("imf:OECD.TAD,DSD_LAND@DF_LAND", [("REF_AREA", "ESP"), ("time", "2020")])
    assert url == "https://api.imf.org/external/sdmx/2.1/data/OECD.TAD,DSD_LAND@DF_LAND/ESP.?endPeriod=2020&startPeriod=2020"
    assert asked[-1][1] == providers.SDMX_CSV_1 and table["time"].to_pylist() == ["2020"]
    assert table.column_names == ["REF_AREA", "MEASURE", "time", "value", "flag"]
    with pytest.raises(providers.FetchError, match="who keeps it"):
        providers.fetch("imf:IMTS", [])

    # Comtrade: one question per period, values and weights as a measure
    found = catalogue.structure("comtrade", "C/A/HS")
    assert [d["name"] for d in found["dimensions"]] == ["reporterCode", "partnerCode", "cmdCode", "flowCode", "measure", "time"]
    assert found["dimensions"][2]["codes"][1] == {"code": "0401", "title": "Milk", "parent": "TOTAL"}
    before = len(asked)
    table, url = providers.fetch("comtrade:C/A/HS", [("reporterCode", "724"), ("cmdCode", "0401"), ("startPeriod", "2021"),
                                                     ("endPeriod", "2022")])
    assert [a[0].rsplit("period=", 1)[1] for a in asked[before:]] == ["2021", "2022"] and "partnerCode=0" in url
    assert [(r["measure"], r["time"], r["value"], r["flag"]) for r in table.to_pylist()] == [
        ("USD", "2021", 20210.0, None), ("KG", "2021", 5.0, None), ("USD", "2022", 20220.0, None), ("KG", "2022", 5.0, "estimated")]
    with pytest.raises(providers.FetchError, match="needs the periods"):
        providers.fetch("comtrade:C/A/HS", [("reporterCode", "724"), ("cmdCode", "0401")])


def test_the_problem_is_of_the_model_as_compiled(tmp_path):
    """One processor tied to a table is specified; the members the table makes of it are what is solved."""
    from nexus_core import problem
    example = Path(__file__).resolve().parent.parent / "nexus_core" / "examples" / "dairy_region.nxm"
    result = build(example)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    found = problem.view(directory)
    assert found["expanded"] and found["populations"][0]["members"] == 200
    assert found["counts"]["specified"] == 13 and found["counts"]["variables"] == 13 + 200 * 5
    one = next(v for v in found["variables"] if v["name"] == "Region.Farms.F0001.milk")
    assert one["population"] == "Farms" and one["carrier"] == "Milk"
    # What a table feeds a member is observed, with the line of the model that says the feed
    fed = [r for r in found["relations"] if r["target"] == one["id"] and r["origin"] == "observed"]
    assert fed and fed[0]["text"].startswith("feed Farms.milk from FarmData") and fed[0]["line"] > 0
    # A sum over the population has every member as a term
    assert max(len(r.get("terms", [])) for r in found["relations"]) >= 200
    solve(directory, "base")
    report = problem.check(directory)
    assert report["holds"] == found["counts"]["relations"] and not report["broken"] and not report["partial"]
    # As specified only, when asked so: the members are counted and said to be left out
    short = problem.view(directory, expand=False)
    assert short["counts"]["variables"] == 13 and short["counts"]["left_out"] > 0 and not short["expanded"]


def values(directory, scenario="base"):
    """What a scenario came to, by the name of each variable written one by one."""
    from nexus_core import problem
    names = {v["id"]: v["name"] for v in problem.view(directory, scenario)["variables"]}
    return {names[r["var"]]: r["value"] for r in store.rows(store.read_table(directory / "results", scenario))
            if r["scope"] == "total" and r["resolution"] != "dismissed" and r["var"] in names and r["value"] == r["value"]}


def test_a_loop_is_solved_at_once(tmp_path):
    """Treated water goes to the fields and part of it comes back: nothing in the loop is ready first."""
    text = """
carrier Water [m3]
processor Town {
    processor Homes { flow out used : Water
        used = 80 }
    processor Works { flow in used : Water
        flow out clean : Water
        clean = 0.6 * used }
    processor Fields { flow in clean : Water
        flow out back : Water
        back = RETURN * clean }
}
exchange Town.Homes.used -> Town.Works.used
exchange Town.Works.clean -> Town.Fields.clean
exchange Town.Fields.back -> Town.Works.used
"""
    result = build(model(tmp_path, text.replace("RETURN", "0.25")))
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    summary = solve(directory, "base")
    assert summary["loops"] == {"solved": 1, "variables": 4, "open": 0} and summary["status"]["undetermined"] == 0
    got = values(directory)
    # used = 80 + 0.25 * 0.6 * used
    assert got["Town.Works.used"] == pytest.approx(80 / 0.85) and got["Town.Fields.back"] == pytest.approx(0.15 * 80 / 0.85)
    from nexus_core import problem
    report = problem.check(directory)
    assert not report["broken"] and report["open"] == 0

    # A loop that feeds itself whole and takes nothing from outside has no single solution: it is left, and said
    alone = text.replace("RETURN", "1").replace("clean = 0.6 * used", "clean = used").replace(
        "exchange Town.Homes.used -> Town.Works.used\n", "")
    result = build(model(tmp_path, alone))
    assert result["build_id"], result["issues"]
    summary = solve(store.build_dir(result["build_id"]), "base")
    assert summary["loops"]["solved"] == 0 and summary["loops"]["open"] == 1 and summary["status"]["undetermined"] == 4


def test_a_whole_waits_for_a_part_that_is_still_to_come_from_its_own_parts(tmp_path):
    """With a part missing far below, sums are made of the parts known from the bottom up, never a whole
    before a part of it that will follow."""
    path = model(tmp_path, """
carrier Land [ha]
processor Society {
    fund land : Land
    processor Fuel {
        fund land : Land
        processor Crops {
            fund land : Land
            processor Rape { fund land : Land }
            processor Palm { fund land : Land
                land = 7 }
        }
    }
    processor Food { fund land : Land
        land = 100 }
}
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    solve(directory, "base")
    got = values(directory)
    assert got["Society.Fuel.Crops.land"] == 7 and got["Society.Fuel.land"] == 7 and got["Society.land"] == 107


def test_the_account_of_a_loop_and_what_is_taken_up(tmp_path):
    from nexus_core import engines, loops
    path = model(tmp_path, """
carrier Water [m3]
carrier Energy [MJ]
carrier Land [ha]
processor Town {
    processor Homes { flow out used : Water
        used = 80 }
    processor Works { flow in used : Water
        flow in power : Energy
        flow out clean : Water
        flow out brine : Water
        clean = 0.6 * used
        brine = 0.1 * used
        power = 2 [MJ] per used }
    processor Fields { flow in clean : Water
        flow out back : Water
        fund land : Land
        land = 12
        back = 0.25 * clean }
}
exchange Town.Homes.used -> Town.Works.used
exchange Town.Works.clean -> Town.Fields.clean
exchange Town.Fields.back -> Town.Works.used
selection Reuse of Town.Works, Town.Fields
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    with pytest.raises(ValueError, match="not solved"):
        loops.account(directory)
    solve(directory, "base")
    found = loops.account(directory)
    assert found["loops"] == [{"name": "Reuse", "processors": ["Town.Fields", "Town.Works"], "carriers": ["Energy", "Land", "Water"]}]
    line = {(r["carrier"], r["line"]): r["value"] for r in found["rows"]}
    takes = 80 / 0.85                       # what the works take: 80 and what comes back
    assert line[("Water", "enters")] == 80 and line[("Water", "goes between")] == pytest.approx(0.75 * takes)
    # Of what the two take, what had been in the loop before; as a share, the cycling index
    assert line[("Water", "cycling")] == pytest.approx(0.15)
    assert line[("Water", "comes back")] == pytest.approx(0.15 * 1.6 * takes)
    assert line[("Water", "met inside")] == pytest.approx(0.75 * takes / (1.6 * takes))
    # The brine is given to nobody; the rest that enters is used up or kept
    assert line[("Water", "goes nowhere")] == pytest.approx(0.1 * takes)
    assert line[("Water", "used up or kept")] == pytest.approx(80 - 0.1 * takes)
    # What closing the loop takes: energy enters and nothing of it comes back; land is held
    assert line[("Energy", "enters")] == pytest.approx(2 * takes) and ("Energy", "comes back") not in line
    assert line[("Land", "holds")] == 12
    gone = {(o["processor"], o["interface"]): o for o in found["outflows"]}
    assert gone[("Town.Works", "brine")]["share taken"] == 0 and gone[("Town.Works", "brine")]["goes nowhere"] == pytest.approx(0.1 * takes)
    assert gone[("Town.Homes", "used")]["share taken"] == 1 and gone[("Town.Homes", "used")]["taken by"] == "Town.Works"
    # Asked as questions: the engine says first what it accepts
    can = engines.admitted(directory, "account")
    assert can["admitted"] == ["Town.Fields", "Town.Works"] and can["refused"]["Town.Homes"] == "It is in no loop"
    answer = engines.ask(directory, "account", {"selection": "Reuse"})
    assert answer["provenance"]["question"].startswith("How far does this loop close") and "15%" in answer["summary"]
    answer = engines.ask(directory, "taken", {"paths": ["Town.*"]})
    assert answer["summary"] == "4 outflows; 1 go nowhere in the model, wholly or in part"


def test_the_states_that_are_possible_and_the_statements_that_clash(tmp_path):
    from nexus_core import engines, possible
    text = """
carrier Water [m3]
processor Town {
    flow in water : Water
    processor Homes { flow in water : Water
        water = 100 }
    processor Works { flow in water : Water }
    processor Fields { flow in water : Water }
}
limit Town.water <= 180 [m3] "What the aquifer gives"
limit Town.Fields.water >= 30 [m3] "What the crops need at least"
"""
    result = build(model(tmp_path, text))
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    solve(directory, "base")
    found = possible.states(directory)
    assert found["exists"]
    ranges = {r["variable"]: r for r in found["ranges"]}
    # Not a best value: how far each can go while the rest holds, and what stops it there
    assert (ranges["Town.Fields.water"]["low"], ranges["Town.Fields.water"]["high"]) == (30, 80)
    assert "Town.Fields.water >= 30" in ranges["Town.Fields.water"]["held low by"]
    assert "Town.water <= 180" in ranges["Town.Fields.water"]["held high by"]
    assert (ranges["Town.Works.water"]["low"], ranges["Town.Works.water"]["high"]) == (0, 50)
    assert ranges["Town.Works.water"]["held low by"] == "amounts are not negative"
    assert ranges["Town.Homes.water"]["one value"] and (ranges["Town.water"]["low"], ranges["Town.water"]["high"]) == (130, 180)
    # Observed values let move: the homes too
    loose = {r["variable"]: r for r in possible.states(directory, tolerance=0.1)["ranges"]}
    assert (loose["Town.Homes.water"]["low"], loose["Town.Homes.water"]["high"]) == pytest.approx((90, 110))
    # Read through a part of the model
    answer = engines.ask(directory, "states", {"processors": ["Town.Fields"]})
    assert [r[:5] for r in answer["tables"][0]["rows"]] == [["Town.Fields", "water", "Water", 30.0, 80.0]]
    assert answer["shape"] == "ranges" and answer["summary"].startswith("A state exists")
    assert engines.ask(directory, "clashes", {})["summary"] == "All 4 statements can hold together"

    # The crops need more than there is: no state, and the smallest set of statements that says why
    result = build(model(tmp_path, text.replace(">= 30", ">= 90")))
    directory = store.build_dir(result["build_id"])
    solve(directory, "base")
    assert not possible.states(directory)["exists"]
    found = possible.clashes(directory)
    assert len(found["clashes"]) == 1 and found["clashes"][0]["smallest"]
    said = sorted(s["statement"] for s in found["clashes"][0]["statements"])
    assert len(said) == 4 and any("Town.Fields.water >= 90" in s for s in said) and any("Town.water <= 180" in s for s in said)
    assert next(s for s in found["clashes"][0]["statements"] if "Homes" in s["statement"])["says"] == 100
    answer = engines.ask(directory, "clashes", {})
    assert answer["summary"].startswith("1 sets of statements cannot hold together") and len(answer["tables"][0]["rows"]) == 4
    assert "No state satisfies them all" in engines.ask(directory, "states", {})["summary"]


def test_a_limit_shared_among_those_who_claim_it(tmp_path):
    """The classic of the Talmud: 100, 200 and 300 are claimed of 200."""
    from nexus_core import engines, sharing
    import numpy as np
    claims = np.array([100.0, 200.0, 300.0])
    assert sharing.proportional(200, claims).round(2).tolist() == [33.33, 66.67, 100.0]
    assert sharing.equal_awards(200, claims).round(2).tolist() == [66.67, 66.67, 66.67]
    assert sharing.equal_losses(200, claims).round(2).tolist() == [0.0, 50.0, 150.0]
    assert sharing.talmud(200, claims).tolist() == [50.0, 75.0, 75.0]
    assert sharing.talmud(100, claims).round(2).tolist() == [33.33, 33.33, 33.33]
    assert sharing.talmud(300, claims).tolist() == [50.0, 100.0, 150.0]
    path = model(tmp_path, """
carrier Water [m3]
processor Town {
    flow in water : Water
    processor Homes { flow in water : Water
        water = 100 }
    processor Works { flow in water : Water
        water = 200 }
    processor Fields { flow in water : Water
        water = 300 }
}
limit Town.water <= 200 [m3] "What the aquifer gives"
limit Town.Homes.water <= 150 [m3] "The pipe to the homes"
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    solve(directory, "base")
    found = {l["variable"]: l for l in sharing.shares(directory)["limits"]}
    town = found["Town.water"]
    assert town["there is"] == 200 and town["claimed"] == 600 and town["short"] == 400
    got = {c["claimant"]: c for c in town["claimants"]}
    assert [got[n]["Talmud"] for n in ("Town.Homes.water", "Town.Works.water", "Town.Fields.water")] == [50, 75, 75]
    assert got["Town.Fields.water"]["equal losses"] == 150 and got["Town.Homes.water"]["equal awards"] == pytest.approx(200 / 3)
    assert "nobody to share among" in found["Town.Homes.water"]["why"]
    answer = engines.ask(directory, "share", {})
    assert answer["shape"] == "split" and "1 with less than is claimed" in answer["summary"]
    assert len(answer["tables"][1]["rows"]) == 3 and answer["tables"][1]["columns"][3:7] == list(sharing.RULES)


def test_each_system_sees_the_others_as_outside(tmp_path):
    """Two systems in one model: what sits in one is external to the other, and the other way round."""
    path = model(tmp_path, """
carrier Land [ha]
processor Spain { system Spain
    fund land : Land
    land = 100 }
processor France { system France
    fund land : Land
    land = 40 }
boundary processor Abroad { system Spain
    fund land : Land
    land = 7 }
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    where = {r["system"]: r for r in solve(directory, "base")["where"] if r["carrier"] == "Land"}
    assert (where["Spain"]["internal"], where["Spain"]["external"]) == (100, 47)
    assert (where["France"]["internal"], where["France"]["external"]) == (40, 107)
    # One system, or none named: one account, as before
    alone = build(model(tmp_path, "carrier Land [ha]\nprocessor Spain { fund land : Land\n    land = 100 }\n"))
    assert [r["system"] for r in solve(store.build_dir(alone["build_id"]), "base")["where"]] == [""]


def test_who_accepts_which_way():
    """Stakeholders frame indicators with traffic lights; nothing is weighed."""
    from nexus_core import saved
    columns = [{"model": "desalination"}, {"model": "wells"}, {"model": "saving"}]
    said = [
        [(["WaterBoard"], "red", "energy_per_m3"), (["Farmers"], "green", "aquifer_share"), (["Residents"], "green", "RightToWater")],
        [(["WaterBoard"], "green", "energy_per_m3"), (["Farmers"], "red", "aquifer_share"), (["Residents"], "green", "RightToWater")],
        [(["WaterBoard"], "green", "energy_per_m3"), (["Farmers"], "amber", "aquifer_share"), (["Residents"], "red", "RightToWater")],
    ]
    found = saved.accepted(columns, said)
    who = {r["stakeholder"]: [c["verdict"] for c in r["cells"]] for r in found["stakeholders"]}
    assert who == {"Farmers": ["accepts", "rejects", "tolerates"], "Residents": ["accepts", "accepts", "rejects"],
                   "WaterBoard": ["rejects", "accepts", "accepts"]}
    assert [o["verdict"] for o in found["overall"]] == ["rejected", "rejected", "rejected"]
    assert found["overall"][0]["by"] == ["WaterBoard"]
    # No way is accepted by all, and no two of them have a way in common that the third also takes;
    # pairs that share a way do not clash
    assert [c["why"] for c in found["clashes"]] == ["any two of them have a way in common, but no way suits them all"]
    # Take the saving way out: the farmers and the water board have no way in common
    two = saved.accepted(columns[:2], said[:2])
    assert [c["between"] for c in two["clashes"]] == [["Farmers", "WaterBoard"]]
    assert two["clashes"][0]["over"] == ["aquifer_share", "energy_per_m3"]
    # A way nobody rejects
    said[2][2] = (["Residents"], "green", "RightToWater")
    assert [o["verdict"] for o in saved.accepted(columns, said)["overall"]] == ["rejected", "rejected", "tolerated"]


def test_a_matrix_of_local_indicators_and_of_what_is_said_of_processors(tmp_path):
    """A local indicator may read another; a matrix column may be something said of the processor."""
    path = model(tmp_path, """
carrier Land [ha]
carrier Food [t]
processor Region {
    processor Upper {
        @soil = "good"
        @altitude = 800
        fund land : Land
        flow out food : Food
        land = 10
        food = 40 }
    processor Lower {
        @soil = "poor"
        @altitude = 100
        fund land : Land
        flow out food : Food
        land = 20
        food = 30 }
}
indicator yield local = food / land [t/ha]
indicator yield_gap local = 5 - yield
indicator per_metre local = yield / altitude
matrix Farms of Region.* { yield, yield_gap, per_metre, soil, altitude, land }
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    solve(directory, "base")
    import json
    matrix = json.loads((directory / "results" / "base.matrices.json").read_text())[0]
    assert matrix["columns"] == ["yield", "yield_gap", "per_metre", "soil", "altitude", "land"]
    rows = {r["processor"]: r["values"] for r in matrix["rows"]}
    assert rows["Region.Upper"] == [4.0, 1.0, 0.005, "good", 800.0, 10.0]
    assert rows["Region.Lower"] == [1.5, 3.5, 0.015, "poor", 100.0, 20.0]
    from nexus_core import sheets
    kinds = [s["kind"] for s in sheets.SHEETS]
    assert kinds.index("matrices") == kinds.index("indicators") + 1


def test_a_comment_starts_with_a_hash(tmp_path):
    """# to the end of the line; the older // is still read; what is between quotes is not a comment."""
    path = model(tmp_path, """
# A town and its land
carrier Land [ha]     # in hectares
// the older mark is still read
processor Town "A place # with a hash in its words" {
    fund land : Land   # what it holds
    land = 12
}
/* and several
   lines */
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    solve(directory, "base")
    assert values(directory) == {"Town.land": 12}
    town = next(p for p in store.rows(store.read_table(directory, "processors")) if p["name"] == "Town")
    assert town["description"] == "A place # with a hash in its words"


def test_a_selection_of_interfaces_and_of_exchanges(tmp_path):
    path = model(tmp_path, """
carrier Water [m3]
carrier Rain in Water [m3]
carrier Food [t]
processor Region {
    processor Farm { flow in rain : Rain
        flow in tap : Water
        flow out food : Food
        fund crew : Food
        rain = 30
        tap = 10
        food = 4 }
    processor Town { flow in tap : Water
        flow in food : Food
        tap = 50 }
}
processor Abroad { flow in food : Food }
exchange Region.Farm.food -> Region.Town.food share 0.75
exchange Region.Farm.food -> Abroad.food rest
selection Thirst "Water taken" interfaces of Region..* where direction == "in" and of("Water")
selection Sold exchanges of Region..* where leaving
selection Kept exchanges of Region..* where inside and of("Food")
indicator water_taken = total(Thirst) [m3]
indicator how_many = count(Thirst)
""")
    result = build(path)
    assert result["build_id"], result["issues"]
    directory = store.build_dir(result["build_id"])
    declared = {s["name"]: s for s in store.rows(store.read_table(directory, "selections"))}
    assert declared["Thirst"]["elements"] == "interfaces"
    assert declared["Thirst"]["names"] == "Region.Farm.rain; Region.Farm.tap; Region.Town.tap" and declared["Thirst"]["size"] == 3
    assert declared["Sold"]["names"] == "Region.Farm.food -> Abroad.food" and declared["Sold"]["elements"] == "exchanges"
    assert declared["Kept"]["names"] == "Region.Farm.food -> Region.Town.food"
    told = {i["name"]: i["value"] for i in solve(directory, "base")["indicators"]}
    assert told == {"water_taken": 90, "how_many": 3}
    from nexus_core import selections, sheets
    part = selections.resolve(directory, {"selection": "Sold"})
    assert part["elements"] == {"kind": "exchanges", "names": ["Region.Farm.food -> Abroad.food"]}
    assert part["members"] == ["Abroad", "Region.Farm"]
    read = sheets.read(path.read_text())["selections"]
    assert [r["elements"] for r in read] == ["interfaces", "exchanges", "exchanges"]
    assert sheets.write(path.read_text(), None, "selections", read) == path.read_text()


def test_datasets_are_looked_for_at_every_provider(tmp_path, monkeypatch):
    """One search over all the providers whose lists are kept, whatever the case of the letters."""
    from nexus_core import catalogue, providers
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("NIS_FADN", str(tmp_path / "fadn"))

    def text(url, accept=None, tries=1):
        return OECD_FLOWS
    monkeypatch.setattr(providers, "get_text", text)
    monkeypatch.setattr(providers, "get_json", lambda url: {"result": {"count": 0, "results": []}})
    # Nothing listed yet: nothing is asked of anybody, and it is said which are not listed
    found = catalogue.datasets("all", "land")
    assert found["rows"] == [] and "OECD" in found["not_listed"] and "ILOSTAT (labour, International Labour Organization)" in found["not_listed"]
    catalogue.datasets("oecd")
    catalogue.datasets("ilostat")
    found = catalogue.datasets("all", "AGRICULTURAL LAND")
    assert {(r["provider"], r["code"]) for r in found["rows"]} == {("oecd", "OECD.TAD,DSD_LAND@DF_LAND"), ("ilostat", "DSD_LAND@DF_LAND")}
    assert found["total"] == 2 and found["counts"]["oecd"] == 1 and "OECD" not in found["not_listed"]
    assert catalogue.datasets("all", "agricultural land")["total"] == 2
    assert catalogue.datasets("all", "nothing of the kind")["rows"] == []


def test_what_falls_outside_where_a_description_holds_is_told(tmp_path):
    """An archetype measured on farms of some sizes, in some years, says so; what is made of it beyond is told."""
    (tmp_path / "farms.csv").write_text("farm,land\na,5\nb,150\nc,3000\n")
    (tmp_path / "lib.nxm").write_text("""
        valid at 2015..2018 "The years of the survey"
        valid in "Almeria"
        carrier Land [ha]
        carrier Water [m3]
        archetype processor Greenhouse {
            fund land : Land [ha]
            flow in water : Water [m3]
            water = 4580 * land
            valid land [10, 500] [ha] "The farms of the survey"
        }
        archetype processor Orchard {
            fund land : Land [ha]
            valid at 2020..2022
            valid land (0, 0.2] [km**2]
        }
        """)
    path = model(tmp_path, """
        import "lib.nxm"
        source Farms table "farms.csv"
        processor Region {
            fund land : Land [ha]
            flow in water : Water [m3]
            valid water [0, 1000000]
        }
        population Farms_ of Greenhouse from Farms key "farm" in Region
        feed Farms_ from Farms key "farm" at 2020 { land = column "land" }
        instance Trees of Orchard sized by Region.land per land scale 0.01 in Region
        """)
    result = build(path)
    assert result["build_id"], result["issues"]
    # The years are known when building: the archetype of the file's years is used in another
    assert [i["message"] for i in result["issues"] if i["severity"] == "warning"] == [
        "'Greenhouse' is said to hold at 2015..2018; 'Region.Farms_' uses it at 2020"]
    directory = store.build_dir(result["build_id"])
    validity = store.rows(store.read_table(directory, "validity"))
    assert sorted((r["kind"], r["where"].split(",")[0]) for r in validity) == [
        ("place", "Region.Farms_"), ("place", "Region.Trees"), ("size", "Region"), ("size", "Region"),
        ("size", "Region.Farms_"), ("size", "Region.Farms_"), ("size", "Region.Trees"), ("size", "Region.Trees"),
        ("years", "Region.Farms_"), ("years", "Region.Trees")]
    summary = solve(directory)
    # Nothing is held back: all is computed, and what is outside is said
    assert summary["status"]["undetermined"] == 0
    outside = {(o["kind"], o["interface"] or o["where"].split(",")[0], o["holds"]): o for o in summary["outside_scope"]}
    assert set(outside) == {("size", "Farms_::land", ">= 10"), ("size", "Farms_::land", "<= 500"),
                            ("size", "Trees::land", "<= 20"), ("size", "Region.water", "<= 1e+06"),
                            ("years", "Region.Farms_", "2015..2018")}
    big = outside["size", "Farms_::land", "<= 500"]
    assert (big["value"], big["members"], big["description"], big["file"]) == (3000, 1, "The farms of the survey", "lib.nxm")
    assert summary["scope"]["outside"] == 5 and summary["scope"]["places"] == [
        ("Region.Farms_, made from 'Greenhouse'", "Almeria"), ("Region.Trees, made from 'Orchard'", "Almeria")]


def test_what_an_exchange_is_asked_against_what_its_ends_can_count_on(tmp_path):
    """A ceiling, a floor and a cut on exchanges: nothing is held back, what is asked beyond is told."""
    (tmp_path / "old.nxm").write_text("carrier X [kg]\n")
    path = model(tmp_path, """
        framing "Can the plant run on the cable?" by "The board" after "old.nxm" because "The cable was missing"
        carrier Water [m3]
        carrier Energy [MJ]
        parameter demand = 40000
        parameter contract = 400 "What the cable is contracted for, in GJ"
        processor Plant {
            flow out water : Water
            flow in energy : Energy
            water = demand
            energy = 14 * water
        }
        boundary processor Grid { flow out energy : Energy }
        processor Town { flow in water : Water }
        exchange Grid.energy -> Plant.energy origin 1
        exchange Plant.water -> Town.water share 1
        commitment Grid.energy -> Plant.energy most contract [GJ] cut in NoCable "The cable contract"
        commitment Plant.water -> Town.water least 50000 "The town pays for this much"
        scenario NoCable "The cable fails" { demand = 40000 }
        scenario Less { demand = 20000 }
        """)
    result = build(path)
    assert result["build_id"] and not [i for i in result["issues"] if i["severity"] != "info"], result["issues"]
    directory = store.build_dir(result["build_id"])
    assert [(f["after"], f["after_why"]) for f in store.rows(store.read_table(directory, "framing"))] == [
        ("old.nxm", "The cable was missing")]
    summary = solve(directory)
    # All is computed as asked: 560 000 MJ through a cable contracted for 400 000
    assert summary["status"]["undetermined"] == 0 and summary["commitments"] == {"stated": 2, "not_met": 2, "cut": []}
    cable, town = summary["unmet"]
    assert (cable["exchange"], cable["asked"], cable["most"], cable["short"], cable["unit"], cable["cut"]) == (
        "Grid.energy -> Plant.energy", 560000, 400000, 160000, "MJ", False)
    assert (town["asked"], town["least"], town["idle"], town["short"]) == (40000, 50000, 10000, 0)
    # Half the demand fits the cable, and is further under what the town pays for
    less = solve(directory, "Less")["unmet"]
    assert [(u["exchange"], u["idle"]) for u in less] == [("Plant.water -> Town.water", 30000)]
    # Cut: nothing of what is asked can be counted on
    cut = solve(directory, "NoCable")
    assert cut["commitments"]["cut"] == ["Grid.energy -> Plant.energy"]
    assert (cut["unmet"][0]["short"], cut["unmet"][0]["most"], cut["unmet"][0]["share"], cut["unmet"][0]["cut"]) == (560000, 0, 1, True)
    wrong = build(model(tmp_path, """
        carrier Water [m3]
        processor A { flow out w : Water }
        processor B { flow in w : Water }
        commitment A.w -> B.w most 3
        """))
    assert [i["message"] for i in wrong["issues"] if i["severity"] == "error"] == ["There is no exchange A.w -> B.w to commit"]
