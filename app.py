
import os
import re
import json
import secrets
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import urlparse

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, abort, jsonify
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text
import requests
from bs4 import BeautifulSoup
from openpyxl import load_workbook


app = Flask(__name__)

secret_key = os.environ.get("SECRET_KEY")
if not secret_key:
    raise RuntimeError("SECRET_KEY Heroku Config Vars mein set karein.")

app.secret_key = secret_key

uri = os.environ.get("DATABASE_URL", "sqlite:///portal.db")

if uri.startswith("postgres://"):
    uri = uri.replace("postgres://", "postgresql+psycopg://", 1)
elif uri.startswith("postgresql://"):
    uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = uri
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True
}

db = SQLAlchemy(app)

ALLOWED = {
    x.strip().lower()
    for x in os.environ.get(
        "SOURCE_ALLOWED_HOSTS",
        "quizard-beta-v1-o-a0a22711dc92.herokuapp.com"
    ).split(",")
    if x.strip()
}

EXAM_SECONDS = 3 * 60 * 60


class Test(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    source_url = db.Column(db.Text)
    published = db.Column(db.Boolean, default=True)

    questions = db.relationship(
        "Question",
        cascade="all,delete-orphan",
        backref="test"
    )


class Question(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    test_id = db.Column(
        db.Integer,
        db.ForeignKey("test.id"),
        nullable=False
    )
    number = db.Column(db.Integer)
    text = db.Column(db.Text)
    options_json = db.Column(db.Text)
    correct_index = db.Column(db.Integer)
    section = db.Column(db.String(40), default="General")

    @property
    def options(self):
        try:
            return json.loads(self.options_json or "[]")
        except Exception:
            return []


class Attempt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    test_id = db.Column(db.Integer, db.ForeignKey("test.id"))
    student_name = db.Column(db.String(100))
    answers_json = db.Column(db.Text, default="{}")
    score = db.Column(db.Integer, default=0)
    correct = db.Column(db.Integer, default=0)
    incorrect = db.Column(db.Integer, default=0)
    skipped = db.Column(db.Integer, default=0)

    started_at = db.Column(db.String(40))
    marked_json = db.Column(db.Text, default="[]")
    submitted = db.Column(db.Boolean, default=False)

    test = db.relationship("Test")


def is_admin():
    return bool(session.get("admin"))


def can_access_attempt(aid):
    return session.get("attempt_id") == aid or is_admin()


def normalize_answer(answer, options):
    if answer is None:
        return None

    if isinstance(answer, int):
        if 0 <= answer < len(options):
            return answer
        return None

    answer = str(answer).strip()

    if len(answer) == 1 and answer.upper() in "ABCD":
        idx = ord(answer.upper()) - 65
        return idx if idx < len(options) else None

    if answer in options:
        return options.index(answer)

    return None


def extract_options(raw):
    if not isinstance(raw, list):
        return []

    values = []

    for option in raw:
        if isinstance(option, dict):
            value = next(
                (
                    option.get(k)
                    for k in ("text", "value", "content", "option")
                    if option.get(k) is not None
                ),
                None
            )
        else:
            value = option

        if value is None:
            return []

        values.append(str(value).strip())

    return values


def parse_public_json(html):
    soup = BeautifulSoup(html, "html.parser")
    roots = []

    def add_json(raw):
        if not raw:
            return

        try:
            roots.append(json.loads(raw))
        except Exception:
            pass

    for script in soup.find_all("script"):
        raw = (script.string or script.get_text() or "").strip()
        script_type = (script.get("type") or "").lower()
        script_id = (script.get("id") or "").lower()

        if raw.startswith("{") or raw.startswith("["):
            add_json(raw)

        if script_id == "__next_data__":
            add_json(raw)

        if "json" in script_type:
            add_json(raw)

        for match in re.finditer(r'=\s*([\{\[])', raw):
            start = match.start(1)
            opening = raw[start]
            closing = "}" if opening == "{" else "]"

            depth = 0
            in_string = False
            escaped = False

            for pos in range(start, len(raw)):
                ch = raw[pos]

                if in_string:
                    if escaped:
                        escaped = False
                    elif ch == "\\":
                        escaped = True
                    elif ch == '"':
                        in_string = False
                    continue

                if ch == '"':
                    in_string = True
                elif ch == opening:
                    depth += 1
                elif ch == closing:
                    depth -= 1

                    if depth == 0:
                        add_json(raw[start:pos + 1])
                        break

    for tag in soup.find_all(True):
        for key in (
            "data-props",
            "data-state",
            "data-page",
            "data-questions"
        ):
            if tag.has_attr(key):
                add_json(tag.get(key))

    found = []
    seen = set()

    def walk(obj, depth=0):
        if depth > 20:
            return

        if isinstance(obj, dict):
            question = next(
                (
                    obj.get(k)
                    for k in (
                        "question",
                        "question_text",
                        "questionText",
                        "questionHtml",
                        "question_title"
                    )
                    if isinstance(obj.get(k), str)
                    and obj.get(k).strip()
                ),
                None
            )

            raw_options = next(
                (
                    obj.get(k)
                    for k in ("options", "choices")
                    if isinstance(obj.get(k), list)
                ),
                None
            )

            if question and raw_options:
                options = extract_options(raw_options)

                if len(options) >= 2:
                    signature = question.strip()

                    if signature not in seen:
                        seen.add(signature)

                        answer = next(
                            (
                                obj.get(k)
                                for k in (
                                    "correct_index",
                                    "correct_answer",
                                    "correctAnswer",
                                    "answer",
                                    "correct_option"
                                )
                                if obj.get(k) is not None
                            ),
                            None
                        )

                        section = obj.get(
                            "subject",
                            obj.get(
                                "section",
                                obj.get("subjectName", "General")
                            )
                        )

                        found.append({
                            "q": question.strip(),
                            "opts": options,
                            "idx": normalize_answer(answer, options),
                            "section": str(section)[:40]
                        })

            for value in obj.values():
                walk(value, depth + 1)

        elif isinstance(obj, list):
            for value in obj:
                walk(value, depth + 1)

    for root in roots:
        walk(root)

    return found


def import_url(url):
    parsed = urlparse(url)

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.hostname.lower() not in ALLOWED
    ):
        raise ValueError("Only approved HTTPS source host is allowed.")

    response = requests.get(
        url,
        timeout=25,
        allow_redirects=False,
        headers={
            "User-Agent": "Mozilla/5.0 SumitTestPortal/1.0",
            "Accept": "text/html,application/json"
        }
    )

    if response.status_code in (301, 302, 303, 307, 308):
        raise ValueError("Source redirect allowed nahi hai.")

    response.raise_for_status()

    if len(response.content) > 10 * 1024 * 1024:
        raise ValueError("Source page 10 MB se badi hai.")

    questions = parse_public_json(response.text)

    if not questions:
        raise ValueError(
            "Public HTML mein structured questions nahi mile. "
            "Authorized JSON/export required."
        )

    return questions


def attempt_remaining(attempt):
    if not attempt.started_at:
        attempt.started_at = datetime.now(timezone.utc).isoformat()
        db.session.commit()

    started = datetime.fromisoformat(attempt.started_at)
    elapsed = (
        datetime.now(timezone.utc) - started
    ).total_seconds()

    return max(0, EXAM_SECONDS - int(elapsed))


def save_answer_data(attempt, data):
    answers = data.get("answers", {})
    marked = data.get("marked", [])

    if not isinstance(answers, dict):
        raise ValueError("Invalid answers")

    if not isinstance(marked, list):
        raise ValueError("Invalid review data")

    questions = Question.query.filter_by(
        test_id=attempt.test_id
    ).all()

    valid_ids = {str(q.id): q for q in questions}
    clean_answers = {}

    for qid, value in answers.items():
        question = valid_ids.get(str(qid))

        if (
            question
            and isinstance(value, int)
            and not isinstance(value, bool)
            and 0 <= value < len(question.options)
        ):
            clean_answers[str(qid)] = value

    clean_marked = [
        str(qid) for qid in marked
        if str(qid) in valid_ids
    ]

    attempt.answers_json = json.dumps(clean_answers)
    attempt.marked_json = json.dumps(clean_marked)


def calculate_result(attempt):
    questions = Question.query.filter_by(
        test_id=attempt.test_id
    ).all()

    answers = json.loads(attempt.answers_json or "{}")

    correct = 0
    incorrect = 0
    skipped = 0
    ungraded = 0

    for q in questions:
        value = answers.get(str(q.id))

        if value is None:
            skipped += 1
        elif q.correct_index is None:
            ungraded += 1
        elif value == q.correct_index:
            correct += 1
        else:
            incorrect += 1

    attempt.correct = correct
    attempt.incorrect = incorrect
    attempt.skipped = skipped
    attempt.score = correct * 4 - incorrect

    return ungraded


@app.route("/")
def home():
    return render_template(
        "home.html",
        tests=Test.query.filter_by(published=True).all()
    )


@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        password = request.form.get("password", "")
        expected = os.environ.get("ADMIN_PASSWORD", "")

        if expected and secrets.compare_digest(password, expected):
            session["admin"] = True
            return redirect(url_for("admin"))

        flash("Wrong admin password")

    if not is_admin():
        return render_template("login.html")

    return render_template(
        "admin.html",
        tests=Test.query.all()
    )


@app.post("/admin/create")
def create_test():
    if not is_admin():
        abort(403)

    title = request.form.get("title", "").strip()

    if not title:
        flash("Test title required")
        return redirect(url_for("admin"))

    test = Test(title=title, source_url="Manual entry")
    db.session.add(test)
    db.session.commit()

    flash("Test created.")
    return redirect(url_for("admin"))


@app.post("/admin/test/<int:tid>/question")
def add_question(tid):
    if not is_admin():
        abort(403)

    Test.query.get_or_404(tid)

    try:
        question = request.form.get("question", "").strip()

        options = [
            request.form.get("option_" + x, "").strip()
            for x in "abcd"
        ]

        answer = request.form.get("answer", "").strip().upper()

        if not question or any(not x for x in options):
            raise ValueError("Question aur chaaro options zaroori hain.")

        if answer not in ("A", "B", "C", "D"):
            raise ValueError("Correct answer A/B/C/D select karein.")

        number = (
            db.session.query(db.func.max(Question.number))
            .filter_by(test_id=tid)
            .scalar() or 0
        ) + 1

        db.session.add(
            Question(
                test_id=tid,
                number=number,
                text=question,
                options_json=json.dumps(options, ensure_ascii=False),
                correct_index=ord(answer) - 65,
                section=request.form.get("section", "General").strip()
                or "General"
            )
        )

        db.session.commit()
        flash("Question add ho gaya.")

    except Exception as error:
        db.session.rollback()
        flash(str(error))

    return redirect(url_for("admin"))


@app.post("/admin/test/<int:tid>/excel")
def import_excel(tid):
    if not is_admin():
        abort(403)

    Test.query.get_or_404(tid)

    try:
        file = request.files.get("file")

        if not file or not file.filename.lower().endswith(".xlsx"):
            raise ValueError(".xlsx Excel file upload karein.")

        workbook = load_workbook(
            BytesIO(file.read()),
            read_only=True,
            data_only=True
        )

        worksheet = workbook.active
        rows = worksheet.iter_rows(values_only=True)
        headers = next(rows, None)

        if not headers:
            raise ValueError("Excel file empty hai.")

        headers = [
            str(x or "").strip().lower().replace(" ", "_")
            for x in headers
        ]

        aliases = {
            "question": "question",
            "question_text": "question",
            "option_a": "option_a",
            "a": "option_a",
            "option_b": "option_b",
            "b": "option_b",
            "option_c": "option_c",
            "c": "option_c",
            "option_d": "option_d",
            "d": "option_d",
            "answer": "answer",
            "correct_answer": "answer",
            "section": "section",
            "subject": "section"
        }

        columns = {
            aliases[h]: i
            for i, h in enumerate(headers)
            if h in aliases
        }

        required = [
            "question", "option_a", "option_b",
            "option_c", "option_d", "answer"
        ]

        if any(k not in columns for k in required):
            raise ValueError(
                "Headers: question, option_a, option_b, "
                "option_c, option_d, answer"
            )

        number = (
            db.session.query(db.func.max(Question.number))
            .filter_by(test_id=tid)
            .scalar() or 0
        )

        count = 0

        for row in rows:
            def value(key):
                return str(row[columns[key]] or "").strip()

            question = value("question")
            options = [value("option_" + x) for x in "abcd"]
            answer = value("answer").upper()

            if not question:
                continue

            if any(not x for x in options):
                raise ValueError("Excel options missing.")

            if answer not in ("A", "B", "C", "D", "1", "2", "3", "4"):
                raise ValueError("Invalid answer.")

            index = (
                ord(answer) - 65
                if answer in ("A", "B", "C", "D")
                else int(answer) - 1
            )

            section = value("section") if "section" in columns else "General"

            number += 1

            db.session.add(
                Question(
                    test_id=tid,
                    number=number,
                    text=question,
                    options_json=json.dumps(options, ensure_ascii=False),
                    correct_index=index,
                    section=section or "General"
                )
            )

            count += 1

        if not count:
            raise ValueError("Excel mein questions nahi mile.")

        db.session.commit()
        flash(f"{count} questions Excel se import ho gaye.")

    except Exception as error:
        db.session.rollback()
        flash("Excel import failed: " + str(error))

    return redirect(url_for("admin"))


@app.post("/admin/import")
def import_test():
    if not is_admin():
        abort(403)

    try:
        title = (
            request.form.get("title", "Imported Test").strip()
            or "Imported Test"
        )

        url = request.form.get("url", "").strip()
        questions = import_url(url)

        test = Test(
            title=title,
            source_url=url,
            published=True
        )

        db.session.add(test)
        db.session.flush()

        for number, question in enumerate(questions, 1):
            db.session.add(
                Question(
                    test_id=test.id,
                    number=number,
                    text=question["q"],
                    options_json=json.dumps(
                        question["opts"],
                        ensure_ascii=False
                    ),
                    correct_index=question["idx"],
                    section=question["section"]
                )
            )

        db.session.commit()

        answer_count = sum(
            q["idx"] is not None for q in questions
        )

        flash(
            f'{len(questions)} questions imported. '
            f'Answer keys found: {answer_count}.'
        )

    except Exception as error:
        db.session.rollback()
        flash("Import failed: " + str(error))

    return redirect(url_for("admin"))


@app.post("/admin/json")
def import_json():
    if not is_admin():
        abort(403)

    try:
        data = json.loads(request.form["data"])
        questions = data if isinstance(data, list) else data["questions"]

        if not questions:
            raise ValueError("JSON mein questions nahi mile.")

        test = Test(
            title=request.form.get("title", "").strip() or "JSON Test"
        )

        db.session.add(test)
        db.session.flush()

        for number, question in enumerate(questions, 1):
            options = extract_options(question.get("options"))

            if len(options) < 2:
                raise ValueError("Invalid options in question " + str(number))

            answer = normalize_answer(
                question.get(
                    "correct_index",
                    question.get("answer")
                ),
                options
            )

            db.session.add(
                Question(
                    test_id=test.id,
                    number=number,
                    text=question["question"],
                    options_json=json.dumps(options, ensure_ascii=False),
                    correct_index=answer,
                    section=question.get("section", "General")
                )
            )

        db.session.commit()
        flash(f"{len(questions)} questions JSON se import ho gaye.")

    except Exception as error:
        db.session.rollback()
        flash("JSON import failed: " + str(error))

    return redirect(url_for("admin"))


@app.post("/admin/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


@app.route("/test/<int:tid>", methods=["GET", "POST"])
def start(tid):
    test = Test.query.get_or_404(tid)

    if request.method == "POST":
        name = request.form.get("name", "").strip()

        if not name:
            flash("Name required")
            return redirect(url_for("start", tid=tid))

        attempt = Attempt(
            test_id=tid,
            student_name=name,
            answers_json="{}",
            marked_json="[]",
            started_at=datetime.now(timezone.utc).isoformat()
        )

        db.session.add(attempt)
        db.session.commit()

        session["attempt_id"] = attempt.id

        return redirect(url_for("paper", aid=attempt.id))

    return render_template("start.html", test=test)


@app.route("/attempt/<int:aid>", methods=["GET"])
def paper(aid):
    attempt = Attempt.query.get_or_404(aid)

    if not can_access_attempt(aid):
        abort(403)

    if attempt.submitted:
        return redirect(url_for("result", aid=aid))

    remaining = attempt_remaining(attempt)

    if remaining <= 0:
        return redirect(url_for("submit_attempt", aid=aid))

    questions = (
        Question.query
        .filter_by(test_id=attempt.test_id)
        .order_by(Question.number)
        .all()
    )

    return render_template(
        "paper.html",
        a=attempt,
        qs=questions,
        saved_answers=json.loads(attempt.answers_json or "{}"),
        marked=json.loads(attempt.marked_json or "[]"),
        remaining=remaining
    )


@app.post("/attempt/<int:aid>/save")
def save_attempt(aid):
    attempt = Attempt.query.get_or_404(aid)

    if not can_access_attempt(aid):
        abort(403)

    if attempt.submitted or attempt_remaining(attempt) <= 0:
        return jsonify({"ok": False, "expired": True}), 400

    data = request.get_json(silent=True) or {}

    try:
        save_answer_data(attempt, data)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"ok": False}), 400

    return jsonify({
        "ok": True,
        "remaining": attempt_remaining(attempt)
    })


