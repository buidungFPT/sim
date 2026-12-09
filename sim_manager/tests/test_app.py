"""Functional tests for every screen and action. Run from sim_manager/: python -m unittest -v"""
import io, os, re, sys, stat, shutil, subprocess, tempfile, threading, time, unittest
from datetime import datetime, timedelta, timezone

os.environ['TZ'] = 'UTC'; time.tzset()  # behave like a cloud server (Vercel runs in UTC)

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import app as m

ADMIN = ('admin', 'admin123@')
AG1 = ('daily01', 'Daily01@123')
AG2 = ('daily02', 'Daily02@123')
ADMIN_PAGES = ['/agencies', '/finance', '/users', '/audit']
ALL_PAGES = ['/dashboard', '/sims', '/batches', '/customers', '/reports'] + ADMIN_PAGES


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        m.DB = os.path.join(self.tmp, 'test.db')
        m.app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
        m.app.logger.disabled = True

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def client(self, who=None):
        c = m.app.test_client()
        if who:
            r = c.post('/login', data={'username': who[0], 'password': who[1]})
            self.assertEqual(r.status_code, 302, f'login failed for {who[0]}')
        return c

    def post(self, c, url, **data):
        r = c.post(url, data=data, follow_redirects=True)
        self.assertNotEqual(r.status_code, 500, f'{url} crashed with {data}')
        return r, r.get_data(as_text=True)

    def assertFlashError(self, body):
        self.assertIn('class="flash error"', body)

    def assertFlashOk(self, body):
        self.assertIn('class="flash success"', body)
        self.assertNotIn('class="flash error"', body)

    def q(self, sql, *args):
        con = m.sqlite3.connect(m.DB); con.row_factory = m.sqlite3.Row
        try: return con.execute(sql, args).fetchall()
        finally: con.close()

    def add_sim(self, c, phone, **kw):
        return self.post(c, '/sims/add', phone=phone, **kw)

    def batch(self, c, phones, agency_id='1', **kw):
        return self.post(c, '/batches/create', agency_id=agency_id, phones=phones, **kw)


class AuthAndPermissions(Base):
    def test_login_wrong_password_shows_error(self):
        r, body = self.post(self.client(), '/login', username='admin', password='wrong')
        self.assertFlashError(body)

    def test_login_logout(self):
        c = self.client(ADMIN)
        self.assertEqual(c.get('/dashboard').status_code, 200)
        c.get('/logout')
        self.assertEqual(c.get('/dashboard').status_code, 302)

    def test_pages_require_login(self):
        c = self.client()
        for p in ALL_PAGES + ['/export/sims.csv']:
            r = c.get(p)
            self.assertEqual(r.status_code, 302, p)
            self.assertIn('/login', r.headers['Location'])

    def test_every_screen_renders_for_admin(self):
        c = self.client(ADMIN)
        for p in ALL_PAGES:
            self.assertEqual(c.get(p).status_code, 200, p)

    def test_every_screen_renders_for_agency(self):
        c = self.client(AG1)
        for p in ['/dashboard', '/sims', '/batches', '/customers', '/reports']:
            self.assertEqual(c.get(p).status_code, 200, p)

    def test_agency_blocked_from_admin_screens_and_actions(self):
        c = self.client(AG1)
        for p in ADMIN_PAGES + ['/export/finance.csv']:
            self.assertEqual(c.get(p).status_code, 403, p)
        for p in ['/sims/add', '/batches/create', '/agencies/update', '/finance', '/users/create']:
            self.assertEqual(c.post(p, data={}).status_code, 403, p)

    def test_inactive_user_cannot_login(self):
        self.client().get('/login')  # first request creates the database
        con = m.db(); con.execute("UPDATE users SET active=0 WHERE username='daily02'"); con.commit(); con.close()
        r, body = self.post(self.client(), '/login', username=AG2[0], password=AG2[1])
        self.assertFlashError(body)


class Sims(Base):
    def test_add_sim_and_list(self):
        c = self.client(ADMIN)
        r, body = self.add_sim(c, '0909888888', cost_price='100000', list_price='2000000', notes='VIP')
        self.assertFlashOk(body)
        self.assertIn('0909888888', c.get('/sims').get_data(as_text=True))
        s = self.q('SELECT * FROM sims')[0]
        self.assertEqual((s['status'], s['cost_price'], s['list_price']), ('in_stock', 100000, 2000000))

    def test_duplicate_sim_rejected(self):
        c = self.client(ADMIN)
        self.add_sim(c, '0909888888')
        r, body = self.add_sim(c, '0909888888')
        self.assertFlashError(body)
        self.assertEqual(len(self.q('SELECT * FROM sims')), 1)

    def test_phone_is_normalized(self):
        c = self.client(ADMIN)
        self.add_sim(c, ' 0909.888-888 ')
        r, body = self.add_sim(c, '0909 888 888')
        self.assertFlashError(body)
        self.assertEqual([s['phone'] for s in self.q('SELECT phone FROM sims')], ['0909888888'])

    def test_invalid_phone_rejected(self):
        c = self.client(ADMIN)
        for bad in ['abc', '09x9', '']:
            r, body = self.add_sim(c, bad)
            self.assertFlashError(body)
        self.assertEqual(len(self.q('SELECT * FROM sims')), 0)

    def test_invalid_or_negative_price_rejected(self):
        c = self.client(ADMIN)
        for kw in [dict(cost_price='abc'), dict(list_price='1e'), dict(cost_price='-5')]:
            r, body = self.add_sim(c, '0909000001', **kw)
            self.assertFlashError(body)
        self.assertEqual(len(self.q('SELECT * FROM sims')), 0)

    def test_search_and_status_filter(self):
        c = self.client(ADMIN)
        self.add_sim(c, '0909111111'); self.add_sim(c, '0912222222')
        self.batch(c, '0912222222')
        body = c.get('/sims?q=0909').get_data(as_text=True)
        self.assertIn('0909111111', body); self.assertNotIn('0912222222', body)
        body = c.get('/sims?status=assigned').get_data(as_text=True)
        self.assertIn('0912222222', body); self.assertNotIn('0909111111', body)

    def test_agency_sees_only_own_sims(self):
        c = self.client(ADMIN)
        self.batch(c, '0901000001', agency_id='1'); self.batch(c, '0902000002', agency_id='2')
        body = self.client(AG1).get('/sims').get_data(as_text=True)
        self.assertIn('0901000001', body); self.assertNotIn('0902000002', body)
        self.assertNotIn('Giá nhập', body)  # cost price hidden from agencies


