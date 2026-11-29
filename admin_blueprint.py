"""
Expense Tracker Pro 2.0 - Protected Owner/Admin Monitoring Blueprint
Zero hardcoded admin passwords in source: uses ADMIN_SECRET_KEY / ADMIN_PASSWORD
env vars (or Render runtime-generated SECRET_KEY when not matching dev fallback).
"""

import os
import csv
import io
import hmac
import hashlib
from functools import wraps
from datetime import datetime, timedelta, date
import jwt
from flask import Blueprint, request, jsonify, Response, current_app

import database
import db_engine

admin_api = Blueprint("admin_api", __name__)

_DEFAULT_DEV_APP_SECRET = "expense_tracker_secure_production_secret_key_2026"
_DEFAULT_DEV_JWT_SECRET = "expense_tracker_pro_v2_jwt_secret_2026_super_secure"
_ADMIN_ATTEMPTS = {}


def _is_prod_env() -> bool:
    return (os.environ.get("FLASK_ENV") == "production") or (os.environ.get("RENDER") == "true")


def _client_ip() -> str:
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown").split(",")[0].strip()


def _csv_safe(val) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _mask_otp(val) -> str:
    s = str(val or "").strip()
    if not s:
        return "—"
    if len(s) >= 2:
        return s[:2] + ("*" * (len(s) - 2))
    return "****"


def _ts_str(val) -> str:
    if val is None:
        return ""
    if hasattr(val, "strftime"):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    return str(val)[:19]


def _get_configured_admin_keys():
    """Returns valid non-default secret keys allowed to unlock /admin."""
    keys = []
    for env_name in ("ADMIN_SECRET_KEY", "ADMIN_PASSWORD"):
        val = (os.environ.get(env_name) or "").strip()
        if len(val) >= 6:
            keys.append(val)

    # Allow Render's private runtime-generated SECRET_KEY only if it is NOT the public repo fallback
    if not keys:
        app_secret = (os.environ.get("SECRET_KEY") or "").strip()
        if app_secret and app_secret != _DEFAULT_DEV_APP_SECRET and len(app_secret) >= 16:
            keys.append(app_secret)

    return keys


def _admin_jwt_secret() -> str:
    base_jwt = (
        os.environ.get("JWT_SECRET_KEY")
        or os.environ.get("SECRET_KEY")
        or _DEFAULT_DEV_JWT_SECRET
    )
    keys = _get_configured_admin_keys()
    key_part = keys[0] if keys else "unconfigured_admin_lock"
    return hashlib.sha256(f"admin_console::{base_jwt}::{key_part}".encode("utf-8")).hexdigest()


def _is_admin_rate_limited(ip: str, max_attempts: int = 5, window_sec: int = 900) -> bool:
    now = datetime.utcnow().timestamp()
    recent = [t for t in _ADMIN_ATTEMPTS.get(ip, []) if now - t < window_sec]
    if recent:
        _ADMIN_ATTEMPTS[ip] = recent
    else:
        _ADMIN_ATTEMPTS.pop(ip, None)
    if len(_ADMIN_ATTEMPTS) > 2048:
        for k in list(_ADMIN_ATTEMPTS.keys())[:512]:
            _ADMIN_ATTEMPTS.pop(k, None)
    return len(recent) >= max_attempts


def _record_admin_failure(ip: str):
    now = datetime.utcnow().timestamp()
    arr = _ADMIN_ATTEMPTS.get(ip, [])
    arr.append(now)
    _ADMIN_ATTEMPTS[ip] = arr


def _clear_admin_failures(ip: str):
    _ADMIN_ATTEMPTS.pop(ip, None)


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not _get_configured_admin_keys():
            return jsonify({
                "success": False,
                "error": "Admin console is locked: set ADMIN_SECRET_KEY in environment settings."
            }), 503

        auth_header = request.headers.get("Authorization") or ""
        if not auth_header.startswith("Bearer "):
            return jsonify({"success": False, "error": "Admin authentication required"}), 401

        token = auth_header.split(" ", 1)[1].strip()
        try:
            payload = jwt.decode(token, _admin_jwt_secret(), algorithms=["HS256"])
            if payload.get("role") != "admin" or payload.get("purpose") != "admin_console":
                return jsonify({"success": False, "error": "Insufficient privileges"}), 403
        except jwt.ExpiredSignatureError:
            return jsonify({"success": False, "error": "Admin session expired. Please sign in again."}), 401
        except Exception:
            return jsonify({"success": False, "error": "Invalid admin token"}), 401

        return f(*args, **kwargs)
    return decorated


