import os, csv, io, re, math, sqlite3, tempfile
from datetime import datetime, date, timedelta, timezone
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, Response, abort, g, has_app_context
from werkzeug.security import generate_password_hash, check_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))
# Serverless hosts (e.g. Vercel) mount the code read-only; fall back to the temp dir there.
# Data in the temp dir is NOT persistent - set SIM_DB to durable storage for real use.
DB = os.environ.get('SIM_DB', os.path.join(BASE if os.access(BASE, os.W_OK) else tempfile.gettempdir(), 'sim_manager.db'))
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'CHANGE-THIS-SECRET-KEY-BEFORE-DEPLOYMENT')
app.config['MAX_CONTENT_LENGTH'] = 4 * 1024 * 1024  # SIM list uploads (Vercel rejects bodies over 4.5 MB)

SCHEMA = '''
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','agency')), agency_id INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS agencies(id INTEGER PRIMARY KEY, name TEXT NOT NULL, contact TEXT DEFAULT '', phone TEXT DEFAULT '', commission_rate REAL DEFAULT 0, deposit REAL DEFAULT 0, monthly_fee REAL DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS sims(id INTEGER PRIMARY KEY, phone TEXT UNIQUE NOT NULL, cost_price REAL DEFAULT 0, list_price REAL DEFAULT 0, status TEXT NOT NULL DEFAULT 'in_stock', agency_id INTEGER, batch_id INTEGER, assigned_at TEXT, sold_at TEXT, customer_id INTEGER, sale_price REAL, commission REAL DEFAULT 0, notes TEXT DEFAULT '', commit_price REAL DEFAULT 0, activated_at TEXT);
CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, agency_id INTEGER NOT NULL, period TEXT DEFAULT '', issued_at TEXT NOT NULL, note TEXT DEFAULT '', created_by INTEGER);
CREATE TABLE IF NOT EXISTS customers(id INTEGER PRIMARY KEY, agency_id INTEGER NOT NULL, name TEXT NOT NULL, phone TEXT DEFAULT '', identity_ref TEXT DEFAULT '', address TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions(id INTEGER PRIMARY KEY, agency_id INTEGER NOT NULL, kind TEXT NOT NULL, amount REAL NOT NULL, description TEXT DEFAULT '', txn_date TEXT NOT NULL, created_by INTEGER);
CREATE TABLE IF NOT EXISTS audit_logs(id INTEGER PRIMARY KEY, user_id INTEGER, action TEXT NOT NULL, detail TEXT DEFAULT '', created_at TEXT NOT NULL);
'''

def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    if has_app_context(): g.setdefault('_dbs', []).append(con)
    return con

@app.teardown_appcontext
def close_dbs(exc):
    # A connection left open after an error keeps its write lock ("database is locked" for everyone after).
    # Close every connection of the request; closing rolls back anything not committed.
    for con in g.pop('_dbs', []): con.close()

def init_db():
    con=db()
    try:
        con.executescript(SCHEMA)
        # Databases created before "giá cam kết" / "đã kích hoạt" existed lack the columns.
        cols={r[1] for r in con.execute('PRAGMA table_info(sims)')}
        for col,ddl in [('commit_price','REAL DEFAULT 0'),('activated_at','TEXT')]:
            if col in cols: continue
            try: con.execute(f'ALTER TABLE sims ADD COLUMN {col} {ddl}'); con.commit()
            except sqlite3.OperationalError as e:
                if 'duplicate column' not in str(e): raise  # another request added it first
        if con.execute('SELECT id FROM users LIMIT 1').fetchone(): return
        # Concurrent first requests must not seed twice: take the write lock, then re-check.
        con.execute('BEGIN IMMEDIATE')
        if con.execute('SELECT id FROM users LIMIT 1').fetchone(): return
        con.execute("INSERT INTO agencies(name,commission_rate,deposit,monthly_fee) VALUES ('Đại lý 01',0,25000000,5000000)")
        con.execute("INSERT INTO agencies(name,commission_rate,deposit,monthly_fee) VALUES ('Đại lý 02',0,25000000,5000000)")
        con.execute("INSERT INTO users(username,password_hash,role) VALUES (?,?, 'admin')",('admin',generate_password_hash('admin123@')))
        con.execute("INSERT INTO users(username,password_hash,role,agency_id) VALUES (?,?, 'agency',1)",('daily01',generate_password_hash('Daily01@123')))
        con.execute("INSERT INTO users(username,password_hash,role,agency_id) VALUES (?,?, 'agency',2)",('daily02',generate_password_hash('Daily02@123')))
        con.commit()
    finally: con.close()  # always release the lock, even on error (uncommitted work is rolled back)

@app.before_request
def setup(): init_db()

# Active account; an agency account also needs its agency to be active.
ACTIVE_USER_SQL = "SELECT u.* FROM users u LEFT JOIN agencies a ON a.id=u.agency_id WHERE u.active=1 AND (u.role='admin' OR a.active=1)"