class Batches(Base):
    def test_batch_assigns_new_and_stock_sims(self):
        c = self.client(ADMIN)
        self.add_sim(c, '0909000001')
        r, body = self.batch(c, '0909000001\n0909000002, 0909000003', code='DOT-1', period='T12', issued_at='2026-12-01', note='n')
        self.assertFlashOk(body)
        rows = self.q('SELECT phone,status,agency_id FROM sims ORDER BY phone')
        self.assertEqual([(s['phone'], s['status'], s['agency_id']) for s in rows],
                         [('0909000001', 'assigned', 1), ('0909000002', 'assigned', 1), ('0909000003', 'assigned', 1)])
        b = self.q('SELECT * FROM batches')[0]
        self.assertEqual((b['code'], b['period'], b['issued_at'], b['note']), ('DOT-1', 'T12', '2026-12-01', 'n'))
        self.assertIn('DOT-1', c.get('/batches').get_data(as_text=True))

    def test_batch_with_already_assigned_sim_rolls_back(self):
        c = self.client(ADMIN)
        self.batch(c, '0909000001', code='A')
        r, body = self.batch(c, '0909000002\n0909000001', code='B', agency_id='2')
        self.assertFlashError(body)
        self.assertEqual(len(self.q("SELECT * FROM sims WHERE phone='0909000002'")), 0)
        self.assertEqual(len(self.q("SELECT * FROM batches WHERE code='B'")), 0)

    def test_same_number_twice_in_one_batch_is_deduplicated(self):
        c = self.client(ADMIN)
        r, body = self.batch(c, '0909000001\n0909 000 001')
        self.assertFlashOk(body)
        self.assertEqual(len(self.q('SELECT * FROM sims')), 1)

    def test_duplicate_batch_code_has_clear_message(self):
        c = self.client(ADMIN)
        self.batch(c, '0909000001', code='DOT-X')
        r, body = self.batch(c, '0909000002', code='DOT-X')
        self.assertFlashError(body)
        self.assertIn('Mã đợt', body)
        self.assertNotIn('UNIQUE constraint', body)

    def test_invalid_input_rejected(self):
        c = self.client(ADMIN)
        for kw in [dict(phones=''), dict(phones='abc'), dict(phones='0909000001', agency_id='99'),
                   dict(phones='0909000001', agency_id='x')]:
            r, body = self.post(c, '/batches/create', **{'agency_id': '1', **kw})
            self.assertFlashError(body)
        self.assertEqual(len(self.q('SELECT * FROM batches')), 0)

    def test_agency_sees_only_own_batches(self):
        c = self.client(ADMIN)
        self.batch(c, '0901000001', code='FOR-1', agency_id='1'); self.batch(c, '0902000002', code='FOR-2', agency_id='2')
        body = self.client(AG1).get('/batches').get_data(as_text=True)
        self.assertIn('FOR-1', body); self.assertNotIn('FOR-2', body)
        self.assertNotIn('Tạo đợt cấp SIM mới', body)