@admin_api.route("/login", methods=["POST"])
def admin_login():
    keys = _get_configured_admin_keys()
    if not keys:
        return jsonify({
            "success": False,
            "error": "Admin access key is not configured. Set ADMIN_SECRET_KEY in Render Environment Variables."
        }), 503

    ip = _client_ip()
    if _is_admin_rate_limited(ip):
        return jsonify({
            "success": False,
            "error": "Too many failed admin login attempts. Locked for 15 minutes."
        }), 429

    data = request.get_json() or {}
    entered = str(data.get("admin_key") or data.get("password") or "").strip()
    if not entered:
        return jsonify({"success": False, "error": "Admin access key is required"}), 400

    matched = any(hmac.compare_digest(entered, k) for k in keys)
    if not matched:
        _record_admin_failure(ip)
        return jsonify({"success": False, "error": "Invalid admin access key"}), 401

    _clear_admin_failures(ip)
    now = datetime.utcnow()
    token = jwt.encode(
        {
            "sub": "owner_admin",
            "role": "admin",
            "purpose": "admin_console",
            "iat": now,
            "exp": now + timedelta(hours=6),
        },
        _admin_jwt_secret(),
        algorithm="HS256",
    )
    return jsonify({
        "success": True,
        "admin_token": token,
        "expires_in_hours": 6,
        "message": "Admin session authenticated"
    }), 200


@admin_api.route("/verify", methods=["GET"])
@admin_required
def admin_verify():
    return jsonify({"success": True, "role": "admin"}), 200


def _fetch_user_rows_with_stats(cursor, search: str = "", filter_mode: str = "all", limit: int = 100, offset: int = 0):
    today_ymd = date.today().strftime("%Y-%m-%d")
    today_start = datetime.utcnow().strftime("%Y-%m-%d 00:00:00")

    where_clauses = ["1=1"]
    params = []

    if search:
        term = f"%{search.strip().lower()}%"
        where_clauses.append("(LOWER(u.name) LIKE ? OR LOWER(u.email) LIKE ? OR LOWER(COALESCE(u.phone, '')) LIKE ?)")
        params.extend([term, term, term])

    if filter_mode == "verified":
        where_clauses.append("u.is_verified = 1")
    elif filter_mode == "active_today":
        where_clauses.append(
            "(u.last_active_at >= ? OR u.last_login_at >= ? OR u.created_at >= ? "
            "OR EXISTS (SELECT 1 FROM transactions t2 WHERE t2.user_id = u.id AND t2.date = ?))"
        )
        params.extend([today_start, today_start, today_start, today_ymd])
    elif filter_mode == "with_tx":
        where_clauses.append("EXISTS (SELECT 1 FROM transactions t2 WHERE t2.user_id = u.id)")

    where_sql = " AND ".join(where_clauses)
    query = f"""
        SELECT
            u.id, u.name, u.email, COALESCE(u.phone, '') AS phone,
            u.is_verified, COALESCE(u.currency_code, 'INR') AS currency_code,
            COALESCE(u.currency_symbol, '₹') AS currency_symbol,
            COALESCE(u.is_pin_enabled, 0) AS is_pin_enabled,
            u.created_at, u.last_login_at, u.last_active_at,
            (SELECT COUNT(*) FROM transactions t WHERE t.user_id = u.id) AS tx_count,
            (SELECT COALESCE(SUM(CASE WHEN t.transaction_type = 'EXPENSE' THEN t.amount ELSE 0 END), 0)
             FROM transactions t WHERE t.user_id = u.id) AS total_spent,
            (SELECT COALESCE(SUM(a.current_balance), 0)
             FROM accounts a WHERE a.user_id = u.id AND a.is_active = 1) AS total_balance,
            (SELECT COUNT(*) FROM budgets b WHERE b.user_id = u.id) AS budget_count,
            (SELECT COUNT(*) FROM financial_goals g WHERE g.user_id = u.id) AS goal_count,
            (SELECT COUNT(*) FROM recurring_bills r WHERE r.user_id = u.id AND r.is_active = 1) AS bill_count,
            (SELECT COUNT(*) FROM notifications n WHERE n.user_id = u.id) AS notif_count
        FROM users u
        WHERE {where_sql}
        ORDER BY u.id DESC
        LIMIT ? OFFSET ?
    """
    params.extend([limit, offset])
    cursor.execute(query, params)
    rows = []
    for r in cursor.fetchall():
        d = dict(r)
        for k in ("created_at", "last_login_at", "last_active_at"):
            d[k] = _ts_str(d.get(k))
        d["total_spent"] = round(float(d.get("total_spent") or 0), 2)
        d["total_balance"] = round(float(d.get("total_balance") or 0), 2)
        rows.append(d)
    return rows