def current_user():
    if not session.get('uid'): return None
    con=db(); u=con.execute(ACTIVE_USER_SQL+' AND u.id=?',(session['uid'],)).fetchone(); con.close(); return u

def login_required(fn):
    @wraps(fn)
    def wrap(*a,**kw):
        if not current_user(): return redirect(url_for('login'))
        return fn(*a,**kw)
    return wrap

def admin_required(fn):
    @wraps(fn)
    def wrap(*a,**kw):
        u=current_user()
        if not u: return redirect(url_for('login'))
        if u['role']!='admin': abort(403)
        return fn(*a,**kw)
    return wrap

def log(action, detail=''):
    u=current_user(); con=db(); con.execute('INSERT INTO audit_logs(user_id,action,detail,created_at) VALUES(?,?,?,?)',(u['id'] if u else None,action,detail,now_iso())); con.commit(); con.close()

# Servers (Vercel) run in UTC; all business times are Vietnam time (UTC+7, no DST).
VN_TZ = timezone(timedelta(hours=7))
def now(): return datetime.now(VN_TZ).replace(tzinfo=None)
def now_iso(): return now().isoformat(timespec='seconds')
def today(): return now().date()

class BadInput(ValueError):
    """Invalid form input; the message is shown to the user."""

def num(field, label, default=0.0, lo=0.0, hi=None, required=False):
    raw = request.form.get(field, '').strip()
    if raw == '':
        if required: raise BadInput(f'Vui lòng nhập {label}.')
        return default
    try: v = float(raw)
    except ValueError: raise BadInput(f'{label} không hợp lệ.')
    if not math.isfinite(v) or v < lo or (hi is not None and v > hi):
        raise BadInput(f'{label} phải từ {lo:g}' + (f' đến {hi:g}.' if hi is not None else ' trở lên.'))
    return v

def int_field(field, label):
    try: return int(request.form.get(field, ''))
    except ValueError: raise BadInput(f'{label} không hợp lệ.')

def norm_phone(raw):
    phone = re.sub(r'[\s.\-]', '', raw or '')
    if not (phone.isdigit() and 8 <= len(phone) <= 15): raise BadInput(f'Số SIM "{(raw or "").strip()}" không hợp lệ (chỉ gồm 8-15 chữ số).')
    return phone

def date_field(field, label):
    raw = request.form.get(field, '').strip()
    if not raw: return today().isoformat()
    try: return date.fromisoformat(raw).isoformat()
    except ValueError: raise BadInput(f'{label} không hợp lệ.')

def get_agency(con, agency_id, active_only=False):
    a = con.execute('SELECT * FROM agencies WHERE id=?', (agency_id,)).fetchone()
    if not a: raise BadInput('Đại lý không tồn tại.')
    if active_only and not a['active']: raise BadInput(f'Đại lý {a["name"]} đang ngừng hoạt động.')
    return a

def agency_name(con, own_id=None):
    """Required, trimmed agency name that no other agency uses (case-insensitive)."""
    name = re.sub(r'\s+', ' ', request.form.get('name', '')).strip()
    if not name: raise BadInput('Vui lòng nhập tên đại lý.')
    if len(name) > 100: raise BadInput('Tên đại lý quá dài (tối đa 100 ký tự).')
    for r in con.execute('SELECT id,name FROM agencies'):
        if r['id'] != own_id and r['name'].casefold() == name.casefold(): raise BadInput(f'Đã có đại lý tên {r["name"]}.')
    return name

# ---------- SIM list file import (.xlsx / .csv / .txt) ----------
IMPORT_COLUMNS = [('commit_price', ('cam kết', 'cam ket')), ('list_price', ('niêm yết', 'niem yet')),
                  ('notes', ('ghi chú', 'ghi chu', 'note')), ('phone', ('sim', 'số', 'so ', 'thuê bao', 'thue bao', 'phone', 'điện thoại'))]
NO_HEADER_ORDER = ['phone', 'commit_price', 'list_price', 'notes']

def file_phone(v):
    if isinstance(v, float) and v.is_integer(): v = int(v)
    phone = norm_phone(str(v))
    # Excel drops the leading 0 of numbers typed as numbers (0909... -> 909...)
    if len(phone) == 9 and not phone.startswith('0'): phone = '0' + phone
    return phone

def file_price(v, label):
    if v is None or str(v).strip() == '': return None
    if isinstance(v, (int, float)): price = float(v)
    else:
        raw = re.sub(r'[\s₫đĐ]|vnđ|vnd', '', str(v), flags=re.I).replace('.', '').replace(',', '')
        try: price = float(raw)
        except ValueError: raise BadInput(f'{label} "{v}" không hợp lệ.')
    if not math.isfinite(price) or price < 0: raise BadInput(f'{label} "{v}" không hợp lệ.')
    return price

