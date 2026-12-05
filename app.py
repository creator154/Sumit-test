
import os
import re
import json
import secrets
from io import BytesIO
from urllib.parse import urlparse

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, abort
)
from flask_sqlalchemy import SQLAlchemy
import requests
from bs4 import BeautifulSoup
from openpyxl import load_workbook


app = Flask(__name__)

secret_key = os.environ.get("SECRET_KEY")
if not secret_key:
    raise RuntimeError("Heroku Config Vars mein SECRET_KEY set karein.")

app.secret_key = secret_key

uri = os.environ.get("DATABASE_URL", "sqlite:///portal.db")

if uri.startswith("postgres://"):
    uri = uri.replace("postgres://", "postgresql+psycopg://", 1)
elif uri.startswith("postgresql://"):
    uri = uri.replace("postgresql://", "postgresql+psycopg://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = uri
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

ALLOWED = {
    x.strip().lower()
    for x in os.environ.get(
        "SOURCE_ALLOWED_HOSTS",
        "quizard-beta-v1-o-a0a22711dc92.herokuapp.com"
    ).split(",")
    if x.strip()
}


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
        return json.loads(self.options_json or "[]")


class Attempt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    test_id = db.Column(db.Integer, db.ForeignKey("test.id"))
    student_name = db.Column(db.String(100))
    answers_json = db.Column(db.Text, default="{}")
    score = db.Column(db.Integer, default=0)
    correct = db.Column(db.Integer, default=0)
    incorrect = db.Column(db.Integer, default=0)
    skipped = db.Column(db.Integer, default=0)

    test = db.relationship("Test")


def is_admin():
    return bool(session.get("admin"))


def normalize_answer(answer, options):
    if answer is None:
        return None

    if isinstance(answer, int):
        if 0 <= answer < len(options):
            return answer
        if 1 <= answer <= len(options):
            return answer - 1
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

        # Public JavaScript variable assignments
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

    # Public JSON data attributes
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
                    for k in (
                        "options",
                        "choices",
                        "answers"
                    )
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
        raise ValueError(
            "Only approved HTTPS source host is allowed."
        )

    response = requests.get(
        url,
        timeout=25,
        headers={
            "User-Agent": "Mozilla/5.0 SumitTestPortal/1.0",
            "Accept": "text/html,application/json"
        }
    )

    response.raise_for_status()

    questions = parse_public_json(response.text)

    if not questions:
        raise ValueError(
            "Page ke public HTML mein questions ka structured data "
            "nahi mila. Authorized JSON/export required."
        )

    return questions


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
                index = columns[key]
                return str(row[index] or "").strip()

            question = value("question")
            options = [value("option_" + x) for x in "abcd"]
            answer = value("answer").upper()

            if not question:
                continue

            if any(not x for x in options):
                raise ValueError("Excel options missing: " + question[:50])

            if answer not in ("A", "B", "C", "D", "1", "2", "3", "4"):
                raise ValueError("Invalid answer: " + question[:50])

            index = (
                ord(answer) - 65
                if answer in ("A", "B", "C", "D")
                else int(answer) - 1
            )

            section = (
                value("section")
                if "section" in columns
                else "General"
            )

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
            f'Answer keys found: {answer_count}. '
            f'Missing answers can be added later.'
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
        questions = (
            data if isinstance(data, list)
            else data["questions"]
        )

        if not questions:
            raise ValueError("JSON mein questions nahi mile.")

        test = Test(
            title=request.form.get("title", "").strip() or "JSON Test"
        )

        db.session.add(test)
        db.session.flush()

        for number, question in enumerate(questions, 1):
            options = question["options"]

            if not isinstance(options, list) or len(options) < 2:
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
                    options_json=json.dumps(
                        options,
                        ensure_ascii=False
                    ),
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
            student_name=name
        )

        db.session.add(attempt)
        db.session.commit()

        session["attempt_id"] = attempt.id

        return redirect(url_for("paper", aid=attempt.id))

    return render_template("start.html", test=test)


@app.route("/attempt/<int:aid>", methods=["GET", "POST"])
def paper(aid):
    attempt = Attempt.query.get_or_404(aid)

    if session.get("attempt_id") != aid and not is_admin():
        abort(403)

    questions = (
        Question.query
        .filter_by(test_id=attempt.test_id)
        .order_by(Question.number)
        .all()
    )

    if request.method == "POST":
        answers = {}

        for question in questions:
            value = request.form.get("q" + str(question.id))

            if (
                value is not None
                and value.isdigit()
                and 0 <= int(value) < len(question.options)
            ):
                answers[str(question.id)] = int(value)

        attempt.answers_json = json.dumps(answers)
        attempt.correct = 0
        attempt.incorrect = 0
        attempt.skipped = 0

        for question in questions:
            value = answers.get(str(question.id))

            if value is None:
                attempt.skipped += 1
            elif question.correct_index is None:
                continue
            elif value == question.correct_index:
                attempt.correct += 1
            else:
                attempt.incorrect += 1

        if all(q.correct_index is not None for q in questions):
            attempt.score = attempt.correct * 4 - attempt.incorrect

        db.session.commit()

        return redirect(url_for("result", aid=aid))

    return render_template(
        "paper.html",
        a=attempt,
        qs=questions
    )


@app.route("/result/<int:aid>")
def result(aid):
    attempt = Attempt.query.get_or_404(aid)

    if session.get("attempt_id") != aid and not is_admin():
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
