from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file
import sqlite3
import re
import time
from functools import wraps
import os
import pandas as pd
from io import BytesIO
from datetime import datetime
from waitress import serve

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, 'stocktake.db')
BINS_PATH = os.path.join(APP_DIR, 'bins.xlsx')
PAGE_SIZE = 500

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'change_this_secret_in_production')
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_PERMANENT'] = False

USERS = {
    'admin': {'password': 'admin', 'role': 'admin'},
    'user': {'password': 'user', 'role': 'user'},
}


def get_db_conn():
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_function('REGEXP', 2, lambda pattern, value: 1 if re.search(pattern, str(value or '')) else 0)
    return conn


def seed_bin_master(cur):
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS bin_master (
            bin_location TEXT PRIMARY KEY
        )
        '''
    )

    existing_count = cur.execute('SELECT COUNT(*) FROM bin_master').fetchone()[0]
    if existing_count > 0 or not os.path.exists(BINS_PATH):
        return

    df = pd.read_excel(BINS_PATH)
    if df.empty:
        return

    bin_locations = []
    for value in df.iloc[:, 0].dropna().astype(str):
        normalized_value = value.strip()
        if normalized_value:
            bin_locations.append((normalized_value,))

    if bin_locations:
        cur.executemany('INSERT OR IGNORE INTO bin_master (bin_location) VALUES (?)', bin_locations)


def init_db():
    conn = get_db_conn()
    cur = conn.cursor()
    cur.execute('PRAGMA journal_mode=WAL;')
    cur.execute('PRAGMA synchronous=NORMAL;')
    cur.execute('PRAGMA busy_timeout = 15000;')
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS stocktake (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bin_location TEXT NOT NULL,
            item_number TEXT NOT NULL,
            item_qty INTEGER NOT NULL,
            year TEXT NOT NULL,
            user_name TEXT,
            timestamp TEXT DEFAULT (datetime('now','localtime'))
        )
        '''
    )
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bin_location TEXT NOT NULL,
            item_number TEXT NOT NULL,
            item_qty INTEGER NOT NULL,
            year TEXT NOT NULL,
            user_name TEXT,
            action_type TEXT NOT NULL,
            timestamp TEXT DEFAULT (datetime('now','localtime'))
        )
        '''
    )
    conn.commit()
    # Migrate existing tables by adding columns if missing
    cur.execute("PRAGMA table_info(stocktake)")
    stock_cols = [row['name'] for row in cur.fetchall()]
    if 'user_name' not in stock_cols:
        cur.execute('ALTER TABLE stocktake ADD COLUMN user_name TEXT')
    cur.execute("PRAGMA table_info(logs)")
    log_cols = [row['name'] for row in cur.fetchall()]
    if 'user_name' not in log_cols:
        cur.execute('ALTER TABLE logs ADD COLUMN user_name TEXT')
    seed_bin_master(cur)
    conn.commit()
    conn.close()


def log_db_error(error, user=None, action='db operation'):
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    user_part = f'user={user}' if user else 'user=unknown'
    print(f'[DB ERROR] {timestamp} {user_part} action={action} error={error}')


def execute_db_write(statements, user=None):
    last_error = None
    for attempt in range(1, 4):
        conn = get_db_conn()
        try:
            cur = conn.cursor()
            for sql, params in statements:
                cur.execute(sql, params)
            conn.commit()
            return
        except sqlite3.OperationalError as error:
            last_error = error
            conn.rollback()
            if 'locked' in str(error).lower():
                log_db_error(error, user=user, action=f'write retry attempt={attempt}')
                time.sleep(0.2)
                continue
            log_db_error(error, user=user, action='write failed')
            raise
        finally:
            conn.close()
    log_db_error(last_error, user=user, action='write failed after retries')
    raise last_error


def fetch_rows(query, params=()):
    conn = get_db_conn()
    try:
        cur = conn.cursor()
        cur.execute(query, params)
        return cur.fetchall()
    finally:
        conn.close()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)

    return decorated


@app.route('/')
def index():
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        if username and password and username == password:
            session['user'] = username
            session['role'] = 'admin' if username == 'admin' else 'user'
            return redirect(url_for('menu'))
        error = 'Invalid credentials'
    return render_template('login.html', error=error)


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/menu')
@login_required
def menu():
    role = session.get('role')
    return render_template('menu.html', role=role, username=session.get('user'))


@app.route('/rf')
@login_required
def rf():
    return render_template('rf.html')


@app.route('/submit', methods=['POST'])
@login_required
def submit():
    # Accept JSON (AJAX) or form POST
    data = request.get_json(silent=True)
    if data:
        bin_location = str(data.get('bin_location', '')).strip()
        item_number = str(data.get('item_number', '')).strip()
        item_qty = data.get('item_qty', '')
        year = str(data.get('year', '')).strip()
    else:
        bin_location = request.form.get('bin_location', '').strip()
        item_number = request.form.get('item_number', '').strip()
        item_qty = request.form.get('item_qty', '').strip()
        year = request.form.get('year', '').strip()

    if not bin_location or not item_number or item_qty in (None, '') or not year:
        return jsonify({'success': False, 'error': 'All fields are required'}), 400

    try:
        item_qty = int(item_qty)
    except ValueError:
        return jsonify({'success': False, 'error': 'Quantity must be an integer'}), 400

    # Validate year: either 4 digits (YYYY) or combined format (YYYYA/YYYYB)
    if not ((year.isdigit() and len(year) == 4) or (len(year) == 5 and year[:4].isdigit() and year[4] in 'AB')):
        return jsonify({'success': False, 'error': 'Year must be YYYY or YYYYA/YYYYB'}), 400

    current_user = session.get('user')
    execute_db_write([
        (
            'INSERT INTO stocktake (bin_location, item_number, item_qty, year, user_name) VALUES (?, ?, ?, ?, ?)',
            (bin_location, item_number, item_qty, year, current_user),
        ),
        (
            'INSERT INTO logs (bin_location, item_number, item_qty, year, user_name, action_type) VALUES (?, ?, ?, ?, ?, ?)',
            (bin_location, item_number, item_qty, year, current_user, 'CREATED'),
        ),
    ], user=current_user)

    return jsonify({'success': True})


@app.route('/ui')
@login_required
def ui():
    if session.get('role') != 'admin':
        return redirect(url_for('menu'))

    bin_location = request.args.get('bin_location', '').strip()
    item_number = request.args.get('item_number', '').strip()
    user_name = request.args.get('user_name', '').strip()
    year = request.args.get('year', '').strip()
    page = request.args.get('page', '1')
    try:
        page = int(page)
    except ValueError:
        page = 1
    if page < 1:
        page = 1

    where = []
    params = []
    if bin_location:
        where.append('bin_location LIKE ?')
        params.append(f'%{bin_location}%')
    if item_number:
        where.append('item_number LIKE ?')
        params.append(f'%{item_number}%')
    if user_name:
        where.append('user_name LIKE ?')
        params.append(f'%{user_name}%')
    if year:
        where.append('year LIKE ?')
        params.append(f'%{year}%')

    base_query = 'SELECT id, bin_location, item_number, item_qty, year, user_name, timestamp FROM stocktake'
    if where:
        base_query += ' WHERE ' + ' AND '.join(where)
    base_query += ' ORDER BY timestamp DESC'

    count_query = 'SELECT COUNT(*) AS total_count FROM stocktake'
    if where:
        count_query += ' WHERE ' + ' AND '.join(where)

    total_row = fetch_rows(count_query, tuple(params))
    total = total_row[0]['total_count'] if total_row else 0

    offset = (page - 1) * PAGE_SIZE
    if offset >= total and total > 0:
        page = max(1, (total - 1) // PAGE_SIZE + 1)
        offset = (page - 1) * PAGE_SIZE

    rows = fetch_rows(base_query + ' LIMIT ? OFFSET ?', tuple(params) + (PAGE_SIZE, offset))

    remaining_rows = fetch_rows(
        'SELECT bin_location FROM bin_master WHERE bin_location NOT IN (SELECT bin_location FROM stocktake)'
    )
    zone_counts = {'Zone 1': 0, 'Zone 2': 0, 'Zone 3': 0}
    for row in remaining_rows:
        location = str(row['bin_location'] or '')
        parts = location.split('-')
        if len(parts) > 1:
            zone_token = parts[1]
            if zone_token in ('Z1', 'Z2', 'Z3'):
                zone_counts[f'Zone {zone_token[1]}'] += 1

    return render_template('ui.html', rows=rows, total=total, is_admin=True,
                           bin_location=bin_location, item_number=item_number,
                           user_name=user_name, year=year, page=page,
                           zone_counts=zone_counts)


@app.route('/export', methods=['POST'])
@login_required
def export():
    if session.get('role') != 'admin':
        return redirect(url_for('menu'))

    start = request.form.get('start')
    end = request.form.get('end')
    bin_location = request.form.get('bin_location', '').strip()
    item_number = request.form.get('item_number', '').strip()
    user_name = request.form.get('user_name', '').strip()
    year = request.form.get('year', '').strip()

    query = 'SELECT bin_location, item_number, item_qty, year, user_name, timestamp FROM stocktake s'
    params = []
    where = []
    if start:
        try:
            dt_start = datetime.strptime(start, '%Y-%m-%dT%H:%M')
            where.append("timestamp >= ?")
            params.append(dt_start.strftime('%Y-%m-%d %H:%M:%S'))
        except ValueError:
            return 'Invalid start datetime', 400
    if end:
        try:
            dt_end = datetime.strptime(end, '%Y-%m-%dT%H:%M')
            where.append("timestamp <= ?")
            # Add seconds to include full minute
            params.append(dt_end.strftime('%Y-%m-%d %H:%M:%S'))
        except ValueError:
            return 'Invalid end datetime', 400

    if bin_location:
        where.append('bin_location LIKE ?')
        params.append(f'%{bin_location}%')
    if item_number:
        where.append('item_number LIKE ?')
        params.append(f'%{item_number}%')
    if user_name:
        where.append('user_name LIKE ?')
        params.append(f'%{user_name}%')
    if year:
        where.append('year LIKE ?')
        params.append(f'%{year}%')

    export_mode = request.form.get('export_mode', 'default')
    if export_mode == 'remaining':
        query = (
            'SELECT bm.bin_location '
            'FROM bin_master bm '
            'WHERE bm.bin_location NOT IN (SELECT bin_location FROM stocktake)'
        )
        if bin_location:
            query += ' AND bm.bin_location LIKE ?'
            params.append(f'%{bin_location}%')
        query += ' ORDER BY bm.bin_location ASC'
        rows = fetch_rows(query, tuple(params))

        df = pd.DataFrame(rows, columns=['bin_location'])
        output = BytesIO()
        now = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f'remaining_locations_{now}.xlsx'
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='remaining_locations')
        output.seek(0)
        return send_file(output, download_name=filename, as_attachment=True, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    if export_mode in ('valid', 'invalid'):
        validity_condition = (
            "((s.item_number = '0' AND s.item_qty = 0) "
            "OR (s.bin_location REGEXP ? AND ((s.item_number REGEXP ? OR s.item_number REGEXP ? OR s.item_number LIKE ?) "
            "AND s.item_qty < 1200))) "
            "AND (s.year LIKE ? OR s.year LIKE ?)")
        if export_mode == 'valid':
            where.append(validity_condition)
        else:
            where.append(f'NOT ({validity_condition})')
        params.extend([
            '^G-[A-Z0-9]+-[A-Z0-9]+-L[0-9]{2}-[0-9]{2}$',
            '^(22|51|62|85|87|19|20|23|24|33|40|45|46|50|52|54|69|71|73|80|84|86|89|92|93|88|32)[0-9]{11}$',
            '^(22|51|62|85|87|19|20|23|24|33|40|45|46|50|52|54|69|71|73|80|84|86|89|92|93|88|32)[0-9]{11}-[0-9]{2}/[0-9]{2}$',
            'HNS%',
            '20%',
            '00%',
        ])

    if where:
        query += ' WHERE ' + ' AND '.join(where)
    query += ' ORDER BY timestamp DESC'

    rows = fetch_rows(query, params)

    # Build DataFrame for export (preserve column order)
    df = pd.DataFrame(rows, columns=['bin_location', 'item_number', 'item_qty', 'year', 'user_name', 'timestamp'])

    output = BytesIO()
    now = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'stocktake_{now}.xlsx'
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='stocktake')
    output.seek(0)

    return send_file(output, download_name=filename, as_attachment=True, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/delete/<int:record_id>', methods=['POST'])
@login_required
def delete(record_id):
    if session.get('role') != 'admin':
        return jsonify({'success': False, 'error': 'Unauthorized'}), 403

    record_rows = fetch_rows('SELECT bin_location, item_number, item_qty, year, user_name FROM stocktake WHERE id = ?', (record_id,))
    record = record_rows[0] if record_rows else None

    if not record:
        return jsonify({'success': False, 'error': 'Record not found'}), 404

    execute_db_write([
        ('DELETE FROM stocktake WHERE id = ?', (record_id,)),
        (
            'INSERT INTO logs (bin_location, item_number, item_qty, year, user_name, action_type) VALUES (?, ?, ?, ?, ?, ?)',
            (record['bin_location'], record['item_number'], record['item_qty'], record['year'], session.get('user'), 'DELETED'),
        ),
    ], user=session.get('user'))

    return jsonify({'success': True})


@app.route('/delete_selected', methods=['POST'])
@login_required
def delete_selected():
    if session.get('role') != 'admin':
        return jsonify({'success': False, 'error': 'Unauthorized'}), 403

    data = request.get_json(silent=True)
    if not data or 'ids' not in data or not isinstance(data['ids'], list):
        return jsonify({'success': False, 'error': 'Invalid request'}), 400

    ids = [int(i) for i in data['ids'] if str(i).isdigit()]
    if not ids:
        return jsonify({'success': False, 'error': 'No valid IDs provided'}), 400

    placeholders = ','.join('?' for _ in ids)
    rows = fetch_rows(f'SELECT id, bin_location, item_number, item_qty, year, user_name FROM stocktake WHERE id IN ({placeholders})', tuple(ids))
    if not rows:
        return jsonify({'success': False, 'error': 'No records found'}), 404

    statements = []
    for record in rows:
        statements.append(('DELETE FROM stocktake WHERE id = ?', (record['id'],)))
        statements.append(
            (
                'INSERT INTO logs (bin_location, item_number, item_qty, year, user_name, action_type) VALUES (?, ?, ?, ?, ?, ?)',
                (record['bin_location'], record['item_number'], record['item_qty'], record['year'], session.get('user'), 'DELETED'),
            )
        )

    execute_db_write(statements, user=session.get('user'))
    return jsonify({'success': True})


@app.route('/logs')
@login_required
def logs():
    if session.get('role') != 'admin':
        return redirect(url_for('menu'))
    rows = fetch_rows('SELECT bin_location, item_number, item_qty, year, user_name, action_type, timestamp FROM logs ORDER BY timestamp DESC')
    return render_template('logs.html', rows=rows, total=len(rows))


if __name__ == '__main__':
    init_db()
    port = int(os.environ.get('PORT', '8080'))
    threads = int(os.environ.get('WAITRESS_THREADS', '8'))
    serve(app, host='0.0.0.0', port=port, threads=threads)
