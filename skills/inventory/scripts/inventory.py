#!/usr/bin/env python3
"""Search and extend the user's hardware inventory: CSV files in a private repository, never in this one.

Usage: inventory.py find WORD [WORD...] [--kind KIND]
       inventory.py import SELLER FILE --orders N --lines M
       inventory.py check

The data directory is INVENTORY_DIR, else ~/code/inventory:

  inventory.csv         one row per product, edited by hand; `import` only adds rows
  orders/<seller>.csv   order lines as the shop lists them

inventory.csv columns, blank meaning unknown:
  id                    lower-case words joined by "-"; order lines point at it, so it never changes
  kind                  board module sensor display probe adapter cable power component tool other
  chip, interfaces      lower-case words separated by spaces, such as esp32-p4 and "usb-hs can"
  chip_source, interfaces_source   the document that confirms the field; blank means unverified
  have, free, checked   how many are owned, how many are free to use, and the YYYY-MM-DD they were counted
  hil                   farm boards it is, as <host>:<roster name> words, such as ci:mimxrt1064_evk
orders/<seller>.csv columns that need saying:
  line                  the shop's line number in the order
  sku                   the shop's number for one exact product, variant included
  status                shipped, cancelled or unclear, for the line rather than its order
  item                  the id of its inventory.csv row

`find` matches every word against an item's fields and its order lines. A word with a digit, or of four letters or more,
matches anywhere and ignores punctuation (esp32-p4 finds "ESP32 P4"); a shorter one starts a word (can, usb). "bought"
adds up shipped lines only. --kind also shows items whose kind is still blank.

`import` reads a CSV with the columns of orders/<seller>.csv less `item`; for SELLER adafruit, the shop's own product
history export, which has no dates and no status: its lines count as shipped. FILE holds whole orders; N and M are the
order and line totals the shop shows, and a file that does not have them is refused. An order already recorded must be
the same, its descriptions aside, and is left alone.

Exit 0 found or done, 1 no matching record, 2 bad usage or a refused import, 3 the data is unavailable or broken.
"""
import argparse
import collections
import contextlib
import csv
import datetime
import errno
import io
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path

ITEM_COLUMNS = ('id', 'name', 'manufacturer', 'mpn', 'kind', 'chip', 'chip_source', 'interfaces', 'interfaces_source',
                'have', 'free', 'checked', 'location', 'hil', 'url', 'notes')
ORDER_COLUMNS = ('order', 'line', 'date', 'sku', 'manufacturer', 'mpn', 'description', 'qty', 'status', 'item')
ADAFRUIT_COLUMNS = ('order', 'product id', 'product name', 'quantity', 'price', 'subtotal')
KINDS = ('board', 'module', 'sensor', 'display', 'probe', 'adapter', 'cable', 'power', 'component', 'tool', 'other')
STATUSES = ('shipped', 'cancelled', 'unclear')
SEARCHED = ('id', 'name', 'manufacturer', 'mpn', 'kind', 'chip', 'interfaces', 'location', 'hil', 'notes')
SHORT_FORM_OVER = 30
AGENTRC = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(AGENTRC / 'lib'), str(AGENTRC / 'skills' / 'pr-babysit' / 'scripts')]
import facts  # noqa: E402
import windows  # noqa: E402


class Refusal(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def listed(problems, limit=20):
    more = [f'... and {len(problems) - limit} more'] if len(problems) > limit else []
    return '\n  '.join(['', *problems[:limit], *more])


def norm(text):
    return unicodedata.normalize('NFKC', text).casefold()


def squeeze(text):
    return re.sub(r'[\W_]+', '', norm(text))


def slug(text):
    return re.sub(r'[\W_]+', '-', norm(text)).strip('-')


def data_dir():
    path = Path(os.environ.get('INVENTORY_DIR') or '~/code/inventory').expanduser().resolve()
    for parent in (path, *path.parents):
        if (parent / 'install.py').exists() and (parent / 'instructions' / 'user.md').exists():
            raise Refusal(2, f'{path} is inside {parent}, a checkout of the public agentrc; set INVENTORY_DIR to the '
                             'private repository')
    return path


def parse(data, columns):
    """The rows of a CSV with exactly `columns`, stripped; a short or long row is a ValueError, not a guess."""
    try:
        rows = list(csv.reader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True))
    except csv.Error as e:
        raise ValueError(e) from e
    if not rows or tuple(rows[0]) != tuple(columns):
        raise ValueError(f'the columns are not {",".join(columns)}')
    for n, row in enumerate(rows[1:], 2):
        if len(row) != len(columns):
            raise ValueError(f'record {n} has {len(row)} fields, not {len(columns)}')
    return [dict(zip(columns, (field.strip() for field in row))) for row in rows[1:]]


