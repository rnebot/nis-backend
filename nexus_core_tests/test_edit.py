"""Diagram edits written back into the text."""
from pathlib import Path

import pytest

from nexus_core.build import build
from nexus_core.edit import EditError, apply

EXAMPLES = Path(__file__).parent.parent / "nexus_core" / "examples"
REGION = (EXAMPLES / "dairy_region.nxm").read_text()


@pytest.fixture(autouse=True)
def local_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("NIS_CACHE", str(tmp_path / "cache"))


def builds(text):
    """The text builds without errors, beside the tables of the examples."""
    result = build(EXAMPLES / "dairy_region.nxm", text)
    assert result["build_id"], [i for i in result["issues"] if i["severity"] == "error"]
    return result


def test_add_processor_at_top_and_inside():
    text = apply(REGION, [{"op": "add_processor", "name": "Slaughterhouse"},
                          {"op": "add_processor", "name": "Pasture", "parent": "Region"},
                          {"op": "add_processor", "name": "Plots", "parent": "Region.Pasture",
                           "boundary": True}])
    assert "\nprocessor Slaughterhouse {\n}\n" in text
    assert "    processor Pasture {\n        boundary processor Plots {\n        }\n    }\n}" in text
    before = builds(REGION)["meta"]["counts"]["processors"]
    assert builds(text)["meta"]["counts"]["processors"] == before + 3


def test_add_processor_refuses_duplicates_and_bad_names():
    with pytest.raises(EditError, match="exists already"):
        apply(REGION, [{"op": "add_processor", "name": "Digester"}])
    with pytest.raises(EditError, match="not a name"):
        apply(REGION, [{"op": "add_processor", "name": "two words"}])


def test_add_interface_and_exchange():
    text = apply(REGION, [
        {"op": "add_carrier", "name": "Heat", "unit": "MJ"},
        {"op": "add_processor", "name": "Boiler"},
        {"op": "add_interface", "node": "Boiler", "role": "flow", "direction": "in",
         "name": "gas", "carrier": "Energy", "unit": "GJ"},
        {"op": "add_interface", "node": "Boiler", "role": "flow", "direction": "out",
         "name": "heat", "carrier": "Heat"},
        {"op": "add_exchange", "provider": {"node": "Digester", "interface": "biogas"},
         "receiver": {"node": "Boiler", "interface": "gas"}, "kind": "share", "weight": "0.5"},
    ])
    assert "carrier Energy [MJ]\ncarrier Heat [MJ]\n" in text
    assert "processor Boiler {\n    flow in gas : Energy [GJ]\n    flow out heat : Heat\n}" in text
    assert "exchange Digester.biogas -> Boiler.gas share 0.5\n" in text
    builds(text)


def test_exchange_from_a_population_uses_its_own_form():
    text = apply(REGION, [{"op": "add_processor", "name": "Shop"},
                          {"op": "add_interface", "node": "Shop", "role": "flow", "direction": "in",
                           "name": "milk", "carrier": "Milk"},
                          {"op": "add_exchange", "provider": {"node": "Region.Farms", "interface": "milk"},
                           "receiver": {"node": "Shop", "interface": "milk"}}])
    assert "exchange Farms::milk -> Shop.milk\n" in text


def test_interface_added_to_a_population_goes_to_its_archetype():
    text = apply(REGION, [{"op": "add_interface", "node": "Region.Farms", "role": "fund",
                           "name": "barn", "carrier": "Land"}])
    assert "    flow out manure : Manure [t]\n    fund barn : Land\n\n    feed = 6.5" in text


def line_of(text, start):
    return next(i for i, line in enumerate(text.split("\n"), 1) if line.startswith(start))


def test_set_exchange_weight():
    line = line_of(REGION, "exchange Farms::manure -> Digester.manure")
    text = apply(REGION, [{"op": "set_exchange", "line": line, "kind": "share", "weight": "0.25"}])
    assert "exchange Farms::manure -> Digester.manure share 0.25\n" in text
    text = apply(text, [{"op": "set_exchange", "line": line, "kind": "origin", "weight": "soy_share"}])
    assert "exchange Farms::manure -> Digester.manure origin soy_share\n" in text
    text = apply(text, [{"op": "set_exchange", "line": line, "weight": ""}])
    assert "exchange Farms::manure -> Digester.manure\n" in text
    with pytest.raises(EditError, match="would not parse"):
        apply(REGION, [{"op": "set_exchange", "line": line, "weight": "1 +"}])


def test_rename_processor_follows_every_reference():
    text = apply(REGION, [{"op": "rename", "node": "Region.OwnCrops", "name": "Maize"},
                          {"op": "rename", "node": "Region", "name": "Valley"}])
    assert "OwnCrops" not in text and "Region." not in text
    assert "exchange Valley.Maize.feed -> Valley.feed origin 1 - soy_share" in text
    assert "indicator CropLandShare = Valley.Maize.land / Valley.land" in text
    assert "population Farms of DairyFarmUnit from FarmList key \"farm\" in Valley" in text
    assert "# --- The region" in text, "comments stay"
    builds(text)


def test_rename_population_and_archetype():
    text = apply(REGION, [{"op": "rename", "node": "Region.Farms", "name": "Holdings"},
                          {"op": "rename", "node": "DairyFarmUnit", "name": "Unit"}])
    assert "population Holdings of Unit from" in text
    assert "feed Holdings from FarmData" in text
    assert "exchange Holdings::milk -> DairyPlant.milk" in text
    builds(text)


def test_rename_interface_follows_quantities_exchanges_and_indicators():
    text = apply(REGION, [{"op": "rename_interface", "node": "Digester", "interface": "biogas",
                           "name": "gas"}])
    assert "flow out gas : Energy [GJ]\n    gas = biogas_yield * manure [MJ]" in text
    assert "indicator BiogasPerCow = Digester.gas / Region.herd" in text
    builds(text)