def read_rows(fs):
    name = (fs.filename or '').lower(); data = fs.read()
    if name.endswith('.xlsx'):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
        except Exception: raise BadInput('File Excel không đọc được. Hãy lưu lại dạng .xlsx hoặc .csv.')
    if name.endswith(('.csv', '.txt')):
        try: text = data.decode('utf-8-sig')
        except UnicodeDecodeError: text = data.decode('cp1258', errors='replace')
        delim = ';' if text.split('\n', 1)[0].count(';') > text.split('\n', 1)[0].count(',') else ','
        if '\t' in text.split('\n', 1)[0]: delim = '\t'
        return list(csv.reader(io.StringIO(text), delimiter=delim))
    raise BadInput('Chỉ nhận file Excel .xlsx hoặc .csv/.txt (file .xls cũ: mở bằng Excel rồi lưu lại dạng .xlsx).')

def parse_sim_file(fs):
    """Rows of {phone, commit_price, list_price, notes}. A header row is optional."""
    rows = [(i, r) for i, r in enumerate(read_rows(fs), 1) if any(c is not None and str(c).strip() for c in r)]
    if not rows: raise BadInput('File không có số SIM nào.')
    cols = dict((f, n) for n, f in enumerate(NO_HEADER_ORDER))
    first = rows[0][1]
    try: file_phone(first[0])
    except BadInput:  # first row is a header: find the columns by name
        cols = {}
        for n, cell in enumerate(first):
            title = str(cell or '').strip().lower() + ' '
            for field, keys in IMPORT_COLUMNS:
                if field not in cols and any(k in title for k in keys): cols[field] = n; break
        cols.setdefault('phone', 0); rows = rows[1:]
        if not rows: raise BadInput('File không có số SIM nào.')
    out = []
    for line, r in rows:
        cell = lambda f: r[cols[f]] if f in cols and cols[f] < len(r) else None
        try:
            out.append({'phone': file_phone(cell('phone')), 'commit_price': file_price(cell('commit_price'), 'Giá cam kết'),
                        'list_price': file_price(cell('list_price'), 'Giá niêm yết'),
                        'notes': str(cell('notes')).strip() if cell('notes') is not None else None})
        except BadInput as e: raise BadInput(f'Dòng {line}: {e}')
    return out

def agency_filter(alias='s'):
    u=current_user()
    return (f' AND {alias}.agency_id=?', [u['agency_id']]) if u['role']=='agency' else ('',[])

# SIM status codes stored in the DB -> Vietnamese labels shown to users.
# 'sold' and 'activated' both count as sold in every statistic.
STATUS_LABELS={'in_stock':'Trong kho','assigned':'Đã cấp','selling':'Đang bán','sold':'Đã bán','activated':'Đã kích hoạt','recalled':'Thu hồi','locked':'Khóa'}
app.jinja_env.filters['status_vi']=lambda st: STATUS_LABELS.get(st,st)

@app.context_processor
def inject(): return {'me':current_user(),'statuses':STATUS_LABELS}

@app.route('/')
def home(): return redirect(url_for('dashboard') if current_user() else url_for('login'))

@app.route('/login',methods=['GET','POST'])
def login():
    if request.method=='POST':
        con=db(); u=con.execute(ACTIVE_USER_SQL+' AND u.username=?',(request.form.get('username','').strip(),)).fetchone(); con.close()
        if u and check_password_hash(u['password_hash'],request.form.get('password','')):
            session.clear(); session['uid']=u['id']; log('Đăng nhập'); return redirect(url_for('dashboard'))
        flash('Tên đăng nhập hoặc mật khẩu không đúng.','error')
    return render_template('login.html')

@app.route('/logout')
def logout():
    if current_user(): log('Đăng xuất')
    session.clear(); return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    u=current_user(); con=db(); clause,params=agency_filter('s')
    total=con.execute('SELECT COUNT(*) n FROM sims s WHERE 1=1'+clause,params).fetchone()['n']
    sold=con.execute("SELECT COUNT(*) n FROM sims s WHERE status IN ('sold','activated')"+clause,params).fetchone()['n']
    stock=con.execute("SELECT COUNT(*) n FROM sims s WHERE status IN ('in_stock','assigned','selling')"+clause,params).fetchone()['n']
    revenue=con.execute("SELECT COALESCE(SUM(sale_price),0) n FROM sims s WHERE status IN ('sold','activated')"+clause,params).fetchone()['n']
    commit=con.execute("SELECT COALESCE(SUM(CASE WHEN status IN ('sold','activated') THEN commit_price END),0) sold, COALESCE(SUM(CASE WHEN status IN ('assigned','selling') THEN commit_price END),0) left_ FROM sims s WHERE 1=1"+clause,params).fetchone()
    if u['role']=='admin':
        agencies=con.execute('SELECT a.*,'+AGENCY_PROGRESS+' FROM agencies a ORDER BY a.active DESC,a.id').fetchall()
    else: agencies=[]
    recent=con.execute('SELECT s.*,a.name agency_name,b.code batch_code FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id LEFT JOIN batches b ON b.id=s.batch_id WHERE 1=1'+clause+' ORDER BY s.id DESC LIMIT 12',params).fetchall()
    con.close(); return render_template('dashboard.html',total=total,sold=sold,stock=stock,revenue=revenue,commit=commit,agencies=agencies,recent=recent)