def is_count(text):
    return re.fullmatch(r'[0-9]+', text) is not None


def is_date(text):
    try:
        return datetime.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def line_problems(line):
    if not line['order'] or not is_count(line['line']):
        yield 'needs an order and a line number'
    if not (line['sku'] or line['mpn']):
        yield 'needs a sku or an mpn'
    if line['date'] and not is_date(line['date']):
        yield f'date {line["date"]!r} is not YYYY-MM-DD'
    if line['status'] not in STATUSES:
        yield f'status {line["status"]!r} is not one of {", ".join(STATUSES)}'
    if not is_count(line['qty']) or (line['status'] == 'shipped' and int(line['qty']) == 0):
        yield f'qty {line["qty"]!r} does not fit status {line["status"]!r}'


def order_problems(lines):
    for line in lines:
        yield from (f'{line["order"]}/{line["line"]}: {p}' for p in line_problems(line))
    yield from (f'{o}/{n} is repeated' for o, n in repeated((x['order'], x['line']) for x in lines))


def item_problems(item):
    if not item['id'] or item['id'] != slug(item['id']):
        yield 'id is not lower-case words joined by "-"'
    if not item['name']:
        yield 'has no name'
    if item['kind'] and item['kind'] not in KINDS:
        yield f'kind {item["kind"]!r} is not one of {", ".join(KINDS)}'
    counts = [item[c] for c in ('have', 'free') if item[c]]
    if not all(map(is_count, counts)):
        yield 'have and free are blank or a number'
    elif len(counts) == 2 and int(item['free']) > int(item['have']):
        yield 'free is more than have'
    if (counts or item['checked']) and not is_date(item['checked']):
        yield 'checked is not the YYYY-MM-DD the count was made'
    for field in ('chip', 'interfaces'):
        if item[f'{field}_source'] and not item[field]:
            yield f'{field}_source is set but {field} is blank'
    if any(not re.fullmatch(r'[^:]+:[^:]+', name) for name in item['hil'].split()):
        yield 'hil is not <host>:<roster name> words'


def repeated(values):
    return [v for v, n in collections.Counter(values).items() if n > 1]


def product(row):
    """What identifies a product across shops, or None: a blank never matches a blank."""
    return (norm(row['manufacturer']), norm(row['mpn'])) if row['manufacturer'] and row['mpn'] else None


class Inventory:
    def __init__(self, path):
        try:
            self.items = self.load(path / 'inventory.csv', ITEM_COLUMNS)
            self.orders = {f.stem: self.load(f, ORDER_COLUMNS) for f in self.order_files(path / 'orders')}
        except OSError as e:
            raise Refusal(3, f'the inventory is unavailable: {e}') from e
        problems = list(self.problems())
        if problems:
            raise Refusal(3, f'the inventory is broken:{listed(problems)}')

    @staticmethod
    def order_files(directory):
        try:
            # Not glob(), which takes an unreadable directory for an empty one.
            return sorted(f for f in directory.iterdir() if f.match('*.csv'))
        except FileNotFoundError:
            return []

    @staticmethod
    def load(file, columns):
        try:
            return parse(file.read_bytes(), columns)
        except ValueError as e:
            raise Refusal(3, f'the inventory is broken: {file}: {e}') from e

    def problems(self):
        for item in self.items:
            yield from (f'inventory.csv {item["id"]}: {p}' for p in item_problems(item))
        yield from (f'inventory.csv: id {v} is repeated' for v in repeated(i['id'] for i in self.items))
        yield from (f'inventory.csv: {v[0]} {v[1]} is in two rows'
                    for v in repeated(p for p in map(product, self.items) if p))
        yield from (f'inventory.csv: farm board {v} is in two rows'
                    for v in repeated(h for i in self.items for h in i['hil'].split()))
        ids = {i['id'] for i in self.items}
        for seller, lines in self.orders.items():
            yield from (f'orders/{seller}.csv {p}' for p in order_problems(lines))
            yield from (f'orders/{seller}.csv {x["order"]}/{x["line"]}: item {x["item"]!r} is not in inventory.csv'
                        for x in lines if x['item'] not in ids)