def test_rename_interface_of_an_archetype_follows_instances_and_feeds():
    text = apply(REGION, [{"op": "rename_interface", "node": "Region.Farms", "interface": "milk",
                           "name": "raw_milk"}])
    assert "flow out raw_milk   : Milk [L]" in text
    assert "raw_milk = 7000 [L] per herd" in text
    assert "exchange Farms::raw_milk -> DairyPlant.milk" in text
    assert "    raw_milk = column \"milk_per_head\"" in text
    assert "flow in milk : Milk [m**3]" in text, "the interface of the same name elsewhere stays"
    assert "indicator MilkPerCow = Region.milk" in text


def test_rename_refuses_a_name_in_use():
    with pytest.raises(EditError, match="exists already"):
        apply(REGION, [{"op": "rename", "node": "Digester", "name": "Region"}])
    with pytest.raises(EditError, match="already"):
        apply(REGION, [{"op": "rename_interface", "node": "Region", "interface": "herd", "name": "land"}])


def test_delete_exchange_and_processor_with_its_exchanges():
    line = line_of(REGION, "exchange SoyImports.feed")
    text = apply(REGION, [{"op": "delete", "items": [{"exchange": line}]}])
    assert "exchange SoyImports.feed" not in text and "exchange Region.OwnCrops.feed" in text
    text = apply(REGION, [{"op": "delete", "items": [{"node": "Region.Fields"}, {"node": "DairyPlant"}]}])
    assert "Fields" not in text and "DairyPlant" not in text
    assert "exchange Farms::manure -> Digester.manure" in text
    assert "\n\n\n" not in text
    builds(text)


def test_delete_interface_takes_its_quantities_and_exchanges():
    text = apply(REGION, [{"op": "delete", "items": [{"node": "Region.Farms", "interface": "manure"}]}])
    assert "manure = manure_per_head" not in text
    assert "exchange Farms::manure" not in text
    assert "flow in  manure : Manure [t]" in text, "other processors keep theirs"
    text = apply(REGION, [{"op": "delete", "items": [{"node": "Region.Farms", "interface": "land"}]}])
    assert "land = column" not in text and "herd = column" in text


def test_delete_refuses_what_a_population_needs():
    with pytest.raises(EditError, match="delete it first"):
        apply(REGION, [{"op": "delete", "items": [{"node": "DairyFarmUnit"}]}])
    text = apply(REGION, [{"op": "delete", "items": [{"node": "Region.Farms"}]}])
    assert "population" not in text.split("# --- Model construction")[1].split("# ---")[0]
    assert "feed Farms" not in text and "Farms::" not in text


def test_start_from_an_empty_text():
    text = apply("", [{"op": "add_carrier", "name": "Water", "unit": "m3"},
                      {"op": "add_processor", "name": "Well"},
                      {"op": "add_interface", "node": "Well", "role": "flow", "direction": "out",
                       "name": "water", "carrier": "Water"}])
    assert text == "carrier Water [m3]\n\nprocessor Well {\n    flow out water : Water\n}\n"


def test_unknown_node_and_operation():
    with pytest.raises(EditError, match="not in the text"):
        apply(REGION, [{"op": "rename", "node": "Nowhere", "name": "X"}])
    with pytest.raises(EditError, match="Unknown operation"):
        apply(REGION, [{"op": "explode"}])
    with pytest.raises(EditError, match="not complete"):
        apply(REGION, [{"op": "rename", "node": "Digester"}])


def test_service_edits_text_and_says_why_not(tmp_path, monkeypatch):
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path / "workspace"))
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    client = TestClient(app)
    done = client.post("/api/edit", json={"text": REGION, "operations": [
        {"op": "add_processor", "name": "Shop"}]})
    assert done.status_code == 200 and "processor Shop {" in done.json()["text"]
    refused = client.post("/api/edit", json={"text": REGION, "operations": [
        {"op": "add_processor", "name": "Digester"}]})
    assert refused.status_code == 422 and "exists already" in refused.json()["detail"]


# -- imported files -------------------------------------------------------------

LIBRARY_MODEL = (EXAMPLES / "dairy_with_library.nxm").read_text()
LIBRARY_PATH = EXAMPLES / "dairy_with_library.nxm"


def test_imported_items_are_not_changed():
    for operations in ([{"op": "rename", "node": "DairyFarmUnit", "name": "Unit"}],
                       [{"op": "add_interface", "node": "Region.Farms", "role": "flow", "direction": "out",
                         "name": "whey", "carrier": "Milk"}],
                       [{"op": "rename_interface", "node": "Region.Farms", "interface": "milk", "name": "m"}],
                       [{"op": "delete", "items": [{"node": "Region.Farms", "interface": "milk"}]}],
                       [{"op": "delete", "items": [{"exchange": 3, "file": "libraries/dairy.nxm"}]}]):
        with pytest.raises(EditError, match="libraries/dairy.nxm'; change it there"):
            apply(LIBRARY_MODEL, operations, LIBRARY_PATH)
    with pytest.raises(EditError, match="exists already"):
        apply(LIBRARY_MODEL, [{"op": "add_carrier", "name": "Milk"}], LIBRARY_PATH)


def test_own_items_change_beside_imported_ones():
    text = apply(LIBRARY_MODEL, [
        {"op": "add_processor", "name": "Cheese"},
        {"op": "add_interface", "node": "Cheese", "role": "flow", "direction": "in", "name": "milk",
         "carrier": "Milk"},
        {"op": "add_exchange", "provider": {"node": "Region.Farms", "interface": "milk"},
         "receiver": {"node": "Cheese", "interface": "milk"}},
        {"op": "rename", "node": "Region.Farms", "name": "Holdings"}], LIBRARY_PATH)
    assert "exchange Holdings::milk -> Cheese.milk" in text
    assert "feed Holdings from Farms2020" in text
    result = build(LIBRARY_PATH, text)
    assert result["build_id"], [i for i in result["issues"] if i["severity"] == "error"]


def test_text_with_imports_needs_its_file():
    with pytest.raises(EditError, match="imported by the model cannot be read"):
        apply(LIBRARY_MODEL, [{"op": "add_processor", "name": "Cheese"}])


def test_case_studies_are_listed_made_changed_and_taken_away(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    root = tmp_path / "workspace"
    monkeypatch.setenv("NIS_WORKSPACE", str(root))
    client = TestClient(app)
    listed = client.get("/api/cases").json()
    # The examples, loose in a new workspace, become case studies with what they read beside them
    region = next(c for c in listed if c["id"] == "dairy_region")
    assert region["main_path"] == "dairy_region/dairy_region.nxm" and region["tables"] == 2
    assert (root / "dairy_with_library" / "libraries" / "dairy.nxm").is_file()
    assert not (root / "dairy_region.nxm").exists()
    built = client.post("/api/build", json={"path": region["main_path"]}).json()
    assert built["build_id"], built["issues"]

    made = client.post("/api/cases", json={"name": "Water of an island", "description": "A try"}).json()
    assert made["id"] == "Water_of_an_island" and [f["name"] for f in made["files"]] == ["model.nxm"]
    assert client.post("/api/cases", json={"name": "Water of an island"}).status_code == 422
    client.put("/api/files/Water_of_an_island/parts.nxm", json={"text": "carrier Water [m3]\n"})
    changed = client.put("/api/cases/Water_of_an_island", json={"description": "Changed"}).json()
    assert changed["description"] == "Changed" and changed["models"] == 2
    assert client.delete("/api/files/Water_of_an_island/model.nxm").status_code == 400
    assert client.delete("/api/files/Water_of_an_island/parts.nxm").status_code == 200
    gone = client.delete("/api/cases/Water_of_an_island").json()
    assert (root / gone["trash"] / "model.nxm").is_file()
    assert client.get("/api/cases/Water_of_an_island").status_code == 404


def test_carriers_are_made_kinds_of_others_renamed_and_deleted():
    from nexus_core import edit
    text = """carrier Feed [t]
carrier Soy [t]
carrier Milk [L]
processor Farm {
    flow in soy : Soy
}
"""
    text = edit.apply(text, [{"op": "set_broader", "carrier": "Soy", "broader": "Feed"}])
    assert "carrier Soy in Feed [t]" in text
    with pytest.raises(edit.EditError, match="kind of itself"):
        edit.apply(text, [{"op": "set_broader", "carrier": "Feed", "broader": "Soy"}])
    text = edit.apply(text, [{"op": "rename_carrier", "carrier": "Soy", "name": "Soya"}])
    assert "carrier Soya in Feed [t]" in text and "flow in soy : Soya" in text
    text = edit.apply(text, [{"op": "rename_carrier", "carrier": "Feed", "name": "Fodder"}])
    assert "carrier Soya in Fodder [t]" in text
    with pytest.raises(edit.EditError, match="is used in line"):
        edit.apply(text, [{"op": "delete_carrier", "carrier": "Soya"}])
    text = edit.apply(text, [{"op": "delete_carrier", "carrier": "Milk"},
                             {"op": "set_broader", "carrier": "Soya", "broader": ""},
                             {"op": "add_carrier", "name": "Maize", "unit": "t", "broader": "Fodder"}])
    assert "Milk" not in text and "carrier Soya [t]" in text and "carrier Maize in Fodder [t]" in text


def test_results_are_kept_with_the_case_study_and_read_back(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path / "workspace"))
    client = TestClient(app)
    client.get("/api/cases")
    run = client.post("/api/cases/food_energy/runs", json={"name": "first"}).json()
    assert run["name"] == "first" and run["status"]["determined"] > 0
    assert client.post("/api/cases/food_energy/runs", json={"name": "first"}).status_code == 422
    listed = client.get("/api/cases/food_energy/runs").json()
    assert listed[0]["name"] == "first" and "values" in listed[0]["datasets"]
    # The files of the results are not files of the model
    assert all("results" not in f["name"] for f in client.get("/api/cases/food_energy").json()["files"])

    said = client.get("/api/cases/food_energy/runs/first/values").json()
    assert said["hints"]["path"] == "processor"
    scope = next(c for c in said["columns"] if c["name"] == "scope")
    assert scope["values"] == ["external", "internal", "total"]
    page = client.get("/api/cases/food_energy/runs/first/values/rows",
                      params={"limit": 5, "sort": "value", "descending": True, "filter": '{"scope": "total"}'}).json()
    assert page["total"] < said["rows"] and len(page["rows"]) == 5
    at = page["columns"].index("value")
    assert page["rows"][0][at] >= page["rows"][1][at]
    added = client.get("/api/cases/food_energy/runs/first/values/grouped",
                       params={"by": "processor,scope", "value": "value"}).json()
    assert added["by"] == ["processor", "scope"] and len(added["rows"][0]) == 3
    assert client.get("/api/cases/food_energy/runs/first/values/grouped", params={"by": "nothing"}).status_code == 422
    assert client.get("/api/cases/food_energy/runs/first/values/csv").text.startswith("scenario,period,scope")
    assert client.delete("/api/cases/food_energy/runs/first").status_code == 200
    assert client.get("/api/cases/food_energy/runs").json() == []

    # A run of the solver on one scenario of a build is kept as it stands
    built = client.post("/api/build", json={"path": "food_energy/food_energy.nxm"}).json()
    one = built["meta"]["scenarios"][0]["name"]
    client.post(f"/api/builds/{built['build_id']}/solve", json={"scenarios": [one], "missing": "invalidate"})
    kept = client.post("/api/cases/food_energy/runs",
                       json={"name": "one scenario", "scenarios": [one], "build": built["build_id"]}).json()
    assert kept["scenarios"] == [one] and kept["policy"][one]["missing"] == "invalidate"
    assert client.post("/api/cases/food_energy/runs", json={"build": "0000"}).status_code == 422


SHEET_TEXT = """// A model with what the sheets hold
source Census table "farms.csv"
carrier Food [t]
carrier Land [ha]
parameter yield : number in [0, 10] = 3 "Tonnes for each hectare"
parameter share = yield / 10   // kept as written

processor Farm {
    flow out food : Food
    fund land : Land
}

benchmark Pressure feasibility {
    [0, 2] [t/ha] Low "Light use"
    (2, inf) [t/ha] High
}
indicator per_ha local = food / land [t/ha] benchmarks Pressure "Food for each hectare"
matrix use "What each has" of Farm scope internal { food, per_ha }

solving { missing zero }
scenario Dry "A year with little rain" {
    yield = 2
    solving { observers Census  aggregation lower }
}
"""


def test_sheets_are_read_checked_and_written_back():
    from nexus_core import sheets
    read = sheets.read(SHEET_TEXT)
    assert read["parameters"][0] == {"name": "yield", "type": "number", "domain": "[0, 10]", "value": "3",
                                     "group": "", "description": "Tonnes for each hectare"}
    assert [(r["scenario"], r["parameter"], r["value"]) for r in read["scenarios"]] == [
        ("", "solving.missing", "zero"), ("Dry", "yield", "2"), ("Dry", "solving.observers", "Census"),
        ("Dry", "solving.aggregation", "lower")]
    assert read["benchmarks"][1] == {"benchmark": "Pressure", "group": "", "stakeholders": "", "color": "",
                                     "range": "(2, inf)", "unit": "t/ha", "category": "High", "label": "", "because": "", "origin": ""}
    assert read["indicators"][0]["formula"] == "food / land" and read["indicators"][0]["local"] == "yes"
    assert read["matrices"][0] == {"name": "use", "description": "What each has", "of": "Farm", "scope": "internal",
                                   "columns": "food, per_ha"}
    # Written back unchanged, the text is the same letter by letter
    for kind, rows in read.items():
        assert sheets.check(SHEET_TEXT, None, kind, rows) == []
        assert sheets.write(SHEET_TEXT, None, kind, rows) == SHEET_TEXT

    wrong = sheets.check(SHEET_TEXT, None, "indicators", [
        {"name": "2bad", "formula": "food /", "unit": "blorps", "benchmarks": "Nothing", "local": "maybe"}])
    assert {w["column"] for w in wrong} == {"name", "formula", "unit", "benchmarks", "local"}
    wrong = sheets.check(SHEET_TEXT, None, "scenarios", [
        {"scenario": "Wet", "parameter": "rain", "value": "1"}, {"scenario": "Wet", "parameter": "solving.missing", "value": "some"},
        {"scenario": "", "parameter": "yield", "value": "1"}])
    assert [(w["row"], w["column"]) for w in wrong] == [(0, "parameter"), (1, "value"), (2, "scenario")]

    rows = read["scenarios"] + [{"scenario": "Wet", "description": "Much rain", "parameter": "yield", "value": "4.5"}]
    rows[1]["value"] = "1.5"
    text = sheets.write(SHEET_TEXT, None, "scenarios", rows)
    assert 'scenario Wet "Much rain" {\n    yield = 4.5\n}' in text and "    yield = 1.5\n" in text
    assert "parameter share = yield / 10   // kept as written" in text
    text = sheets.write(text, None, "benchmarks", read["benchmarks"][:1] + [
        {"benchmark": "Pressure", "range": "(2, 5]", "unit": "t/ha", "category": "Mid"},
        {"benchmark": "Pressure", "range": "(5, inf)", "unit": "t/ha", "category": "High", "label": "Heavy use"}])
    assert '    (5, inf) [t/ha] High "Heavy use"\n' in text
    text = sheets.write(text, None, "matrices", [])
    assert "matrix" not in text
    with pytest.raises(EditError, match="Row 1, name"):
        sheets.write(text, None, "parameters", [{"name": "not a name"}])