class Selling(Base):
    def setUp(self):
        super().setUp()
        a = self.client(ADMIN)
        self.post(a, '/agencies/update', id='1', commission_rate='10', deposit='0', monthly_fee='0', contact='', phone='')
        self.add_sim(a, '0909000001', list_price='2000000')
        self.batch(a, '0909000001\n0909000002', agency_id='1')
        self.batch(a, '0902000002', agency_id='2')
        self.sid = {s['phone']: s['id'] for s in self.q('SELECT id,phone FROM sims')}

    def test_agency_sells_own_sim_with_commission(self):
        c = self.client(AG1)
        r, body = self.post(c, f"/sell/{self.sid['0909000001']}", customer_name='Nguyen Van A', customer_phone='0988',
                            identity_ref='0123', address='HN', sale_price='3000000')
        self.assertFlashOk(body)
        s = self.q("SELECT * FROM sims WHERE phone='0909000001'")[0]
        self.assertEqual((s['status'], s['sale_price'], s['commission']), ('sold', 3000000, 300000))
        cu = self.q('SELECT * FROM customers')[0]
        self.assertEqual((cu['name'], cu['agency_id'], cu['phone'], cu['identity_ref'], cu['address']),
                         ('Nguyen Van A', 1, '0988', '0123', 'HN'))
        self.assertIn('Nguyen Van A', c.get('/customers').get_data(as_text=True))
        self.assertNotIn('Nguyen Van A', self.client(AG2).get('/customers').get_data(as_text=True))

    def test_empty_price_uses_list_price(self):
        self.post(self.client(AG1), f"/sell/{self.sid['0909000001']}", customer_name='A', sale_price='')
        self.assertEqual(self.q("SELECT sale_price FROM sims WHERE phone='0909000001'")[0][0], 2000000)

    def test_cannot_sell_other_agency_sim(self):
        r = self.client(AG1).post(f"/sell/{self.sid['0902000002']}", data={'customer_name': 'A'})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.q("SELECT status FROM sims WHERE phone='0902000002'")[0][0], 'assigned')

    def test_cannot_sell_twice_or_unknown(self):
        c = self.client(AG1)
        self.post(c, f"/sell/{self.sid['0909000001']}", customer_name='A', sale_price='1')
        r, body = self.post(c, f"/sell/{self.sid['0909000001']}", customer_name='B', sale_price='1')
        self.assertFlashError(body)
        self.assertEqual(c.post('/sell/99999', data={'customer_name': 'A'}).status_code, 404)
        self.assertEqual(len(self.q('SELECT * FROM customers')), 1)

    def test_invalid_sale_input_rejected(self):
        c = self.client(AG1)
        for kw in [dict(customer_name='', sale_price='1'), dict(customer_name='A', sale_price='abc'),
                   dict(customer_name='A', sale_price='-1')]:
            r, body = self.post(c, f"/sell/{self.sid['0909000002']}", **kw)
            self.assertFlashError(body)
        self.assertEqual(self.q("SELECT status FROM sims WHERE phone='0909000002'")[0][0], 'assigned')
        self.assertEqual(len(self.q('SELECT * FROM customers')), 0)


class AgenciesFinanceUsers(Base):
    def test_update_agency(self):
        c = self.client(ADMIN)
        r, body = self.post(c, '/agencies/update', id='2', commission_rate='12.5', deposit='30000000',
                            monthly_fee='6000000', contact='Anh B', phone='0911')
        self.assertFlashOk(body)
        a = self.q('SELECT * FROM agencies WHERE id=2')[0]
        self.assertEqual((a['commission_rate'], a['deposit'], a['monthly_fee'], a['contact'], a['phone']),
                         (12.5, 30000000, 6000000, 'Anh B', '0911'))

    def test_update_agency_invalid_input(self):
        c = self.client(ADMIN)
        for kw in [dict(commission_rate='abc'), dict(commission_rate='101'), dict(commission_rate='-1'),
                   dict(deposit='-5'), dict(id='99'), dict(id='x')]:
            r, body = self.post(c, '/agencies/update', **{'id': '1', 'commission_rate': '5', 'deposit': '0', 'monthly_fee': '0', **kw})
            self.assertFlashError(body)
        self.assertEqual(self.q('SELECT commission_rate FROM agencies WHERE id=1')[0][0], 0)

    def test_finance_record_redirects_so_refresh_does_not_duplicate(self):
        c = self.client(ADMIN)
        r = c.post('/finance', data=dict(agency_id='1', kind='deposit', amount='25000000', description='Coc', txn_date='2026-12-01'))
        self.assertEqual(r.status_code, 302)
        body = c.get(r.headers['Location']).get_data(as_text=True)
        self.assertFlashOk(body)
        self.assertIn('Coc', body)
        t = self.q('SELECT * FROM transactions')
        self.assertEqual(len(t), 1)
        self.assertEqual((t[0]['amount'], t[0]['kind'], t[0]['txn_date']), (25000000, 'deposit', '2026-12-01'))

    def test_finance_invalid_input(self):
        c = self.client(ADMIN)
        for kw in [dict(amount='abc'), dict(amount='-1'), dict(amount=''), dict(kind='hack'), dict(agency_id='99')]:
            r, body = self.post(c, '/finance', **{'agency_id': '1', 'kind': 'deposit', 'amount': '1000', **kw})
            self.assertFlashError(body)
        self.assertEqual(len(self.q('SELECT * FROM transactions')), 0)

    def test_finance_shows_in_reports_and_export(self):
        c = self.client(ADMIN)
        self.post(c, '/finance', agency_id='1', kind='monthly_fee', amount='5000000', description='Phi T12')
        self.assertIn('Phi T12', self.client(AG1).get('/reports').get_data(as_text=True))
        self.assertNotIn('Phi T12', self.client(AG2).get('/reports').get_data(as_text=True))
        self.assertIn('Phi T12', c.get('/export/finance.csv').get_data(as_text=True))

    def test_create_user_and_login(self):
        c = self.client(ADMIN)
        r, body = self.post(c, '/users/create', username='nguyenchung', password='Chung@123', role='agency', agency_id='1')
        self.assertFlashOk(body)
        nc = self.client(('nguyenchung', 'Chung@123'))
        self.assertEqual(nc.get('/agencies').status_code, 403)
        r, body = self.post(c, '/users/create', username='boss', password='Boss@1234', role='admin', agency_id='1')
        self.assertFlashOk(body)
        self.assertIsNone(self.q("SELECT agency_id FROM users WHERE username='boss'")[0][0])

    def test_create_user_invalid_input(self):
        c = self.client(ADMIN)
        for kw in [dict(username='admin'), dict(username='  '), dict(password='short'),
                   dict(role='root'), dict(agency_id='99'), dict(agency_id='')]:
            r, body = self.post(c, '/users/create', **{'username': 'newuser', 'password': 'Abc@12345', 'role': 'agency', 'agency_id': '1', **kw})
            self.assertFlashError(body)
            self.assertNotIn('constraint', body)
        self.assertEqual(len(self.q('SELECT * FROM users')), 3)