@app.route('/sims')
@login_required
def sims():
    u=current_user(); con=db(); clause,params=agency_filter('s'); q=request.args.get('q','').strip(); status=request.args.get('status','')
    sql='SELECT s.*,a.name agency_name,b.code batch_code FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id LEFT JOIN batches b ON b.id=s.batch_id WHERE 1=1'+clause
    if q: sql+=' AND s.phone LIKE ?'; params.append('%'+q+'%')
    if status: sql+=' AND s.status=?'; params.append(status)
    batch=request.args.get('batch','')
    if batch.isdigit(): sql+=' AND s.batch_id=?'; params.append(int(batch))
    rows=con.execute(sql+' ORDER BY s.id DESC LIMIT 1000',params).fetchall(); agencies=con.execute('SELECT * FROM agencies ORDER BY id').fetchall() if u['role']=='admin' else []
    con.close(); return render_template('sims.html',rows=rows,agencies=agencies)

@app.route('/sims/add',methods=['POST'])
@admin_required
def add_sim():
    try: phone=norm_phone(request.form.get('phone')); cost=num('cost_price','Giá nhập'); price=num('list_price','Giá niêm yết')
    except BadInput as e: flash(str(e),'error'); return redirect(url_for('sims'))
    con=db()
    try: con.execute('INSERT INTO sims(phone,cost_price,list_price,notes) VALUES(?,?,?,?)',(phone,cost,price,request.form.get('notes','').strip())); con.commit(); flash('Đã thêm SIM vào kho.','success'); log('Thêm SIM',phone)
    except sqlite3.IntegrityError: flash(f'Số SIM {phone} đã tồn tại.','error')
    finally: con.close()
    return redirect(url_for('sims'))

BATCH_PROGRESS = ("(SELECT COUNT(*) FROM sims s WHERE s.batch_id=b.id) sim_count,"
                  "(SELECT COUNT(*) FROM sims s WHERE s.batch_id=b.id AND s.status IN ('sold','activated')) sold_count,"
                  "(SELECT COUNT(*) FROM sims s WHERE s.batch_id=b.id AND s.status IN ('assigned','selling')) left_count,"
                  "(SELECT COALESCE(SUM(s.commit_price),0) FROM sims s WHERE s.batch_id=b.id) commit_total")

@app.route('/batches')
@login_required
def batches():
    u=current_user(); con=db(); where=' WHERE b.agency_id=?' if u['role']=='agency' else ''; params=[u['agency_id']] if u['role']=='agency' else []
    rows=con.execute('SELECT b.*,a.name agency_name,'+BATCH_PROGRESS+' FROM batches b JOIN agencies a ON a.id=b.agency_id'+where+' ORDER BY b.id DESC',params).fetchall(); agencies=con.execute('SELECT * FROM agencies WHERE active=1').fetchall() if u['role']=='admin' else []; con.close()
    return render_template('batches.html',rows=rows,agencies=agencies)

