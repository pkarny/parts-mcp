---
name: tme-bom-purchase
description: Turn a KiCad/BOM into a checked TME Quick Buy cart using the parts MCP server, skipping parts already in InvenTree; also book deliveries into InvenTree.
---

# TME BOM purchase and inventory

Use this when the user wants to buy the parts for a board or BOM from TME (tme.eu), check what
they already have, or book a delivery into their InvenTree inventory. It relies on the local
**parts** MCP server (tools `parts_status`, `bom_read`, `tme_*`, `inv_*`; see the parts-mcp repo README).

## Hard rules

1. **Never place an order.** The tools can't, and in a browser you stop once the items are in the
   cart. Never click checkout, "Order", "Submit" or payment. Say plainly that the user checks out.
2. **Every TME symbol must come from a tool result** (`tme_lookup_mpns`, `tme_search`,
   `tme_alternatives`). Never write a symbol from memory.
3. **InvenTree writes:** run `inv_receive` with `confirm=false` first, show the plan, and call
   `confirm=true` only after the user says yes.
4. **Use the current design files.** Prefer `.kicad_sch` (or the generator script's fresh output)
   over old `.net` / CSV exports. If an export is older than the schematic, or the values disagree,
   say so and use the newer source.
5. Present money with the currency **and the price type** the tools return (`price_type` in
   `tme_quote` and `tme_prices_stock`: NET or GROSS). Never call a price net unless the tool says
   NET. A TME account can return GROSS prices (VAT included), as the first Rev A order did; the
   invoice confirmed it. Shipping comes on top in both cases.

## Procedure: BOM → cart

1. **Scope** (ask only what you can't infer): which boards and how many of each, any parts to
   skip (e.g. modules bought elsewhere), and whether to keep spares (default yes).
2. `parts_status`. If TME or InvenTree isn't configured, continue with what works and tell the
   user what's missing (README: `~/.config/parts-mcp/.env`).
3. `bom_read(files=[{path, boards, label}])`. Show the summary and the **excluded** list (test
   points, pads, DNP) so the user can catch anything wrongly dropped.
4. `inv_check_bom(lines)`:
   - `exact` with `suggested_buy = 0` → covered from stock, drop the line.
   - `candidates` (generic value+package) → confirm with the user whether a found part matches.
     If it does, the quantity to buy is `need - available + spares`.
   - `none` → buy `suggested_qty`.
5. **Match each remaining line to a TME symbol**
   - Lines with an MPN: `tme_lookup_mpns` (one call for all of them).
     - `exact` with several symbols (cut tape vs reel, packaging variants): pick the one whose
       MOQ and multiples fit the quantity, has stock ≥ quantity and the lowest line total. Avoid
       reels unless the quantity justifies them.
     - `fuzzy`: compare suffixes (packaging, temperature grade, RoHS). Accept only
       packaging-only differences. Anything else goes to the user.
     - `not_found`: search the base MPN or the function. Propose 1–2 substitutes with key
       parameters (`tme_parameters`) and flag them for the user.
   - Generic passives (no MPN): `tme_search("<value> <package> ...", in_stock_only=True)`, then
     confirm the top candidates with `tme_parameters` against the rules below.
6. **Rules for generic parts** (unless the BOM says otherwise)
   - Resistors: thick film, ±1 %, package from the footprint, ≥ 0.1 W for 0603.
     Prefer ROYALOHM, YAGEO, UNI-OHM, VISHAY.
   - Ceramic capacitors: use the dielectric and voltage written in the value if given. Otherwise
     use C0G/NP0 up to 1 nF, X7R up to 100 nF, X5R/X7R for ≥ 1 µF, with a rated voltage of at least
     2× the rail. Prefer SAMSUNG, YAGEO, MURATA, KEMET.
   - Pin headers and generic connectors: match pitch, pin count and orientation from the
     footprint name.
   - Semiconductors, LEDs, ICs and modules: by MPN only, never "equivalent" without asking.
7. `tme_quote(lines=[{symbol, qty, ref}])` (it merges duplicate symbols). Act on the flags:
   - `STOCK_SHORT_n`: offer an alternative (`tme_alternatives`), or a split with the delivery
     estimate (`tme_delivery`).
   - `NOT_IN_OFFER`, `CANNOT_BE_ORDERED`, `UNKNOWN_SYMBOL`: replace the part.
   - `PRICE_BREAK_a_TO_b`: already applied (buying more costs no more). Mention it.
   - `ROUNDED_UP_FROM_n`: MOQ or multiples. Normal for passives.
   - Optionally pass `max_extra_cost_per_line` (e.g. 1–2 PLN) if the user likes stocking up on
     cheap passives.
8. **Review table for the user**: line, refs, need, in stock, buy qty, TME symbol, MPN,
   manufacturer, unit price, line total, flags. Put decisions first, then the total with its
   price type (NET or GROSS). Wait for approval or changes.
9. `tme_export_quickbuy(lines, name="<project>-<yyyy-mm-dd>", review_rows=<the table>)`. Report
   both file paths and say which one to upload: only `<name>.csv` (`SYMBOL;QTY` lines). The
   `-review.csv`, the `bom_read` output and any BOM CSV are not Quick Buy files; TME reads their
   first column as symbols and rejects every line.
10. **Filling the cart**
    - Default: the user goes to tme.eu → Quick Buy → "Upload products from a file" (or "Paste a
      list" with the file content) → checks the list → "Add to cart".
    - If the user asks you to do it and a browser is available: open Quick Buy while they are
      logged in, paste the list, check that every line was recognised (TME flags bad lines),
      click "Add to cart", show the cart total and **stop there**.
11. Keep the review CSV with the project (e.g. `<project>/purchasing/`). It is the record used
    for receiving.

## Procedure: receiving a delivery

1. Get what arrived: the review CSV of that order, or the TME order confirmation the user
   provides. Note the order number.
2. `inv_structure` → ask where each group of parts is stored (suggest one location per order
   if the user doesn't care).
3. `inv_receive(items, confirm=false)` with `tme_symbol`, `mpn`, `manufacturer`, `description`,
   `qty` (what actually arrived), `location_id`, `unit_price` (as invoiced, and say whether it is
   GROSS or NET; use the invoice's prices instead of the quote's when you have it), `currency`,
   `batch` = TME order number, and `value` / `package` / `kind` from the BOM line (these become
   keywords, so generic passives can be found next time).
4. Show the plan: new parts vs existing parts topped up. After the user says yes, run
   `confirm=true`. If writing is disabled, tell them to set `INVENTREE_ALLOW_WRITE=1` and
   restart the server.

## Spares (what `bom_read` adds by default)

| Kind | Spares |
|---|---|
| 0201/0402/0603 passives | max(10, 20 %) |
| larger passives | max(5, 10 %) |
| diodes, LEDs, transistors | max(2, 10 %) |
| ICs, crystals, connectors, mechanical | +1 (10 % from 10 pcs) |

Pass `spare_policy="none"` for exact quantities. TME's MOQ and multiples often round small
passives up to 100 anyway.

## Long lists

- Call the bulk tools once per stage (`tme_lookup_mpns`, `tme_quote` and `inv_check_bom` take
  whole lists, batched internally). Don't loop over single parts.
- Keep a running decisions list (line → chosen symbol → reason) and put it into `review_rows`.
- Ask about all open questions in one message instead of one at a time.