@admin_api.route("/overview", methods=["GET"])
@admin_required
def admin_overview():
    today_ymd = date.today().strftime("%Y-%m-%d")
    now_utc = datetime.utcnow()
    today_start = now_utc.strftime("%Y-%m-%d 00:00:00")
    week_start = (now_utc - timedelta(days=7)).strftime("%Y-%m-%d 00:00:00")
    day_ago = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    week_ymd = (date.today() - timedelta(days=7)).strftime("%Y-%m-%d")

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()

        # 1. Core KPI Metrics
        cursor.execute("SELECT COUNT(*) AS cnt FROM users")
        total_users = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE is_verified = 1")
        verified_users = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE created_at >= ?", (today_start,))
        signups_today = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE created_at >= ?", (week_start,))
        signups_7d = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("""
            SELECT COUNT(DISTINCT u.id) AS cnt
            FROM users u
            WHERE u.last_active_at >= ?
               OR u.last_login_at >= ?
               OR u.created_at >= ?
               OR EXISTS (
                    SELECT 1 FROM transactions t
                    WHERE t.user_id = u.id AND (t.date = ? OR t.created_at >= ?)
               )
        """, (today_start, today_start, today_start, today_ymd, today_start))
        dau_today = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("""
            SELECT COUNT(DISTINCT u.id) AS cnt
            FROM users u
            WHERE u.last_active_at >= ?
               OR u.last_login_at >= ?
               OR u.created_at >= ?
               OR EXISTS (
                    SELECT 1 FROM transactions t
                    WHERE t.user_id = u.id AND (t.date >= ? OR t.created_at >= ?)
               )
        """, (week_start, week_start, week_start, week_ymd, week_start))
        active_7d = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("""
            SELECT
                COUNT(*) AS total_tx,
                COALESCE(SUM(CASE WHEN transaction_type = 'EXPENSE' THEN 1 ELSE 0 END), 0) AS exp_cnt,
                COALESCE(SUM(CASE WHEN transaction_type = 'INCOME' THEN 1 ELSE 0 END), 0) AS inc_cnt,
                COALESCE(SUM(CASE WHEN transaction_type = 'TRANSFER' THEN 1 ELSE 0 END), 0) AS tr_cnt,
                COALESCE(SUM(CASE WHEN transaction_type = 'EXPENSE' THEN amount ELSE 0 END), 0) AS exp_vol,
                COALESCE(SUM(CASE WHEN transaction_type = 'INCOME' THEN amount ELSE 0 END), 0) AS inc_vol
            FROM transactions
        """)
        tx_agg = dict(cursor.fetchone())

        cursor.execute("SELECT COUNT(*) AS cnt FROM accounts WHERE is_active = 1")
        total_accounts = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS cnt FROM budgets")
        total_budgets = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS cnt FROM financial_goals")
        total_goals = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS cnt FROM recurring_bills WHERE is_active = 1")
        total_recurring = int(cursor.fetchone()["cnt"] or 0)

        cursor.execute("SELECT COUNT(*) AS total_n, COALESCE(SUM(CASE WHEN is_read = 0 THEN 1 ELSE 0 END), 0) AS unread_n FROM notifications")
        notif_agg = dict(cursor.fetchone())

        cursor.execute("SELECT COUNT(*) AS cnt FROM financial_alerts")
        total_alerts = int(cursor.fetchone()["cnt"] or 0)

        # OTP metrics
        otp_24h = {"total": 0, "sent": 0, "failed": 0, "verified": 0}
        try:
            cursor.execute("""
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status = 'SENT' THEN 1 ELSE 0 END), 0) AS sent,
                    COALESCE(SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END), 0) AS failed,
                    COALESCE(SUM(CASE WHEN status = 'VERIFIED' THEN 1 ELSE 0 END), 0) AS verified
                FROM otp_dispatch_logs
                WHERE created_at >= ?
            """, (day_ago,))
            row_o = cursor.fetchone()
            if row_o:
                otp_24h = {k: int(row_o[k] or 0) for k in ("total", "sent", "failed", "verified")}
        except Exception:
            pass

        # 2. Recent Users
        users_list = _fetch_user_rows_with_stats(cursor, limit=100, offset=0)

        # 3. Recent Transactions Across App
        cursor.execute("""
            SELECT
                t.id, t.user_id, u.name AS user_name, u.email AS user_email,
                COALESCE(u.currency_symbol, '₹') AS currency_symbol,
                t.transaction_type, t.amount, t.date, t.note, t.tag, t.created_at,
                a.name AS account_name, ta.name AS target_account_name,
                c.name AS category_name, s.name AS subcategory_name
            FROM transactions t
            JOIN users u ON t.user_id = u.id
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.target_account_id = ta.id
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN subcategories s ON t.subcategory_id = s.id
            ORDER BY t.id DESC
            LIMIT 80
        """)
        recent_txs = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            recent_txs.append(d)

        # 4. OTP Dispatch Logs & Pending Email Verification Queue
        otp_dispatch_logs = []
        try:
            cursor.execute("""
                SELECT id, identifier, flow_type, channel, provider, status, masked_code, ip_address, created_at
                FROM otp_dispatch_logs
                ORDER BY id DESC
                LIMIT 100
            """)
            for r in cursor.fetchall():
                d = dict(r)
                d["created_at"] = _ts_str(d.get("created_at"))
                otp_dispatch_logs.append(d)
        except Exception:
            pass

        signup_otp_queue = []
        try:
            cursor.execute("""
                SELECT email, otp_code, otp_expires_at, verified, attempts, updated_at
                FROM email_otp_verifications
                ORDER BY updated_at DESC
                LIMIT 60
            """)
            for r in cursor.fetchall():
                d = dict(r)
                d["masked_code"] = _mask_otp(d.pop("otp_code", ""))
                d["updated_at"] = _ts_str(d.get("updated_at"))
                signup_otp_queue.append(d)
        except Exception:
            pass

        # 5. Global Budgets, Goals, Bills & Alerts Feeds
        cursor.execute("""
            SELECT
                b.id, b.user_id, u.name AS user_name, u.email AS user_email,
                COALESCE(u.currency_symbol, '₹') AS currency_symbol,
                b.category_id, COALESCE(c.name, 'Overall Monthly') AS category_name,
                b.month, b.year, b.amount, b.created_at
            FROM budgets b
            JOIN users u ON b.user_id = u.id
            LEFT JOIN categories c ON b.category_id = c.id
            ORDER BY b.id DESC
            LIMIT 50
        """)
        recent_budgets = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            m_pat = f"{int(d['year']):04d}-{int(d['month']):02d}%"
            if d.get("category_id"):
                cursor.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS s FROM transactions WHERE user_id = ? AND category_id = ? AND transaction_type = 'EXPENSE' AND date LIKE ?",
                    (d["user_id"], d["category_id"], m_pat)
                )
            else:
                cursor.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS s FROM transactions WHERE user_id = ? AND transaction_type = 'EXPENSE' AND date LIKE ?",
                    (d["user_id"], m_pat)
                )
            d["spent"] = round(float(cursor.fetchone()["s"] or 0), 2)
            recent_budgets.append(d)

        cursor.execute("""
            SELECT
                g.id, g.user_id, u.name AS user_name, u.email AS user_email,
                COALESCE(u.currency_symbol, '₹') AS currency_symbol,
                g.title, g.target_amount, g.current_amount, g.target_date, g.is_completed, g.created_at
            FROM financial_goals g
            JOIN users u ON g.user_id = u.id
            ORDER BY g.id DESC
            LIMIT 50
        """)
        recent_goals = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["target_amount"] = round(float(d.get("target_amount") or 0), 2)
            d["current_amount"] = round(float(d.get("current_amount") or 0), 2)
            recent_goals.append(d)

        cursor.execute("""
            SELECT
                r.id, r.user_id, u.name AS user_name, u.email AS user_email,
                COALESCE(u.currency_symbol, '₹') AS currency_symbol,
                r.title, r.amount, r.frequency, r.due_day, r.next_due_date, r.is_active,
                a.name AS account_name, c.name AS category_name, r.created_at
            FROM recurring_bills r
            JOIN users u ON r.user_id = u.id
            LEFT JOIN accounts a ON r.account_id = a.id
            LEFT JOIN categories c ON r.category_id = c.id
            ORDER BY r.id DESC
            LIMIT 50
        """)
        recent_bills = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            recent_bills.append(d)

        cursor.execute("""
            SELECT n.id, n.user_id, u.name AS user_name, u.email AS user_email,
                   n.type AS severity, n.title, n.message, n.is_read, n.created_at
            FROM notifications n
            JOIN users u ON n.user_id = u.id
            ORDER BY n.id DESC
            LIMIT 50
        """)
        recent_notifications = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["source"] = "NOTIFICATION"
            recent_notifications.append(d)

        cursor.execute("""
            SELECT fa.id, fa.user_id, u.name AS user_name, u.email AS user_email,
                   fa.alert_type, fa.severity, fa.title, fa.message, fa.supporting_metric, fa.is_read, fa.created_at
            FROM financial_alerts fa
            JOIN users u ON fa.user_id = u.id
            ORDER BY fa.id DESC
            LIMIT 50
        """)
        recent_fin_alerts = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["source"] = "SMART_ALERT"
            recent_fin_alerts.append(d)
    finally:
        conn.close()

    system_health = {
        "db_type": db_engine.get_db_type().upper(),
        "is_production": _is_prod_env(),
        "has_brevo_key": bool((os.environ.get("BREVO_API_KEY") or "").strip()),
        "has_resend_key": bool((os.environ.get("RESEND_API_KEY") or "").strip()),
        "has_gmail_webhook": bool((os.environ.get("GMAIL_WEBHOOK_URL") or os.environ.get("EMAIL_WEBHOOK_URL") or "").strip()),
        "has_smtp_creds": bool((os.environ.get("SMTP_USER") or "").strip() and (os.environ.get("SMTP_PASSWORD") or "").strip()),
        "has_gemini_key": bool((os.environ.get("GEMINI_API_KEY") or "").strip()),
        "has_groq_key": bool((os.environ.get("GROQ_API_KEY") or "").strip()),
        "has_explicit_admin_key": bool((os.environ.get("ADMIN_SECRET_KEY") or os.environ.get("ADMIN_PASSWORD") or "").strip()),
        "server_utc_now": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
    }

    return jsonify({
        "success": True,
        "metrics": {
            "total_users": total_users,
            "verified_users": verified_users,
            "unverified_users": max(0, total_users - verified_users),
            "signups_today": signups_today,
            "signups_7d": signups_7d,
            "dau_today": dau_today,
            "active_7d": active_7d,
            "total_transactions": int(tx_agg.get("total_tx") or 0),
            "expenses_count": int(tx_agg.get("exp_cnt") or 0),
            "income_count": int(tx_agg.get("inc_cnt") or 0),
            "transfers_count": int(tx_agg.get("tr_cnt") or 0),
            "total_expense_volume": round(float(tx_agg.get("exp_vol") or 0), 2),
            "total_income_volume": round(float(tx_agg.get("inc_vol") or 0), 2),
            "total_accounts": total_accounts,
            "total_budgets": total_budgets,
            "total_goals": total_goals,
            "total_recurring_bills": total_recurring,
            "total_notifications": int(notif_agg.get("total_n") or 0),
            "unread_notifications": int(notif_agg.get("unread_n") or 0),
            "total_alerts": total_alerts,
            "otp_24h": otp_24h,
        },
        "users": users_list,
        "recent_transactions": recent_txs,
        "otp_dispatch_logs": otp_dispatch_logs,
        "signup_otp_queue": signup_otp_queue,
        "recent_budgets": recent_budgets,
        "recent_goals": recent_goals,
        "recent_bills": recent_bills,
        "recent_notifications": recent_notifications,
        "recent_fin_alerts": recent_fin_alerts,
        "system_health": system_health,
    }), 200