def test_a_dataset_is_shaped_previewed_and_written_as_a_query(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    monkeypatch.setenv("NIS_WORKSPACE", str(tmp_path / "workspace"))
    client = TestClient(app)
    client.get("/api/cases")
    path = "dairy_region/dairy_region.nxm"
    text = client.get(f"/api/files/{path}").json()["text"]
    built = client.post("/api/build", json={"path": path}).json()
    said = client.get(f"/api/builds/{built['build_id']}/sources/FarmData/columns").json()
    herd = next(c for c in said["columns"] if c["name"] == "herd")
    assert herd["type"] == "number" and herd["low"] < herd["high"] and said["rows"] > 0
    query = {"source": "FarmData", "where": f"herd >= {herd['high']}", "columns": [{"column": "farm"}, {"column": "herd", "alias": "cows"}],
             "order": [{"column": "cows", "descending": True}]}
    seen = client.post("/api/preview", json={"path": path, "text": text, "query": query}).json()
    assert [c["name"] for c in seen["columns"]] == ["farm", "cows"] and 0 < seen["total"] < said["rows"]
    wrong = client.post("/api/preview", json={"path": path, "text": text, "query": {**query, "where": "nothing > 1"}})
    assert wrong.status_code == 422
    written = client.post("/api/edit", json={"path": path, "text": text, "operations": [
        {"op": "put_query", "name": "Largest", "description": "The farms with most cows", **query}]}).json()["text"]
    assert f'query Largest from FarmData where herd >= {herd["high"]} columns farm, herd as cows order cows desc ' \
           f'"The farms with most cows"' in written
    again = client.post("/api/edit", json={"path": path, "text": written, "operations": [
        {"op": "put_query", "name": "Largest", "source": "FarmData"}]}).json()["text"]
    assert "query Largest from FarmData\n" in again and again.count("query Largest") == 1
    gone = client.post("/api/edit", json={"path": path, "text": again, "operations": [
        {"op": "delete_query", "name": "Largest"}]}).json()["text"]
    assert "Largest" not in gone
    # A run keeps the datasets the model prepares, beside its results
    client.put(f"/api/files/{path}", json={"text": written})
    run = client.post("/api/cases/dairy_region/runs", json={"name": "with a dataset"}).json()
    assert "dataset Largest" in client.get("/api/cases/dairy_region/runs").json()[0]["datasets"], run


def test_more_sheets_sources_codes_mappings_limits_exchanges():
    from nexus_core import sheets
    text = """reference Census2020 bibliographic "The census"
source Farms table "farms.csv" cite Census2020 {
    @sheet = "2020"
}
carrier Milk [L]
carrier Land [ha]
parameter land_there = 500
taxonomy Regions "Where" {
    ES "Spain" {
        ES7 "Canarias" weight 0.5
        ES1
    }
    PT
}
reclassify ToBlocks from Regions to Blocks {
    ES -> Iberia
    PT -> Iberia weight 0.5
}
processor Farm {
    flow out milk : Milk
    fund land : Land
}
processor Plant {
    flow in milk : Milk
}
limit Farm.land <= land_there [ha] "The land there is"
exchange Farm.milk -> Plant.milk share 0.9 at 2022 {
    @note = "by contract"
}
"""
    read = sheets.read(text)
    assert read["sources"] == [{"name": "Farms", "kind": "table", "location": "farms.csv", "cite": "Census2020",
                                "attributes": 'sheet = "2020"'}]
    assert [(r["code"], r["parent"], r["weight"]) for r in read["codes"]] == [
        ("ES", "", ""), ("ES7", "ES", "0.5"), ("ES1", "ES", ""), ("PT", "", "")]
    assert read["mappings"][1] == {"mapping": "ToBlocks", "from": "", "to": "", "source": "", "origin": "PT",
                                   "destination": "Iberia", "weight": "0.5"}
    assert read["limits"] == [{"interface": "Farm.land", "op": "<=", "value": "land_there", "unit": "ha", "at": "",
                               "description": "The land there is"}]
    assert read["exchanges"] == [{"provider": "Farm.milk", "receiver": "Plant.milk", "how": "share", "weight": "0.9",
                                  "unit": "", "by": "", "back": "", "at": "2022"}]
    for kind in ("sources", "codes", "mappings", "limits", "exchanges"):
        assert [w for w in sheets.check(text, None, kind, read[kind]) if w["severity"] == "error"] == [], kind
        assert sheets.write(text, None, kind, read[kind]) == text, kind

    wrong = sheets.check(text, None, "exchanges", [
        {"provider": "Farm.cheese", "receiver": "Plant", "how": "share", "weight": ""},
        {"provider": "Farm.milk", "receiver": "Plant.milk", "how": "", "weight": "nothing * 2"}])
    assert [(w["row"], w["column"]) for w in wrong] == [(0, "provider"), (0, "receiver"), (0, "weight"), (1, "how"), (1, "weight")]
    wrong = sheets.check(text, None, "codes", [{"list": "L", "code": "a", "parent": "b"}, {"list": "L", "code": "b", "parent": "a"}])
    assert {w["column"] for w in wrong} == {"parent"}

    # A weight changed: the exchange is written again and keeps what it says between braces
    rows = [dict(read["exchanges"][0], weight="0.8")]
    changed = sheets.write(text, None, "exchanges", rows)
    assert 'exchange Farm.milk -> Plant.milk share 0.8 at 2022 {\n    @note = "by contract"\n}' in changed
    grown = sheets.write(text, None, "codes", read["codes"] + [{"list": "Regions", "code": "ES705", "parent": "ES7", "label": "Gran Canaria"}])
    assert '        ES7 "Canarias" weight 0.5 {\n            ES705 "Gran Canaria"\n        }\n' in grown
    more = sheets.write(text, None, "limits", read["limits"] + [{"interface": "Farm.milk", "op": ">=", "value": "100", "at": "2022"}])
    assert "limit Farm.milk >= 100 at 2022\n" in more


def test_a_query_counts_and_averages(tmp_path):
    (tmp_path / "farms.csv").write_text("farm,size,herd\nA,small,10\nB,small,\nC,large,300\nD,large,500\n")
    path = tmp_path / "m.nxm"
    path.write_text('source Farms table "farms.csv"\n'
                    'query BySize from Farms aggregate count(farm) as farms, available(herd) as told, mean(herd), '
                    'sum(herd) as cows columns size order farms desc, size\n')
    from nexus_core import store
    result = build(path)
    assert result["build_id"], result["issues"]
    table = store.read_table(store.build_dir(result["build_id"]), "query_0").to_pydict()
    assert table == {"size": ["large", "small"], "farms": [2, 2], "told": [2, 1], "mean_herd": [400.0, 10.0],
                     "cows": [800, 10]}
    text = apply(path.read_text(), [{"op": "put_query", "name": "Sizes", "source": "Farms", "columns": [{"column": "size"}],
                                     "aggregates": [{"function": "count", "column": "farm", "alias": "n"}]}], path)
    assert "query Sizes from Farms aggregate count(farm) as n columns size" in text


def test_sheets_of_scale_changes_and_maps():
    from nexus_core import sheets
    text = """source Shapes table "islands.geojson"
source Plain table "farms.csv"
parameter price = 2
carrier Water [m3]
carrier Money [EUR]
facet protein [kg]
processor Seller {
    flow out water : Water
}
reprojector WaterPrice valuation "What water costs" { from Water [m3] to Money [EUR] factor price provider Seller properties local conserved commutes invertible }
reprojector Inside intrinsic { from Water [m3] to Water.protein [kg] factor 0.1 }
geolayer WaterMap "Water by island" from Shapes key "island" of Seller { water }
"""
    read = sheets.read(text)
    assert read["scale_changes"] == [{"name": "WaterPrice", "kind": "valuation", "from": "Water", "from_unit": "m3",
                                      "to": "Money", "to_unit": "EUR", "factor": "price", "provider": "Seller",
                                      "receiver": "", "description": "What water costs"}]
    assert read["geolayers"] == [{"name": "WaterMap", "description": "Water by island", "source": "Shapes",
                                  "key": "island", "of": "Seller", "columns": "water"}]
    for kind in ("scale_changes", "geolayers"):
        assert sheets.check(text, None, kind, read[kind]) == [], kind
        assert sheets.write(text, None, kind, read[kind]) == text, kind
    wrong = sheets.check(text, None, "scale_changes", [{"name": "Inside", "kind": "odd", "from": "Water", "to": "Water",
                                                        "factor": "nothing", "provider": "Nobody"}])
    assert {w["column"] for w in wrong} == {"name", "kind", "to", "factor", "provider"}
    wrong = sheets.check(text, None, "geolayers", [{"name": "M", "source": "Plain", "key": ""}])
    assert [(w["column"]) for w in wrong] == ["source", "key"]
    changed = sheets.write(text, None, "scale_changes", [dict(read["scale_changes"][0], factor="3", provider="")])
    assert 'reprojector WaterPrice valuation "What water costs" { from Water [m3] to Money [EUR] factor 3 ' \
           'properties local conserved commutes invertible }' in changed
    assert "reprojector Inside intrinsic" in changed          # the one the sheet does not show is left alone
    more = sheets.write(text, None, "geolayers", read["geolayers"] + [{"name": "All", "source": "Shapes", "key": "island"}])
    assert 'geolayer All from Shapes key "island"\n' in more


def test_two_models_of_a_case_study_compared_by_what_they_share(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    root = tmp_path / "workspace"
    case = root / "water"
    case.mkdir(parents=True)
    monkeypatch.setenv("NIS_WORKSPACE", str(root))
    (case / "case.json").write_text(json.dumps({"name": "Water for a town", "main": "desalination.nxm"}))
    (case / "shared.nxm").write_text('''
carrier Water [m3]
carrier Energy [MJ]
parameter people = 1000
stakeholder Residents "Those who live there"
measure water_delivered [m3] "Water that reaches the town in a year"
measure energy_used [MJ] "Energy it takes to deliver it"
indicator per_person = water_delivered / people [m3]
indicator energy_per_m3 = energy_used / water_delivered [MJ/m3] benchmarks Effort
benchmark Effort feasibility stakeholders "Residents" {
    [0, 5] [MJ/m3] Light color green
    (5, inf) [MJ/m3] Heavy color red
}
claim EnoughWater "Everyone has 36 cubic metres a year" by Residents : per_person >= 36 [m3]
''')
    (case / "desalination.nxm").write_text('''
import "shared.nxm"
processor Plant { flow out water : Water
    flow in energy : Energy
    water = 40000
    energy = 480000 }
measure water_delivered = Plant.water
measure energy_used = Plant.energy
''')
    client = TestClient(app)
    assert [m["name"] for m in client.get("/api/cases/water").json()["alternatives"]] == ["desalination"]
    made = client.post("/api/cases/water/models", json={"name": "wells", "like": "desalination.nxm"}).json()
    assert [m["name"] for m in made["alternatives"]] == ["desalination", "wells"]
    # The other way has two works where the first has one, and gives the same measures from them
    (case / "wells.nxm").write_text('''
import "shared.nxm"
processor Wells { flow out water : Water
    flow in energy : Energy
    water = 20000
    energy = 40000 }
processor Reuse { flow out water : Water
    flow in energy : Energy
    water = 10000
    energy = 30000 }
measure water_delivered = total("water")
measure energy_used = total("energy")
''')
    first = client.post("/api/cases/water/runs", json={"model": "desalination.nxm"}).json()
    second = client.post("/api/cases/water/runs", json={"model": "wells.nxm"}).json()
    assert first["name"].startswith("desalination ") and second["model"] == "wells.nxm"
    table = client.get("/api/cases/water/compare").json()
    assert [c["model"] for c in table["columns"]] == ["desalination", "wells"]
    rows = {(r["kind"], r["name"]): r["cells"] for r in table["rows"]}
    assert [c["verdict"] for c in rows[("claim", "EnoughWater")]] == ["holds", "does not hold"]
    assert [c["value"] for c in rows[("measure", "water_delivered")]] == [40000, 30000]
    assert [(round(c["value"], 2), c["category"], c["color"]) for c in rows[("indicator", "energy_per_m3")]] == [
        (12.0, "Heavy", "red"), (2.33, "Light", "green")]
    assert [c["value"] for c in rows[("limits", "Limits gone beyond")]] == [0, 0]
    # A model that does not say how it gets a measure is told so, and the claim cannot be told
    (case / "nothing.nxm").write_text('import "shared.nxm"\nprocessor P { flow out water : Water }\n')
    built = client.post("/api/build", json={"path": "water/nothing.nxm"}).json()
    assert any("is not given by this model" in i["message"] for i in built["issues"])


def test_sheets_of_measures_and_claims():
    from nexus_core import sheets
    text = """parameter people = 1000
stakeholder Residents
measure water_delivered [m3] "Water that reaches the town"
measure energy_used = total("energy") [MJ]
indicator per_person = water_delivered / people [m3]
claim EnoughWater "Everyone has 36 cubic metres a year" by Residents : per_person >= 36 [m3] at 2035
"""
    read = sheets.read(text)
    assert read["measures"][1] == {"name": "energy_used", "formula": 'total("energy")', "unit": "MJ", "description": ""}
    assert read["claims"] == [{"name": "EnoughWater", "words": "Everyone has 36 cubic metres a year",
                               "stakeholders": "Residents", "subject": "per_person", "op": ">=", "value": "36",
                               "unit": "m3", "at": "2035", "because": "", "origin": ""}]
    for kind in ("measures", "claims"):
        assert sheets.check(text, None, kind, read[kind]) == [], kind
        assert sheets.write(text, None, kind, read[kind]) == text, kind
    wrong = sheets.check(text, None, "claims", [{"name": "C", "stakeholders": "Nobody", "subject": "nothing", "op": ">", "value": ""}])
    assert [w["column"] for w in wrong] == ["stakeholders", "subject", "op", "value"]
    more = sheets.write(text, None, "claims", read["claims"] + [{"name": "LittleEnergy", "subject": "energy_used", "op": "<=", "value": "people * 50"}])
    assert "claim LittleEnergy : energy_used <= people * 50\n" in more


def test_a_part_of_a_model_its_edge_and_the_part_as_one_box(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    root = tmp_path / "workspace"
    case = root / "valley"
    case.mkdir(parents=True)
    monkeypatch.setenv("NIS_WORKSPACE", str(root))
    (case / "case.json").write_text(json.dumps({"name": "Valley", "main": "model.nxm"}))
    (case / "model.nxm").write_text("""
carrier Milk [L]
carrier Feed [t]
carrier Land [ha]
processor Valley {
    processor Farm { flow out milk : Milk
        flow in feed : Feed
        fund land : Land
        milk = 1000
        feed = 20
        land = 50 }
    processor Plant { flow in milk : Milk
        flow out cheese : Milk }
}
processor Mill { flow out feed : Feed }
processor Shop { flow in cheese : Milk }
exchange Valley.Farm.milk -> Valley.Plant.milk
exchange Mill.feed -> Valley.Farm.feed origin 1
exchange Valley.Plant.cheese -> Shop.cheese
scale Valley.Plant.milk -> Valley.Plant.cheese by 0.1
""")
    client = TestClient(app)
    built = client.post("/api/build", json={"path": "valley/model.nxm"}).json()
    client.post(f"/api/builds/{built['build_id']}/solve", json={})
    part = client.post(f"/api/builds/{built['build_id']}/selection", json={"spec": {"paths": "Valley.*"}}).json()
    assert part["members"] == ["Valley.Farm", "Valley.Plant"] and part["of"] >= 5
    assert [(e["provider"], e["amount"]) for e in part["inside"]] == [("Valley.Farm.milk", 1000)]
    assert [(c["direction"], c["carrier"], c["with"], c["amount"]) for c in part["crossing"]] == [
        ("in", "Feed", "Mill", 20), ("out", "Milk", "Shop", 100)]
    # What it holds and the model ties to nothing is its own; the part is then one box
    assert [(i["processor"], i["interface"], i["value"]) for i in part["loose"]] == [("Valley.Farm", "land", 50)]
    assert [(b["role"], b["direction"], b["carrier"], b["value"]) for b in part["box"]] == [
        ("flow", "in", "Feed", 20), ("flow", "out", "Milk", 100), ("fund", "", "Land", 50)]
    assert "flow in Feed_in : Feed" in part["text"] and "Land = 50" in part["text"]
    # Seen as milk only; and a whole with its parts counts once
    milk = client.post(f"/api/builds/{built['build_id']}/selection", json={"spec": {"paths": ["Valley", "Valley.*"], "carrier": "Milk"}}).json()
    assert milk["leaves"] == 2 and [b["carrier"] for b in milk["box"]] == ["Milk"]
    kept = client.put("/api/cases/valley/selections/The valley", json={"spec": {"paths": "Valley.*"}}).json()
    assert kept == {"The valley": {"paths": ["Valley.*"]}} and client.get("/api/cases/valley/selections").json() == kept
    assert all(f["name"] != "selections.json" for f in client.get("/api/cases/valley").json()["files"])
    assert client.delete("/api/cases/valley/selections/The valley").json() == {}
    assert client.post(f"/api/builds/{built['build_id']}/selection", json={"spec": {"result": "odd"}}).status_code == 422


def test_sheet_of_selections():
    from nexus_core import sheets
    text = 'carrier Land [ha]\nprocessor Region {\n    processor Farm { fund land : Land }\n}\n' \
           'selection Fields "With land" of Region..*, ..Farm where holds("Land") and level != "n" carrier Land\n'
    read = sheets.read(text)
    assert read["selections"] == [{"name": "Fields", "description": "With land", "elements": "", "of": "Region..*, ..Farm",
                                   "where": 'holds("Land") and level != "n"', "carrier": "Land"}]
    assert sheets.check(text, None, "selections", read["selections"]) == []
    assert sheets.write(text, None, "selections", read["selections"]) == text
    wrong = sheets.check(text, None, "selections", [{"name": "S", "of": "", "where": "level ==", "carrier": "Gold"}])
    assert [w["column"] for w in wrong] == ["of", "where", "carrier"]
    more = sheets.write(text, None, "selections", read["selections"] + [{"name": "All", "of": "Region.*"}])
    assert "selection All of Region.*\n" in more


def test_what_is_said_in_words_goes_with_the_judgements(tmp_path, monkeypatch):
    """Why a threshold is where it is, who was not heard, who objects, and how the model was framed."""
    import json
    from fastapi.testclient import TestClient
    from nexus_core.api import app
    root = tmp_path / "workspace"
    case = root / "water"
    case.mkdir(parents=True)
    monkeypatch.setenv("NIS_WORKSPACE", str(root))
    (case / "case.json").write_text(json.dumps({"name": "Water for a town", "main": "plant.nxm"}))
    (case / "plant.nxm").write_text('''
framing "Can the town have its water without more energy than it can pay?" by "Water board staff"
    for WaterBoard, Residents leaves out "Tourism" because "No data", "Leaks in the network"
carrier Water [m3]
carrier Energy [MJ]
stakeholder Residents "Those who live there"
stakeholder WaterBoard "The body that runs the supply"
stakeholder Fishers "Those who live off the lagoon" absent "Not invited to the workshops"
processor Plant { flow out water : Water
    flow in energy : Energy
    water = 40000
    energy = 80000 }
indicator energy_per_m3 = Plant.energy / Plant.water [MJ/m3] benchmarks Effort
benchmark Effort feasibility stakeholders "WaterBoard" because "Above 5 the tariff has to rise" from "Board meeting, March" {
    [0, 5] [MJ/m3] Light color green
    (5, inf) [MJ/m3] Heavy color red
}
claim Cheap "Water stays cheap to deliver" by WaterBoard : energy_per_m3 <= 3 [MJ/m3] because "The budget of 2027" from "Budget"
objection NoPlant by Residents to Plant "It would stand next to the school" from "Assembly of May"
objection Odd by Residents to Nothing "Unknown subject"
''')
    client = TestClient(app)
    built = client.post("/api/build", json={"path": "water/plant.nxm"}).json()
    assert [i["message"] for i in built["issues"] if i["severity"] == "warning"] == [
        "Objection 'Odd' is to 'Nothing', which is not an indicator, a measure, a claim, a benchmark or a processor of the model"]
    run = client.post("/api/cases/water/runs", json={"model": "plant.nxm"}).json()
    table = client.get("/api/cases/water/compare").json()
    assert table["columns"][0]["framing"][0]["left out"] == "Tourism (No data); Leaks in the network"
    people = {r["stakeholder"]: r["cells"][0] for r in table["accepted"]["stakeholders"]}
    # The board's own light is green and its claim holds; the residents have no light and object in words
    assert people["WaterBoard"]["verdict"] == "accepts"
    # Its claim holds at 2 against 3, too far to be told as close; its light would not turn below 150% more
    assert people["WaterBoard"]["near"] == []
    assert people["Residents"]["verdict"] == "rejects" and people["Residents"]["rejects"][0] == "objection: It would stand next to the school"
    assert (people["Fishers"]["verdict"], people["Fishers"]["why"]) == ("not heard", "Not invited to the workshops")
    assert table["accepted"]["overall"][0] == {"verdict": "rejected", "by": ["Residents"], "not heard": ["Fishers"]}
    assert {"framing", "not heard", "objections", "judgements"} <= set(client.get("/api/cases/water/runs").json()[0]["datasets"])
    told = client.get(f"/api/cases/water/runs/{run['name']}/judgements/rows").json()
    first = dict(zip(told["columns"], told["rows"][0])) if isinstance(told["rows"][0], list) else told["rows"][0]
    assert (first["because"], first["said in"]) == ("Above 5 the tariff has to rise", "Board meeting, March")


def test_sheets_of_what_is_said_in_words():
    from nexus_core import sheets
    text = """framing "Can the town have its water?" by "Water board staff" for Board leaves out "Tourism" because "No data", "Leaks"
stakeholder Board "Runs the supply"
stakeholder Fishers absent "Not invited"
indicator effort = 2 [MJ/m3] benchmarks Effort
benchmark Effort stakeholders "Board" because "Above 5 the tariff rises" from "Board meeting" {
    [0, 5] [MJ/m3] Light color green
    (5, inf) [MJ/m3] Heavy color red
}
claim Cheap by Board : effort <= 3 because "The budget" from "Budget 2027"
objection NoPlant by Board to effort "Not this way" from "Assembly"
"""
    read = sheets.read(text)
    assert read["framing"] == [{"question": "Can the town have its water?", "author": "Water board staff",
                                "stakeholders": "Board", "left_out": "Tourism (No data); Leaks", "after": "",
                                "after_why": ""}]
    assert read["stakeholders"][1] == {"name": "Fishers", "description": "", "absent": "yes", "why": "Not invited"}
    assert (read["benchmarks"][0]["because"], read["benchmarks"][0]["origin"], read["benchmarks"][1]["because"]) == (
        "Above 5 the tariff rises", "Board meeting", "")
    assert (read["claims"][0]["because"], read["claims"][0]["origin"]) == ("The budget", "Budget 2027")
    assert read["objections"] == [{"name": "NoPlant", "stakeholders": "Board", "subject": "effort", "words": "Not this way",
                                   "origin": "Assembly"}]
    for kind in ("framing", "stakeholders", "benchmarks", "claims", "objections"):
        assert sheets.check(text, None, kind, read[kind]) == [], kind
        assert sheets.write(text, None, kind, read[kind]) == text, kind
    # Written from the sheets into a text that has none of it
    bare = "stakeholder Board\n"
    more = sheets.write(bare, None, "objections", [{"name": "No", "stakeholders": "Board", "words": "Not so"}])
    more = sheets.write(more, None, "framing", [{"question": "What for?", "stakeholders": "Board", "left_out": "Trade (too far)"}])
    assert 'objection No by Board "Not so"\n' in more
    assert 'framing "What for?" for Board leaves out "Trade" because "too far"\n' in more
    wrong = sheets.check(bare, None, "objections", [{"name": "No", "stakeholders": "Nobody"}])
    assert [w["column"] for w in wrong] == ["stakeholders", "words"]


def test_a_judgement_close_to_its_threshold_is_told_so():
    from nexus_core import saved
    assert saved._close(-4.2, "Light") == "Light if 4% lower" and saved._close(0.3, "holds") == "holds if less than 1% higher"
    assert saved._close(25.0, "Heavy") == "" and saved._close(None, "x") == ""
    found = saved.accepted([{}], [[(["Board"], "red", "effort", "Medium if 4% lower"), (["Board"], "green", "Cheap", "")]])
    cell = found["stakeholders"][0]["cells"][0]
    assert cell["verdict"] == "rejects" and cell["near"] == ["effort: Medium if 4% lower"]


def test_sheets_of_commitments_and_of_where_a_model_comes_from():
    from nexus_core import sheets
    text = """framing "What for?" after "wells.nxm" because "Reuse was missing" leaves out "Trade"
carrier Energy [MJ]
parameter contract = 400
processor Grid { flow out energy : Energy }
processor Plant { flow in energy : Energy }
exchange Grid.energy -> Plant.energy origin 1
scenario NoCable { contract = 0 }
commitment Grid.energy -> Plant.energy least 10 most contract [GJ] cut in NoCable "The cable contract"
"""
    read = sheets.read(text)
    assert (read["framing"][0]["after"], read["framing"][0]["after_why"]) == ("wells.nxm", "Reuse was missing")
    assert read["commitments"] == [{"provider": "Grid.energy", "receiver": "Plant.energy", "least": "10", "most": "contract",
                                    "unit": "GJ", "cuts": "NoCable", "note": "The cable contract"}]
    for kind in ("framing", "commitments", "exchanges"):
        assert sheets.check(text, None, kind, read[kind]) == [], kind
        assert sheets.write(text, None, kind, read[kind]) == text, kind
    bare = text.rsplit("commitment", 1)[0]
    assert sheets.write(bare, None, "commitments", [{"provider": "Grid.energy", "receiver": "Plant.energy", "most": "5"}]) \
        == bare + "\ncommitment Grid.energy -> Plant.energy most 5\n"
    wrong = sheets.check(text, None, "commitments", [{"provider": "Grid.energy", "receiver": "Town.x", "cuts": "Never"}])
    assert [w["column"] for w in wrong] == ["receiver", "cuts"]