class ReportsDashboardExport(Base):
    def setUp(self):
        super().setUp()
        a = self.client(ADMIN)
        self.post(a, '/agencies/update', id='1', commission_rate='10', deposit='0', monthly_fee='0')
        self.add_sim(a, '0900000000')  # stays in company stock
        self.batch(a, '0909000001\n0909000002', code='DOT-A', agency_id='1')
        self.batch(a, '0902000002', code='DOT-B', agency_id='2')
        sid = self.q("SELECT id FROM sims WHERE phone='0909000001'")[0][0]
        self.post(self.client(AG1), f'/sell/{sid}', customer_name='A', sale_price='3000000')

    def test_dashboard_numbers_and_batch_code(self):
        body = self.client(ADMIN).get('/dashboard').get_data(as_text=True)
        nums = re.findall(r'<b>([^<]*)</b>', body)
        self.assertEqual(nums[:3], ['4', '1', '3'])
        self.assertIn('3,000,000', nums[3])
        self.assertIn('DOT-A', body)
        body = self.client(AG1).get('/dashboard').get_data(as_text=True)
        self.assertEqual(re.findall(r'<b>([^<]*)</b>', body)[:3], ['2', '1', '1'])
        self.assertNotIn('0902000002', body)

    def test_reports_rows(self):
        body = self.client(ADMIN).get('/reports').get_data(as_text=True)
        self.assertNotIn('None', body)
        self.assertIn('Kho công ty', body)
        self.assertIn('300,000', body)
        body = self.client(AG1).get('/reports').get_data(as_text=True)
        self.assertNotIn('Đại lý 02', body)

    def test_export_sims_scoped(self):
        csv_admin = self.client(ADMIN).get('/export/sims.csv').get_data(as_text=True)
        self.assertTrue(csv_admin.startswith('﻿Số SIM'))
        for p in ['0900000000', '0909000001', '0902000002']: self.assertIn(p, csv_admin)
        csv_ag = self.client(AG1).get('/export/sims.csv').get_data(as_text=True)
        self.assertIn('0909000001', csv_ag); self.assertNotIn('0902000002', csv_ag); self.assertNotIn('0900000000', csv_ag)
        self.assertEqual(self.client(ADMIN).get('/export/other.csv').status_code, 403)


class AuditAndTime(Base):
    def test_actions_are_audited(self):
        c = self.client(ADMIN)
        self.add_sim(c, '0909000001')
        self.batch(c, '0909000002')
        self.post(c, '/agencies/update', id='1', commission_rate='5', deposit='0', monthly_fee='0')
        self.post(c, '/finance', agency_id='1', kind='deposit', amount='1', description='x')
        self.post(c, '/users/create', username='u1', password='Abc@12345', role='agency', agency_id='1')
        sid = self.q("SELECT id FROM sims WHERE phone='0909000002'")[0][0]
        self.post(self.client(AG1), f'/sell/{sid}', customer_name='A', sale_price='1')
        actions = ' | '.join(r['action'] for r in self.q('SELECT action FROM audit_logs'))
        for a in ['Đăng nhập', 'Thêm SIM', 'Cấp SIM', 'đại lý', 'tài chính', 'tài khoản', 'bán']:
            self.assertIn(a, actions)
        self.assertIn('Thêm SIM', c.get('/audit').get_data(as_text=True))

    def test_times_are_vietnam_time(self):
        self.client(ADMIN)
        logged = datetime.fromisoformat(self.q('SELECT created_at FROM audit_logs')[0][0])
        vn_now = datetime.now(timezone(timedelta(hours=7))).replace(tzinfo=None)
        self.assertLess(abs((vn_now - logged).total_seconds()), 120)


class Robustness(Base):
    def test_failed_write_does_not_lock_database(self):
        c = self.client(ADMIN)
        bad = [('/users/create', dict(username='admin', password='Abc@12345', role='admin')),
               ('/sims/add', dict(phone='0909000001')), ('/sims/add', dict(phone='0909000001')),
               ('/sell/99999', dict(customer_name='A'))]
        for i, (url, data) in enumerate(bad):
            self.post(c, url, **data)
            r, body = self.post(c, '/users/create', username=f'u{i}', password='Abc@12345', role='agency', agency_id='1')
            self.assertFlashOk(body)

    def test_concurrent_cold_start_seeds_once(self):
        res = []
        ts = [threading.Thread(target=lambda: res.append(m.app.test_client().get('/login').status_code)) for _ in range(20)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(res, [200] * 20)
        self.assertEqual((len(self.q('SELECT * FROM users')), len(self.q('SELECT * FROM agencies'))), (3, 2))
        self.client(ADMIN)

    def test_read_only_app_dir_falls_back_to_temp(self):
        app_dir = os.path.join(self.tmp, 'task'); os.mkdir(app_dir)
        shutil.copy(os.path.join(HERE, 'app.py'), app_dir)
        for d in ('templates', 'static'): shutil.copytree(os.path.join(HERE, d), os.path.join(app_dir, d))
        os.chmod(app_dir, stat.S_IRUSR | stat.S_IXUSR)
        env = {k: v for k, v in os.environ.items() if k != 'SIM_DB'}; env['TMPDIR'] = self.tmp
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import app as m; c=m.app.test_client();"
                "print(c.get('/login').status_code, c.post('/login', data={'username':'admin','password':'admin123@'}).status_code)")
        try:
            out = subprocess.run([sys.executable, '-c', code, app_dir], env=env, capture_output=True, text=True, cwd=self.tmp)
        finally:
            os.chmod(app_dir, stat.S_IRWXU)
        self.assertEqual(out.stdout.strip(), '200 302', out.stderr[-500:])



