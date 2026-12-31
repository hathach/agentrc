"""Tests for the inventory skill's inventory.py, on made-up data only."""
import contextlib
import csv
import importlib.util
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, tmpdir, umask  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'skills' / 'inventory' / 'scripts' / 'inventory.py'
spec = importlib.util.spec_from_file_location('inventory_skill', SCRIPT)
inv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inv)

LINE = inv.ORDER_COLUMNS[:-1]
ADAFRUIT = ('A1,11,"Demo RP9 Board   USB C",1,0.0100,0.01', 'A1,12,"Demo Sensor   STEMMA",2,0.0100,0.02',
            'A1,12,"Demo Sensor   STEMMA",2,0.0100,0.02', 'A2,11,"Demo RP9 Board   USB C",3,0.0100,0.03')


def line(order, n, sku, maker, mpn, text, qty=1, status='shipped', date='2020-01-02'):
    return dict(zip(LINE, (order, str(n), date, sku, maker, mpn, text, str(qty), status)))


def setUpModule():
    guard_survivors(__name__)


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir(self)
        self.data = self.tmp / 'data'
        (self.data / 'orders').mkdir(parents=True)
        self.items()
        self.enterContext(mock.patch.dict(os.environ, {'INVENTORY_DIR': str(self.data)}))

    def items(self, *rows):
        self.table(self.data / 'inventory.csv', inv.ITEM_COLUMNS,
                   [{**dict.fromkeys(inv.ITEM_COLUMNS, ''), 'name': r['id'], **r} for r in rows])

    def table(self, path, columns, rows):
        with open(path, 'w', encoding='utf-8', newline='') as f:
            out = csv.DictWriter(f, columns)
            out.writeheader()
            out.writerows(rows)
        return path

    def rows(self, name):
        with open(self.data / name, encoding='utf-8', newline='') as f:
            return list(csv.DictReader(f))

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = inv.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def adafruit(self, *lines, orders=2, total=4):
        path = self.tmp / 'export.csv'
        path.write_text('\ufeff' + ','.join(f'"{c}"' if ' ' in c else c for c in inv.ADAFRUIT_COLUMNS) + '\n'
                        + '\n'.join(lines) + '\n', encoding='utf-8')
        return self.run_cli('import', 'adafruit', path, '--orders', orders, '--lines', total)

    def shop(self, *lines, seller='shop', orders=None):
        path = self.table(self.tmp / 'shop.csv', LINE, lines)
        orders = len({x['order'] for x in lines}) if orders is None else orders
        return self.run_cli('import', seller, path, '--orders', orders, '--lines', len(lines))

    def snapshot(self):
        return {p.relative_to(self.data).as_posix(): p.read_bytes() for p in self.data.rglob('*') if p.is_file()}

    def test_adafruit_import_keeps_identical_lines_and_replays_in_any_order(self):
        code, out, err = self.adafruit(*ADAFRUIT)
        self.assertEqual((code, err), (0, ''))
        self.assertIn('2 new orders, 4 lines, 2 new items', out)
        self.assertEqual([(x['order'], x['line'], x['item'], x['qty']) for x in self.rows('orders/adafruit.csv')],
                         [('A1', '1', 'adafruit-11', '1'), ('A1', '2', 'adafruit-12', '2'),
                          ('A1', '3', 'adafruit-12', '2'), ('A2', '1', 'adafruit-11', '3')])
        before = self.snapshot()
        code, out, _ = self.adafruit(*reversed(ADAFRUIT))
        self.assertEqual(code, 0)
        self.assertIn('0 new orders, 0 lines, 0 new items; 2 orders already recorded', out)
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn('0.0100', self.snapshot()['orders/adafruit.csv'].decode())

    def test_import_keeps_curated_fields_and_a_moved_item(self):
        self.adafruit(*ADAFRUIT)
        items = self.rows('inventory.csv')
        items[0].update(name='Curated', kind='board', chip='rp9', have='2', checked='2026-01-01')
        self.items(*items[:1])
        moved = [{**x, 'item': 'adafruit-11'} for x in self.rows('orders/adafruit.csv')]
        self.table(self.data / 'orders/adafruit.csv', inv.ORDER_COLUMNS, moved)
        code, _, err = self.adafruit(*ADAFRUIT, 'A3,12,"Demo Sensor",1,0.01,0.01', orders=3, total=5)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(self.rows('inventory.csv'), items[:1])
        self.assertEqual(self.rows('orders/adafruit.csv')[-1]['item'], 'adafruit-11')

    def test_import_refuses_other_totals_and_changed_orders_without_writing(self):
        first = line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1')
        self.assertEqual(self.shop(first)[0], 0)
        before = self.snapshot()
        code, _, err = self.shop(line('S2', 1, 'k2', 'Acme', 'X2', 'Acme X2'), orders=2)
        self.assertEqual(code, 2)
        self.assertIn('has 1 orders and 1 lines, not 2 and 1', err)
        for changed in ([{**first, 'qty': '2'}], [{**first, 'status': 'cancelled'}],
                        [first, line('S1', 2, 'k2', 'Acme', 'X2', 'Acme X2')]):
            code, _, err = self.shop(*changed, line('S9', 1, 'k9', 'Acme', 'X9', 'Acme X9'))
            self.assertEqual(code, 2, changed)
            self.assertIn('order S1', err)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.shop({**first, 'description': 'renamed by the shop'})[0], 0)
        self.assertEqual(self.snapshot(), before)

    def test_import_refuses_bad_lines(self):
        good = line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1')
        for change, text in (({'status': 'complete'}, 'status'), ({'qty': '0'}, 'qty'), ({'qty': '-1'}, 'qty'),
                             ({'date': '20-Jul-24'}, 'date'), ({'sku': '', 'mpn': ''}, 'needs a sku or an mpn')):
            code, _, err = self.shop({**good, **change})
            self.assertEqual(code, 2, change)
            self.assertIn(text, err)
        self.assertIn('S1/1 is repeated', self.shop(good, good)[2])
        self.assertEqual(self.run_cli('import', 'shop', self.tmp / 'none.csv', '--orders', 1, '--lines', 1)[0], 2)
        for seller in ('../shop', ''):
            code, _, err = self.shop(good, seller=seller)
            self.assertEqual((code, 'is not lower-case words' in err), (2, True), seller)
        err = self.shop(*({**good, 'line': str(n), 'qty': 'x'} for n in range(25)))[2]
        self.assertEqual((err.count('qty'), '... and 5 more' in err), (20, True))
        self.assertEqual(self.rows('inventory.csv'), [])
        self.assertEqual(list((self.data / 'orders').iterdir()), [])

    def test_shops_share_an_item_only_by_a_full_part_number(self):
        self.shop(line('S1', 1, 'k1', 'Acme', 'X-1', 'Acme X-1'), line('S1', 2, '900', '', '', 'loose module'))
        code, _, err = self.shop(line('T1', 1, 't1', 'ACME', 'x-1', 'same'), line('T1', 2, '900', '', '', 'other'),
                                 line('T1', 3, 't3', '', 'X-1', 'no maker'), seller='taobao')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([x['item'] for x in self.rows('orders/taobao.csv')],
                         ['acme-x-1', 'taobao-900', 'taobao-t3'])
        code, _, err = self.shop(line('S2', 1, 'k2', 'Acme', 'X.1', 'another part, same id'))
        self.assertEqual(code, 2)
        self.assertIn('acme-x-1 is already another product', err)

    def test_import_cut_off_between_the_files_is_finished_by_a_rerun(self):
        lines = line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1'), line('S1', 2, '900', '', '', 'loose module')
        write = inv.write

        def cut(path, *args):
            if path.name == 'shop.csv':
                raise KeyboardInterrupt
            write(path, *args)
        with mock.patch.object(inv, 'write', cut), self.assertRaises(KeyboardInterrupt):
            self.shop(*lines)
        self.assertFalse((self.data / 'orders/shop.csv').exists())
        items = self.rows('inventory.csv')
        items[1]['notes'] = 'curated since'
        self.items(*items)
        self.assertEqual(self.shop(*lines)[0], 0)
        self.assertEqual(self.rows('inventory.csv'), items)
        self.assertEqual([x['item'] for x in self.rows('orders/shop.csv')], ['acme-x1', 'shop-900'])

    def test_failed_write_is_unavailable_and_leaves_the_files(self):
        self.shop(line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1'))
        before = self.snapshot()
        with mock.patch.object(inv.windows.os, 'replace', side_effect=OSError('disk')):
            code, _, err = self.shop(line('S2', 1, 'k2', 'Acme', 'X2', 'Acme X2'))
        self.assertEqual((code, 'disk' in err), (3, True))
        self.assertEqual(self.snapshot(), before)

    @unittest.skipIf(os.name == 'nt', 'POSIX mode bits')
    def test_import_keeps_the_mode_of_the_files_it_replaces(self):
        files = [self.data / 'inventory.csv', self.data / 'orders' / 'shop.csv']
        with umask(0o022):
            self.assertEqual(self.shop(line('S0', 1, 'k0', 'Acme', 'X0', 'Acme X0'))[0], 0)
            self.assertEqual(files[1].stat().st_mode & 0o777, 0o644)  # a new file: the umask's
            for n, mode in enumerate((0o600, 0o400, 0o664), 1):
                for path in files:
                    path.chmod(mode)
                    leftover = path.with_name(f'.{path.name}.tmp')
                    leftover.touch()
                    leftover.chmod(0o444)  # by an import killed while the file had this mode
                self.assertEqual(self.shop(line(f'S{n}', 1, f'k{n}', 'Acme', f'X{n}', f'Acme X{n}'))[0], 0)
                self.assertEqual([oct(p.stat().st_mode & 0o777) for p in files], [oct(mode)] * 2)

    def files_of_another_group(self):
        """The data files after a first import, 0640 with a group new files do not get; that group."""
        self.assertEqual(self.shop(line('S0', 1, 'k0', 'Acme', 'X0', 'Acme X0'))[0], 0)
        files = [self.data / 'inventory.csv', self.data / 'orders' / 'shop.csv']
        others = sorted(set(os.getgroups()) - {p.stat().st_gid for p in files})
        if not others:
            self.skipTest('this process has no supplementary group')
        for path in files:
            os.chown(path, -1, others[0])
            path.chmod(0o640)
        return files, others[0]

    @unittest.skipUnless(os.name == 'posix', 'POSIX groups')
    def test_import_keeps_the_group_of_the_files_it_replaces(self):
        files, gid = self.files_of_another_group()
        self.assertEqual(self.shop(line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1'))[0], 0)
        self.assertEqual([(p.stat().st_gid, oct(p.stat().st_mode & 0o777)) for p in files], [(gid, '0o640')] * 2)

    @unittest.skipUnless(os.name == 'posix', 'POSIX groups')
    def test_import_replaces_nothing_when_it_cannot_keep_the_group(self):
        self.files_of_another_group()
        before = self.snapshot()
        with mock.patch.object(inv.os, 'fchown', side_effect=PermissionError('not a member')):
            code, _, err = self.shop(line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1'))
        self.assertEqual((code, 'not a member' in err), (3, True))
        self.assertEqual(self.snapshot(), before)

    def test_import_is_refused_while_another_holds_the_lock_only(self):
        good = line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1')
        with inv.facts.locked(self.data / 'inventory.csv'):
            code, _, err = self.shop(good)
        self.assertEqual((code, 'another import is running' in err), (2, True))
        self.assertEqual(self.rows('inventory.csv'), [])
        self.assertEqual(self.shop(good)[0], 0)

    def test_products_are_never_merged_by_a_shared_sku_or_id(self):
        for lines in (
                (line('S1', 1, 'same', 'Acme', 'X1', 'one'), line('S2', 1, 'same', 'Acme', 'X2', 'two')),
                (line('S1', 1, 'same', '', 'X1', 'one'), line('S2', 1, 'same', 'MakerA', 'X1', 'one'),
                 line('S3', 1, 'same', 'MakerB', 'X1', 'one')),
                (line('S1', 1, '777', '', '', 'CAN variant'), line('S1', 2, '777', '', '', 'display variant')),
                (line('S1', 1, 'A/B', '', '', 'thing'), line('S1', 2, 'A-B', '', '', 'thing'))):
            code, _, err = self.shop(*lines)
            self.assertEqual(code, 2, lines)
            self.assertRegex(err, 'own sku|another product')
        self.assertEqual(self.rows('inventory.csv'), [])

    def test_a_repeated_part_number_alone_reuses_its_item(self):
        code, _, err = self.shop(line('S1', 1, '', '', 'X-1', 'widget'), line('S1', 2, '', '', 'x-1', 'renamed'))
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([x['item'] for x in self.rows('orders/shop.csv')], ['shop-x-1'] * 2)
        self.items({'id': 'moved'})
        self.table(self.data / 'orders/shop.csv', inv.ORDER_COLUMNS,
                   [{**x, 'item': 'moved'} for x in self.rows('orders/shop.csv')])
        code, _, err = self.shop(line('S2', 1, '', '', 'X-1', 'widget'))
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([x['item'] for x in self.rows('orders/shop.csv')], ['moved'] * 3)
        self.assertEqual([i['id'] for i in self.rows('inventory.csv')], ['moved'])

    def test_a_part_number_alone_matches_only_another_one_alone(self):
        for first in (line('S1', 1, '', '', 'X-1', 'one'), line('S1', 1, 'X.1', '', '', 'one')):
            code, _, err = self.shop(first, line('S2', 1, '', '', 'X.1', 'two'))
            self.assertEqual((code, 'shop-x-1 is already another product' in err), (2, True), first)
        self.assertEqual(self.rows('inventory.csv'), [])
        code, _, err = self.shop(line('S1', 1, '', 'Acme', 'X-1', 'one'), line('S1', 2, 'k2', '', 'X-1', 'two'),
                                 line('S2', 1, '', '', 'X-1', 'three'))
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([x['item'] for x in self.rows('orders/shop.csv')], ['acme-x-1', 'shop-k2', 'shop-x-1'])

    def test_a_product_split_over_items_is_refused_not_guessed(self):
        self.items({'id': 'left', 'mpn': 'X-1'}, {'id': 'right', 'mpn': 'X-1'})
        for sku in ('', 'k1'):
            split = [{**line(f'S{n}', 1, sku, '', 'X-1', 'widget'), 'item': item}
                     for n, item in enumerate(('left', 'right'), 1)]
            for rows in (split, split[::-1]):
                with self.subTest(sku=sku, first=rows[0]['item']):
                    self.table(self.data / 'orders/shop.csv', inv.ORDER_COLUMNS, rows)
                    self.assertEqual(self.run_cli('check')[0], 0)
                    self.assertIn('2 item(s)', self.run_cli('find', 'x-1')[1])
                    recorded = [{c: x[c] for c in LINE} for x in rows]
                    self.assertEqual(self.shop(*recorded)[0], 0)
                    before = self.snapshot()
                    code, _, err = self.shop(*recorded, line('S3', 1, sku, '', 'X-1', 'widget'))
                    self.assertEqual(code, 2)
                    self.assertIn('order S3 line 1: ', err)
                    self.assertIn('left, right; record the order by hand', err)
                    self.assertEqual(self.snapshot(), before)

    def recorded_as(self, *owners):
        """One shop order line of Acme X-1 per item in `owners`, each under a sku of its own: k1, k2..."""
        self.table(self.data / 'orders/shop.csv', inv.ORDER_COLUMNS,
                   [{**line(f'S{n}', 1, f'k{n}', 'Acme', 'X-1', 'widget'), 'item': item}
                    for n, item in enumerate(owners, 1)])

    def test_a_product_split_over_items_by_sku_is_refused_for_a_new_sku(self):
        for right, owners in (({}, ('left', 'right')), ({'manufacturer': 'ACME', 'mpn': 'x-1'}, ('left',))):
            self.items({'id': 'left'}, {'id': 'right', **right})
            self.recorded_as(*owners)
            self.assertEqual(self.shop(line('S1', 1, 'k1', 'Acme', 'X-1', 'widget'))[0], 0)
            before = self.snapshot()
            for seller, sku in (('shop', 'k9'), ('shop', ''), ('taobao', 't1')):
                with self.subTest(owners=owners, seller=seller, sku=sku):
                    code, _, err = self.shop(line('N1', 1, sku, 'acme', 'x-1', 'widget'), seller=seller)
                    self.assertEqual(code, 2)
                    self.assertIn('order N1 line 1: ', err)
                    self.assertIn('left, right; record the order by hand', err)
                    self.assertEqual(self.snapshot(), before)
            code, _, err = self.shop(line('S9', 1, 'k1', 'Acme', 'X-1', 'widget'))
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(self.rows('orders/shop.csv')[-1]['item'], 'left')

    def test_a_new_sku_reuses_the_item_recorded_for_its_full_part_number(self):
        self.items({'id': 'moved'})
        self.recorded_as('moved')
        for seller, sku in (('shop', 'k9'), ('shop', ''), ('taobao', 't1')):
            code, _, err = self.shop(line('N' + sku, 1, sku, 'ACME', 'x-1', 'widget'), seller=seller)
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(self.rows(f'orders/{seller}.csv')[-1]['item'], 'moved')
        self.assertEqual([i['id'] for i in self.rows('inventory.csv')], ['moved'])

    def test_import_that_would_break_the_inventory_writes_nothing(self):
        before = self.snapshot()
        code, _, err = self.shop(line('S1', 1, 'k', '---', '...', 'no letters'))
        self.assertEqual((code, 'would break' in err), (2, True))
        self.assertEqual({k: v for k, v in self.snapshot().items() if k != 'inventory.lock'}, before)

    def test_unclassified_items_are_listed_and_not_hidden_by_kind(self):
        out = self.shop(line('S1', 1, 'k1', 'Acme', 'RP9', 'Acme RP9 USB'))[1]
        self.assertIn('to classify: acme-rp9', out)
        code, out, _ = self.run_cli('find', 'rp9', '--kind', 'board')
        self.assertEqual(code, 0)
        self.assertIn('[kind unknown]\n    chip: ?; interfaces: ?\n', out)
        self.assertIn('1 without a kind:\n  acme-rp9', self.run_cli('check')[1])

    def test_a_long_result_is_names_only(self):
        self.items(*({'id': f'board-{n}', 'chip': 'rp9'} for n in range(31)))
        out = self.run_cli('find', 'board')[1].splitlines()
        self.assertEqual(len(out), 32)
        self.assertIn('31 items, names only', out[-1])
        self.assertIn('chip: rp9?', self.run_cli('find', 'board-30')[1])

    def test_find_counts_shipped_only_and_marks_the_rest(self):
        self.shop(line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1', 2),
                  line('S1', 2, 'k1', 'Acme', 'X1', 'Acme X1', 5, 'cancelled'),
                  line('S1', 3, 'k1', 'Acme', 'X1', 'Acme X1', 7, 'unclear'),
                  line('S1', 4, 'k4', 'Acme', 'X4', 'Acme X4', 3, 'cancelled'))
        out = self.run_cli('find', 'x1')[1]
        self.assertIn('bought 2; 1 order line(s) with unclear shipment; not counted', out)
        self.assertIn('bought 0, every recorded order line was cancelled; not counted', self.run_cli('find', 'x4')[1])

    def test_find_shows_provenance_stock_and_farm(self):
        self.items({'id': 'a', 'kind': 'board', 'chip': 'esp99-p4', 'interfaces': 'usb-hs can', 'chip_source': '12 p3',
                    'have': '2', 'free': '0', 'checked': '2026-01-01', 'hil': 'ci:a_board', 'location': 'box 3'})
        code, out, _ = self.run_cli('find', 'esp99')
        self.assertEqual(code, 0)
        self.assertIn('[board]', out)
        self.assertIn('chip: esp99-p4 (12 p3); interfaces: usb-hs can?', out)
        self.assertIn('no purchase record; have 2, free 0 on 2026-01-01; on the farm: ci:a_board; at box 3', out)

    def test_find_matching(self):
        self.items({'id': 'one', 'name': 'Demo ESP99 P4 Board', 'kind': 'board', 'interfaces': 'can usb-hs'},
                   {'id': 'two', 'name': 'Barcode Scanner', 'kind': 'module', 'notes': 'featherwing'})
        for words, want in ((['esp99-p4'], ['one']), (['ESP99P4'], ['one']), (['can'], ['one']), (['usb'], ['one']),
                            (['scan'], ['two']), (['wing'], ['two']), (['demo', 'can'], ['one']),
                            (['demo', 'scanner'], []), (['board', '--kind', 'module'], [])):
            code, out, err = self.run_cli('find', *words)
            self.assertEqual([x.split()[0] for x in out.splitlines()[:-1] if not x.startswith(' ')], want, words)
            self.assertEqual(code, 0 if want else 1, words)
            self.assertEqual('not proof that none is owned' in err, not want)
        self.assertEqual(self.run_cli('find', '--', '-')[0], 2)

    def test_unavailable_or_broken_data_is_never_no_match(self):
        with mock.patch.dict(os.environ, {'INVENTORY_DIR': str(self.tmp / 'absent')}):
            code, out, err = self.run_cli('find', 'x')
        self.assertEqual((code, out), (3, ''))
        self.assertIn('unavailable', err)
        (self.data / 'inventory.csv').write_text('id,name\n', encoding='utf-8')
        self.assertEqual(self.run_cli('find', 'x')[0], 3)
        good = {'id': 'a'}
        for rows, text in (([good, good], 'id a is repeated'), ([{'id': 'A b'}], 'id is not'),
                           ([{**good, 'kind': 'thing'}], 'kind'), ([{**good, 'have': '1'}], 'checked'),
                           ([{**good, 'have': '1', 'free': '2', 'checked': '2026-01-01'}], 'free is more'),
                           ([{**good, 'have': 'two', 'checked': '2026-01-01'}], 'blank or a number'),
                           ([{**good, 'chip_source': 'x'}], 'chip is blank'), ([{**good, 'hil': 'board'}], 'hil is not'),
                           ([{**good, 'hil': 'ci:x'}, {'id': 'b', 'hil': 'ci:x'}], 'farm board ci:x is in two'),
                           ([{**good, 'manufacturer': 'M', 'mpn': 'P'}, {'id': 'b', 'manufacturer': 'm', 'mpn': 'p'}],
                            'in two rows')):
            self.items(*rows)
            code, _, err = self.run_cli('check')
            self.assertEqual(code, 3, rows)
            self.assertIn(text, err)
        self.items(good)
        self.assertEqual(self.run_cli('check')[0], 0)
        self.table(self.data / 'orders/shop.csv', inv.ORDER_COLUMNS,
                   [{**line('S1', 1, 'k', 'M', 'P', 'd'), 'item': 'gone'}])
        self.assertIn("item 'gone' is not in inventory.csv", self.run_cli('check')[2])

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0, 'needs POSIX permissions that bind the caller')
    def test_unreadable_orders_directory_is_unavailable_not_empty(self):
        self.shop(line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1'))
        before = self.snapshot()
        orders = self.data / 'orders'
        self.addCleanup(orders.chmod, 0o700)
        orders.chmod(0o300)  # files in it can still be opened and replaced by name
        results = [self.run_cli('find', 'x1'), self.run_cli('check'),
                   self.shop(line('S2', 1, 'k2', 'Acme', 'X2', 'Acme X2'))]
        orders.chmod(0o700)
        for code, out, err in results:
            self.assertEqual((code, out, 'unavailable' in err), (3, '', True))
        self.assertEqual(self.snapshot(), before)

    def test_missing_orders_directory_is_empty(self):
        (self.data / 'orders').rmdir()
        self.assertEqual(self.run_cli('check')[0], 0)
        self.assertEqual(self.shop(line('S1', 1, 'k1', 'Acme', 'X1', 'Acme X1'))[0], 0)
        self.assertEqual(len(self.rows('orders/shop.csv')), 1)

    def test_check_counts_lines_by_status(self):
        self.shop(line('S1', 1, 'a', '', '', 'a'), line('S1', 2, 'b', '', '', 'b', 0, 'unclear'))
        self.assertEqual(self.run_cli('check')[1], 'ok: 2 items; 2 order lines: 1 shipped, 0 cancelled, 1 unclear\n'
                         '2 without a kind:\n  shop-a\n  shop-b\n')

    def test_a_reader_that_stops_early_is_not_an_error(self):
        for count in (1, 2000):
            self.items(*({'id': f'board-{n}', 'name': 'x' * 200} for n in range(count)))
            read, write = os.pipe()
            os.close(read)
            try:
                done = subprocess.run([sys.executable, str(SCRIPT), 'find', 'board'], stdout=write,
                                      stderr=subprocess.PIPE)
            finally:
                os.close(write)
            self.assertEqual((done.returncode, done.stderr), (0, b''), count)

    def test_help_gives_the_exact_headers(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()) as out:
            inv.main(['--help'])
        for columns in (inv.ITEM_COLUMNS, LINE):
            self.assertIn(' ' + ','.join(columns) + '\n', out.getvalue())

    def test_data_inside_any_checkout_of_this_repository_is_refused(self):
        (self.tmp / 'agentrc' / 'instructions').mkdir(parents=True)
        for name in ('install.py', 'instructions/user.md'):
            (self.tmp / 'agentrc' / name).touch()
        for inside in (ROOT / 'skills', self.tmp / 'agentrc' / 'private'):
            with mock.patch.dict(os.environ, {'INVENTORY_DIR': str(inside)}):
                for args in (['check'], ['find', 'x'], ['import', 'shop', self.tmp / 'x', '--orders', 1, '--lines', 1]):
                    code, _, err = self.run_cli(*args)
                    self.assertEqual(code, 2)
                    self.assertIn('public agentrc', err)


if __name__ == '__main__':
    unittest.main()
