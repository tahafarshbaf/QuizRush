# QuizRush

**[فارسی](README.fa.md) | English**

A real-time interactive classroom quiz platform for teachers and students over a local network — built with Flask and Flask-SocketIO.

## Features

- Teacher creates/hosts a quiz session and controls question flow
- Students join a room over LAN using a room code (no internet required)
- Per-question countdown timer; answer results (option percentages) stay hidden until reveal
- Configurable points per question, with scoring based on speed/streak
- Live leaderboard with total score per student
- Quiz templates and past session results saved locally (SQLite)
- QR code generation for quick student join
- CSV export of session results

## Requirements

- Python 3.9+
- Dependencies listed in `requirements.txt`

## Installation

```bash
git clone https://github.com/tahafarshbaf/QuizRush.git
cd QuizRush
pip install -r requirements.txt
```

## Usage

```bash
python app.py
```

By default the server runs on `http://0.0.0.0:5000`. The teacher opens this address in a browser on the host machine; students on the same network connect to the host's LAN IP (e.g. `http://192.168.x.x:5000`).

### Environment variables (optional)

| Variable | Default | Description |
|---|---|---|
| `QUIZ_SECRET_KEY` | `classroom-quiz-secret` | Flask session secret key |
| `QUIZ_TEACHER_PASSWORD` | `admin123` | Password required to host a quiz |
| `QUIZ_DEBUG` | `0` | Set to `1` to enable Flask debug mode |

## Project Structure

```
QuizRush/
├── app.py                 # Flask + SocketIO backend
├── templates/
│   ├── index.html          # Landing page
│   ├── teacher.html        # Teacher dashboard
│   └── student.html       # Student join/answer view
├── requirements.txt
└── quiz.db                 # SQLite database (created at runtime)
```

## License

Not yet specified.