def matches(word, fields):
    if len(word) < 4 and word.isalpha():
        return any(re.search(rf'(?<![^\W_]){re.escape(word)}', field) for field in map(norm, fields))
    return any(squeeze(word) in squeeze(field) for field in fields)


def title(item):
    return f'{item["id"]}  {item["name"]}  [{item["kind"] or "kind unknown"}]'


def describe(item, lines):
    yield title(item)
    yield '    ' + '; '.join(f'{f}: {item[f]}' + (f' ({item[f + "_source"]})' if item[f + '_source'] else '?')
                             for f in ('chip', 'interfaces'))
    status = collections.Counter(x['status'] for x in lines)
    if not lines:
        stock = ['no purchase record']
    elif status['cancelled'] == len(lines):
        stock = ['bought 0, every recorded order line was cancelled']
    else:
        stock = [f'bought {sum(int(x["qty"]) for x in lines if x["status"] == "shipped")}']
    if status['unclear']:
        stock.append(f'{status["unclear"]} order line(s) with unclear shipment')
    if item['checked']:
        stock.append(f'have {item["have"] or "?"}, free {item["free"] or "?"} on {item["checked"]}')
    else:
        stock.append('not counted')
    stock += [f'{label} {item[f]}' for f, label in (('hil', 'on the farm:'), ('location', 'at'), ('notes', 'note:'))
              if item[f]]
    yield '    ' + '; '.join(stock)


def grouped(lines, key):
    groups = collections.defaultdict(list)
    for line in lines:
        groups[line[key]].append(line)
    return groups


def find(inventory, words, kind):
    if not all(map(squeeze, words)):
        raise Refusal(2, 'a search word needs a letter or a digit')
    lines = grouped((x for order in inventory.orders.values() for x in order), 'item')
    found = []
    for item in inventory.items:
        fields = [item[f] for f in SEARCHED] + [x[f] for x in lines[item['id']] for f in ('sku', 'mpn', 'description')]
        if (not kind or item['kind'] in (kind, '')) and all(matches(norm(w), fields) for w in words):
            found.append(item)
    if not found:
        print(f'no matching record among {len(inventory.items)} items; that is not proof that none is owned',
              file=sys.stderr)
        return 1
    if len(found) > SHORT_FORM_OVER:
        print('\n'.join(map(title, found)))
        print(f'{len(found)} items, names only; add a word or --kind to see chips and stock')
    else:
        for item in found:
            print('\n'.join(describe(item, lines[item['id']])))
        print(f'{len(found)} item(s). "?" is unverified: a match on a name or on such a field does not prove what the '
              'hardware can do')
    return 0


def read_orders(seller, file):
    """FILE's lines in ORDER_COLUMNS, `item` blank."""
    try:
        rows = parse(file.read_bytes(), ADAFRUIT_COLUMNS if seller == 'adafruit' else ORDER_COLUMNS[:-1])
    except (OSError, ValueError) as e:
        raise Refusal(2, f'cannot read {file}: {e}') from e
    if seller != 'adafruit':
        return [{**row, 'item': ''} for row in rows]
    # The export numbers no lines and promises no order, so number them by content.
    rows.sort(key=lambda r: [r[c] for c in ('order', 'product id', 'quantity', 'product name')])
    numbers = collections.Counter()
    lines = []
    for row in rows:
        numbers[row['order']] += 1
        lines.append({'order': row['order'], 'line': str(numbers[row['order']]), 'date': '', 'sku': row['product id'],
                      'manufacturer': 'Adafruit', 'mpn': row['product id'], 'description': row['product name'],
                      'qty': row['quantity'], 'status': 'shipped', 'item': ''})
    return lines


