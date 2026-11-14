from parts_mcp import bom
from parts_mcp.quote import quote_line, round_qty, unit_price

TIERS = [{"from": 100, "price": 0.02}, {"from": 500, "price": 0.008}, {"from": 1000, "price": 0.005}]


def test_round_qty():
    assert round_qty(13, 100, 100) == 100
    assert round_qty(130, 100, 100) == 200
    assert round_qty(3, 1, 1) == 3
    assert round_qty(7, 5, 5) == 10
    assert round_qty(0, None, None) == 1


def test_unit_price():
    assert unit_price(TIERS, 100) == 0.02
    assert unit_price(TIERS, 499) == 0.02
    assert unit_price(TIERS, 500) == 0.008
    assert unit_price(TIERS, 50) == 0.02


def test_price_break_moves_up_when_cheaper():
    product = {"minimal_amount": 100, "multiples": 100, "status": []}
    # 400 x 0.02 = 8.00 ; 500 x 0.008 = 4.00 -> buy 500
    q = quote_line(requested=400, product=product, price_stock={"stock": 10000, "tiers": TIERS})
    assert q["order_qty"] == 500
    assert q["line_total"] == 4.0
    assert any(f.startswith("PRICE_BREAK_400_TO_500") for f in q["flags"])
    # 1000 x 0.005 = 5.00 > 4.00 so it stops at 500
    assert q["next_tier"]["from"] == 1000


def test_no_move_when_more_expensive_and_flags():
    product = {"minimal_amount": 1, "multiples": 1, "status": ["HARDLY_AVAILABLE"]}
    tiers = [{"from": 1, "price": 1.0}, {"from": 10, "price": 0.95}]
    q = quote_line(requested=3, product=product, price_stock={"stock": 2, "tiers": tiers})
    assert q["order_qty"] == 3
    assert "HARDLY_AVAILABLE" in q["flags"]
    assert "STOCK_SHORT_2" in q["flags"]
    q2 = quote_line(requested=3, product=product, price_stock={"stock": 99, "tiers": tiers}, max_extra_cost=7.0)
    assert q2["order_qty"] == 10


def test_unknown_symbol():
    assert quote_line(requested=5, product=None, price_stock=None)["flags"] == ["UNKNOWN_SYMBOL"]


NETLIST = r'''(export (version "E")
  (design (source "x.kicad_sch"))
  (components
    (comp (ref "R1") (value "100k") (footprint "Resistor_SMD:R_0603_1608Metric")
      (fields (field (name "Footprint") "Resistor_SMD:R_0603_1608Metric") (field (name "MPN") "RC0603FR-07100KL") (field (name "Manufacturer") "YAGEO")))
    (comp (ref "R2") (value "100k") (footprint "Resistor_SMD:R_0603_1608Metric")
      (fields (field (name "MPN") "RC0603FR-07100KL")))
    (comp (ref "R3") (value "4.7M") (footprint "Resistor_SMD:R_0603_1608Metric"))
    (comp (ref "C1") (value "10u") (footprint "Capacitor_SMD:C_0603_1608Metric")
      (property (name "dnp")))
    (comp (ref "TP1") (value "SWDIO") (footprint "TestPoint:TestPoint_Pad_D1.0mm"))
    (comp (ref "U1") (value "MCP1700T-3302E/TT") (footprint "Package_TO_SOT_SMD:SOT-23")
      (fields (field (name "TME") "MCP1700T-3302E/TT"))))
  (nets))'''


def test_netlist_consolidation_two_boards():
    comps = bom.components_from_netlist(NETLIST)
    assert len(comps) == 6
    res = bom.consolidate([{"label": "a", "boards": 2, "components": comps}])
    lines = {l["key"]: l for l in res["lines"]}
    r = lines["MPN:RC0603FR07100KL"]
    assert r["need"] == 4 and r["refs"] == ["R1", "R2"] and r["manufacturer"] == "YAGEO"
    assert r["package"] == "0603" and r["spares"] == 10 and r["suggested_qty"] == 14
    assert "GEN:4.7M|0603" in lines
    assert lines["TME:MCP1700T-3302E/TT"]["kind"] == "ic"
    excluded = {e["ref"]: e["reason"] for e in res["excluded"]}
    assert excluded["C1"] == "dnp" and "TP1" in excluded


