import calendar
from collections import defaultdict
from datetime import date, timedelta
import hmac
import re
import secrets
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import LoginManager, current_user, login_user, logout_user
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from .config import MODULES, Settings
from .db import connection, distinct_values, initialize, query_lessons, sync_status, utc_now
from .excel import video_report
from .rate_limit import init_login_limiter, login_limiter_healthy, normalize_login, valid_login
from .users import User, initialize_users, register_user_routes


def normalize_telegram_username(value):
    username = str(value or "").strip().removeprefix("@")
    if username and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise ValueError("Укажите Telegram username: от 5 до 32 латинских букв, цифр или _.")
    return username


def create_app(settings=None, *, config=None):
    settings = settings or Settings.from_env()
    settings.validate_web()
    initialize(settings.db_path)
    initialize_users(settings.db_path, settings.password)
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.secret_key,
        SESSION_COOKIE_NAME="smj_session",
        SESSION_COOKIE_SECURE=settings.production,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=settings.session_days),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=8192,
        SETTINGS=settings,
    )
    if settings.production:
        # Exactly one trusted proxy: system Caddy; the upstream must remain loopback-only.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    if config:
        app.config.update(config)
    login_manager = LoginManager(app)
    dummy_hash = generate_password_hash(secrets.token_urlsafe(32))

    @login_manager.user_loader
    def load_user(session_id):
        with connection(settings.db_path) as db:
            row = db.execute("SELECT id,login,role,session_id FROM users WHERE session_id=?",
                             (session_id,)).fetchone()
        return User(row) if row is not None else None

    @app.template_filter("lesson_word")
    def lesson_word(number):
        if 11 <= number % 100 <= 14:
            return "занятий"
        return "занятие" if number % 10 == 1 else "занятия" if number % 10 in {2, 3, 4} else "занятий"

    @app.template_filter("teacher_rating")
    def teacher_rating(value):
        """Average rating with one decimal place; NA when there is nothing to average."""
        return "NA" if value is None else f"{float(value):.1f}"

    @app.template_filter("week_band")
    def week_band(value):
        lesson_day = date.fromisoformat(value)
        week_start = lesson_day - timedelta(days=lesson_day.weekday())
        anchor = date(1970, 1, 5)  # Monday; keeps adjacent weeks opposite across year boundaries.
        return "a" if ((week_start - anchor).days // 7) % 2 == 0 else "b"

    def is_admin():
        return current_user.is_authenticated and current_user.role == "admin"

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    admin_pages = {"coordinator_new", "coordinator_edit", "video_new", "video_edit", "video_delete"}

    @app.before_request
    def protect():
        writes = request.method not in {"GET", "HEAD", "OPTIONS"}
        endpoint = request.endpoint
        if endpoint not in {"login", "static", "health"}:
            if not current_user.is_authenticated:
                if request.path.startswith("/api/"):
                    return jsonify(error="Authentication required"), 401
                return redirect(url_for("login"))
            settings_page = request.path == "/settings" or request.path.startswith("/settings/")
            if (settings_page or endpoint in admin_pages or (writes and endpoint != "logout")) and not is_admin():
                abort(403)
        if writes:
            supplied, expected = request.form.get("csrf_token", ""), session.get("csrf", "")
            if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
                abort(400, "Invalid form token. Reload the page and retry.")
        return None

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        if settings.production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.context_processor
    def context():
        authenticated = current_user.is_authenticated
        return {"csrf_token": csrf_token, "is_authenticated": authenticated, "is_admin": is_admin(),
                "modules": MODULES, "data_start": settings.start_date,
                "sync": sync_status(settings) if authenticated else None}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("weekly"))
        if request.method == "POST":
            login_name = normalize_login(request.form.get("login", ""))
            password = request.form.get("password", "")
            row = None
            if valid_login(login_name):
                with connection(settings.db_path) as db:
                    row = db.execute("SELECT * FROM users WHERE login=?", (login_name,)).fetchone()
            if check_password_hash(row["password_hash"] if row is not None else dummy_hash,
                                   password) and row is not None:
                session.clear()
                session.permanent = True
                login_user(User(row))
                csrf_token()
                return redirect(url_for("weekly"))
            return render_template("login.html", error="Неверный логин или пароль.",
                                   login_value=login_name[:32]), 401
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        logout_user()
        session.clear()
        return redirect(url_for("login"))

    @app.get("/healthz")
    def health():
        # Caddyfile blocks this route publicly. Direct loopback checks use no forwarded headers.
        if request.remote_addr not in {"127.0.0.1", "::1"} and not current_user.is_authenticated:
            abort(404)
        if not login_limiter_healthy(app):
            abort(503)
        with connection(settings.db_path) as db:
            db.execute("SELECT 1 FROM lessons LIMIT 1")
        return jsonify(status="ok")

    @app.get("/")
    def index():
        return redirect(url_for("weekly"))

    def filters(module=None):
        result = {field: request.args.get(field, "").strip() for field in
                  ("city", "teacher", "group_name", "start", "end")}
        result["module"] = module or request.args.get("module", "")
        if result["module"] and result["module"] not in MODULES:
            abort(400, "Unknown module")
        if any(len(v) > 200 for v in result.values()):
            abort(400, "Filter too long")
        try:
            for field in ("start", "end"):
                if result[field]:
                    result[field] = date.fromisoformat(result[field]).isoformat()
            if result["start"] and result["end"] and result["start"] > result["end"]:
                raise ValueError
        except ValueError:
            abort(400, "Invalid date range")
        result["start"] = max(result["start"] or settings.start_date.isoformat(),
                              settings.start_date.isoformat())
        return result

    def pagination():
        try:
            page, size = int(request.args.get("page", "1")), int(request.args.get("per_page", "25"))
        except ValueError:
            abort(400, "Invalid pagination")
        if not 1 <= page <= 1_000_000 or not 1 <= size <= 100:
            abort(400, "Invalid pagination")
        return page, size

    def report(title, module=None):
        selected = filters(module)
        page, per_page = pagination()
        with connection(settings.db_path) as db:
            lessons, total = query_lessons(db, selected, page, per_page)
            cities = distinct_values(db, "city")
            teachers = distinct_values(db, "teacher", selected["city"])
            groups = distinct_values(db, "group_name", selected["city"])
            teacher_choices = [dict(row) for row in db.execute(
                "SELECT DISTINCT city,teacher FROM lessons ORDER BY teacher,city")
            ] if request.endpoint == "cities" else []
            teacher_usernames = {(row["city"], row["teacher"]): row["telegram_username"]
                                for row in db.execute("SELECT city,teacher,telegram_username FROM tutor_contacts")
                                } if request.endpoint == "cities" else {}
        pages = max(1, (total + per_page - 1) // per_page)
        links = {"prev": url_for(request.endpoint, **{**request.args.to_dict(), "page": page - 1}),
                 "next": url_for(request.endpoint, **{**request.args.to_dict(), "page": page + 1})}
        page_numbers = sorted({1, pages, *range(max(1, page - 2), min(pages, page + 2) + 1)})
        links["pages"] = {
            number: url_for(request.endpoint, **{**request.args.to_dict(), "page": number})
            for number in page_numbers
        }
        return render_template("report.html", title=title, selected=selected, lessons=lessons,
                               total=total, page=page, pages=pages, per_page=per_page,
                               cities=cities, teachers=teachers, groups=groups, links=links,
                               locked_module=module, teacher_choices=teacher_choices,
                               teacher_usernames=teacher_usernames)

    @app.get("/lessons")
    def lessons():
        return report("Все занятия")

    @app.get("/tutors")
    def tutors():
        course_filter = request.args.get("module", "").strip()
        if course_filter and course_filter not in MODULES:
            abort(400, "Unknown course")
        sort_options = {
            "city": "Город (А–Я)",
            "teacher_asc": "Преподаватель (А–Я)",
            "teacher_desc": "Преподаватель (Я–А)",
            "rating_desc": "Оценка (от высокой к низкой)",
            "rating_asc": "Оценка (от низкой к высокой)",
        }
        sort = request.args.get("sort", "city")
        if sort not in sort_options:
            abort(400, "Unknown sort order")
        search = request.args.get("q", "").strip()[:200]
        with connection(settings.db_path) as db:
            teacher_map = {}
            telegram_names = {(row["city"], row["teacher"]): row["telegram_username"]
                              for row in db.execute("SELECT city,teacher,telegram_username FROM tutor_contacts")}
            for row in db.execute("SELECT DISTINCT city,teacher,module FROM lessons"):
                key = (row["city"], row["teacher"])
                teacher_map.setdefault(key, {"city": row["city"], "teacher": row["teacher"],
                                              "modules": set(), "video_count": 0,
                                              "telegram_username": telegram_names.get(key, "")})
                teacher_map[key]["modules"].add(row["module"])
            for row in db.execute("""
                SELECT city,teacher,module,COUNT(*) AS video_count FROM videos
                GROUP BY city,teacher,module
            """):
                key = (row["city"], row["teacher"])
                teacher = teacher_map.setdefault(key, {"city": row["city"], "teacher": row["teacher"],
                                                       "modules": set(), "video_count": 0,
                                                       "telegram_username": telegram_names.get(key, "")})
                teacher["modules"].add(row["module"])
                teacher["video_count"] += row["video_count"]
            # Teacher rating is always derived: AVG ignores unrated (NULL) videos.
            ratings = {(row["city"], row["teacher"]): row["rating"] for row in db.execute(
                "SELECT city,teacher,AVG(rating) AS rating FROM videos GROUP BY city,teacher")}
            for key, teacher in teacher_map.items():
                teacher["rating"] = ratings.get(key)
        teachers = sorted(teacher_map.values(), key=lambda row: (row["city"].casefold(),
                                                                  row["teacher"].casefold()))
        module_order = {name: index for index, name in enumerate(MODULES)}
        for teacher in teachers:
            teacher["modules"] = sorted(teacher["modules"], key=lambda name: module_order.get(name, 99))
        if course_filter:
            teachers = [teacher for teacher in teachers if course_filter in teacher["modules"]]
        if sort in {"teacher_asc", "teacher_desc"}:
            teachers.sort(key=lambda row: row["teacher"].casefold().replace("ё", "е"),
                          reverse=sort == "teacher_desc")
        elif sort in {"rating_asc", "rating_desc"}:
            direction = -1 if sort == "rating_desc" else 1
            teachers.sort(key=lambda row: (row["rating"] is None, direction * (row["rating"] or 0)))
        return render_template("tutors.html", title="Преподаватели", teachers=teachers,
                               modules=MODULES, course_filter=course_filter,
                               sort=sort, sort_options=sort_options, search=search)

    @app.route("/tutors/profile", methods=["GET", "POST"])
    def tutor_profile():
        fields = request.form if request.method == "POST" else request.args
        values = {"city": fields.get("city", "").strip(), "teacher": fields.get("teacher", "").strip(),
                  "telegram_username": ""}
        if not values["city"] or len(values["city"]) > 200 or not values["teacher"] or len(values["teacher"]) > 200:
            abort(400, "Invalid teacher")
        with connection(settings.db_path) as db:
            current = db.execute("""SELECT telegram_username FROM tutor_contacts
                WHERE city=? AND teacher=?""", [values["city"], values["teacher"]]).fetchone()
            lessons = [dict(row) for row in db.execute("""SELECT module,topic,city,teacher,group_name,date
                FROM lessons WHERE city=? AND teacher=?
                ORDER BY date DESC,module COLLATE NOCASE,topic COLLATE NOCASE""",
                [values["city"], values["teacher"]])]
            videos = [dict(row) for row in db.execute("""SELECT v.*,c.name AS coordinator_name
                FROM videos v LEFT JOIN coordinators c ON c.id=v.coordinator_id
                WHERE v.city=? AND v.teacher=?
                ORDER BY v.request_date DESC,v.id DESC""", [values["city"], values["teacher"]])]
        if not lessons and not videos:
            abort(404)
        rated = [row["rating"] for row in videos if row["rating"] is not None]
        values["rating"] = sum(rated) / len(rated) if rated else None
        values["telegram_username"] = current["telegram_username"] if current else ""
        values["telegram_input"] = values["telegram_username"]
        module_order = {name: index for index, name in enumerate(MODULES)}
        modules = sorted({row["module"] for row in lessons + videos},
                         key=lambda name: module_order.get(name, 99))
        error = None
        if request.method == "POST":
            values["telegram_input"] = request.form.get("telegram_username", "").strip().removeprefix("@")
            try:
                values["telegram_username"] = normalize_telegram_username(values["telegram_input"])
                values["telegram_input"] = values["telegram_username"]
                with connection(settings.db_path) as db:
                    db.execute("""INSERT INTO tutor_contacts(city,teacher,telegram_username)
                        VALUES(:city,:teacher,:telegram_username)
                        ON CONFLICT(city,teacher) DO UPDATE SET telegram_username=excluded.telegram_username""",
                        values)
                return redirect(url_for("tutor_profile", city=values["city"], teacher=values["teacher"]))
            except ValueError as exception:
                error = str(exception)
        return render_template("tutor_profile.html", title=values["teacher"], tutor=values,
                               modules=modules, lessons=lessons, videos=videos, error=error)

    def coordinator_form_values():
        values = {key: request.form.get(key, "").strip() for key in
                  ("city", "name", "phone", "personal_email", "corporate_email", "birth_date",
                   "telegram_username")}
        if not values["city"] or len(values["city"]) > 200:
            raise ValueError("Укажите город (до 200 символов).")
        if not values["name"] or len(values["name"]) > 200:
            raise ValueError("Укажите ФИО (до 200 символов).")
        for key, title, limit in (("phone", "Контакт", 200), ("personal_email", "Личная почта", 500),
                                  ("corporate_email", "Корпоративная почта", 2000)):
            if len(values[key]) > limit:
                raise ValueError(f"Поле «{title}» слишком длинное.")
        if values["birth_date"]:
            try:
                date.fromisoformat(values["birth_date"])
            except ValueError as exception:
                raise ValueError("Проверьте дату рождения.") from exception
        values["telegram_username"] = normalize_telegram_username(values["telegram_username"])
        return values

    @app.get("/coordinators")
    def coordinators():
        with connection(settings.db_path) as db:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM coordinators ORDER BY city COLLATE NOCASE,name COLLATE NOCASE")]
        return render_template("coordinators.html", title="Координаторы", coordinators=rows)

    @app.route("/coordinators/new", methods=["GET", "POST"])
    def coordinator_new():
        values = {key: "" for key in ("city", "name", "phone", "personal_email", "corporate_email",
                                      "birth_date", "telegram_username")}
        error = None
        if request.method == "POST":
            values = {key: request.form.get(key, "").strip() for key in values}
            try:
                values = coordinator_form_values()
                with connection(settings.db_path) as db:
                    db.execute("""INSERT INTO coordinators(city,name,phone,personal_email,corporate_email,
                        birth_date,telegram_username) VALUES(:city,:name,:phone,:personal_email,
                        :corporate_email,:birth_date,:telegram_username)""",
                        values)
                return redirect(url_for("coordinators"))
            except ValueError as exception:
                error = str(exception)
            except Exception as exception:
                if "UNIQUE constraint failed" in str(exception):
                    error = "Координатор с таким именем уже есть в этом городе."
                else:
                    raise
        return render_template("coordinator_form.html", title="Новый координатор", coordinator=values,
                               error=error)

    @app.route("/coordinators/<int:coordinator_id>/edit", methods=["GET", "POST"])
    def coordinator_edit(coordinator_id):
        with connection(settings.db_path) as db:
            current = db.execute("SELECT * FROM coordinators WHERE id=?", [coordinator_id]).fetchone()
        if not current:
            abort(404)
        values = dict(current)
        error = None
        if request.method == "POST":
            values.update({key: request.form.get(key, "").strip() for key in
                           ("city", "name", "phone", "personal_email", "corporate_email", "birth_date",
                            "telegram_username")})
            try:
                values = coordinator_form_values()
                with connection(settings.db_path) as db:
                    db.execute("""UPDATE coordinators SET city=:city,name=:name,phone=:phone,
                        personal_email=:personal_email,corporate_email=:corporate_email,
                        birth_date=:birth_date,telegram_username=:telegram_username WHERE id=:id""",
                        {**values, "id": coordinator_id})
                return redirect(url_for("coordinators"))
            except ValueError as exception:
                error = str(exception)
            except Exception as exception:
                if "UNIQUE constraint failed" in str(exception):
                    error = "Координатор с таким именем уже есть в этом городе."
                else:
                    raise
        return render_template("coordinator_form.html", title="Редактировать координатора",
                               coordinator=values, error=error)

    def video_teacher_cities():
        with connection(settings.db_path) as db:
            rows = db.execute("""SELECT teacher,city FROM lessons
                UNION SELECT teacher,city FROM videos
                UNION SELECT teacher,city FROM tutor_contacts""").fetchall()
        result = defaultdict(list)
        for row in sorted(rows, key=lambda row: (row["teacher"].casefold(), row["city"].casefold())):
            result[row["teacher"]].append(row["city"])
        return result

    def resolve_video_teacher(values, teacher_cities):
        teacher = values.get("teacher", "")
        # Duplicate names are selected as a teacher/city pair in the datalist.
        if teacher not in teacher_cities:
            for name, cities in teacher_cities.items():
                if len(cities) > 1:
                    for city in cities:
                        if teacher == f"{name} — {city}":
                            values.update(teacher=name, city=city)
                            return
        cities = teacher_cities.get(teacher, [])
        if len(cities) == 1:
            values["city"] = cities[0]
        elif cities and values.get("city") not in cities:
            values["city"] = ""

    def video_teacher_modules():
        with connection(settings.db_path) as db:
            rows = db.execute("SELECT DISTINCT teacher,city,module FROM lessons").fetchall()
        result = defaultdict(set)
        for row in rows:
            result[(row["teacher"], row["city"])].add(row["module"])
        return {key: [module for module in MODULES if module in available]
                for key, available in result.items()}

    def available_video_modules(values, teacher_modules, existing_video=None):
        available = set(teacher_modules.get((values.get("teacher"), values.get("city")), []))
        # Keep old observations editable without treating their modules as teaching assignments.
        if (existing_video and values.get("teacher") == existing_video["teacher"]
                and values.get("city") == existing_video["city"]):
            available.add(existing_video["module"])
        return [module for module in MODULES if module in available]

    def video_form_values(existing_video=None):
        values = {key: request.form.get(key, "").strip() for key in
                  ("city", "teacher", "request_date", "sent_date", "module", "video_url",
                   "positive_notes", "growth_notes", "coordinator_id", "rating")}
        teacher_cities = video_teacher_cities()
        resolve_video_teacher(values, teacher_cities)
        if not values["city"] or len(values["city"]) > 200:
            if values["teacher"] in teacher_cities:
                raise ValueError("Выберите преподавателя с городом из списка.")
            raise ValueError("Укажите город нового преподавателя (до 200 символов).")
        if not values["teacher"] or len(values["teacher"]) > 200:
            raise ValueError("Укажите преподавателя (до 200 символов).")
        try:
            date.fromisoformat(values["request_date"])
            if values["sent_date"]:
                date.fromisoformat(values["sent_date"])
        except ValueError as exception:
            raise ValueError("Проверьте даты запроса и отправки.") from exception
        if values["module"] not in MODULES:
            raise ValueError("Выберите модуль из списка.")
        available = available_video_modules(values, video_teacher_modules(), existing_video)
        if not available:
            raise ValueError("У преподавателя пока нет проведённых занятий. Его модули ещё не определены.")
        if values["module"] not in available:
            raise ValueError("Выберите модуль, который ведёт этот преподаватель.")
        if len(values["video_url"]) > 2048:
            raise ValueError("Ссылка слишком длинная.")
        if values["video_url"]:
            parsed = urlsplit(values["video_url"])
            if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username:
                raise ValueError("Ссылка должна начинаться с http:// или https://.")
        if values["sent_date"] and not values["video_url"]:
            raise ValueError("Добавьте ссылку на отправленное видео.")
        for key, title in (("positive_notes", "Поле «Что хорошо»"),
                            ("growth_notes", "Поле «Зона роста»")):
            if len(values[key]) > 16000:
                raise ValueError(f"{title} не должно превышать 16 000 символов.")
        if values["rating"]:
            if not re.fullmatch(r"[0-9]{1,2}", values["rating"]) or not 1 <= int(values["rating"]) <= 10:
                raise ValueError("Оценка должна быть целым числом от 1 до 10.")
            values["rating"] = int(values["rating"])
        else:
            values["rating"] = None
        try:
            values["coordinator_id"] = int(values["coordinator_id"]) if values["coordinator_id"] else None
        except ValueError as exception:
            raise ValueError("Выберите координатора из списка.") from exception
        if values["coordinator_id"] is not None:
            with connection(settings.db_path) as db:
                exists = db.execute("SELECT 1 FROM coordinators WHERE id=?",
                                    [values["coordinator_id"]]).fetchone()
            if not exists:
                raise ValueError("Выбранный координатор не найден.")
        return values

    def video_form_choices(city=""):
        with connection(settings.db_path) as db:
            teachers = sorted({row[0] for row in db.execute(
                "SELECT teacher FROM lessons UNION SELECT teacher FROM videos")}, key=str.casefold)
            cities = sorted({row[0] for row in db.execute(
                "SELECT city FROM lessons UNION SELECT city FROM videos UNION SELECT city FROM coordinators")},
                key=str.casefold)
            coordinator_rows = [dict(row) for row in db.execute(
                "SELECT id,city,name FROM coordinators ORDER BY city COLLATE NOCASE,name COLLATE NOCASE")]
            default_coordinator = db.execute(
                "SELECT id FROM coordinators WHERE city=? COLLATE NOCASE ORDER BY id LIMIT 1", [city]
            ).fetchone() if city else None
        return teachers, cities, coordinator_rows, default_coordinator[0] if default_coordinator else None

    @app.get("/videos")
    def videos():
        city_filter = request.args.get("city", "").strip()
        teacher_filter = request.args.get("teacher", "").strip()
        status_filter = request.args.get("status", "").strip()
        if status_filter not in ("sent", "pending"):
            status_filter = ""
        clauses, params = [], []
        if city_filter:
            clauses.append("v.city=?")
            params.append(city_filter)
        if teacher_filter:
            clauses.append("v.teacher=?")
            params.append(teacher_filter)
        if status_filter == "sent":
            clauses.append("COALESCE(v.sent_date, '') <> ''")
        elif status_filter == "pending":
            clauses.append("COALESCE(v.sent_date, '') = ''")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with connection(settings.db_path) as db:
            rows = [dict(row) for row in db.execute("""
                SELECT v.*, c.name AS coordinator_name,
                    c.telegram_username AS coordinator_telegram_username,
                    tc.telegram_username AS teacher_telegram_username FROM videos v
                LEFT JOIN coordinators c ON c.id=v.coordinator_id
                LEFT JOIN tutor_contacts tc ON tc.city=v.city AND tc.teacher=v.teacher
            """ + where + " ORDER BY (COALESCE(v.sent_date, '') <> ''),v.request_date DESC,"
                "v.city COLLATE NOCASE,v.teacher COLLATE NOCASE,v.id DESC",
                params)]
        teachers, cities, _, _ = video_form_choices()
        return render_template("videos.html", title="Видео", videos=rows, city_filter=city_filter,
                               teacher_filter=teacher_filter, status_filter=status_filter,
                               teachers=teachers, cities=cities)

    def render_video_form(values, error=None, video_id=None, existing_video=None):
        teacher_cities = video_teacher_cities()
        resolve_video_teacher(values, teacher_cities)
        teacher_modules = video_teacher_modules()
        available = available_video_modules(values, teacher_modules, existing_video)
        if not error and values.get("module") not in available:
            values["module"] = available[0] if available else ""
        teacher_options = [
            {"value": name if len(cities) == 1 else f"{name} — {city}",
             "teacher": name, "city": city,
             "modules": available_video_modules({"teacher": name, "city": city},
                                                 teacher_modules, existing_video)}
            for name, cities in teacher_cities.items() for city in cities
        ]
        teacher_input = values.get("teacher", "")
        if len(teacher_cities.get(teacher_input, [])) > 1 and values.get("city"):
            teacher_input = f"{teacher_input} — {values['city']}"
        teachers, cities, coordinator_rows, default_coordinator = video_form_choices(values.get("city", ""))
        if not values.get("coordinator_id"):
            values["coordinator_id"] = default_coordinator
        return render_template("video_form.html", title="Видео преподавателя" if video_id else "Добавить видео",
                               video=values, teachers=teachers, cities=cities,
                               teacher_options=teacher_options, teacher_input=teacher_input,
                               video_modules=available,
                               automatic_city=values.get("teacher") in teacher_cities,
                               coordinators=coordinator_rows, error=error, video_id=video_id), 400 if error else 200

    @app.route("/videos/new", methods=["GET", "POST"])
    def video_new():
        values = {key: "" for key in ("city", "teacher", "request_date", "sent_date", "module",
                                      "video_url", "positive_notes", "growth_notes", "coordinator_id",
                                      "rating")}
        values["city"] = request.args.get("city", "").strip()[:200]
        values["teacher"] = request.args.get("teacher", "").strip()[:200]
        values["request_date"] = utc_now().astimezone(settings.timezone).date().isoformat()
        values["module"] = ""
        error = None
        if request.method == "POST":
            values = {key: request.form.get(key, "").strip() for key in values}
            try:
                values = video_form_values()
                now = utc_now().isoformat()
                if values["coordinator_id"] is None:
                    _, _, _, match = video_form_choices(values["city"])
                    values["coordinator_id"] = match
                with connection(settings.db_path) as db:
                    db.execute("""INSERT INTO videos(city,teacher,coordinator_id,request_date,sent_date,
                        module,video_url,positive_notes,growth_notes,rating,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", [values["city"], values["teacher"],
                        values["coordinator_id"], values["request_date"], values["sent_date"] or None,
                        values["module"], values["video_url"], values["positive_notes"],
                        values["growth_notes"], values["rating"], now, now])
                return redirect(url_for("videos"))
            except ValueError as exception:
                error = str(exception)
        return render_video_form(values, error)

    @app.route("/videos/<int:video_id>/edit", methods=["GET", "POST"])
    def video_edit(video_id):
        with connection(settings.db_path) as db:
            current = db.execute("SELECT * FROM videos WHERE id=?", [video_id]).fetchone()
        if not current:
            abort(404)
        values = dict(current)
        values["rating"] = "" if values.get("rating") is None else str(values["rating"])
        error = None
        if request.method == "POST":
            values.update({key: request.form.get(key, "").strip() for key in
                           ("city", "teacher", "request_date", "sent_date", "module", "video_url",
                            "positive_notes", "growth_notes", "coordinator_id", "rating")})
            try:
                values = video_form_values(current)
                now = utc_now().isoformat()
                if values["coordinator_id"] is None:
                    _, _, _, match = video_form_choices(values["city"])
                    values["coordinator_id"] = match
                with connection(settings.db_path) as db:
                    db.execute("""UPDATE videos SET city=?,teacher=?,coordinator_id=?,request_date=?,
                        sent_date=?,module=?,video_url=?,positive_notes=?,growth_notes=?,rating=?,updated_at=? WHERE id=?""",
                        [values["city"], values["teacher"], values["coordinator_id"], values["request_date"],
                         values["sent_date"] or None, values["module"], values["video_url"],
                         values["positive_notes"], values["growth_notes"], values["rating"], now, video_id])
                return redirect(url_for("videos"))
            except ValueError as exception:
                error = str(exception)
        return render_video_form(values, error, video_id, current)

    @app.route("/videos/<int:video_id>/delete", methods=["GET", "POST"])
    def video_delete(video_id):
        selected = {key: request.args.get(key, "").strip()[:200] for key in ("city", "teacher")}
        status = request.args.get("status", "").strip()
        if status in ("sent", "pending"):
            selected["status"] = status
        listing_url = url_for("videos", **{key: value for key, value in selected.items() if value})
        with connection(settings.db_path) as db:
            if request.method == "POST":
                deleted = db.execute("DELETE FROM videos WHERE id=?", [video_id])
                if deleted.rowcount != 1:
                    abort(404)
                return redirect(listing_url)
            video = db.execute("SELECT * FROM videos WHERE id=?", [video_id]).fetchone()
        if not video:
            abort(404)
        cancel_url = (url_for("video_edit", video_id=video_id)
                      if request.args.get("return_to") == "edit" else listing_url)
        return render_template("video_delete.html", title="Удалить видео", video=dict(video),
                               cancel_url=cancel_url)

    @app.get("/videos/<int:video_id>/report.xlsx")
    def video_excel_report(video_id):
        with connection(settings.db_path) as db:
            video = db.execute("""
                SELECT v.*, c.name AS coordinator_name FROM videos v
                LEFT JOIN coordinators c ON c.id=v.coordinator_id WHERE v.id=?
            """, [video_id]).fetchone()
        if not video:
            abort(404)
        filename = secure_filename(f"{video['request_date']}-{video['city']}-{video['teacher']}-"
                                   f"{video['module']}.xlsx") or f"video-{video_id}.xlsx"
        return send_file(video_report(dict(video)), as_attachment=True, download_name=filename,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.get("/cities")
    def cities():
        return report("Отчет по городам")

    for name in MODULES:
        slug = name.lower()
        app.add_url_rule(f"/{slug}", slug, lambda module=name: report(module, module))

    @app.get("/weekly")
    @app.get("/weekly/<start_date>")
    def weekly(start_date=None):
        today = utc_now().astimezone(settings.timezone).date()
        city_filter = request.args.get("city", "").strip()
        if len(city_filter) > 200:
            abort(400, "Filter too long")
        value = start_date or request.args.get("week")
        try:
            start = date.fromisoformat(value) if value else today - timedelta(days=today.weekday() + 7)
        except ValueError:
            abort(400, "Invalid week")
        try:
            start -= timedelta(days=start.weekday())
            end = start + timedelta(days=6)
        except OverflowError:
            abort(400, "Invalid week")
        if end < settings.start_date or start > today:
            abort(400, "Week outside the reporting period")
        with connection(settings.db_path) as db:
            city_clause = " AND city=?" if city_filter else ""
            params = [max(start, settings.start_date).isoformat(), end.isoformat()]
            if city_filter:
                params.append(city_filter)
            rows = db.execute("""SELECT module,topic,city,teacher,group_name,date FROM lessons
                WHERE date >= ? AND date <= ?""" + city_clause +
                " ORDER BY city,module,date,topic,group_name", params).fetchall()
            cities = distinct_values(db, "city")
        grouped = defaultdict(lambda: defaultdict(list))
        for row in rows:
            grouped[row["city"]][row["module"]].append(dict(row))
        current = today - timedelta(days=today.weekday())
        first = settings.start_date - timedelta(days=settings.start_date.weekday())
        # All weeks since the beginning of the period; no arbitrary 12-week cutoff.
        weeks = []
        cursor = current
        while cursor >= first:
            weeks.append(cursor)
            cursor -= timedelta(days=7)
        calendars = []
        month_keys = sorted({(start.year, start.month), (end.year, end.month)})
        for year, month in month_keys:
            calendars.append({"label": f"{month:02d}.{year}", "month": month,
                              "weeks": calendar.Calendar().monthdatescalendar(year, month)})
        previous = start - timedelta(days=7)
        return render_template("weekly.html", title="Недельный отчет", grouped=grouped,
                               start=start, end=end, total=len(rows), weeks=weeks,
                               previous=previous if previous >= first else None,
                               following=start + timedelta(days=7) if start < current else None,
                               calendars=calendars, today=today, first_week=first,
                               last_week_end=current + timedelta(days=6), cities=cities,
                               city_filter=city_filter, city_query={"city": city_filter} if city_filter else {})

    @app.get("/api/lessons")
    def api_lessons():
        page, size = pagination()
        with connection(settings.db_path) as db:
            rows, total = query_lessons(db, filters(), page, size)
        return jsonify(lessons=rows, pagination={"total_count": total, "current_page": page,
                       "per_page": size, "total_pages": max(1, (total + size - 1) // size)})

    @app.get("/api/status")
    def api_status():
        return jsonify(sync_status(settings))

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    @app.errorhandler(500)
    def error_page(error):
        if request.path.startswith("/api/"):
            return jsonify(error="Request failed", status=error.code), error.code
        return render_template("error.html", title="Ошибка", code=error.code), error.code

    register_user_routes(app, settings.db_path)
    init_login_limiter(app)
    return app
