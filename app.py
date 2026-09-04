import time
import random
import string
import threading
import uuid
import secrets
import sqlite3
import json
import csv
import io
import os
import re
import socket
import subprocess
import qrcode
try:
    import PIL  # noqa: F401
except ImportError:
    raise SystemExit(
        "Missing dependency: Pillow (PIL) is required to render QR codes.\n"
        "Install it with: pip install -r requirements.txt\n"
        "(Make sure you're using the same Python interpreter/venv you run app.py with.)"
    )
from collections import Counter
from datetime import datetime, timezone

from flask import Flask, render_template, request, Response
from flask_socketio import SocketIO, emit, join_room

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('QUIZ_SECRET_KEY', 'classroom-quiz-secret')
app.config['MAX_CONTENT_LENGTH'] = 8 * 1024 * 1024  # 8MB cap on uploaded images
socketio = SocketIO(app, async_mode='threading')

TEACHER_PASSWORD = os.environ.get('QUIZ_TEACHER_PASSWORD', 'admin123')
DEBUG_MODE = os.environ.get('QUIZ_DEBUG', '0') == '1'
DB_PATH = 'quiz.db'
ROOM_CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no ambiguous 0/O/1/I
PORT = int(os.environ.get('QUIZ_PORT', 5000))
UPLOAD_DIR = os.path.join('static', 'uploads')
ALLOWED_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
os.makedirs(UPLOAD_DIR, exist_ok=True)


_VIRTUAL_ADAPTER_HINTS = (
    'virtualbox', 'vmware', 'hyper-v', 'wsl', 'loopback', 'virtual',
    'bluetooth', 'tailscale', 'vpn', 'npcap', 'docker',
)
_PREFERRED_ADAPTER_HINTS = ('wi-fi', 'wireless', 'ethernet', 'wlan')


def _is_private_ipv4(ip):
    return bool(re.match(r'^(192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})$', ip))


def detect_lan_ip_windows():
    """Parse `ipconfig` output to find this machine's LAN IPv4 address.

    Preferred over guessing from a socket, because on a machine with a VPN,
    Hyper-V, WSL, or another virtual adapter installed, that trick can pick
    the wrong interface. This walks ipconfig's adapter sections and returns
    the first private IPv4 address belonging to a non-virtual adapter,
    preferring one explicitly labeled Wi-Fi/Ethernet if there's a choice.
    """
    try:
        output = subprocess.check_output(
            ['ipconfig'], text=True, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except Exception:
        return None

    candidates = []
    current_adapter = ''
    for line in output.splitlines():
        # Adapter section headers are unindented lines ending in ':'
        # (e.g. "Wireless LAN adapter Wi-Fi:"); everything else is indented.
        if line and not line[0].isspace() and ':' in line:
            current_adapter = line.strip().lower()
            continue
        m = re.search(r'IPv4[^:]*:\s*([\d.]+)', line)
        if m and _is_private_ipv4(m.group(1)):
            is_virtual = any(hint in current_adapter for hint in _VIRTUAL_ADAPTER_HINTS)
            if not is_virtual:
                candidates.append((current_adapter, m.group(1)))

    if not candidates:
        return None
    for adapter, ip in candidates:
        if any(hint in adapter for hint in _PREFERRED_ADAPTER_HINTS):
            return ip
    return candidates[0][1]


def detect_lan_ip_via_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # No packets are actually sent; connect() on a UDP socket just picks
        # the local interface/address that would be used to reach that host.
        s.connect(('8.8.8.8', 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def detect_lan_ip():
    """Best-effort detection of this machine's LAN IP address.

    Used for the QR code so it always points students to an address reachable
    from other devices on the network, regardless of whether the teacher opened
    the dashboard via 'localhost', '127.0.0.1', or the LAN IP itself.
    """
    if os.name == 'nt':
        ip = detect_lan_ip_windows()
        if ip:
            return ip
    return detect_lan_ip_via_socket() or '127.0.0.1'


LAN_IP = os.environ.get('QUIZ_HOST_IP') or detect_lan_ip()

# ---------- Persistence (SQLite) ----------

def get_db():
    return sqlite3.connect(DB_PATH)


def init_db():
    conn = get_db()
    conn.execute('''CREATE TABLE IF NOT EXISTS quiz_templates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        questions_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS session_results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_code TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        leaderboard_json TEXT NOT NULL,
        questions_json TEXT NOT NULL,
        answers_json TEXT NOT NULL
    )''')
    conn.commit()
    conn.close()


init_db()

# ---------- Global in-memory state ----------
# rooms: code -> room dict (see new_room())
rooms = {}
teacher_tokens = set()


def new_room():
    return {
        'teacher_sid': None,
        'students': {},        # token -> {'name','score','streak','sid'}
        'sid_to_token': {},    # sid -> token
        'questions': [],       # list of question dicts
        'next_qid': 1,
        'current_index': -1,
        'question_open': False,
        'question_start': None,
        'question_deadline': None,
        'current_answers': {},  # token -> {'time':..., 'option'/'options'/'text':..., 'correct':bool, 'awarded':int}
        'option_maps': {},      # token -> [original_index,...] (shuffle order for current question)
        'answer_log': [],       # per-question analytics, appended at end_question
        'quiz_ended': False,
        'lock': threading.Lock(),
    }


def generate_room_code():
    while True:
        code = ''.join(random.choice(ROOM_CODE_CHARS) for _ in range(6))
        if code not in rooms:
            return code


def online_count(room):
    return sum(1 for s in room['students'].values() if s.get('sid'))


def build_roster(room):
    return {
        'students': [
            {'token': tok, 'name': s['name'], 'score': s['score'], 'online': bool(s.get('sid'))}
            for tok, s in room['students'].items()
        ]
    }


def build_leaderboard(room):
    return sorted(
        [{'name': s['name'], 'score': s['score'], 'token': tok} for tok, s in room['students'].items()],
        key=lambda x: x['score'], reverse=True,
    )


def question_dict(q):
    return dict(q)


def build_question_payload(q, idx, total):
    payload = {
        'q_id': q['id'], 'index': idx, 'total': total, 'type': q['type'],
        'text': q['text'], 'image_url': q.get('image_url'), 'time_limit': q['time_limit'],
    }
    if q['type'] != 'text':
        payload['options'] = q['options']
        if q.get('option_images'):
            payload['option_images'] = q['option_images']
    return payload


def _collect_option_pairs(data):
    """Pair up per-option text and image inputs by index, dropping rows where
    both are empty. Returns (texts, images) as parallel lists; an image entry
    is None where that option has no image.

    Used for 'single', 'multi', and 'image_choice' questions, so an option
    counts as filled if it has EITHER text or an image (an image_choice option
    is typically image-only, with an empty caption).
    """
    raw_opts = data.get('options') or []
    raw_imgs = data.get('option_images') or []
    texts, images = [], []
    for i in range(max(len(raw_opts), len(raw_imgs))):
        text = (raw_opts[i] or '').strip() if i < len(raw_opts) and isinstance(raw_opts[i], str) else ''
        img = (raw_imgs[i] or '').strip() if i < len(raw_imgs) and isinstance(raw_imgs[i], str) else ''
        if text or img:
            texts.append(text)
            images.append(img or None)
    return texts, images


def make_question(data, qid):
    qtype = data.get('type', 'single')
    text = (data.get('text') or '').strip()
    try:
        points = int(data.get('points') or 1)
    except (TypeError, ValueError):
        points = 1
    try:
        time_limit = int(data.get('time_limit') or 60)
    except (TypeError, ValueError):
        time_limit = 60
    image_url = (data.get('image_url') or '').strip() or None

    q = {'id': qid, 'type': qtype, 'text': text, 'image_url': image_url,
         'points': points, 'time_limit': time_limit}

    if qtype == 'true_false':
        q['options'] = ['True', 'False']
        try:
            q['correct'] = int(data.get('correct', 0))
        except (TypeError, ValueError):
            q['correct'] = 0
    elif qtype == 'text':
        raw = data.get('correct_text', [])
        if isinstance(raw, str):
            raw = raw.split(',')
        q['correct_text'] = [a.strip() for a in raw if a.strip()]
    elif qtype == 'multi':
        opts, imgs = _collect_option_pairs(data)
        q['options'] = opts
        q['option_images'] = imgs
        raw_correct = data.get('correct', [])
        if isinstance(raw_correct, (str, int)):
            raw_correct = [raw_correct]
        q['correct'] = sorted(set(int(i) for i in raw_correct))
    elif qtype == 'image_choice':
        # Like 'single', but each option is primarily an image (options[i] is
        # an optional caption, option_images[i] the image URL).
        opts, imgs = _collect_option_pairs(data)
        q['options'] = opts
        q['option_images'] = imgs
        try:
            q['correct'] = int(data.get('correct', 0))
        except (TypeError, ValueError):
            q['correct'] = 0
    else:  # single
        opts, imgs = _collect_option_pairs(data)
        q['options'] = opts
        q['option_images'] = imgs
        try:
            q['correct'] = int(data.get('correct', 0))
        except (TypeError, ValueError):
            q['correct'] = 0
    return q


def check_answer(q, ans):
    if q['type'] in ('single', 'true_false', 'image_choice'):
        return ans.get('option') == q.get('correct')
    if q['type'] == 'multi':
        return set(ans.get('options', [])) == set(q.get('correct', []))
    if q['type'] == 'text':
        submitted = (ans.get('text') or '').strip().lower()
        accepted = [a.strip().lower() for a in q.get('correct_text', [])]
        return submitted != '' and submitted in accepted
    return False


def build_breakdown(q, answers):
    total = len(answers)
    if q['type'] in ('single', 'true_false', 'image_choice'):
        n = len(q['options'])
        counts = [0] * n
        for a in answers.values():
            opt = a.get('option')
            if opt is not None and 0 <= opt < n:
                counts[opt] += 1
        percentages = [round(c / total * 100, 1) if total else 0 for c in counts]
        return {'kind': 'options', 'counts': counts, 'percentages': percentages}
    if q['type'] == 'multi':
        n = len(q['options'])
        counts = [0] * n
        for a in answers.values():
            for opt in a.get('options', []):
                if 0 <= opt < n:
                    counts[opt] += 1
        percentages = [round(c / total * 100, 1) if total else 0 for c in counts]
        return {'kind': 'options', 'counts': counts, 'percentages': percentages}
    if q['type'] == 'text':
        correct_count = sum(1 for a in answers.values() if a.get('correct'))
        top = Counter((a.get('text') or '').strip() for a in answers.values() if (a.get('text') or '').strip())
        top_list = [{'text': t, 'count': c} for t, c in top.most_common(5)]
        return {'kind': 'text', 'correct_count': correct_count, 'total': total, 'top_answers': top_list}
    return {'kind': 'none'}


# ---------------- HTTP Routes ----------------

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/teacher')
def teacher_page():
    return render_template('teacher.html')


@app.route('/student')
def student_page():
    return render_template('student.html')


@app.route('/qr/<code>.png')
def qr_code(code):
    # Generated server-side so joining works with zero external/CDN dependency
    # (classroom networks are often LAN-only with no internet access).
    #
    # Deliberately built from LAN_IP/PORT rather than request.host_url: if the
    # teacher opened the dashboard via 'localhost', request.host_url would be
    # 'http://localhost:5000/', producing a QR code that only works when
    # scanned from the host machine itself. LAN_IP is detected once at startup
    # so the QR code is scannable from any device on the network.
    code = code.upper()
    join_url = f"http://{LAN_IP}:{PORT}/student?room={code}"
    buf = io.BytesIO()
    qrcode.make(join_url, box_size=8, border=2).save(buf, format='PNG')
    buf.seek(0)
    return Response(buf.getvalue(), mimetype='image/png')


@app.route('/upload', methods=['POST'])
def upload_image():
    token = request.form.get('token', '')
    if token not in teacher_tokens:
        return Response('Unauthorized', status=401)

    file = request.files.get('file')
    if not file or not file.filename:
        return Response('No file uploaded', status=400)

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        return Response('Unsupported file type', status=400)

    filename = f"{uuid.uuid4().hex}{ext}"
    file.save(os.path.join(UPLOAD_DIR, filename))
    return {'url': f'/static/uploads/{filename}'}


@app.route('/export/<code>.csv')
def export_csv(code):
    token = request.args.get('token', '')
    if token not in teacher_tokens:
        return Response('Unauthorized', status=401)

    code = code.upper()
    room = rooms.get(code)
    if room:
        leaderboard = build_leaderboard(room)
        answer_log = room['answer_log']
    else:
        conn = get_db()
        row = conn.execute(
            'SELECT leaderboard_json, answers_json FROM session_results WHERE room_code=? ORDER BY id DESC LIMIT 1',
            (code,),
        ).fetchone()
        conn.close()
        if not row:
            return Response('No results found for this room', status=404)
        leaderboard = json.loads(row[0])
        answer_log = json.loads(row[1])

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Final Leaderboard'])
    writer.writerow(['Rank', 'Name', 'Score'])
    for i, s in enumerate(leaderboard, 1):
        writer.writerow([i, s['name'], s['score']])
    writer.writerow([])
    writer.writerow(['Per-Question Analytics'])
    writer.writerow(['#', 'Question', 'Accuracy (%)', 'Answered', 'Avg Time (s)'])
    for i, qa in enumerate(answer_log, 1):
        writer.writerow([i, qa['text'], qa['accuracy'], qa['total_answers'], qa['avg_time']])

    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="quiz_{code}_results.csv"'},
    )


# ---------------- Socket Events: Teacher Auth & Rooms ----------------

@socketio.on('teacher_login')
def teacher_login(data):
    if (data or {}).get('password') == TEACHER_PASSWORD:
        token = secrets.token_hex(16)
        teacher_tokens.add(token)
        emit('teacher_login_result', {'ok': True, 'token': token})
    else:
        emit('teacher_login_result', {'ok': False, 'error': 'Incorrect password'})


@socketio.on('create_room')
def create_room(data):
    if (data or {}).get('token') not in teacher_tokens:
        emit('room_error', {'message': 'Not authenticated'})
        return
    code = generate_room_code()
    rooms[code] = new_room()
    rooms[code]['teacher_sid'] = request.sid
    join_room(code)
    emit('room_created', {'code': code})


@socketio.on('teacher_join_room')
def teacher_join_room(data):
    data = data or {}
    if data.get('token') not in teacher_tokens:
        emit('room_error', {'message': 'Not authenticated'})
        return
    code = (data.get('room') or '').upper()
    room = rooms.get(code)
    if not room:
        emit('room_error', {'message': 'Room not found'})
        return
    room['teacher_sid'] = request.sid
    join_room(code)
    emit('teacher_state', {
        'code': code,
        'questions': [question_dict(q) for q in room['questions']],
        'students': build_roster(room)['students'],
    })


@socketio.on('save_template')
def save_template(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    name = (data.get('name') or '').strip() or f"Quiz {datetime.now():%Y-%m-%d %H:%M}"
    conn = get_db()
    conn.execute(
        'INSERT INTO quiz_templates(name, questions_json, created_at) VALUES (?,?,?)',
        (name, json.dumps(room['questions']), datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    emit('template_saved', {'name': name})


@socketio.on('list_templates')
def list_templates(data):
    data = data or {}
    if data.get('token') not in teacher_tokens:
        return
    conn = get_db()
    rows = conn.execute('SELECT id, name, created_at FROM quiz_templates ORDER BY id DESC').fetchall()
    conn.close()
    emit('templates_list', {'templates': [{'id': r[0], 'name': r[1], 'created_at': r[2]} for r in rows]})


@socketio.on('load_template')
def load_template(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    conn = get_db()
    row = conn.execute('SELECT questions_json FROM quiz_templates WHERE id=?', (data.get('id'),)).fetchone()
    conn.close()
    if not row:
        return
    qs = json.loads(row[0])
    for q in qs:
        q['id'] = room['next_qid']
        room['next_qid'] += 1
    room['questions'] = qs
    emit('questions_updated', {'questions': [question_dict(q) for q in room['questions']]})


# ---------------- Socket Events: Question Management ----------------

@socketio.on('add_question')
def add_question(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    q = make_question(data, room['next_qid'])
    room['next_qid'] += 1
    room['questions'].append(q)
    emit('questions_updated', {'questions': [question_dict(x) for x in room['questions']]})


@socketio.on('edit_question')
def edit_question(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    qid = data.get('id')
    for i, q in enumerate(room['questions']):
        if q['id'] == qid:
            room['questions'][i] = make_question(data, qid)
            break
    emit('questions_updated', {'questions': [question_dict(x) for x in room['questions']]})


@socketio.on('delete_question')
def delete_question(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    qid = data.get('id')
    room['questions'] = [q for q in room['questions'] if q['id'] != qid]
    emit('questions_updated', {'questions': [question_dict(x) for x in room['questions']]})


@socketio.on('reorder_questions')
def reorder_questions(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    order = data.get('order', [])
    lookup = {q['id']: q for q in room['questions']}
    reordered = [lookup[i] for i in order if i in lookup]
    # Defensively keep any questions the client's order list omitted (e.g. due to a
    # stale client state) instead of silently deleting them.
    seen_ids = {q['id'] for q in reordered}
    missing = [q for q in room['questions'] if q['id'] not in seen_ids]
    room['questions'] = reordered + missing
    emit('questions_updated', {'questions': [question_dict(x) for x in room['questions']]})


@socketio.on('import_questions')
def import_questions(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    for item in data.get('questions', []):
        q = make_question(item, room['next_qid'])
        room['next_qid'] += 1
        room['questions'].append(q)
    emit('questions_updated', {'questions': [question_dict(x) for x in room['questions']]})


# ---------------- Socket Events: Roster Management ----------------

@socketio.on('kick_student')
def kick_student(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    token = data.get('token')
    student = room['students'].pop(token, None)
    if student:
        sid = student.get('sid')
        if sid:
            socketio.emit('kicked', {}, room=sid)
            room['sid_to_token'].pop(sid, None)
            socketio.server.disconnect(sid)
    emit('roster_update', build_roster(room))


@socketio.on('rename_student')
def rename_student(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    token = data.get('token')
    new_name = (data.get('name') or '').strip()
    if token in room['students'] and new_name:
        room['students'][token]['name'] = new_name
        emit('roster_update', build_roster(room))


# ---------------- Socket Events: Students ----------------

@socketio.on('student_join')
def student_join(data):
    data = data or {}
    code = (data.get('room') or '').upper()
    room = rooms.get(code)
    sid = request.sid

    if not room:
        emit('join_error', {'message': 'Room not found. Check the code and try again.'})
        return

    token = data.get('token')

    # Reconnect flow
    if token and token in room['students']:
        student = room['students'][token]
        student['sid'] = sid
        room['sid_to_token'][sid] = token
        join_room(code)
        emit('join_ok', {'name': student['name'], 'token': token, 'score': student['score'], 'reconnected': True})
        if room['teacher_sid']:
            socketio.emit('roster_update', build_roster(room), room=room['teacher_sid'])

        if room['question_open'] and room['current_index'] >= 0:
            q = room['questions'][room['current_index']]
            payload = build_question_payload(q, room['current_index'], len(room['questions']))
            if q['type'] != 'text':
                order = room['option_maps'].get(token)
                if not order:
                    order = list(range(len(q['options'])))
                    random.shuffle(order)
                    room['option_maps'][token] = order
                payload['options'] = [q['options'][i] for i in order]
                if q.get('option_images'):
                    payload['option_images'] = [q['option_images'][i] for i in order]
            remaining = max(0, int(room['question_deadline'] - time.time())) if room['question_deadline'] else q['time_limit']
            payload['time_limit'] = remaining
            emit('question_started', payload)
            if token in room['current_answers']:
                emit('already_answered', {})
        return

    # New join flow
    name = (data.get('name') or '').strip()
    if not name:
        emit('join_error', {'message': 'Please enter your name'})
        return
    if any(s['name'].lower() == name.lower() for s in room['students'].values()):
        emit('join_error', {'message': 'That name is already taken in this room'})
        return

    new_token = uuid.uuid4().hex
    room['students'][new_token] = {'name': name, 'score': 0, 'streak': 0, 'sid': sid}
    room['sid_to_token'][sid] = new_token
    join_room(code)
    emit('join_ok', {'name': name, 'token': new_token, 'score': 0, 'reconnected': False})
    if room['teacher_sid']:
        socketio.emit('roster_update', build_roster(room), room=room['teacher_sid'])


@socketio.on('start_question')
def start_question(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    if room['quiz_ended']:
        emit('room_error', {'message': 'This quiz has already ended.'})
        return
    if room['question_open']:
        emit('room_error', {'message': 'A question is already in progress. End it before starting another.'})
        return

    qid = data.get('id')
    if qid is not None:
        idx = next((i for i, q in enumerate(room['questions']) if q['id'] == qid), None)
    else:
        try:
            idx = int(data.get('index', -1))
        except (TypeError, ValueError):
            idx = None
    if idx is None or idx < 0 or idx >= len(room['questions']):
        return

    room['current_index'] = idx
    room['current_answers'] = {}
    room['option_maps'] = {}
    room['question_open'] = True
    q = room['questions'][idx]
    room['question_start'] = time.time()
    room['question_deadline'] = room['question_start'] + q['time_limit']
    total_q = len(room['questions'])

    for token, student in room['students'].items():
        sid = student.get('sid')
        if not sid:
            continue
        payload = build_question_payload(q, idx, total_q)
        if q['type'] != 'text':
            order = list(range(len(q['options'])))
            random.shuffle(order)
            room['option_maps'][token] = order
            payload['options'] = [q['options'][i] for i in order]
            if q.get('option_images'):
                payload['option_images'] = [q['option_images'][i] for i in order]
        socketio.emit('question_started', payload, room=sid)

    if room['teacher_sid']:
        socketio.emit('question_started', build_question_payload(q, idx, total_q), room=room['teacher_sid'])

    def timer_job(code_snapshot, idx_snapshot, deadline_snapshot):
        remaining = deadline_snapshot - time.time()
        if remaining > 0:
            time.sleep(remaining)
        r = rooms.get(code_snapshot)
        if not r:
            return
        with r['lock']:
            if r['question_open'] and r['current_index'] == idx_snapshot:
                end_question(code_snapshot)

    threading.Thread(target=timer_job, args=(code, idx, room['question_deadline']), daemon=True).start()


@socketio.on('submit_answer')
def submit_answer(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room:
        return
    sid = request.sid

    # Acquired the same lock end_question() uses, so a student's answer can
    # never be inserted into current_answers while end_question() is mid-way
    # through iterating it (which previously could raise "dictionary changed
    # size during iteration" when several students submitted right as the
    # timer expired).
    with room['lock']:
        token = room['sid_to_token'].get(sid)
        if not token or not room['question_open'] or token in room['current_answers']:
            return

        q = room['questions'][room['current_index']]
        ans = {'time': time.time()}
        order = room['option_maps'].get(token, [])

        if q['type'] in ('single', 'true_false', 'image_choice'):
            try:
                shuffled_idx = int(data['option'])
            except (KeyError, TypeError, ValueError):
                return
            if not (0 <= shuffled_idx < len(order)):
                return
            ans['option'] = order[shuffled_idx]
        elif q['type'] == 'multi':
            shuffled_list = data.get('options', [])
            if not isinstance(shuffled_list, list):
                shuffled_list = []
            ans['options'] = [order[i] for i in shuffled_list if isinstance(i, int) and 0 <= i < len(order)]
        elif q['type'] == 'text':
            raw_text = data.get('text')
            ans['text'] = raw_text.strip() if isinstance(raw_text, str) else ''

        room['current_answers'][token] = ans
        count = len(room['current_answers'])

    socketio.emit('answer_count', {'count': count, 'total': online_count(room)}, room=code)


@socketio.on('end_question_now')
def end_question_now(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    with room['lock']:
        end_question(code)


def end_question(code):
    room = rooms.get(code)
    if not room or not room['question_open'] or room['current_index'] < 0:
        return
    room['question_open'] = False
    q = room['questions'][room['current_index']]
    answers = room['current_answers']
    total = len(answers)

    for token, student in room['students'].items():
        ans = answers.get(token)
        if ans and check_answer(q, ans):
            elapsed = ans['time'] - room['question_start']
            frac = max(0.0, min(1.0, elapsed / q['time_limit'])) if q['time_limit'] else 0.0
            speed_mult = 1 - 0.5 * frac
            base_award = round(q['points'] * speed_mult)
            student['streak'] = student.get('streak', 0) + 1
            streak_bonus = min(student['streak'] - 1, 5) * 50
            awarded = base_award + streak_bonus
            student['score'] += awarded
            ans['awarded'] = awarded
            ans['correct'] = True
            ans['streak'] = student['streak']
        else:
            student['streak'] = 0
            if ans:
                ans['awarded'] = 0
                ans['correct'] = False
                ans['streak'] = 0

    breakdown = build_breakdown(q, answers)
    avg_time = round(sum(a['time'] - room['question_start'] for a in answers.values()) / total, 2) if total else 0
    correct_count = sum(1 for a in answers.values() if a.get('correct'))
    accuracy = round(correct_count / total * 100, 1) if total else 0
    room['answer_log'].append({
        'question_id': q['id'], 'text': q['text'], 'accuracy': accuracy,
        'total_answers': total, 'avg_time': avg_time,
    })

    leaderboard = build_leaderboard(room)

    for token, student in room['students'].items():
        sid = student.get('sid')
        if not sid:
            continue
        ans = answers.get(token)
        socketio.emit('your_result', {
            'answered': ans is not None,
            'correct': bool(ans and ans.get('correct')),
            'awarded': ans.get('awarded', 0) if ans else 0,
            'streak': student.get('streak', 0),
            'score': student['score'],
        }, room=sid)

    socketio.emit('question_ended', {
        'index': room['current_index'], 'q_id': q['id'], 'type': q['type'],
        'correct': q.get('correct'), 'correct_text': q.get('correct_text'),
        'options': q.get('options'), 'option_images': q.get('option_images'),
        'breakdown': breakdown,
        'total_answers': total, 'leaderboard': leaderboard,
    }, room=code)


@socketio.on('end_quiz')
def end_quiz_handler(data):
    data = data or {}
    code = data.get('room')
    room = rooms.get(code)
    if not room or request.sid != room['teacher_sid']:
        return
    if room['quiz_ended']:
        return
    with room['lock']:
        if room['question_open']:
            end_question(code)
        room['quiz_ended'] = True

    leaderboard = build_leaderboard(room)
    conn = get_db()
    conn.execute(
        'INSERT INTO session_results(room_code, ended_at, leaderboard_json, questions_json, answers_json) '
        'VALUES (?,?,?,?,?)',
        (code, datetime.now(timezone.utc).isoformat(), json.dumps(leaderboard),
         json.dumps(room['questions']), json.dumps(room['answer_log'])),
    )
    conn.commit()
    conn.close()
    socketio.emit('quiz_ended', {'leaderboard': leaderboard}, room=code)


@socketio.on('disconnect')
def on_disconnect():
    sid = request.sid
    for code, room in rooms.items():
        if room['teacher_sid'] == sid:
            room['teacher_sid'] = None
        token = room['sid_to_token'].pop(sid, None)
        if token and token in room['students']:
            # Only clear the student's sid if it still matches this sid. If the
            # student already reconnected with a new sid before this disconnect
            # event was processed, we must not clobber the newer connection.
            if room['students'][token].get('sid') == sid:
                room['students'][token]['sid'] = None
                if room['teacher_sid']:
                    socketio.emit('roster_update', build_roster(room), room=room['teacher_sid'])


if __name__ == '__main__':
    print(f"Server running. Students should connect to http://{LAN_IP}:{PORT}")
    print(f"Teacher: open http://{LAN_IP}:{PORT}/teacher (or http://localhost:{PORT}/teacher on this machine)")
    print(f"Default teacher password: {TEACHER_PASSWORD} (override with QUIZ_TEACHER_PASSWORD env var)")
    if TEACHER_PASSWORD == 'admin123':
        print("WARNING: using the default teacher password. Anyone on the network can log in as teacher. Set QUIZ_TEACHER_PASSWORD to change it.")
    if app.config['SECRET_KEY'] == 'classroom-quiz-secret':
        print("WARNING: using the default SECRET_KEY. Set QUIZ_SECRET_KEY to a random value for anything beyond a local classroom LAN.")
    socketio.run(app, host='0.0.0.0', port=PORT, debug=DEBUG_MODE, allow_unsafe_werkzeug=DEBUG_MODE)