def content(lines):
    return sorted(tuple(line[c] for c in ORDER_COLUMNS if c not in ('description', 'item')) for line in lines)


def same_product(a, b):
    makers = {norm(x['manufacturer']) for x in (a, b)} - {''}
    return len(makers) < 2 and norm(a['mpn'] or a['description']) == norm(b['mpn'] or b['description'])


def assign(inventory, seller, line, lines):
    """The id of the item `line` bought, a row added for it when it has none; `lines` are the seller's assigned ones."""
    where = f'order {line["order"]} line {line["line"]}'
    if line['sku']:
        earlier = [x for x in lines if x['sku'] == line['sku']]
    elif not line['manufacturer']:
        # By mpn, not by id: slug() gives X-1 and X.1 the same one.
        earlier = [x for x in lines if not x['sku'] and not x['manufacturer'] and norm(x['mpn']) == norm(line['mpn'])]
    else:
        earlier = []
    for other in earlier:
        if not same_product(other, line):
            was = f'{other["manufacturer"]} {other["mpn"] or other["description"]}'.strip()
            raise Refusal(2, f'{where}: sku {line["sku"]} is {was!r} in order {other["order"]}; give each variant its '
                             'own sku, or the same one its recorded text')
    recorded = [x for order in (*inventory.orders.values(), lines) for x in order]
    owners = sorted({x['item'] for x in earlier})
    key = product(line)
    if not owners and key:
        # Only without an owner by sku: that is the shop's exact product, so it outranks a split elsewhere.
        owners = sorted({x['item'] for x in recorded if product(x) == key}
                        | {i['id'] for i in inventory.items if product(i) == key})
    if len(owners) > 1:
        raise Refusal(2, f'{where}: its product is already split over items {", ".join(owners)}; record the order by '
                         'hand')
    if owners:
        return owners[0]
    new_id = slug(f'{line["manufacturer"]}-{line["mpn"]}' if key
                  else f'{seller}-{line["sku"] or line["mpn"]}')
    new = {**dict.fromkeys(ITEM_COLUMNS, ''), 'id': new_id, 'name': line['description'] or new_id,
           'manufacturer': line['manufacturer'], 'mpn': line['mpn']}
    for item in inventory.items:
        if item['id'] == new_id:
            # Only an import cut off after inventory.csv leaves such a row with no order line.
            bought = any(x['item'] == new_id for x in recorded)
            if not bought and all(norm(item[c]) == norm(new[c]) for c in ('name', 'manufacturer', 'mpn')):
                return new_id
            raise Refusal(2, f'{where}: {new_id} is already another product, {item["name"]!r}; add its row and order '
                             'line by hand')
    inventory.items.append(new)
    return new_id