@admin_api.route("/users", methods=["GET"])
@admin_required
def admin_list_users():
    search = (request.args.get("search") or "").strip()
    filter_mode = (request.args.get("filter") or "all").strip().lower()
    if filter_mode not in ("all", "verified", "active_today", "with_tx"):
        filter_mode = "all"
    try:
        limit = max(1, min(250, int(request.args.get("limit", 100))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid limit or offset"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        users_list = _fetch_user_rows_with_stats(cursor, search=search, filter_mode=filter_mode, limit=limit, offset=offset)
    finally:
        conn.close()

    return jsonify({"success": True, "count": len(users_list), "users": users_list}), 200


@admin_api.route("/users/<int:target_user_id>", methods=["GET"])
@admin_required
def admin_inspect_user(target_user_id):
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        # NEVER select password, app_pin, or raw otp secrets
        cursor.execute("""
            SELECT id, name, email, COALESCE(phone, '') AS phone,
                   is_verified, COALESCE(currency_code, 'INR') AS currency_code,
                   COALESCE(currency_symbol, '₹') AS currency_symbol,
                   COALESCE(is_pin_enabled, 0) AS is_pin_enabled,
                   COALESCE(privacy_mode, 0) AS privacy_mode,
                   created_at, last_login_at, last_active_at,
                   otp_expires_at, login_otp_expires_at
            FROM users
            WHERE id = ?
        """, (target_user_id,))
        u_row = cursor.fetchone()
        if not u_row:
            return jsonify({"success": False, "error": "User not found"}), 404

        profile = dict(u_row)
        for k in ("created_at", "last_login_at", "last_active_at", "otp_expires_at", "login_otp_expires_at"):
            profile[k] = _ts_str(profile.get(k))

        # Accounts / Wallets
        cursor.execute("""
            SELECT id, name, account_type, initial_balance, current_balance, credit_limit, color_hex, icon, is_active, created_at
            FROM accounts
            WHERE user_id = ?
            ORDER BY id ASC
        """, (target_user_id,))
        accounts = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["initial_balance"] = round(float(d.get("initial_balance") or 0), 2)
            d["current_balance"] = round(float(d.get("current_balance") or 0), 2)
            d["credit_limit"] = round(float(d.get("credit_limit") or 0), 2)
            accounts.append(d)

        # All Transactions (latest 500)
        cursor.execute("""
            SELECT t.id, t.transaction_type, t.amount, t.date, t.note, t.tag, t.is_recurring, t.created_at,
                   a.name AS account_name, ta.name AS target_account_name,
                   c.name AS category_name, s.name AS subcategory_name
            FROM transactions t
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.target_account_id = ta.id
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN subcategories s ON t.subcategory_id = s.id
            WHERE t.user_id = ?
            ORDER BY t.date DESC, t.id DESC
            LIMIT 500
        """, (target_user_id,))
        transactions = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            transactions.append(d)

        # Budgets with spent calculation
        cursor.execute("""
            SELECT b.id, b.category_id, COALESCE(c.name, 'Overall Monthly Budget') AS category_name,
                   b.month, b.year, b.amount, b.created_at
            FROM budgets b
            LEFT JOIN categories c ON b.category_id = c.id
            WHERE b.user_id = ?
            ORDER BY b.year DESC, b.month DESC, b.id DESC
        """, (target_user_id,))
        budgets = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            m_pat = f"{int(d['year']):04d}-{int(d['month']):02d}%"
            if d.get("category_id"):
                cursor.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS s FROM transactions WHERE user_id = ? AND category_id = ? AND transaction_type = 'EXPENSE' AND date LIKE ?",
                    (target_user_id, d["category_id"], m_pat)
                )
            else:
                cursor.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS s FROM transactions WHERE user_id = ? AND transaction_type = 'EXPENSE' AND date LIKE ?",
                    (target_user_id, m_pat)
                )
            d["spent"] = round(float(cursor.fetchone()["s"] or 0), 2)
            budgets.append(d)

        # Goals & Goal Transactions
        cursor.execute("""
            SELECT id, title, target_amount, current_amount, target_date, is_completed, created_at
            FROM financial_goals
            WHERE user_id = ?
            ORDER BY id DESC
        """, (target_user_id,))
        goals = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["target_amount"] = round(float(d.get("target_amount") or 0), 2)
            d["current_amount"] = round(float(d.get("current_amount") or 0), 2)
            goals.append(d)

        cursor.execute("""
            SELECT gt.id, gt.goal_id, fg.title AS goal_title, gt.type, gt.amount, gt.payment_method, gt.note, gt.created_at
            FROM goal_transactions gt
            LEFT JOIN financial_goals fg ON gt.goal_id = fg.id
            WHERE gt.user_id = ?
            ORDER BY gt.id DESC
            LIMIT 100
        """, (target_user_id,))
        goal_transactions = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            goal_transactions.append(d)

        # Recurring Bills & Subscription Candidates
        cursor.execute("""
            SELECT r.id, r.title, r.amount, r.frequency, r.due_day, r.next_due_date, r.auto_paid, r.is_active,
                   a.name AS account_name, c.name AS category_name, r.created_at
            FROM recurring_bills r
            LEFT JOIN accounts a ON r.account_id = a.id
            LEFT JOIN categories c ON r.category_id = c.id
            WHERE r.user_id = ?
            ORDER BY r.next_due_date ASC, r.id DESC
        """, (target_user_id,))
        recurring_bills = []
        for r in cursor.fetchall():
            d = dict(r)
            d["created_at"] = _ts_str(d.get("created_at"))
            d["amount"] = round(float(d.get("amount") or 0), 2)
            recurring_bills.append(d)

        # Notifications & Financial Alerts
        cursor.execute("""
            SELECT id, type, title, message, action_route, is_read, created_at
            FROM notifications
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 100
        """, (target_user_id,))
        notifications = [{**dict(r), "created_at": _ts_str(r["created_at"])} for r in cursor.fetchall()]

        cursor.execute("""
            SELECT id, alert_type, severity, title, message, supporting_metric, is_read, created_at
            FROM financial_alerts
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 100
        """, (target_user_id,))
        financial_alerts = [{**dict(r), "created_at": _ts_str(r["created_at"])} for r in cursor.fetchall()]

        # User OTP logs
        user_otp_logs = []
        user_email = (profile.get("email") or "").strip().lower()
        user_phone = (profile.get("phone") or "").strip().lower()
        try:
            idents = [x for x in (user_email, user_phone) if x]
            if idents:
                ph = ",".join("?" for _ in idents)
                cursor.execute(f"""
                    SELECT id, identifier, flow_type, channel, provider, status, masked_code, ip_address, created_at
                    FROM otp_dispatch_logs
                    WHERE LOWER(identifier) IN ({ph})
                    ORDER BY id DESC
                    LIMIT 50
                """, tuple(idents))
                for r in cursor.fetchall():
                    d = dict(r)
                    d["created_at"] = _ts_str(d.get("created_at"))
                    user_otp_logs.append(d)
        except Exception:
            pass
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "profile": profile,
        "accounts": accounts,
        "transactions": transactions,
        "budgets": budgets,
        "goals": goals,
        "goal_transactions": goal_transactions,
        "recurring_bills": recurring_bills,
        "notifications": notifications,
        "financial_alerts": financial_alerts,
        "otp_logs": user_otp_logs,
    }), 200


@admin_api.route("/export/users.csv", methods=["GET"])
@admin_required
def admin_export_users_csv():
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        users_list = _fetch_user_rows_with_stats(cursor, limit=5000, offset=0)
    finally:
        conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID", "Name", "Email", "Phone", "Verified", "Currency",
        "PIN Enabled", "TX Count", "Total Spent", "Wallet Balance",
        "Budgets", "Goals", "Recurring Bills", "Signed Up At", "Last Active At"
    ])
    for u in users_list:
        writer.writerow([
            u["id"],
            _csv_safe(u["name"]),
            _csv_safe(u["email"]),
            _csv_safe(u["phone"]),
            "Yes" if u["is_verified"] else "No",
            _csv_safe(u["currency_code"]),
            "Yes" if u["is_pin_enabled"] else "No",
            u["tx_count"],
            f"{u['total_spent']:.2f}",
            f"{u['total_balance']:.2f}",
            u["budget_count"],
            u["goal_count"],
            u["bill_count"],
            _csv_safe(u["created_at"]),
            _csv_safe(u["last_active_at"]),
        ])

    filename = f"ExpenseTrackerPro_Users_{date.today().strftime('%Y%m%d')}.csv"
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )
