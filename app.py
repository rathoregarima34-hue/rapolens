"""RepoLens AI Flask application server, API routes, auth, and SPA entrypoint."""

import os
import secrets
import sqlite3
from functools import wraps

from flask import Flask, Response, jsonify, render_template, request, send_from_directory, session

from services import analyzer, db, exporter, github_service

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))
app.secret_key = os.environ.get("REPOLENS_SECRET_KEY") or secrets.token_hex(32)
app.config["JSON_SORT_KEYS"] = False

# Initialize SQLite schema on startup
db.init_db()

# Bounded in-memory cache of fetched repo payloads for instant file preview & repo chat
_REPO_CACHE: dict[str, dict] = {}
MAX_REPO_CACHE = 24


def _cache_repo(repo_data: dict):
    key = repo_data["full_name"].lower()
    if len(_REPO_CACHE) >= MAX_REPO_CACHE and key not in _REPO_CACHE:
        oldest = next(iter(_REPO_CACHE))
        _REPO_CACHE.pop(oldest, None)
    _REPO_CACHE[key] = repo_data


def _get_cached_repo(full_name: str, allow_fetch: bool = False):
    if not full_name:
        return None
    key = full_name.lower()
    if key in _REPO_CACHE:
        return _REPO_CACHE[key]
    if key in github_service.DEMO_REPOS:
        return github_service.DEMO_REPOS[key]
    if allow_fetch:
        repo_data = github_service.fetch_github_repository(full_name, use_demo_on_failure=True)
        _cache_repo(repo_data)
        return repo_data
    return None


def _ensure_guest_token() -> str:
    if "guest_token" not in session:
        session["guest_token"] = secrets.token_hex(16)
    return session["guest_token"]


def _current_identity():
    user_id = session.get("user_id")
    guest_token = _ensure_guest_token()
    owner_key = f"user:{user_id}" if user_id else f"guest:{guest_token}"
    return user_id, guest_token, owner_key


# ---------------------------------------------------------------------------
# Static assets under /src and SPA routes
# ---------------------------------------------------------------------------

@app.route("/src/<path:filename>")
def serve_src(filename):
    return send_from_directory(os.path.join(BASE_DIR, "src"), filename)


@app.route("/")
@app.route("/app")
@app.route("/app/<path:subpath>")
@app.route("/history")
@app.route("/login")
@app.route("/signup")
def serve_spa(subpath=None):
    return render_template("index.html")


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify({"ok": True, "service": "RepoLens AI"})


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

@app.route("/api/auth/me", methods=["GET"])
def api_auth_me():
    user_id = session.get("user_id")
    user = db.get_user_by_id(user_id) if user_id else None
    return jsonify({"user": user})


@app.route("/api/auth/signup", methods=["POST"])
def api_auth_signup():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""

    if len(name) < 2:
        return jsonify({"error": "Please enter your name (at least 2 characters)."}), 400
    if "@" not in email or "." not in email:
        return jsonify({"error": "Please enter a valid email address."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters long."}), 400

    try:
        user = db.create_user(name, email, password)
    except sqlite3.IntegrityError:
        return jsonify({"error": "An account with that email already exists."}), 409

    session["user_id"] = user["id"]
    return jsonify({"user": user}), 201


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""

    user = db.authenticate_user(email, password)
    if not user:
        return jsonify({"error": "Invalid email or password."}), 401

    session["user_id"] = user["id"]
    return jsonify({"user": user})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.pop("user_id", None)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# GitHub Project Explainer & Repo Chat
# ---------------------------------------------------------------------------

@app.route("/api/repo/analyze", methods=["POST"])
def api_repo_analyze():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    use_demo = bool(data.get("demo", False))

    try:
        repo_data = github_service.fetch_github_repository(url, use_demo_on_failure=use_demo)
    except github_service.RepoFetchError as err:
        return jsonify({"error": err.message, "code": err.code, "retryable": err.retryable}), err.status_code

    _cache_repo(repo_data)
    analysis = analyzer.analyze_repository(repo_data)

    user_id, guest_token, _ = _current_identity()
    history_id = db.save_history_entry(
        user_id=user_id,
        guest_token=guest_token,
        tool_type="explainer",
        title=analysis["repo"]["full_name"],
        subtitle=analysis["repo"]["description"] or f"{analysis['stack']['primary_language']} repository",
        input_data={"url": url or analysis["repo"]["html_url"]},
        output_data=analysis,
        markdown=analysis["markdown"],
    )
    analysis["history_id"] = history_id
    return jsonify(analysis)


@app.route("/api/repo/file", methods=["GET"])
def api_repo_file():
    full_name = (request.args.get("repo") or "").strip()
    path = (request.args.get("path") or "").strip()
    branch = (request.args.get("branch") or "main").strip()

    if not full_name or not path or "/" not in full_name:
        return jsonify({"error": "Missing 'repo' or 'path' parameter."}), 400

    cached = _get_cached_repo(full_name)
    if cached and path in cached.get("files_content", {}):
        return jsonify({"path": path, "content": cached["files_content"][path]})

    owner, repo = full_name.split("/", 1)
    try:
        content = github_service.fetch_single_file(owner, repo, path, branch)
        if cached:
            cached["files_content"][path] = content[:24000]
        return jsonify({"path": path, "content": content})
    except github_service.RepoFetchError as err:
        return jsonify({"error": err.message, "code": err.code, "retryable": err.retryable}), err.status_code


@app.route("/api/repo/chat", methods=["GET"])
def api_repo_chat_list():
    repo_name = (request.args.get("repo") or "").strip()
    if not repo_name:
        return jsonify({"messages": []})
    _, _, owner_key = _current_identity()
    return jsonify({"messages": db.get_chat_messages(owner_key, repo_name.lower())})


@app.route("/api/repo/chat", methods=["POST"])
def api_repo_chat_send():
    data = request.get_json(silent=True) or {}
    repo_name = (data.get("repo") or "").strip()
    question = (data.get("question") or "").strip()
    if not repo_name or not question:
        return jsonify({"error": "Both repository and question are required."}), 400

    try:
        repo_data = _get_cached_repo(repo_name, allow_fetch=True)
    except github_service.RepoFetchError as err:
        return jsonify({"error": err.message, "code": err.code}), err.status_code

    if not repo_data:
        return jsonify({"error": "Analyze a repository first before chatting with it."}), 400

    _, _, owner_key = _current_identity()
    repo_key = repo_data["full_name"].lower()
    history = db.get_chat_messages(owner_key, repo_key)

    reply = analyzer.answer_repo_chat(repo_data, question, history)
    db.append_chat_message(owner_key, repo_key, "user", question)
    db.append_chat_message(owner_key, repo_key, "assistant", reply["answer"], reply.get("citations", []))

    return jsonify({"messages": db.get_chat_messages(owner_key, repo_key), "reply": reply})


@app.route("/api/repo/chat", methods=["DELETE"])
def api_repo_chat_clear():
    repo_name = (request.args.get("repo") or "").strip()
    if repo_name:
        _, _, owner_key = _current_identity()
        db.clear_chat_messages(owner_key, repo_name.lower())
    return jsonify({"ok": True, "messages": []})


# ---------------------------------------------------------------------------
# Navigation Tools (1..5 in exact order)
# ---------------------------------------------------------------------------

@app.route("/api/tools/docs", methods=["POST"])
def api_tool_docs():
    data = request.get_json(silent=True) or {}
    repo_name = (data.get("repo") or "").strip()
    repo_data = _get_cached_repo(repo_name) if repo_name else None

    fallback_repo_name = repo_name.split("/")[-1] if "/" in repo_name else repo_name
    project_name = (data.get("project_name") or (repo_data["repo"] if repo_data else fallback_repo_name)).strip()
    description = (data.get("description") or "").strip()
    if not project_name and not description:
        return jsonify({"error": "Provide a project name, description, or select an analyzed repository."}), 400

    result = analyzer.generate_documentation(
        project_name=project_name or "Untitled Project",
        description=description,
        doc_type=data.get("doc_type") or "readme",
        tech_stack=data.get("tech_stack") or "",
        features=data.get("features") or "",
        install_cmd=data.get("install_cmd") or "",
        repo_data=repo_data,
    )

    user_id, guest_token, _ = _current_identity()
    result["history_id"] = db.save_history_entry(
        user_id=user_id,
        guest_token=guest_token,
        tool_type="docs",
        title=result["title"],
        subtitle=f"{(data.get('doc_type') or 'readme').upper()} documentation",
        input_data=data,
        output_data=result,
        markdown=result["markdown"],
    )
    return jsonify(result)


@app.route("/api/tools/code", methods=["POST"])
def api_tool_code():
    data = request.get_json(silent=True) or {}
    code = data.get("code") or ""
    if not code.strip():
        return jsonify({"error": "Paste a code snippet or load a file from the analyzed repository."}), 400

    language = data.get("language") or "auto"
    depth = data.get("depth") or "standard"
    result = analyzer.explain_code(code, language=language, depth=depth)

    user_id, guest_token, _ = _current_identity()
    first_line = code.strip().splitlines()[0][:52]
    result["history_id"] = db.save_history_entry(
        user_id=user_id,
        guest_token=guest_token,
        tool_type="code",
        title=f"Code Explanation ({result['language']})",
        subtitle=first_line,
        input_data={"language": language, "depth": depth, "code": code[:2000]},
        output_data=result,
        markdown=result["markdown"],
    )
    return jsonify(result)


@app.route("/api/tools/api-docs", methods=["POST"])
def api_tool_api_docs():
    data = request.get_json(silent=True) or {}
    source_text = data.get("source") or ""
    repo_name = (data.get("repo") or "").strip()
    repo_data = _get_cached_repo(repo_name) if repo_name else None

    if not source_text.strip() and not repo_data:
        return jsonify({"error": "Paste API route code / OpenAPI spec or select an analyzed repository."}), 400

    result = analyzer.analyze_api_docs(source_text=source_text, repo_data=repo_data)
    user_id, guest_token, _ = _current_identity()
    result["history_id"] = db.save_history_entry(
        user_id=user_id,
        guest_token=guest_token,
        tool_type="api-docs",
        title=f"API Docs ({len(result['endpoints'])} endpoints)",
        subtitle=repo_name or "Custom API specification",
        input_data={"repo": repo_name, "source": source_text[:2000]},
        output_data=result,
        markdown=result["markdown"],
    )
    return jsonify(result)


@app.route("/api/tools/ideas", methods=["POST"])
def api_tool_ideas():
    data = request.get_json(silent=True) or {}
    skills = (data.get("skills") or "").strip()
    interests = (data.get("interests") or "").strip()
    if not skills and not interests:
        return jsonify({"error": "Enter at least one skill or area of interest."}), 400

    result = analyzer.generate_project_ideas(
        skills=skills,
        interests=interests,
        difficulty=data.get("difficulty") or "intermediate",
        constraints=data.get("constraints") or "",
    )
    user_id, guest_token, _ = _current_identity()
    result["history_id"] = db.save_history_entry(
        user_id=user_id,
        guest_token=guest_token,
        tool_type="ideas",
        title=f"Project Ideas ({interests or skills})",
        subtitle=f"{len(result['ideas'])} ideas · {data.get('difficulty', 'intermediate')}",
        input_data=data,
        output_data=result,
        markdown=result["markdown"],
    )
    return jsonify(result)


@app.route("/api/tools/roadmap", methods=["POST"])
def api_tool_roadmap():
    data = request.get_json(silent=True) or {}
    idea = (data.get("idea") or "").strip()
    if not idea:
        return jsonify({"error": "Describe your project idea or goal to build a roadmap."}), 400

    try:
        timeframe = max(2, min(int(data.get("timeframe_weeks") or 6), 24))
    except (TypeError, ValueError):
        timeframe = 6
    result = analyzer.generate_roadmap(
        idea=idea,
        timeframe_weeks=timeframe,
        experience=data.get("experience") or "intermediate",
        stack_pref=data.get("stack_pref") or "",
    )
    user_id, guest_token, _ = _current_identity()
    result["history_id"] = db.save_history_entry(
        user_id=user_id,
        guest_token=guest_token,
        tool_type="roadmap",
        title=result["project_title"],
        subtitle=f"{timeframe}-week roadmap",
        input_data=data,
        output_data=result,
        markdown=result["markdown"],
    )
    return jsonify(result)


# ---------------------------------------------------------------------------
# Saved History & Shared Export (MD / PDF / DOCX)
# ---------------------------------------------------------------------------

@app.route("/api/history", methods=["GET"])
def api_history_list():
    tool_type = request.args.get("tool") or "all"
    user_id, guest_token, _ = _current_identity()
    items = db.list_history_entries(user_id=user_id, guest_token=guest_token, tool_type=tool_type)
    return jsonify({"items": items})


@app.route("/api/history/<int:entry_id>", methods=["DELETE"])
def api_history_delete(entry_id):
    user_id, guest_token, _ = _current_identity()
    deleted = db.delete_history_entry(entry_id, user_id=user_id, guest_token=guest_token)
    if not deleted:
        return jsonify({"error": "History entry not found."}), 404
    return jsonify({"ok": True})


@app.route("/api/export/<fmt>", methods=["POST"])
def api_export(fmt):
    data = request.get_json(silent=True) or {}
    title = data.get("title") or "RepoLens AI Export"
    markdown_text = data.get("markdown") or ""

    fmt_clean = fmt.lower().strip()
    if fmt_clean == "md":
        payload = exporter.export_markdown(title, markdown_text)
        mime = "text/markdown; charset=utf-8"
        filename = exporter.sanitize_filename(title, "md")
    elif fmt_clean == "pdf":
        payload = exporter.export_pdf(title, markdown_text)
        mime = "application/pdf"
        filename = exporter.sanitize_filename(title, "pdf")
    elif fmt_clean == "docx":
        payload = exporter.export_docx(title, markdown_text)
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        filename = exporter.sanitize_filename(title, "docx")
    else:
        return jsonify({"error": "Unsupported export format. Use md, pdf, or docx."}), 400

    return Response(
        payload,
        mimetype=mime,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="127.0.0.1", port=port, debug=False)