def upload(content, name):
    """A file for the batch import form (multipart)."""
    return (io.BytesIO(content if isinstance(content, bytes) else content.encode('utf-8')), name)


def xlsx(rows):
    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active
    for r in rows: ws.append(r)
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


class AgencyCrud(Base):
    def new_agency(self, c, **kw):
        return self.post(c, '/agencies/create', **{'name': 'Đại lý 03', 'contact': 'Chị C', 'phone': '0933',
                                                   'commission_rate': '5', 'deposit': '10000000', 'monthly_fee': '1000000', **kw})

    def test_create_agency(self):
        c = self.client(ADMIN)
        r, body = self.new_agency(c)
        self.assertFlashOk(body)
        a = self.q("SELECT * FROM agencies WHERE name='Đại lý 03'")[0]
        self.assertEqual((a['contact'], a['phone'], a['commission_rate'], a['deposit'], a['monthly_fee'], a['active']),
                         ('Chị C', '0933', 5, 10000000, 1000000, 1))
        self.assertIn('Đại lý 03', c.get('/batches').get_data(as_text=True))  # can receive SIM batches
        self.assertIn('Đại lý 03', c.get('/users').get_data(as_text=True))    # can get an account

    def test_create_agency_invalid_input(self):
        c = self.client(ADMIN)
        for kw in [dict(name=''), dict(name='  '), dict(name='đại lý 01'), dict(commission_rate='150'), dict(deposit='-1')]:
            r, body = self.new_agency(c, **kw)
            self.assertFlashError(body)
        self.assertEqual(len(self.q('SELECT * FROM agencies')), 2)

    def test_rename_agency(self):
        c = self.client(ADMIN)
        r, body = self.post(c, '/agencies/update', id='1', name='ĐL Hà Nội', commission_rate='0', deposit='0', monthly_fee='0')
        self.assertFlashOk(body)
        self.assertEqual(self.q('SELECT name FROM agencies WHERE id=1')[0][0], 'ĐL Hà Nội')
        for name in ['', 'Đại lý 02']:  # blank or taken by another agency
            r, body = self.post(c, '/agencies/update', id='1', name=name, commission_rate='0', deposit='0', monthly_fee='0')
            self.assertFlashError(body)
        self.assertEqual(self.q('SELECT name FROM agencies WHERE id=1')[0][0], 'ĐL Hà Nội')

    def test_delete_agency_without_data(self):
        c = self.client(ADMIN)
        self.new_agency(c)
        aid = self.q("SELECT id FROM agencies WHERE name='Đại lý 03'")[0][0]
        r, body = self.post(c, f'/agencies/{aid}/delete')
        self.assertFlashOk(body)
        self.assertEqual(self.q('SELECT * FROM agencies WHERE id=?', aid), [])
        self.assertIn('Xóa đại lý', c.get('/audit').get_data(as_text=True))

    def test_delete_agency_with_data_is_refused(self):
        c = self.client(ADMIN)
        self.batch(c, '0909000001', agency_id='2')
        for aid in (1, 2):  # agency 1 has a user account, agency 2 has SIMs
            r, body = self.post(c, f'/agencies/{aid}/delete')
            self.assertFlashError(body)
            self.assertIn('ngừng hoạt động', body)
        self.assertEqual(len(self.q('SELECT * FROM agencies')), 2)
        self.assertEqual(self.client(ADMIN).post('/agencies/99/delete').status_code, 404)

    def test_deactivate_agency(self):
        c = self.client(ADMIN)
        ag2 = self.client(AG2)  # logged in before the agency is stopped
        r, body = self.post(c, '/agencies/2/toggle')
        self.assertFlashOk(body)
        self.assertEqual(self.q('SELECT active FROM agencies WHERE id=2')[0][0], 0)
        self.assertEqual(ag2.get('/sims').status_code, 302)  # existing session ends
        r, body = self.post(self.client(), '/login', username=AG2[0], password=AG2[1])
        self.assertFlashError(body)
        self.assertNotIn('<option value="2">', c.get('/batches').get_data(as_text=True))
        r, body = self.batch(c, '0909000001', agency_id='2')
        self.assertFlashError(body)
        r, body = self.post(c, '/users/create', username='x2', password='12345678', role='agency', agency_id='2')
        self.assertFlashError(body)
        self.assertIn('Ngừng hoạt động', c.get('/agencies').get_data(as_text=True))
        r, body = self.post(c, '/agencies/2/toggle')  # reactivate
        self.assertFlashOk(body)
        self.client(AG2)  # can log in again

    def test_agency_cannot_manage_agencies(self):
        c = self.client(AG1)
        for p in ['/agencies/create', '/agencies/1/delete', '/agencies/1/toggle']:
            self.assertEqual(c.post(p, data={'name': 'X'}).status_code, 403, p)
        self.assertEqual(c.get('/agencies/1').status_code, 403)
        self.assertEqual(len(self.q('SELECT * FROM agencies')), 2)