@app.route('/batches/create',methods=['POST'])
@admin_required
def create_batch():
    con=db()
    try:
        agency_id=int_field('agency_id','Đại lý'); get_agency(con,agency_id,active_only=True)
        items={norm_phone(x):{} for x in request.form.get('phones','').replace(',','\n').splitlines() if x.strip()}  # normalized, duplicates removed
        fs=request.files.get('file')
        if fs and fs.filename:
            try: items.update({r['phone']:r for r in parse_sim_file(fs)})
            except BadInput as e: raise BadInput(f'File {fs.filename}: {e}')
        if not items: raise BadInput('Nhập ít nhất một số SIM hoặc chọn file danh sách.')
        phones=list(items)
        issued_at=date_field('issued_at','Ngày cấp'); code=request.form.get('code','').strip()
        if not code:  # auto code; add a suffix if two batches are created in the same second
            base=code='DOT-'+now().strftime('%Y%m%d%H%M%S'); i=1
            while con.execute('SELECT 1 FROM batches WHERE code=?',(code,)).fetchone(): i+=1; code=f'{base}-{i}'
        elif con.execute('SELECT 1 FROM batches WHERE code=?',(code,)).fetchone(): raise BadInput(f'Mã đợt {code} đã tồn tại.')
        cur=con.execute('INSERT INTO batches(code,agency_id,period,issued_at,note,created_by) VALUES(?,?,?,?,?,?)',(code,agency_id,request.form.get('period','').strip(),issued_at,request.form.get('note','').strip(),current_user()['id'])); bid=cur.lastrowid
        for phone in phones:
            sim=con.execute('SELECT id,status FROM sims WHERE phone=?',(phone,)).fetchone(); it=items[phone]
            if not sim: con.execute('INSERT INTO sims(phone,status,agency_id,batch_id,assigned_at,commit_price,list_price,notes) VALUES(?,\'assigned\',?,?,?,?,?,?)',(phone,agency_id,bid,now_iso(),it.get('commit_price') or 0,it.get('list_price') or 0,it.get('notes') or ''))
            elif sim['status']=='in_stock':
                # prices/notes from the file override the stock values; empty cells keep them
                con.execute("UPDATE sims SET status='assigned',agency_id=?,batch_id=?,assigned_at=?,commit_price=COALESCE(?,commit_price),list_price=COALESCE(?,list_price),notes=COALESCE(?,notes) WHERE id=?",(agency_id,bid,now_iso(),it.get('commit_price'),it.get('list_price'),it.get('notes'),sim['id']))
            else: raise BadInput('SIM '+phone+' không ở trạng thái trong kho hoặc đã được cấp.')
        con.commit(); flash(f'Đã tạo đợt {code}, xử lý {len(phones)} số SIM.','success'); log('Cấp SIM theo đợt',f'{code} / agency={agency_id} / {len(phones)} SIM')
    except BadInput as e: con.rollback(); flash('Không thể tạo đợt cấp: '+str(e),'error')
    except sqlite3.Error as e: con.rollback(); flash('Không thể tạo đợt cấp, vui lòng thử lại. ('+str(e)+')','error')
    finally: con.close()
    return redirect(url_for('batches'))