def test_multi_source_labels():
    comps = bom.components_from_netlist(NETLIST)
    res = bom.consolidate([
        {"label": "board_a", "boards": 1, "components": comps},
        {"label": "board_b", "boards": 3, "components": comps},
    ])
    r = next(l for l in res["lines"] if l["key"] == "MPN:RC0603FR07100KL")
    assert r["need"] == 2 + 6
    assert r["per_source"] == {"board_a": 2, "board_b": 6}
    assert r["refs"][0].startswith(("board_b:", "board_a:"))


def test_csv_bom():
    text = "Reference;Value;Footprint;Qty;MPN\nR1,R2;10k;R_0402_1005Metric;2;RC0402FR-0710KL\nJ1;USB-C;USB_C_Receptacle;1;\n"
    comps = bom.components_from_csv(text)
    res = bom.consolidate([{"label": "x", "boards": 1, "components": comps}])
    keys = {l["key"]: l for l in res["lines"]}
    assert keys["MPN:RC0402FR0710KL"]["need"] == 2
    assert keys["MPN:RC0402FR0710KL"]["package"] == "0402"
    assert "FP:USB_C_RECEPTACLE" in keys


SCH = r"""(kicad_sch (version 20230121) (generator eeschema)
(lib_symbols (symbol "Device:R" (in_bom yes) (property "Reference" "R" (at 0 0 0)) (property "Value" "R" (at 0 0 0))))
(symbol (lib_id "Device:R") (at 10 10 0) (unit 1) (in_bom yes) (on_board yes) (dnp no)
  (property "Reference" "R1" (at 0 0 0)) (property "Value" "200R" (at 0 0 0))
  (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 0 0 0)))
(symbol (lib_id "Device:R") (at 20 10 0) (unit 1) (in_bom yes) (on_board yes) (dnp yes)
  (property "Reference" "R2" (at 0 0 0)) (property "Value" "200R" (at 0 0 0))
  (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 0 0 0)))
(symbol (lib_id "Connector:Conn_01x07") (at 30 10 0) (unit 1) (in_bom yes) (on_board yes)
  (property "Reference" "J10" (at 0 0 0)) (property "Value" "XIAO left" (at 0 0 0))
  (property "Footprint" "Connector_PinHeader_2.54mm:PinHeader_1x07_P2.54mm_Vertical" (at 0 0 0)))
(symbol (lib_id "Connector:Conn_01x07") (at 40 10 0) (unit 1) (in_bom yes) (on_board yes)
  (property "Reference" "J11" (at 0 0 0)) (property "Value" "XIAO right" (at 0 0 0))
  (property "Footprint" "Connector_PinHeader_2.54mm:PinHeader_1x07_P2.54mm_Vertical" (at 0 0 0)))
(symbol (lib_id "Connector:Conn_01x01") (at 50 10 0) (unit 1) (in_bom yes) (on_board yes)
  (property "Reference" "J1" (at 0 0 0)) (property "Value" "DOCK+" (at 0 0 0))
  (property "Footprint" "Connector_Wire:SolderWirePad_1x01_SMD_1x2mm" (at 0 0 0)))
(symbol (lib_id "power:GND") (at 60 10 0) (unit 1) (in_bom yes) (on_board yes)
  (property "Reference" "#PWR01" (at 0 0 0)) (property "Value" "GND" (at 0 0 0)) (property "Footprint" "" (at 0 0 0)))
)"""


def test_kicad_sch_direct():
    comps = bom.components_from_kicad_sch(SCH)
    assert {c["ref"] for c in comps} == {"R1", "R2", "J10", "J11", "J1", "#PWR01"}
    res = bom.consolidate([{"label": "c", "boards": 1, "components": comps}])
    keys = {l["key"]: l for l in res["lines"]}
    assert keys["GEN:200R|0603"]["need"] == 1
    assert keys["FP:PINHEADER_1X07_P2.54MM_VERTICAL"]["need"] == 2
    reasons = {e["ref"]: e["reason"] for e in res["excluded"]}
    assert reasons["R2"] == "dnp" and "J1" in reasons and "#PWR01" in reasons