class SimFileImport(Base):
    def imp(self, c, content, name, agency_id='1', **kw):
        return self.post(c, '/batches/create', agency_id=agency_id, phones=kw.pop('phones', ''),
                         file=upload(content, name), **kw)

    def sims(self):
        return {s['phone']: s for s in self.q('SELECT * FROM sims')}

    def test_import_csv_with_header(self):
        c = self.client(ADMIN)
        csv_text = 'Số SIM,Giá cam kết,Giá niêm yết,Ghi chú\n0909.000.001,1.500.000,2000000,Số đẹp\n0909 000 002,800000,,\n'
        r, body = self.imp(c, csv_text, 'tuan1.csv', code='T1-DL1', period='Tuần 1')
        self.assertFlashOk(body)
        s = self.sims()
        self.assertEqual(set(s), {'0909000001', '0909000002'})
        self.assertEqual((s['0909000001']['commit_price'], s['0909000001']['list_price'], s['0909000001']['notes'],
                          s['0909000001']['agency_id'], s['0909000001']['status']), (1500000, 2000000, 'Số đẹp', 1, 'assigned'))
        self.assertEqual(s['0909000002']['commit_price'], 800000)

    def test_import_csv_semicolon_without_header(self):
        r, body = self.imp(self.client(ADMIN), '0909000001;500000\n0909000002;600000\n', 'list.csv')
        self.assertFlashOk(body)
        self.assertEqual({p: v['commit_price'] for p, v in self.sims().items()}, {'0909000001': 500000, '0909000002': 600000})

    def test_import_xlsx_keeps_leading_zero(self):
        content = xlsx([['Số thuê bao', 'Giá cam kết'], [909000001, 1500000], ['0909000002', '700,000']])
        r, body = self.imp(self.client(ADMIN), content, 'tuan1.xlsx')
        self.assertFlashOk(body)
        self.assertEqual({p: v['commit_price'] for p, v in self.sims().items()}, {'0909000001': 1500000, '0909000002': 700000})

    def test_import_updates_stock_sim_and_merges_textarea(self):
        c = self.client(ADMIN)
        self.add_sim(c, '0909000001', cost_price='100000', list_price='900000')
        r, body = self.imp(c, 'Số SIM,Giá cam kết\n0909000001,400000\n', 'a.csv', phones='0909000003')
        self.assertFlashOk(body)
        s = self.sims()
        self.assertEqual((s['0909000001']['status'], s['0909000001']['commit_price'], s['0909000001']['list_price'],
                          s['0909000001']['cost_price']), ('assigned', 400000, 900000, 100000))
        self.assertEqual(s['0909000003']['status'], 'assigned')
        self.assertEqual(self.q('SELECT COUNT(*) FROM sims WHERE batch_id IS NOT NULL')[0][0], 2)

    def test_bad_files_are_rejected_without_changes(self):
        c = self.client(ADMIN)
        cases = [(b'%PDF-1.4', 'a.pdf', 'xlsx'), (b'', 'a.csv', 'không có số SIM'),
                 ('Số SIM,Giá cam kết\n0909000001,1000\nabc,2000\n', 'a.csv', 'Dòng 3'),
                 ('Số SIM,Giá cam kết\n0909000001,-5\n', 'a.csv', 'Dòng 2'),
                 (b'not a real xlsx', 'a.xlsx', 'không đọc được')]
        for content, name, msg in cases:
            r, body = self.imp(c, content, name)
            self.assertFlashError(body)
            self.assertIn(msg, body, name)
        self.assertEqual(self.q('SELECT COUNT(*) FROM sims')[0][0], 0)
        self.assertEqual(self.q('SELECT COUNT(*) FROM batches')[0][0], 0)

    def test_template_download(self):
        r = self.client(ADMIN).get('/batches/template.csv')
        self.assertEqual(r.status_code, 200)
        self.assertIn('Giá cam kết', r.get_data(as_text=True))
        self.assertEqual(self.client(AG1).get('/batches/template.csv').status_code, 403)

    def test_imported_list_visible_only_to_its_agency(self):
        a = self.client(ADMIN)
        self.imp(a, 'Số SIM,Giá cam kết\n0909000001,1000\n', 'dl1.csv', agency_id='1', code='T1-DL1')
        self.imp(a, 'Số SIM,Giá cam kết\n0902000002,1000\n', 'dl2.csv', agency_id='2', code='T1-DL2')
        ag1, ag2 = self.client(AG1), self.client(AG2)
        pages = [('/sims', '0909000001', '0902000002'), ('/dashboard', '0909000001', '0902000002'),
                 ('/export/sims.csv', '0909000001', '0902000002'), ('/batches', 'T1-DL1', 'T1-DL2')]
        for page, own1, own2 in pages:
            b1, b2, ba = (x.get(page).get_data(as_text=True) for x in (ag1, ag2, a))
            self.assertIn(own1, b1, page); self.assertNotIn(own2, b1, page)
            self.assertIn(own2, b2, page); self.assertNotIn(own1, b2, page)
            self.assertIn(own1, ba, page); self.assertIn(own2, ba, page)
        b1 = self.q("SELECT id FROM batches WHERE code='T1-DL1'")[0][0]
        self.assertIn(f'href="/sims?batch={b1}"', ag1.get('/batches').get_data(as_text=True))
        self.assertIn('0909000001', ag1.get(f'/sims?batch={b1}').get_data(as_text=True))
        self.assertNotIn('0909000001', ag2.get(f'/sims?batch={b1}').get_data(as_text=True))  # other agency's file
        self.assertNotIn('0902000002', a.get(f'/sims?batch={b1}').get_data(as_text=True))