@app.route('/batches/template.csv')
@admin_required
def batch_template():
    out='\ufeffSố SIM,Giá cam kết,Giá niêm yết,Ghi chú\n0909000001,1500000,2000000,Số đẹp\n0909000002,800000,,\n'
    return Response(out,mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=mau_danh_sach_sim.csv'})

@app.errorhandler(413)
def too_large(e):
    flash('File quá lớn (tối đa 4 MB). Hãy chia nhỏ danh sách.','error'); return redirect(url_for('batches'))

@app.route('/sell/<int:sim_id>',methods=['POST'])
@login_required
def sell(sim_id):
    u=current_user(); con=db(); clause,params=agency_filter('s'); row=con.execute('SELECT s.*,a.commission_rate FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id WHERE s.id=?'+clause,[sim_id]+params).fetchone()
    if not row: con.close(); abort(404)
    if row['status'] not in ('assigned','selling'): con.close(); flash('SIM không ở trạng thái có thể bán.','error'); return redirect(url_for('sims'))
    name=request.form.get('customer_name','').strip(); phone=request.form.get('customer_phone','').strip()
    try:
        if not name: raise BadInput('Vui lòng nhập tên khách hàng.')
        price=num('sale_price','Giá bán',default=float(row['list_price'] or 0))
    except BadInput as e: con.close(); flash(str(e),'error'); return redirect(url_for('sims'))
    cur=con.execute('INSERT INTO customers(agency_id,name,phone,identity_ref,address,created_at) VALUES(?,?,?,?,?,?)',(row['agency_id'],name,phone,request.form.get('identity_ref','').strip(),request.form.get('address','').strip(),now_iso()))
    rate=float(row['commission_rate'] or 0); commission=price*rate/100
    # status re-checked in the UPDATE so two simultaneous sales of one SIM cannot both succeed
    done=con.execute("UPDATE sims SET status='sold',sold_at=?,customer_id=?,sale_price=?,commission=? WHERE id=? AND status IN ('assigned','selling')",(now_iso(),cur.lastrowid,price,commission,sim_id)).rowcount
    if not done: con.rollback(); con.close(); flash('SIM không ở trạng thái có thể bán.','error'); return redirect(url_for('sims'))
    con.commit(); con.close(); log('Đại lý cập nhật SIM đã bán',f'{row["phone"]} / {price:,.0f}'); flash('Đã ghi nhận SIM bán thành công.','success'); return redirect(url_for('sims'))

@app.route('/sims/<int:sim_id>/activate',methods=['POST'])
@login_required
def activate_sim(sim_id):
    con=db(); clause,params=agency_filter('s'); row=con.execute('SELECT s.* FROM sims s WHERE s.id=?'+clause,[sim_id]+params).fetchone()
    if not row: con.close(); abort(404)
    # status re-checked in the UPDATE so a double click cannot activate twice
    done=con.execute("UPDATE sims SET status='activated',activated_at=? WHERE id=? AND status='sold'",(now_iso(),sim_id)).rowcount
    con.commit(); con.close()
    if not done: flash('Chỉ đánh dấu kích hoạt được SIM đã bán.','error')
    else: log('Kích hoạt SIM',row['phone']); flash(f'Đã ghi nhận SIM {row["phone"]} đã kích hoạt.','success')
    return redirect(request.referrer or url_for('sims'))

@app.route('/sims/<int:sim_id>/undo-activate',methods=['POST'])
@admin_required
def undo_activate_sim(sim_id):
    con=db(); row=con.execute('SELECT * FROM sims WHERE id=?',(sim_id,)).fetchone()
    if not row: con.close(); abort(404)
    done=con.execute("UPDATE sims SET status='sold',activated_at=NULL WHERE id=? AND status='activated'",(sim_id,)).rowcount
    con.commit(); con.close()
    if not done: flash('SIM này chưa được đánh dấu kích hoạt.','error')
    else: log('Hủy kích hoạt SIM',row['phone']); flash(f'Đã chuyển SIM {row["phone"]} về trạng thái đã bán.','success')
    return redirect(request.referrer or url_for('sims'))

@app.route('/agencies')
@admin_required
def agencies():
    con=db(); rows=con.execute('SELECT a.*,'+AGENCY_PROGRESS+' FROM agencies a ORDER BY a.active DESC,a.id').fetchall(); con.close(); return render_template('agencies.html',rows=rows)

AGENCY_PROGRESS = ("(SELECT COUNT(*) FROM sims s WHERE s.agency_id=a.id) sim_count,"
                   "(SELECT COUNT(*) FROM sims s WHERE s.agency_id=a.id AND s.status IN ('sold','activated')) sold_count,"
                   "(SELECT COUNT(*) FROM sims s WHERE s.agency_id=a.id AND s.status IN ('assigned','selling')) left_count")

def agency_money():
    return (num('commission_rate','Tỷ lệ hoa hồng',hi=100),num('deposit','Tiền đặt cọc'),num('monthly_fee','Phí vận hành'),
            request.form.get('contact','').strip(),request.form.get('phone','').strip())

@app.route('/agencies/create',methods=['POST'])
@admin_required
def agency_create():
    con=db()
    try: name=agency_name(con); vals=agency_money()
    except BadInput as e: con.close(); flash('Không thêm được đại lý: '+str(e),'error'); return redirect(url_for('agencies'))
    con.execute('INSERT INTO agencies(name,commission_rate,deposit,monthly_fee,contact,phone) VALUES(?,?,?,?,?,?)',(name,)+vals); con.commit(); con.close()
    log('Thêm đại lý',f'{name} / hoa hồng {vals[0]:g}% / cọc {vals[1]:,.0f} / phí {vals[2]:,.0f}'); flash(f'Đã thêm đại lý {name}.','success'); return redirect(url_for('agencies'))

@app.route('/agencies/<int:aid>')
@admin_required
def agency_detail(aid):
    con=db(); a=con.execute('SELECT * FROM agencies WHERE id=?',(aid,)).fetchone()
    if not a: con.close(); abort(404)
    st=con.execute("""SELECT COUNT(*) total, SUM(status IN ('sold','activated')) sold, SUM(status IN ('assigned','selling')) left_,
        COALESCE(SUM(CASE WHEN status IN ('sold','activated') THEN sale_price END),0) revenue, COALESCE(SUM(commission),0) commission,
        COALESCE(SUM(CASE WHEN status IN ('sold','activated') THEN commit_price END),0) commit_sold,
        COALESCE(SUM(CASE WHEN status IN ('assigned','selling') THEN commit_price END),0) commit_left
        FROM sims WHERE agency_id=?""",(aid,)).fetchone()
    batches=con.execute('SELECT b.*,'+BATCH_PROGRESS+' FROM batches b WHERE b.agency_id=? ORDER BY b.id DESC',(aid,)).fetchall()
    sales=con.execute("SELECT s.*,c.name customer_name,c.phone customer_phone,b.code batch_code FROM sims s LEFT JOIN customers c ON c.id=s.customer_id LEFT JOIN batches b ON b.id=s.batch_id WHERE s.agency_id=? AND s.status IN ('sold','activated') ORDER BY s.sold_at DESC LIMIT 50",(aid,)).fetchall()
    money=con.execute('SELECT kind,SUM(amount) total FROM transactions WHERE agency_id=? GROUP BY kind',(aid,)).fetchall()
    tx=con.execute('SELECT * FROM transactions WHERE agency_id=? ORDER BY txn_date DESC,id DESC LIMIT 20',(aid,)).fetchall()
    accounts=con.execute('SELECT * FROM users WHERE agency_id=? ORDER BY id',(aid,)).fetchall()
    logs=con.execute('SELECT l.*,u.username FROM audit_logs l JOIN users u ON u.id=l.user_id WHERE u.agency_id=? ORDER BY l.id DESC LIMIT 20',(aid,)).fetchall()
    con.close()
    return render_template('agency_detail.html',a=a,st=st,batches=batches,sales=sales,money={r['kind']:r['total'] for r in money},tx=tx,accounts=accounts,logs=logs,kinds=TXN_KINDS)

@app.route('/agencies/<int:aid>/toggle',methods=['POST'])
@admin_required
def agency_toggle(aid):
    con=db(); a=con.execute('SELECT * FROM agencies WHERE id=?',(aid,)).fetchone()
    if not a: con.close(); abort(404)
    con.execute('UPDATE agencies SET active=? WHERE id=?',(0 if a['active'] else 1,aid)); con.commit(); con.close()
    if a['active']: log('Ngừng hoạt động đại lý',a['name']); flash(f'Đã ngừng hoạt động {a["name"]}. Tài khoản của đại lý này không đăng nhập được nữa.','success')
    else: log('Kích hoạt lại đại lý',a['name']); flash(f'Đã kích hoạt lại {a["name"]}.','success')
    return redirect(request.referrer or url_for('agencies'))

@app.route('/agencies/<int:aid>/delete',methods=['POST'])
@admin_required
def agency_delete(aid):
    con=db(); a=con.execute('SELECT * FROM agencies WHERE id=?',(aid,)).fetchone()
    if not a: con.close(); abort(404)
    used={label:con.execute(f'SELECT COUNT(*) FROM {table} WHERE agency_id=?',(aid,)).fetchone()[0]
          for table,label in [('sims','SIM'),('batches','đợt cấp'),('users','tài khoản'),('customers','khách hàng'),('transactions','giao dịch')]}
    used={k:v for k,v in used.items() if v}
    if used:
        con.close(); flash(f'Không xóa được {a["name"]} vì đã có dữ liệu ('+', '.join(f'{v} {k}' for k,v in used.items())+'). Hãy chọn ngừng hoạt động để giữ lại lịch sử.','error')
        return redirect(url_for('agencies'))
    con.execute('DELETE FROM agencies WHERE id=?',(aid,)); con.commit(); con.close()
    log('Xóa đại lý',a['name']); flash(f'Đã xóa đại lý {a["name"]}.','success'); return redirect(url_for('agencies'))

@app.route('/agencies/update',methods=['POST'])
@admin_required
def agency_update():
    con=db()
    try:
        a=get_agency(con,int_field('id','Đại lý'))
        name=agency_name(con,a['id']) if 'name' in request.form else a['name']
        vals=agency_money()+(name,a['id'])
    except BadInput as e: con.close(); flash(str(e),'error'); return redirect(request.referrer or url_for('agencies'))
    con.execute('UPDATE agencies SET commission_rate=?,deposit=?,monthly_fee=?,contact=?,phone=?,name=? WHERE id=?',vals); con.commit(); con.close()
    log('Cập nhật đại lý',(f'{a["name"]} → {name}' if name!=a['name'] else name)+f' / hoa hồng {vals[0]:g}% / cọc {vals[1]:,.0f} / phí {vals[2]:,.0f}'); flash('Đã cập nhật thông tin đại lý.','success'); return redirect(request.referrer or url_for('agencies'))

TXN_KINDS={'deposit':'Tiền đặt cọc','monthly_fee':'Phí vận hành','other_income':'Thu khác','refund':'Hoàn trả'}

@app.route('/finance',methods=['GET','POST'])
@admin_required
def finance():
    con=db()
    if request.method=='POST':
        try:
            a=get_agency(con,int_field('agency_id','Đại lý')); kind=request.form.get('kind','')
            if kind not in TXN_KINDS: raise BadInput('Loại giao dịch không hợp lệ.')
            amount=num('amount','Số tiền',lo=1,required=True); txn_date=date_field('txn_date','Ngày giao dịch'); desc=request.form.get('description','').strip()
        except BadInput as e: con.close(); flash(str(e),'error'); return redirect(url_for('finance'))
        con.execute('INSERT INTO transactions(agency_id,kind,amount,description,txn_date,created_by) VALUES(?,?,?,?,?,?)',(a['id'],kind,amount,desc,txn_date,current_user()['id'])); con.commit(); con.close()
        log('Ghi nhận tài chính',f'{a["name"]} / {TXN_KINDS[kind]} / {amount:,.0f} / {desc}'); flash('Đã lưu giao dịch.','success'); return redirect(url_for('finance'))
    rows=con.execute('SELECT t.*,a.name agency_name FROM transactions t JOIN agencies a ON a.id=t.agency_id ORDER BY t.id DESC').fetchall(); agencies=con.execute('SELECT * FROM agencies').fetchall(); con.close(); return render_template('finance.html',rows=rows,agencies=agencies)

@app.route('/reports')
@login_required
def reports():
    u=current_user(); con=db(); clause,params=agency_filter('s')
    rows=con.execute("SELECT a.name agency_name,COUNT(s.id) total,SUM(CASE WHEN s.status IN ('sold','activated') THEN 1 ELSE 0 END) sold,COALESCE(SUM(CASE WHEN s.status IN ('sold','activated') THEN s.sale_price ELSE 0 END),0) revenue,COALESCE(SUM(s.commission),0) commission FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id WHERE 1=1"+clause+' GROUP BY s.agency_id',params).fetchall()
    tx=con.execute('SELECT t.*,a.name agency_name FROM transactions t JOIN agencies a ON a.id=t.agency_id'+(' WHERE t.agency_id=?' if u['role']=='agency' else '')+' ORDER BY t.id DESC',([u['agency_id']] if u['role']=='agency' else [])).fetchall(); con.close(); return render_template('reports.html',rows=rows,tx=tx)

@app.route('/export/<kind>.csv')
@login_required
def export(kind):
    u=current_user(); con=db(); out=io.StringIO(); w=csv.writer(out); out.write('\ufeff')
    if kind=='sims':
        clause,params=agency_filter('s'); rows=con.execute('SELECT s.phone,a.name,s.cost_price,s.list_price,s.commit_price,s.sale_price,s.commission,s.status,b.code,s.assigned_at,s.sold_at,s.activated_at FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id LEFT JOIN batches b ON b.id=s.batch_id WHERE 1=1'+clause+' ORDER BY s.id',params); w.writerow(['Số SIM','Đại lý','Giá nhập','Giá niêm yết','Giá cam kết','Giá bán','Hoa hồng','Trạng thái','Đợt cấp','Ngày cấp','Ngày bán','Ngày kích hoạt'])
        w.writerows([*r[:7],STATUS_LABELS.get(r[7],r[7]),*r[8:]] for r in rows)
    elif kind=='finance' and u['role']=='admin':
        rows=con.execute('SELECT a.name,t.kind,t.amount,t.description,t.txn_date FROM transactions t JOIN agencies a ON a.id=t.agency_id ORDER BY t.id'); w.writerow(['Đại lý','Loại giao dịch','Số tiền','Nội dung','Ngày']); w.writerows(rows)
    else: con.close(); abort(403)
    con.close(); return Response(out.getvalue(),mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename={kind}_{today()}.csv'})

@app.route('/customers')
@login_required
def customers():
    u=current_user(); con=db(); where=' WHERE c.agency_id=?' if u['role']=='agency' else ''; params=[u['agency_id']] if u['role']=='agency' else []; rows=con.execute('SELECT c.*,a.name agency_name FROM customers c JOIN agencies a ON a.id=c.agency_id'+where+' ORDER BY c.id DESC',params).fetchall(); con.close(); return render_template('customers.html',rows=rows)

@app.route('/users')
@admin_required
def users():
    con=db(); rows=con.execute('SELECT u.*,a.name agency_name FROM users u LEFT JOIN agencies a ON a.id=u.agency_id').fetchall(); agencies=con.execute('SELECT * FROM agencies WHERE active=1').fetchall(); con.close(); return render_template('users.html',rows=rows,agencies=agencies)

@app.route('/users/create',methods=['POST'])
@admin_required
def user_create():
    con=db()
    try:
        username=request.form.get('username','').strip(); password=request.form.get('password',''); role=request.form.get('role','')
        if not username or len(username)>50 or re.search(r'\s',username): raise BadInput('Tên đăng nhập không hợp lệ (không để trống, không chứa khoảng trắng).')
        if len(password)<8: raise BadInput('Mật khẩu phải có ít nhất 8 ký tự.')
        if role not in ('admin','agency'): raise BadInput('Vai trò không hợp lệ.')
        agency_id=get_agency(con,int_field('agency_id','Đại lý'),active_only=True)['id'] if role=='agency' else None
        if con.execute('SELECT 1 FROM users WHERE username=?',(username,)).fetchone(): raise BadInput(f'Tên đăng nhập {username} đã tồn tại.')
        con.execute('INSERT INTO users(username,password_hash,role,agency_id) VALUES(?,?,?,?)',(username,generate_password_hash(password),role,agency_id)); con.commit()
    except BadInput as e: flash('Không tạo được tài khoản: '+str(e),'error'); return redirect(url_for('users'))
    except sqlite3.IntegrityError: flash(f'Không tạo được tài khoản: tên đăng nhập {username} đã tồn tại.','error'); return redirect(url_for('users'))
    finally: con.close()
    log('Tạo tài khoản',f'{username} / {role}'); flash('Đã tạo tài khoản.','success'); return redirect(url_for('users'))

@app.route('/audit')
@admin_required
def audit():
    con=db(); rows=con.execute('SELECT l.*,u.username FROM audit_logs l LEFT JOIN users u ON u.id=l.user_id ORDER BY l.id DESC LIMIT 300').fetchall(); con.close(); return render_template('audit.html',rows=rows)

if __name__=='__main__':
    app.run(host='0.0.0.0',port=int(os.environ.get('PORT',5000)),debug=False)