@app.post("/attempt/<int:aid>/submit")
def submit_attempt(aid):
    attempt = Attempt.query.get_or_404(aid)

    if not can_access_attempt(aid):
        abort(403)

    if attempt.submitted:
        return redirect(url_for("result", aid=aid))

    data = request.get_json(silent=True) or {}

    try:
        if data:
            save_answer_data(attempt, data)

        calculate_result(attempt)
        attempt.submitted = True
        db.session.commit()

    except Exception:
        db.session.rollback()
        return jsonify({"ok": False}), 400

    return redirect(url_for("result", aid=aid))


@app.route("/result/<int:aid>")
def result(aid):
    attempt = Attempt.query.get_or_404(aid)

    if not can_access_attempt(aid):
        abort(403)

    questions = (
        Question.query
        .filter_by(test_id=attempt.test_id)
        .order_by(Question.number)
        .all()
    )

    answers = json.loads(attempt.answers_json or "{}")

    return render_template(
        "result.html",
        a=attempt,
        qs=questions,
        ans=answers,
        complete=all(
            q.correct_index is not None for q in questions
        )
    )


@app.route("/health")
def health():
    return {"status": "ok"}


with app.app_context():
    db.create_all()

    inspector = inspect(db.engine)
    columns = {
        c["name"]
        for c in inspector.get_columns("attempt")
    }

    migrations = {
        "started_at": "VARCHAR(40)",
        "marked_json": "TEXT DEFAULT '[]'",
        "submitted": "BOOLEAN DEFAULT FALSE"
    }

    for name, definition in migrations.items():
        if name not in columns:
            db.session.execute(
                text(
                    f"ALTER TABLE attempt ADD COLUMN {name} {definition}"
                )
            )

    db.session.commit()