class AgencyTracking(Base):
    def setUp(self):
        super().setUp()
        a = self.client(ADMIN)
        self.post(a, '/agencies/update', id='1', commission_rate='10', deposit='25000000', monthly_fee='5000000')
        self.post(a, '/batches/create', agency_id='1', code='T1-DL1', period='Tuần 1', phones='',
                  file=upload('Số SIM,Giá cam kết\n0909000001,1500000\n0909000002,800000\n0909000003,700000\n', 't1.csv'))
        self.post(a, '/batches/create', agency_id='2', code='T1-DL2', phones='0902000002')
        self.post(a, '/finance', agency_id='1', kind='deposit', amount='25000000', description='Coc DL1')
        sid = self.q("SELECT id FROM sims WHERE phone='0909000001'")[0][0]
        self.post(self.client(AG1), f'/sell/{sid}', customer_name='Khach Mot', sale_price='3000000')

    def test_agency_detail_page(self):
        body = self.client(ADMIN).get('/agencies/1').get_data(as_text=True)
        stats = dict(re.findall(r'<small>([^<]*)</small><b>([^<]*)</b>', body))
        self.assertEqual(stats['SIM được cấp'], '3')
        self.assertEqual(stats['Đã bán'], '1')
        self.assertEqual(stats['Còn lại'], '2')
        self.assertIn('3,000,000', stats['Doanh thu'])
        self.assertIn('300,000', stats['Hoa hồng'])
        self.assertIn('1,500,000', stats['Giá cam kết SIM đã bán'])
        self.assertIn('1,500,000', stats['Giá cam kết SIM còn lại'])
        for text in ['T1-DL1', 'Tuần 1', 'Khach Mot', 'Coc DL1', 'daily01']:
            self.assertIn(text, body)
        self.assertNotIn('T1-DL2', body)
        self.assertEqual(self.client(ADMIN).get('/agencies/99').status_code, 404)

    def test_agency_list_links_to_tracking(self):
        body = self.client(ADMIN).get('/agencies').get_data(as_text=True)
        self.assertIn('href="/agencies/1"', body)
        self.assertIn('href="/agencies/1"', self.client(ADMIN).get('/dashboard').get_data(as_text=True))

    def test_agency_sees_sold_remaining_and_commitment(self):
        c = self.client(AG1)
        stats = dict(re.findall(r'<small>([^<]*)</small><b>([^<]*)</b>', c.get('/dashboard').get_data(as_text=True)))
        self.assertIn('1,500,000', stats['Giá cam kết SIM đã bán'])
        self.assertIn('1,500,000', stats['Giá cam kết SIM còn lại'])
        body = c.get('/batches').get_data(as_text=True)
        row = re.search(r'<tr><td><a [^>]*>T1-DL1</a></td>.*?</tr>', body).group(0)
        cells = re.findall(r'<td>([^<]*)</td>', row)  # plain cells after the linked batch code
        self.assertEqual(cells[3:6], ['3', '1', '2'])  # total, sold, remaining
        self.assertIn('1,500,000', c.get('/sims').get_data(as_text=True))  # commit price per SIM
        self.assertIn('Giá cam kết', c.get('/export/sims.csv').get_data(as_text=True))

    def test_existing_database_gets_new_column(self):
        con = m.sqlite3.connect(m.DB); con.execute('DROP TABLE sims')  # recreate as before giá cam kết existed
        con.execute("CREATE TABLE sims(id INTEGER PRIMARY KEY, phone TEXT UNIQUE NOT NULL, cost_price REAL DEFAULT 0, list_price REAL DEFAULT 0, status TEXT NOT NULL DEFAULT 'in_stock', agency_id INTEGER, batch_id INTEGER, assigned_at TEXT, sold_at TEXT, customer_id INTEGER, sale_price REAL, commission REAL DEFAULT 0, notes TEXT DEFAULT '')")
        con.execute("INSERT INTO sims(phone) VALUES('0900000009')"); con.commit(); con.close()
        self.assertEqual(self.client(ADMIN).get('/sims').status_code, 200)
        self.assertEqual(self.q('SELECT commit_price FROM sims')[0][0], 0)
        self.assertIsNone(self.q('SELECT activated_at FROM sims')[0][0])


