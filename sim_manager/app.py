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

SCHEMA = '''
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','agency')), agency_id INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS agencies(id INTEGER PRIMARY KEY, name TEXT NOT NULL, contact TEXT DEFAULT '', phone TEXT DEFAULT '', commission_rate REAL DEFAULT 0, deposit REAL DEFAULT 0, monthly_fee REAL DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS sims(id INTEGER PRIMARY KEY, phone TEXT UNIQUE NOT NULL, cost_price REAL DEFAULT 0, list_price REAL DEFAULT 0, status TEXT NOT NULL DEFAULT 'in_stock', agency_id INTEGER, batch_id INTEGER, assigned_at TEXT, sold_at TEXT, customer_id INTEGER, sale_price REAL, commission REAL DEFAULT 0, notes TEXT DEFAULT '');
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

def current_user():
    if not session.get('uid'): return None
    con=db(); u=con.execute('SELECT * FROM users WHERE id=? AND active=1',(session['uid'],)).fetchone(); con.close(); return u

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

def get_agency(con, agency_id):
    a = con.execute('SELECT * FROM agencies WHERE id=?', (agency_id,)).fetchone()
    if not a: raise BadInput('Đại lý không tồn tại.')
    return a

def agency_filter(alias='s'):
    u=current_user()
    return (f' AND {alias}.agency_id=?', [u['agency_id']]) if u['role']=='agency' else ('',[])

@app.context_processor
def inject(): return {'me':current_user()}

@app.route('/')
def home(): return redirect(url_for('dashboard') if current_user() else url_for('login'))

@app.route('/login',methods=['GET','POST'])
def login():
    if request.method=='POST':
        con=db(); u=con.execute('SELECT * FROM users WHERE username=? AND active=1',(request.form.get('username','').strip(),)).fetchone(); con.close()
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
    sold=con.execute("SELECT COUNT(*) n FROM sims s WHERE status='sold'"+clause,params).fetchone()['n']
    stock=con.execute("SELECT COUNT(*) n FROM sims s WHERE status IN ('in_stock','assigned','selling')"+clause,params).fetchone()['n']
    revenue=con.execute("SELECT COALESCE(SUM(sale_price),0) n FROM sims s WHERE status='sold'"+clause,params).fetchone()['n']
    if u['role']=='admin':
        agencies=con.execute("SELECT a.*, (SELECT COUNT(*) FROM sims s WHERE s.agency_id=a.id) sim_count, (SELECT COUNT(*) FROM sims s WHERE s.agency_id=a.id AND s.status='sold') sold_count FROM agencies a ORDER BY id").fetchall()
    else: agencies=[]
    recent=con.execute('SELECT s.*,a.name agency_name,b.code batch_code FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id LEFT JOIN batches b ON b.id=s.batch_id WHERE 1=1'+clause+' ORDER BY s.id DESC LIMIT 12',params).fetchall()
    con.close(); return render_template('dashboard.html',total=total,sold=sold,stock=stock,revenue=revenue,agencies=agencies,recent=recent)

@app.route('/sims')
@login_required
def sims():
    u=current_user(); con=db(); clause,params=agency_filter('s'); q=request.args.get('q','').strip(); status=request.args.get('status','')
    sql='SELECT s.*,a.name agency_name,b.code batch_code FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id LEFT JOIN batches b ON b.id=s.batch_id WHERE 1=1'+clause
    if q: sql+=' AND s.phone LIKE ?'; params.append('%'+q+'%')
    if status: sql+=' AND s.status=?'; params.append(status)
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

@app.route('/batches')
@login_required
def batches():
    u=current_user(); con=db(); where=' WHERE b.agency_id=?' if u['role']=='agency' else ''; params=[u['agency_id']] if u['role']=='agency' else []
    rows=con.execute('SELECT b.*,a.name agency_name,(SELECT COUNT(*) FROM sims s WHERE s.batch_id=b.id) sim_count FROM batches b JOIN agencies a ON a.id=b.agency_id'+where+' ORDER BY b.id DESC',params).fetchall(); agencies=con.execute('SELECT * FROM agencies WHERE active=1').fetchall() if u['role']=='admin' else []; con.close()
    return render_template('batches.html',rows=rows,agencies=agencies)

@app.route('/batches/create',methods=['POST'])
@admin_required
def create_batch():
    con=db()
    try:
        agency_id=int_field('agency_id','Đại lý'); get_agency(con,agency_id)
        phones=list(dict.fromkeys(norm_phone(x) for x in request.form.get('phones','').replace(',','\n').splitlines() if x.strip()))  # normalized, duplicates removed
        if not phones: raise BadInput('Nhập ít nhất một số SIM.')
        issued_at=date_field('issued_at','Ngày cấp'); code=request.form.get('code','').strip()
        if not code:  # auto code; add a suffix if two batches are created in the same second
            base=code='DOT-'+now().strftime('%Y%m%d%H%M%S'); i=1
            while con.execute('SELECT 1 FROM batches WHERE code=?',(code,)).fetchone(): i+=1; code=f'{base}-{i}'
        elif con.execute('SELECT 1 FROM batches WHERE code=?',(code,)).fetchone(): raise BadInput(f'Mã đợt {code} đã tồn tại.')
        cur=con.execute('INSERT INTO batches(code,agency_id,period,issued_at,note,created_by) VALUES(?,?,?,?,?,?)',(code,agency_id,request.form.get('period','').strip(),issued_at,request.form.get('note','').strip(),current_user()['id'])); bid=cur.lastrowid
        for phone in phones:
            sim=con.execute('SELECT id,status FROM sims WHERE phone=?',(phone,)).fetchone()
            if not sim: con.execute('INSERT INTO sims(phone,status,agency_id,batch_id,assigned_at) VALUES(? ,\'assigned\',?,?,?)',(phone,agency_id,bid,now_iso()))
            elif sim['status']=='in_stock': con.execute("UPDATE sims SET status='assigned',agency_id=?,batch_id=?,assigned_at=? WHERE id=?",(agency_id,bid,now_iso(),sim['id']))
            else: raise BadInput('SIM '+phone+' không ở trạng thái trong kho hoặc đã được cấp.')
        con.commit(); flash(f'Đã tạo đợt {code}, xử lý {len(phones)} số SIM.','success'); log('Cấp SIM theo đợt',f'{code} / agency={agency_id} / {len(phones)} SIM')
    except BadInput as e: con.rollback(); flash('Không thể tạo đợt cấp: '+str(e),'error')
    except sqlite3.Error as e: con.rollback(); flash('Không thể tạo đợt cấp, vui lòng thử lại. ('+str(e)+')','error')
    finally: con.close()
    return redirect(url_for('batches'))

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

@app.route('/agencies')
@admin_required
def agencies():
    con=db(); rows=con.execute('SELECT * FROM agencies ORDER BY id').fetchall(); con.close(); return render_template('agencies.html',rows=rows)

@app.route('/agencies/update',methods=['POST'])
@admin_required
def agency_update():
    con=db()
    try:
        a=get_agency(con,int_field('id','Đại lý'))
        vals=(num('commission_rate','Tỷ lệ hoa hồng',hi=100),num('deposit','Tiền đặt cọc'),num('monthly_fee','Phí vận hành'),request.form.get('contact','').strip(),request.form.get('phone','').strip(),a['id'])
    except BadInput as e: con.close(); flash(str(e),'error'); return redirect(url_for('agencies'))
    con.execute('UPDATE agencies SET commission_rate=?,deposit=?,monthly_fee=?,contact=?,phone=? WHERE id=?',vals); con.commit(); con.close()
    log('Cập nhật đại lý',f'{a["name"]} / hoa hồng {vals[0]:g}% / cọc {vals[1]:,.0f} / phí {vals[2]:,.0f}'); flash('Đã cập nhật thông tin đại lý.','success'); return redirect(url_for('agencies'))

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
    rows=con.execute("SELECT a.name agency_name,COUNT(s.id) total,SUM(CASE WHEN s.status='sold' THEN 1 ELSE 0 END) sold,COALESCE(SUM(CASE WHEN s.status='sold' THEN s.sale_price ELSE 0 END),0) revenue,COALESCE(SUM(s.commission),0) commission FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id WHERE 1=1"+clause+' GROUP BY s.agency_id',params).fetchall()
    tx=con.execute('SELECT t.*,a.name agency_name FROM transactions t JOIN agencies a ON a.id=t.agency_id'+(' WHERE t.agency_id=?' if u['role']=='agency' else '')+' ORDER BY t.id DESC',([u['agency_id']] if u['role']=='agency' else [])).fetchall(); con.close(); return render_template('reports.html',rows=rows,tx=tx)

@app.route('/export/<kind>.csv')
@login_required
def export(kind):
    u=current_user(); con=db(); out=io.StringIO(); w=csv.writer(out); out.write('\ufeff')
    if kind=='sims':
        clause,params=agency_filter('s'); rows=con.execute('SELECT s.phone,a.name,s.cost_price,s.list_price,s.sale_price,s.commission,s.status,b.code,s.assigned_at,s.sold_at FROM sims s LEFT JOIN agencies a ON a.id=s.agency_id LEFT JOIN batches b ON b.id=s.batch_id WHERE 1=1'+clause+' ORDER BY s.id',params); w.writerow(['Số SIM','Đại lý','Giá nhập','Giá niêm yết','Giá bán','Hoa hồng','Trạng thái','Đợt cấp','Ngày cấp','Ngày bán']); w.writerows(rows)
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
    con=db(); rows=con.execute('SELECT u.*,a.name agency_name FROM users u LEFT JOIN agencies a ON a.id=u.agency_id').fetchall(); agencies=con.execute('SELECT * FROM agencies').fetchall(); con.close(); return render_template('users.html',rows=rows,agencies=agencies)

@app.route('/users/create',methods=['POST'])
@admin_required
def user_create():
    con=db()
    try:
        username=request.form.get('username','').strip(); password=request.form.get('password',''); role=request.form.get('role','')
        if not username or len(username)>50 or re.search(r'\s',username): raise BadInput('Tên đăng nhập không hợp lệ (không để trống, không chứa khoảng trắng).')
        if len(password)<8: raise BadInput('Mật khẩu phải có ít nhất 8 ký tự.')
        if role not in ('admin','agency'): raise BadInput('Vai trò không hợp lệ.')
        agency_id=get_agency(con,int_field('agency_id','Đại lý'))['id'] if role=='agency' else None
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