def write(path, columns, rows):
    tmp = path.with_name(f'.{path.name}.tmp')
    old = path.stat() if os.name == 'posix' and path.exists() else None
    tmp.unlink(missing_ok=True)  # a killed import's, with a mode of its own
    try:
        # Private until it has the old file's group: until then the old mode would let another group open it.
        with open(tmp, 'w', encoding='utf-8', newline='',
                  opener=lambda p, flags: os.open(p, flags, 0o600 if old else 0o666)) as f:
            if old:
                if os.fstat(f.fileno()).st_gid != old.st_gid:
                    os.fchown(f.fileno(), -1, old.st_gid)
                os.fchmod(f.fileno(), stat.S_IMODE(old.st_mode))  # last: a chown may clear bits
            out = csv.DictWriter(f, columns, lineterminator='\n')
            out.writeheader()
            out.writerows(rows)
        windows.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def import_orders(path, seller, file, orders, lines):
    if not seller or seller != slug(seller):
        raise Refusal(2, f'seller {seller!r} is not lower-case words joined by "-"')
    new = read_orders(seller, file)
    by_order = grouped(new, 'order')
    if (len(by_order), len(new)) != (orders, lines):
        raise Refusal(2, f'{file.name} has {len(by_order)} orders and {len(new)} lines, not {orders} and {lines}')
    problems = list(order_problems(new))
    if problems:
        raise Refusal(2, f'{file.name}:{listed(problems)}')
    Inventory(path)  # before the lock, which would create a missing directory
    with facts.locked(path / 'inventory.csv', timeout=0):
        inventory = Inventory(path)
        recorded = inventory.orders.get(seller, [])
        old = grouped(recorded, 'order')
        changed = [o for o in by_order if o in old and content(by_order[o]) != content(old[o])]
        if changed:
            raise Refusal(2, f'recorded with other lines: order {", ".join(changed)}; correct orders/{seller}.csv by '
                             'hand, or leave the order out of the file')
        fresh = [o for o in by_order if o not in old]
        known = len(inventory.items)
        after = list(recorded)
        for line in (x for o in fresh for x in by_order[o]):
            line['item'] = assign(inventory, seller, line, after)
            after.append(line)
        inventory.orders[seller] = after
        problems = list(inventory.problems())
        if problems:
            raise Refusal(2, f'{file.name} would break the inventory:{listed(problems)}')
        if fresh:
            (path / 'orders').mkdir(exist_ok=True)
            # Items first: cut off here, a rerun finds them by id and adds the lines.
            write(path / 'inventory.csv', ITEM_COLUMNS, inventory.items)
            write(path / 'orders' / f'{seller}.csv', ORDER_COLUMNS, after)
    print(f'{seller}: {len(fresh)} new orders, {len(after) - len(recorded)} lines, {len(inventory.items) - known} new '
          f'items; {len(by_order) - len(fresh)} orders already recorded')
    for item in inventory.items[known:]:
        print(f'  to classify: {title(item)}')
    return 0


def check(inventory):
    lines = [x for order in inventory.orders.values() for x in order]
    status = collections.Counter(x['status'] for x in lines)
    print(f'ok: {len(inventory.items)} items; {len(lines)} order lines: '
          + ', '.join(f'{status[s]} {s}' for s in STATUSES))
    blank = [i['id'] for i in inventory.items if not i['kind']]
    if blank:
        print(f'{len(blank)} without a kind:{listed(blank)}')
    return 0


def emit(text):
    try:
        print(text, end='', flush=True)
    except OSError as e:
        # The reader, such as `head`, had enough; Windows reports that as EINVAL. Keep the exit flush from failing too.
        if not (isinstance(e, BrokenPipeError) or os.name == 'nt' and e.errno == errno.EINVAL):
            raise
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main(argv=None):
    parser = argparse.ArgumentParser(description=f'{__doc__}\nHeaders, every column required in this order:\n'
                                     f'  inventory.csv    {",".join(ITEM_COLUMNS)}\n'
                                     f'  a file to import {",".join(ORDER_COLUMNS[:-1])}\n', formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('find', help='items matching every word')
    p.add_argument('words', nargs='+', metavar='WORD')
    p.add_argument('--kind', choices=KINDS)
    p = commands.add_parser('import', help='add the orders of a shop')
    p.add_argument('seller')
    p.add_argument('file', type=Path)
    p.add_argument('--orders', type=int, required=True, help='orders the shop shows')
    p.add_argument('--lines', type=int, required=True, help='order lines the shop shows')
    commands.add_parser('check', help='validate the data')
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        path = data_dir()
        # Held back, so that an EINVAL from the data is never taken for a closed pipe.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            if args.command == 'import':
                code = import_orders(path, args.seller, args.file, args.orders, args.lines)
            elif args.command == 'find':
                code = find(Inventory(path), args.words, args.kind)
            else:
                code = check(Inventory(path))
        emit(out.getvalue())
        return code
    except Refusal as e:
        print(e, file=sys.stderr)
        return e.code
    except facts.Busy as e:
        print(f'another import is running: {e}', file=sys.stderr)
        return 2
    except OSError as e:
        print(f'the inventory is unavailable: {e}', file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())