class SimActivation(Base):
    def setUp(self):
        super().setUp()
        a = self.client(ADMIN)
        self.post(a, '/agencies/update', id='1', commission_rate='10', deposit='0', monthly_fee='0')
        self.post(a, '/batches/create', agency_id='1', code='T1-DL1', phones='',
                  file=upload('Số SIM,Giá cam kết\n0909000001,1500000\n0909000002,800000\n', 't1.csv'))
        self.batch(a, '0902000002', agency_id='2')
        self.sid = {s['phone']: s['id'] for s in self.q('SELECT id,phone FROM sims')}
        for phone in ['0909000001']:
            self.post(self.client(AG1), f'/sell/{self.sid[phone]}', customer_name='Khach Mot', sale_price='3000000')
        self.post(self.client(AG2), f"/sell/{self.sid['0902000002']}", customer_name='Khach Hai', sale_price='1')

    def status(self, phone):
        return self.q('SELECT status FROM sims WHERE phone=?', phone)[0][0]

    def test_agency_activates_own_sold_sim(self):
        r, body = self.post(self.client(AG1), f"/sims/{self.sid['0909000001']}/activate")
        self.assertFlashOk(body)
        s = self.q("SELECT * FROM sims WHERE phone='0909000001'")[0]
        self.assertEqual(s['status'], 'activated')
        expected = datetime.now(timezone(timedelta(hours=7))).replace(tzinfo=None)
        self.assertLess(abs((datetime.fromisoformat(s['activated_at']) - expected).total_seconds()), 120)
        self.assertEqual(s['sale_price'], 3000000)  # sale data is kept
        self.assertIn('Kích hoạt SIM', [l['action'] for l in self.q('SELECT action FROM audit_logs')])

    def test_only_sold_own_sim_can_be_activated(self):
        c = self.client(AG1)
        r, body = self.post(c, f"/sims/{self.sid['0909000002']}/activate")  # assigned, not sold yet
        self.assertFlashError(body)
        self.assertEqual(self.status('0909000002'), 'assigned')
        self.assertEqual(c.post(f"/sims/{self.sid['0902000002']}/activate").status_code, 404)  # other agency
        self.assertEqual(self.status('0902000002'), 'sold')
        self.assertEqual(c.post('/sims/99999/activate').status_code, 404)
        self.post(c, f"/sims/{self.sid['0909000001']}/activate")
        r, body = self.post(c, f"/sims/{self.sid['0909000001']}/activate")  # twice
        self.assertFlashError(body)

    def test_activated_sim_still_counts_as_sold(self):
        self.post(self.client(AG1), f"/sims/{self.sid['0909000001']}/activate")
        a = self.client(ADMIN)
        stats = dict(re.findall(r'<small>([^<]*)</small><b>([^<]*)</b>', self.client(AG1).get('/dashboard').get_data(as_text=True)))
        self.assertEqual((stats['SIM đã bán'], stats['SIM còn quản lý']), ('1', '1'))
        self.assertIn('3,000,000', stats['Doanh thu bán SIM'])
        self.assertIn('1,500,000', stats['Giá cam kết SIM đã bán'])
        stats = dict(re.findall(r'<small>([^<]*)</small><b>([^<]*)</b>', a.get('/agencies/1').get_data(as_text=True)))
        self.assertEqual((stats['Đã bán'], stats['Còn lại']), ('1', '1'))
        self.assertIn('3,000,000', stats['Doanh thu'])
        self.assertIn('Khach Mot', a.get('/agencies/1').get_data(as_text=True))  # still in the sold list
        body = self.client(AG1).get('/batches').get_data(as_text=True)
        row = re.search(r'<tr><td><a [^>]*>T1-DL1</a></td>.*?</tr>', body).group(0)
        self.assertEqual(re.findall(r'<td>([^<]*)</td>', row)[3:6], ['2', '1', '1'])
        self.assertIn('3,000,000', self.client(AG1).get('/reports').get_data(as_text=True))
        body = a.get('/agencies').get_data(as_text=True)
        self.assertIn('<td>2</td><td>1</td><td>1</td>', body)  # Đại lý 01: assigned, sold, remaining

    def test_admin_can_undo_activation_agency_cannot(self):
        self.post(self.client(AG1), f"/sims/{self.sid['0909000001']}/activate")
        self.assertEqual(self.client(AG1).post(f"/sims/{self.sid['0909000001']}/undo-activate").status_code, 403)
        self.assertEqual(self.status('0909000001'), 'activated')
        r, body = self.post(self.client(ADMIN), f"/sims/{self.sid['0909000001']}/undo-activate")
        self.assertFlashOk(body)
        s = self.q("SELECT * FROM sims WHERE phone='0909000001'")[0]
        self.assertEqual((s['status'], s['activated_at']), ('sold', None))
        r, body = self.post(self.client(ADMIN), f"/sims/{self.sid['0909000002']}/undo-activate")  # not activated
        self.assertFlashError(body)

    def test_statuses_shown_in_vietnamese(self):
        c = self.client(AG1)
        self.post(c, f"/sims/{self.sid['0909000001']}/activate")
        body = c.get('/sims').get_data(as_text=True)
        self.assertIn('Đã kích hoạt', body)
        self.assertIn('Đã cấp', body)
        self.assertNotIn('<span class="pill">activated</span>', body)
        self.assertNotIn('<span class="pill">assigned</span>', body)
        body = c.get('/sims?status=activated').get_data(as_text=True)
        self.assertIn('0909000001', body); self.assertNotIn('0909000002', body)
        self.assertIn('Đã kích hoạt', c.get('/dashboard').get_data(as_text=True))
        csv_ag = c.get('/export/sims.csv').get_data(as_text=True)
        self.assertIn('Ngày kích hoạt', csv_ag)
        self.assertIn('Đã kích hoạt', csv_ag)
        self.assertNotIn(',activated,', csv_ag)

    def test_sims_page_offers_activate_button_for_sold_sims(self):
        body = self.client(AG1).get('/sims').get_data(as_text=True)
        self.assertIn(f"/sims/{self.sid['0909000001']}/activate", body)
        self.assertNotIn(f"/sims/{self.sid['0909000002']}/activate", body)
        self.post(self.client(AG1), f"/sims/{self.sid['0909000001']}/activate")
        self.assertNotIn('undo-activate', self.client(AG1).get('/sims').get_data(as_text=True))
        self.assertIn(f"/sims/{self.sid['0909000001']}/undo-activate", self.client(ADMIN).get('/sims').get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
