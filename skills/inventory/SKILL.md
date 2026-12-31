---
name: inventory
description: Search the hardware the user owns — dev boards, sensors, displays, debug probes, adapters, cables, parts — and record new orders. Use before suggesting hardware to buy, when a task needs a board, probe or module with a given chip or interface, for "do I have a ...", and to add orders from Adafruit, DigiKey, Mouser, Taobao or another shop.
---

# inventory

```bash
python3 <skill dir>/scripts/inventory.py find esp32-p4
python3 <skill dir>/scripts/inventory.py find can --kind board
```

The data is a private repository, `~/code/inventory` or `INVENTORY_DIR`; this skill holds only code. Never copy its
rows, order numbers or counts into a public repository, issue or PR. `inventory.py --help` has the columns, the matching
rules and the exit codes.

## Reading a result

- **Exit 1 is "no record"**, never "the user owns none": purchases from other shops, gifts and vendor samples may be
  missing. Try the chip family, the board name and the maker before you say so.
- **Exit 3 is "cannot tell"**: a host without the repository (ci.lan) or broken data. Say that, not that nothing matched.
- "bought" is not what is left. "not counted" means nobody has checked: ask the user to confirm the item is at hand
  before planning around it.
- "on the farm" is owned but not free: it is used through the project's HIL contract.
- A "?" marks a chip or interface taken from the product's name. Before relying on one, check it with `read-doc`, or
  `read-pcb` for a board's wiring, then put the source (book id and page, or schematic) in that field's `_source`.

## Changing the data

Edit `inventory.csv` directly, but never an `id`. When two rows are one product, merge the spare row's filled fields
(`have` and `free` with their `checked` date, `location`, `hil`, each field's `_source`, `notes`) into the row that
stays, point its order lines there, then delete it. Run `check`, then commit in the data repository.

## Adding orders

1. Collect every order completely: widen the date filter to the first year, read each page of the list and of each
   order's products, and note the totals the shop shows. DigiKey starts its list two years back, and its older orders
   that shipped in parts list products only in their invoices.
2. Take each line's own status. An order marked complete can hold cancelled lines; a line whose shipment the shop does
   not show is `unclear`.
3. Write the CSV `--help` describes; Adafruit's product history export goes in as it is. Leave out prices, addresses,
   phone numbers and payment details. A Taobao listing sells several variants, so its `sku` is the listing number plus
   the variant; without a part number, leave `manufacturer` and `mpn` blank and translate the description.
4. `inventory.py import <seller> <file> --orders N --lines M`. The script cannot see what a page left out: take the
   totals from the shop, never from the file.
5. Fill in kind, chip and interfaces of the rows it lists to classify, run `check`, commit.
