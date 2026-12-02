import os
import threading
import time
import re
import csv
import io
import json
import hmac
import secrets
import jwt
import calendar
from datetime import datetime, timedelta, date
from functools import wraps
from flask import Blueprint, request, jsonify, g, Response, current_app, stream_with_context
from werkzeug.security import generate_password_hash, check_password_hash
import database
import forecasting_engine
import ai_mentor_service
import voice_tts_service
import forecast_metrics
import sms_parser_service
import subscription_service
import cashflow_calendar_service
import alerts_engine
import push_delivery_service
import otp_service
import category_visuals

api_v1 = Blueprint('api_v1', __name__)

@api_v1.route("/health", methods=["GET", "HEAD"])
@api_v1.route("/ping", methods=["GET", "HEAD"])
def api_health():
    """Ultra-fast zero-DB endpoint for 24/7 uptime monitoring & instant wake-up."""
    return jsonify({
        "status": "healthy",
        "service": "Expense Tracker Pro 2.0 API",
        "alive": True,
        "timestamp": int(time.time())
    }), 200


JWT_SECRET = (
    os.environ.get("JWT_SECRET_KEY")
    or os.environ.get("SECRET_KEY")
    or "expense_tracker_pro_v2_jwt_secret_2026_super_secure"
)
JWT_ALGORITHM = "HS256"

# ==================================================
# JWT & Security Utilities
# ==================================================
def generate_tokens(user_id):
    now = datetime.utcnow()
    access_payload = {
        "sub": str(user_id),
        "type": "access",
        "iat": now,
        "exp": now + timedelta(days=7) # Long-lived for seamless mobile session
    }
    refresh_payload = {
        "sub": str(user_id),
        "type": "refresh",
        "iat": now,
        "exp": now + timedelta(days=60)
    }
    access_token = jwt.encode(access_payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    refresh_token = jwt.encode(refresh_payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return access_token, refresh_token

def normalize_account_name(name):
    if not name:
        return "Cash"
    lower = str(name).lower().strip()
    if "cash" in lower:
        return "Cash"
    if "card" in lower or "credit" in lower or "debit" in lower:
        return "Cards"
    if "bank" in lower or "upi" in lower or "online" in lower or "vault" in lower or "account" in lower:
        return "UPI"
    return "Cash"

_USER_ACTIVITY_CACHE = {}
_USER_ACTIVITY_LOCK = threading.Lock()
_ACTIVITY_TOUCH_INTERVAL_SEC = 300.0


def _should_touch_activity(user_id: int) -> bool:
    """Throttles DB activity timestamp writes to once every 5 minutes per user."""
    now = time.time()
    uid = int(user_id)
    with _USER_ACTIVITY_LOCK:
        last_ts = _USER_ACTIVITY_CACHE.get(uid, 0.0)
        if now - last_ts < _ACTIVITY_TOUCH_INTERVAL_SEC:
            return False
        if len(_USER_ACTIVITY_CACHE) > 5000:
            cutoff = now - _ACTIVITY_TOUCH_INTERVAL_SEC
            stale_keys = [k for k, v in _USER_ACTIVITY_CACHE.items() if v < cutoff]
            for k in stale_keys:
                _USER_ACTIVITY_CACHE.pop(k, None)
            if len(_USER_ACTIVITY_CACHE) > 5000:
                _USER_ACTIVITY_CACHE.clear()
        _USER_ACTIVITY_CACHE[uid] = now
        return True


def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            return jsonify({"success": False, "error": "Authorization token is missing or malformed"}), 401
        
        token = auth_header.split(" ")[1]
        conn = None
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            if payload.get("purpose") or payload.get("type") not in (None, "access"):
                return jsonify({"success": False, "error": "Invalid token type for this resource"}), 401
            user_id = int(payload.get("sub"))
            conn = database.get_db_connection()
            user = conn.execute(
                "SELECT id, name, email, phone, currency_symbol, is_verified FROM users WHERE id = ?",
                (user_id,)
            ).fetchone()
            if user and _should_touch_activity(user_id):
                try:
                    cur = conn.cursor()
                    cur.execute("UPDATE users SET last_active_at = CURRENT_TIMESTAMP WHERE id = ?", (user_id,))
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
        except jwt.ExpiredSignatureError:
            return jsonify({"success": False, "error": "Session token has expired. Please log in again."}), 401
        except (jwt.InvalidTokenError, ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid authentication token"}), 401
        except Exception as e:
            return jsonify({"success": False, "error": f"Authentication verification failed ({type(e).__name__})"}), 401
        finally:
            if conn:
                conn.close()

        if not user:
            return jsonify({"success": False, "error": "User does not exist"}), 401
        g.user = dict(user)
        request.user = dict(user)

        return f(*args, **kwargs)
    return decorated

def generate_otp():
    """Generates a secure 6-digit numeric OTP."""
    return f"{secrets.randbelow(900000) + 100000}"

# In-memory security rate-limiter for brute force mitigation (Phase 0B)
FAILED_SECURITY_ATTEMPTS = {}

def check_security_rate_limit(action_key: str, max_attempts: int = 5, window_seconds: int = 900) -> bool:
    """Returns True if rate limited (locked out), False if allowed."""
    now = datetime.utcnow().timestamp()
    attempts = FAILED_SECURITY_ATTEMPTS.get(action_key, [])
    recent = [t for t in attempts if now - t < window_seconds]
    if recent:
        FAILED_SECURITY_ATTEMPTS[action_key] = recent
    else:
        FAILED_SECURITY_ATTEMPTS.pop(action_key, None)
    if len(FAILED_SECURITY_ATTEMPTS) > 4096:
        # Prune stale keys to keep memory bounded under high public traffic
        for k in list(FAILED_SECURITY_ATTEMPTS.keys())[:1024]:
            FAILED_SECURITY_ATTEMPTS.pop(k, None)
    return len(recent) >= max_attempts

def record_security_failed_attempt(action_key: str):
    now = datetime.utcnow().timestamp()
    attempts = FAILED_SECURITY_ATTEMPTS.get(action_key, [])
    attempts.append(now)
    FAILED_SECURITY_ATTEMPTS[action_key] = attempts

def clear_security_failed_attempts(action_key: str):
    FAILED_SECURITY_ATTEMPTS.pop(action_key, None)

def _is_production_env() -> bool:
    return (os.environ.get("FLASK_ENV") == "production") or (os.environ.get("RENDER") == "true")

def _get_client_ip() -> str:
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown").split(",")[0].strip()

def _csv_safe(val) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s

@api_v1.route('/debug/smtp-status', methods=['GET'])
def debug_smtp_status():
    import socket
    from otp_service import SMTP_HOST, _IPv4SMTP, _IPv4SMTP_SSL

    client_ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown").split(",")[0].strip()
    if check_security_rate_limit(f"debug_smtp:{client_ip}", max_attempts=20, window_seconds=300):
        return jsonify({"success": False, "error": "Too many status requests. Please wait."}), 429
    record_security_failed_attempt(f"debug_smtp:{client_ip}")

    user = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASSWORD", "").replace(" ", "").strip()
    is_prod = _is_production_env() and not current_app.config.get("TESTING")

    status_report = {
        "has_smtp_user": bool(user),
        "has_smtp_password": bool(pwd),
        "has_gmail_webhook": bool((os.environ.get("GMAIL_WEBHOOK_URL") or os.environ.get("EMAIL_WEBHOOK_URL") or "").strip()),
        "has_resend_key": bool((os.environ.get("RESEND_API_KEY") or "").strip()),
        "has_brevo_key": bool((os.environ.get("BREVO_API_KEY") or "").strip()),
        "ipv4_resolved": [],
        "port_465_ipv4": "NOT_TESTED",
        "port_587_ipv4": "NOT_TESTED",
        "connection_test": "NOT_TESTED"
    }
    if not is_prod and user:
        status_report["smtp_user"] = user
        status_report["password_length"] = len(pwd)

    try:
        resolved = [
            info[4][0] for info in socket.getaddrinfo(SMTP_HOST, 465, socket.AF_INET, socket.SOCK_STREAM)
        ]
        status_report["ipv4_resolved"] = ["resolved"] if is_prod and resolved else resolved
    except Exception as e:
        status_report["ipv4_resolved"] = ["DNS_ERROR"] if is_prod else [f"DNS_ERROR: {e}"]

    if user and pwd:
        try:
            with _IPv4SMTP_SSL(SMTP_HOST, 465, timeout=3.5) as server:
                server.login(user, pwd)
            status_report["port_465_ipv4"] = "SUCCESS_AUTHENTICATED_465_IPV4"
            status_report["connection_test"] = "SUCCESS_AUTHENTICATED_465_IPV4"
        except Exception as e:
            status_report["port_465_ipv4"] = f"FAILED_465_IPV4: {e}"
            status_report["connection_test"] = status_report["port_465_ipv4"]

        try:
            with _IPv4SMTP(SMTP_HOST, 587, timeout=3.5) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(user, pwd)
            status_report["port_587_ipv4"] = "SUCCESS_AUTHENTICATED_587_IPV4"
            if status_report["connection_test"].startswith("FAILED"):
                status_report["connection_test"] = "SUCCESS_AUTHENTICATED_587_IPV4"
        except Exception as e:
            status_report["port_587_ipv4"] = f"FAILED_587_IPV4: {e}"

    return jsonify(status_report), 200

# ==================================================
# 1. Authentication & 2FA OTP Endpoints
# ==================================================

def _ensure_email_otp_table(conn):
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_otp_verifications (
                email TEXT PRIMARY KEY,
                otp_code TEXT NOT NULL,
                otp_expires_at TEXT NOT NULL,
                verified INTEGER DEFAULT 0,
                verify_token TEXT,
                attempts INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass


def _ensure_hidden_category_tables(conn):
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_hidden_categories (
                user_id INTEGER NOT NULL,
                category_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, category_id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_hidden_subcategories (
                user_id INTEGER NOT NULL,
                subcategory_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, subcategory_id)
            )
        """)
        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass


def _sync_pg_sequence(conn, table_name: str):
    """Aligns PostgreSQL SERIAL sequence with COALESCE(MAX(id), 1) after imports or manual inserts."""
    import db_engine
    if not db_engine.is_postgres():
        return
    allowed = {"users", "accounts", "categories", "subcategories", "transactions", "budgets", "financial_goals"}
    if table_name not in allowed:
        return
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT setval(pg_get_serial_sequence('{table_name}', 'id'), COALESCE((SELECT MAX(id) FROM \"{table_name}\"), 1))"
        )
        conn.commit()
    except Exception as seq_err:
        print(f"[PG SEQUENCE SYNC NOTE] {table_name}: {seq_err}")
        try:
            conn.rollback()
        except Exception:
            pass


def _lookup_user_by_identifier(cursor, identifier: str, columns: str = "id, name, email, phone, currency_symbol"):
    """Deterministic user lookup prioritizing verified & latest accounts; never matches empty phones."""
    ident = (identifier or "").strip().lower()
    if not ident:
        return None
    if "@" in ident:
        cursor.execute(
            f"SELECT {columns} FROM users WHERE LOWER(email) = ? ORDER BY is_verified DESC, id DESC LIMIT 1",
            (ident,)
        )
    else:
        cursor.execute(
            f"SELECT {columns} FROM users WHERE LOWER(email) = ? OR (phone IS NOT NULL AND phone != '' AND phone = ?) ORDER BY is_verified DESC, id DESC LIMIT 1",
            (ident, ident)
        )
    return cursor.fetchone()


def _safe_bootstrap_payload(user_id: int, conn=None):
    """Builds inline bootstrap snapshot without allowing non-critical query issues to abort auth."""
    if conn is not None:
        try:
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    try:
        return _build_bootstrap_payload(user_id, conn=conn)
    except Exception as boot_err:
        import traceback
        traceback.print_exc()
        print(f"[AUTH BOOTSTRAP FALLBACK WARNING] user_id={user_id}: {boot_err}")
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        # Fallback: try building with a dedicated fresh connection so auth response ALWAYS has bootstrap!
        try:
            return _build_bootstrap_payload(user_id, conn=None)
        except Exception as retry_err:
            traceback.print_exc()
            print(f"[AUTH BOOTSTRAP RETRY ERROR] user_id={user_id}: {retry_err}")
            return None


@api_v1.route('/auth/signup/send-otp', methods=['POST'])
def signup_send_otp():
    """Step 1 of Inline Email-Verified Sign Up: validates new email and dispatches 6-digit OTP."""
    data = request.get_json() or {}
    email = (data.get("email") or data.get("identifier") or "").strip().lower()
    name = (data.get("name") or "User").strip() or "User"

    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please enter a valid email address."}), 400

    client_ip = _get_client_ip()
    if check_security_rate_limit(f"signup_ip:{client_ip}", max_attempts=25, window_seconds=600):
        return jsonify({"success": False, "error": "Too many verification requests from this network. Please wait a few minutes."}), 429

    if check_security_rate_limit(f"signup_send:{email}", max_attempts=8, window_seconds=600):
        return jsonify({"success": False, "error": "Too many OTP requests. Please wait a few minutes and try again."}), 429

    record_security_failed_attempt(f"signup_ip:{client_ip}")

    conn = database.get_db_connection()
    try:
        _ensure_email_otp_table(conn)
        cursor = conn.cursor()
        cursor.execute("SELECT id, is_verified FROM users WHERE LOWER(email) = ?", (email,))
        existing = cursor.fetchone()
        if existing and existing["is_verified"] == 1:
            return jsonify({"success": False, "error": "An account with this email already exists. Please Log In."}), 400

        otp = generate_otp()
        otp_expiry = (datetime.utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO email_otp_verifications (email, otp_code, otp_expires_at, verified, verify_token, attempts, updated_at)
            VALUES (?, ?, ?, 0, NULL, 0, CURRENT_TIMESTAMP)
            ON CONFLICT (email) DO UPDATE SET
                otp_code = EXCLUDED.otp_code,
                otp_expires_at = EXCLUDED.otp_expires_at,
                verified = 0,
                verify_token = NULL,
                attempts = 0,
                updated_at = CURRENT_TIMESTAMP
        """, (email, otp, otp_expiry))
        conn.commit()
    finally:
        conn.close()

    record_security_failed_attempt(f"signup_send:{email}")
    otp_service.dispatch_otp(email, otp, name, flow_type="SIGNUP_OTP", ip_address=client_ip)

    res_payload = {
        "success": True,
        "message": "Verification code sent to your email!",
        "email": email
    }
    is_prod = (os.environ.get("FLASK_ENV") == "production") or (os.environ.get("RENDER") == "true")
    if not is_prod or current_app.config.get("TESTING"):
        res_payload["otp_code"] = otp
    return jsonify(res_payload), 200


@api_v1.route('/auth/signup/verify-otp', methods=['POST'])
def signup_verify_otp():
    """Step 2 of Inline Email-Verified Sign Up: validates 6-digit OTP and returns signed token."""
    data = request.get_json() or {}
    email = (data.get("email") or data.get("identifier") or "").strip().lower()
    otp = (data.get("otp") or data.get("otp_code") or "").strip()

    if not email or not otp:
        return jsonify({"success": False, "error": "Email and 6-digit verification code are required."}), 400

    if check_security_rate_limit(f"signup_verify:{email}", max_attempts=6, window_seconds=900):
        return jsonify({"success": False, "error": "Too many incorrect attempts. Please request a fresh OTP."}), 429

    conn = database.get_db_connection()
    try:
        _ensure_email_otp_table(conn)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT otp_code, otp_expires_at FROM email_otp_verifications WHERE email = ?",
            (email,)
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({"success": False, "error": "Please send an OTP to your email first."}), 400

        exp_str = str(row["otp_expires_at"] or "")[:19]
        if exp_str:
            try:
                if datetime.utcnow() > datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S"):
                    return jsonify({"success": False, "error": "Verification code expired. Please resend a new code."}), 400
            except Exception:
                pass

        if not hmac.compare_digest(str(row["otp_code"] or "").strip(), otp):
            record_security_failed_attempt(f"signup_verify:{email}")
            return jsonify({"success": False, "error": "Invalid verification code. Please check and try again."}), 400

        clear_security_failed_attempts(f"signup_verify:{email}")
        now = datetime.utcnow()
        v_token = jwt.encode(
            {"sub": email, "purpose": "signup_email_verified", "iat": now, "exp": now + timedelta(minutes=30)},
            JWT_SECRET,
            algorithm=JWT_ALGORITHM
        )
        cursor.execute(
            "UPDATE email_otp_verifications SET verified = 1, verify_token = ?, updated_at = CURRENT_TIMESTAMP WHERE email = ?",
            (v_token, email)
        )
        conn.commit()
    finally:
        conn.close()

    otp_service.log_otp_verified(email, flow_type="SIGNUP_OTP", ip_address=_get_client_ip())

    return jsonify({
        "success": True,
        "message": "Email verified successfully!",
        "verification_token": v_token,
        "email": email
    }), 200


def _insert_user_and_defaults(conn, name: str, email: str, phone_db, hashed_pwd: str, is_verified: int, otp=None, otp_expiry=None) -> int:
    """Inserts user + default Cash/UPI/Cards accounts; auto-heals drifted Postgres SERIAL sequences once."""
    for attempt in range(2):
        try:
            cursor = conn.cursor()
            if is_verified:
                cursor.execute("""
                    INSERT INTO users (name, email, phone, password, is_verified, otp_code, otp_expires_at, last_login_at, last_active_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """, (name, email, phone_db, hashed_pwd, is_verified, otp, otp_expiry))
            else:
                cursor.execute("""
                    INSERT INTO users (name, email, phone, password, is_verified, otp_code, otp_expires_at, last_active_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (name, email, phone_db, hashed_pwd, is_verified, otp, otp_expiry))
            user_id = cursor.lastrowid
            if not user_id:
                cursor.execute("SELECT id FROM users WHERE LOWER(email) = ? ORDER BY id DESC LIMIT 1", (email.lower(),))
                id_row = cursor.fetchone()
                user_id = id_row["id"] if id_row else None
            if not user_id:
                raise RuntimeError("Inserted user ID could not be resolved")
            database.create_user_default_data(user_id, conn=conn)
            return int(user_id)
        except Exception as ins_err:
            err_lower = str(ins_err).lower()
            is_pk_seq_err = (
                attempt == 0
                and ("unique" in err_lower or "duplicate" in err_lower)
                and ("pkey" in err_lower or "users_id" in err_lower or "accounts_id" in err_lower)
            )
            if is_pk_seq_err:
                try:
                    conn.rollback()
                except Exception:
                    pass
                _sync_pg_sequence(conn, "users")
                _sync_pg_sequence(conn, "accounts")
                continue
            raise


@api_v1.route('/auth/register', methods=['POST'])
def register():
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    phone_db = (data.get("phone") or "").strip() or None
    phone_out = phone_db or ""
    password = data.get("password") or ""
    confirm_password = data.get("confirm_password") or ""
    verification_token = (data.get("verification_token") or "").strip()

    if not name:
        return jsonify({"success": False, "error": "Name is required"}), 400
    if not email and not phone_db:
        return jsonify({"success": False, "error": "Email address is required"}), 400
    if len(password) < 6:
        return jsonify({"success": False, "error": "Password must be at least 6 characters"}), 400
    if confirm_password and password != confirm_password:
        return jsonify({"success": False, "error": "Passwords do not match. Please re-enter."}), 400

    hashed_pwd = generate_password_hash(password, method="pbkdf2:sha256:150000")

    # Validate pre-verified email token if provided (inline verified Sign Up flow)
    preverified_email = False
    if verification_token:
        try:
            v_payload = jwt.decode(verification_token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            if v_payload.get("purpose") == "signup_email_verified" and v_payload.get("sub") == email:
                preverified_email = True
        except Exception:
            return jsonify({"success": False, "error": "Email verification expired or invalid. Please verify your email again."}), 400

        if not preverified_email:
            return jsonify({"success": False, "error": "Verified email does not match. Please verify your email with OTP."}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()

        if preverified_email:
            _ensure_email_otp_table(conn)
            cursor.execute("SELECT verified, verify_token FROM email_otp_verifications WHERE email = ?", (email,))
            vrow = cursor.fetchone()
            if not vrow or int(vrow["verified"] or 0) != 1 or vrow["verify_token"] != verification_token:
                return jsonify({"success": False, "error": "Please complete Email OTP verification first."}), 400

            cursor.execute(
                "SELECT id, is_verified, currency_symbol FROM users WHERE LOWER(email) = ? ORDER BY is_verified DESC, id DESC LIMIT 1",
                (email,)
            )
            existing = cursor.fetchone()
            if existing:
                if existing["is_verified"] == 1:
                    return jsonify({"success": False, "error": "An account with this email already exists. Please Log In."}), 400
                user_id = existing["id"]
                currency_sym = existing["currency_symbol"] or "₹"
                cursor.execute("""
                    UPDATE users SET name = ?, password = ?, is_verified = 1, otp_code = NULL, otp_expires_at = NULL,
                    last_login_at = CURRENT_TIMESTAMP, last_active_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (name, hashed_pwd, user_id))
                cursor.execute("SELECT count(*) as cnt FROM accounts WHERE user_id = ?", (user_id,))
                cnt_row = cursor.fetchone()
                acc_cnt = int((cnt_row["cnt"] if "cnt" in cnt_row else cnt_row[0]) or 0) if cnt_row else 0
                if acc_cnt == 0:
                    database.create_user_default_data(user_id, conn=conn)
            else:
                user_id = _insert_user_and_defaults(conn, name, email, phone_db, hashed_pwd, 1, None, None)
                currency_sym = "₹"

            cursor.execute("DELETE FROM email_otp_verifications WHERE email = ?", (email,))
            conn.commit()

            access_token, refresh_token = generate_tokens(user_id)
            bootstrap = _safe_bootstrap_payload(user_id, conn=conn)
            return jsonify({
                "success": True,
                "require_otp": False,
                "message": "Account created successfully!",
                "access_token": access_token,
                "refresh_token": refresh_token,
                "user": {
                    "id": user_id,
                    "name": name,
                    "email": email,
                    "phone": phone_out,
                    "currency_symbol": currency_sym
                },
                "bootstrap": bootstrap
            }), 201

        otp = generate_otp()
        otp_expiry = (datetime.utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

        # Legacy post-submit OTP flow (retained for direct API compatibility)
        if email:
            cursor.execute(
                "SELECT id, is_verified FROM users WHERE LOWER(email) = ? ORDER BY is_verified DESC, id DESC LIMIT 1",
                (email,)
            )
            existing = cursor.fetchone()
            if existing:
                if existing["is_verified"] == 1:
                    return jsonify({"success": False, "error": "An account with this email already exists. Please Log In."}), 400
                user_id = existing["id"]
                cursor.execute("""
                    UPDATE users SET name = ?, password = ?, otp_code = ?, otp_expires_at = ?
                    WHERE id = ?
                """, (name, hashed_pwd, otp, otp_expiry, user_id))
                conn.commit()
                otp_service.dispatch_otp(email, otp, name, flow_type="LEGACY_SIGNUP", ip_address=_get_client_ip())
                res_payload = {
                    "success": True,
                    "require_otp": True,
                    "message": "Registration updated. Verification OTP sent.",
                    "identifier": email
                }
                is_prod = (os.environ.get("FLASK_ENV") == "production") or (os.environ.get("RENDER") == "true")
                if not is_prod:
                    res_payload["otp_code"] = otp
                return jsonify(res_payload), 200

        if phone_db:
            cursor.execute(
                "SELECT id, is_verified FROM users WHERE phone = ? ORDER BY is_verified DESC, id DESC LIMIT 1",
                (phone_db,)
            )
            existing = cursor.fetchone()
            if existing:
                if existing["is_verified"] == 1:
                    return jsonify({"success": False, "error": "An account with this phone number already exists. Please Log In."}), 400
                user_id = existing["id"]
                cursor.execute("""
                    UPDATE users SET name = ?, password = ?, otp_code = ?, otp_expires_at = ?
                    WHERE id = ?
                """, (name, hashed_pwd, otp, otp_expiry, user_id))
                conn.commit()
                otp_service.dispatch_otp(phone_db, otp, name, flow_type="LEGACY_SIGNUP", ip_address=_get_client_ip())
                res_payload = {
                    "success": True,
                    "require_otp": True,
                    "message": "Registration updated. Verification OTP sent.",
                    "identifier": phone_db
                }
                is_prod = (os.environ.get("FLASK_ENV") == "production") or (os.environ.get("RENDER") == "true")
                if not is_prod:
                    res_payload["otp_code"] = otp
                return jsonify(res_payload), 200

        _insert_user_and_defaults(
            conn, name, email or f"{phone_db}@phone.local", phone_db, hashed_pwd, 0, otp, otp_expiry
        )
    except Exception as reg_err:
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except Exception:
            pass
        err_str = str(reg_err).lower()
        if ("email" in err_str or "users_email_key" in err_str) and ("unique" in err_str or "duplicate" in err_str):
            return jsonify({"success": False, "error": "An account with this email already exists. Please Log In."}), 400
        return jsonify({"success": False, "error": f"Could not complete registration ({type(reg_err).__name__}). Please try again."}), 500
    finally:
        conn.close()

    otp_service.dispatch_otp(email or phone_db, otp, name, flow_type="LEGACY_SIGNUP", ip_address=_get_client_ip())

    res_payload = {
        "success": True,
        "require_otp": True,
        "message": "Registration initiated. Verification OTP sent.",
        "identifier": email or phone_out
    }
    is_prod = (os.environ.get("FLASK_ENV") == "production") or (os.environ.get("RENDER") == "true")
    if not is_prod:
        res_payload["otp_code"] = otp

    return jsonify(res_payload), 201

@api_v1.route('/auth/resend-otp', methods=['POST'])
def resend_otp():
    """Universal resend endpoint for both Registration and Forgot Password."""
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()

    if not identifier:
        return jsonify({"success": False, "error": "Identifier is required"}), 400

    client_ip = _get_client_ip()
    if check_security_rate_limit(f"resend_ip:{client_ip}", max_attempts=25, window_seconds=600):
        return jsonify({"success": False, "error": "Too many requests from this network. Please wait a few minutes."}), 429
    record_security_failed_attempt(f"resend_ip:{client_ip}")

    if check_security_rate_limit(f"resend_otp:{identifier}", max_attempts=8, window_seconds=600):
        return jsonify({"success": False, "error": "Too many OTP resend requests. Please wait a few minutes."}), 429
    record_security_failed_attempt(f"resend_otp:{identifier}")

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(cursor, identifier, "id, name, email, phone")
        if not user:
            return jsonify({"success": False, "error": "No account found with this email or mobile number."}), 404

        user_dict = dict(user)
        otp = generate_otp()
        otp_expiry = (datetime.utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

        cursor.execute("""
            UPDATE users SET otp_code = ?, otp_expires_at = ? WHERE id = ?
        """, (otp, otp_expiry, user_dict["id"]))
        conn.commit()
    finally:
        conn.close()

    otp_service.dispatch_otp(identifier, otp, user_dict.get("name", "User"), flow_type="RESEND_OTP", ip_address=client_ip)

    res_payload = {
        "success": True,
        "message": "A fresh 6-digit verification code has been dispatched."
    }
    if current_app.config.get("TESTING") or os.environ.get("FLASK_ENV") == "testing":
        res_payload["otp_code"] = otp

    return jsonify(res_payload), 200

# ==================================================
# Forgot Password & Account Recovery Endpoints
# ==================================================

@api_v1.route('/auth/forgot-password/send-otp', methods=['POST'])
def forgot_password_send_otp():
    """
    Step 1 of Forgot Password:
    Dispatches 6-digit verification code to user's registered Email or Phone.
    """
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()

    if not identifier:
        return jsonify({"success": False, "error": "Email address is required"}), 400

    client_ip = _get_client_ip()
    if check_security_rate_limit(f"fp_ip:{client_ip}", max_attempts=25, window_seconds=600):
        return jsonify({"success": False, "error": "Too many recovery requests from this network. Please wait a few minutes."}), 429
    record_security_failed_attempt(f"fp_ip:{client_ip}")

    if check_security_rate_limit(f"fp_send:{identifier}", max_attempts=8, window_seconds=600):
        return jsonify({"success": False, "error": "Too many recovery requests. Please wait a few minutes."}), 429
    record_security_failed_attempt(f"fp_send:{identifier}")

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(cursor, identifier, "id, name, email, phone")
        if not user:
            return jsonify({"success": False, "error": "No account found with this email address."}), 404

        user_dict = dict(user)
        otp = generate_otp()
        otp_expiry = (datetime.utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

        cursor.execute("""
            UPDATE users SET otp_code = ?, otp_expires_at = ? WHERE id = ?
        """, (otp, otp_expiry, user_dict["id"]))
        conn.commit()
    finally:
        conn.close()

    dispatch_info = otp_service.dispatch_otp(identifier, otp, user_dict.get("name", "User"), flow_type="FORGOT_PASSWORD", ip_address=client_ip)
    channel_name = "email inbox" if dispatch_info["channel"] == "EMAIL" else "mobile phone (SMS)"

    return jsonify({
        "success": True,
        "message": f"A 6-digit verification code has been dispatched to your {channel_name}.",
        "identifier": identifier,
        "channel": dispatch_info["channel"]
    }), 200

@api_v1.route('/auth/forgot-password/verify-otp', methods=['POST'])
def forgot_password_verify_otp():
    """
    Step 2 of Forgot Password:
    Validates OTP and returns a short-lived signed reset_token for reliable Step 3 completion.
    """
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()
    otp = (data.get("otp") or data.get("otp_code") or "").strip()

    if not identifier or not otp:
        return jsonify({"success": False, "error": "Identifier and OTP code are required"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(cursor, identifier, "id, name, email, phone, password, otp_code, otp_expires_at")
        if not user:
            return jsonify({"success": False, "error": "User not found"}), 404

        user_dict = dict(user)

        if check_security_rate_limit(f"fp_otp:{user_dict['id']}", max_attempts=5, window_seconds=900):
            return jsonify({"success": False, "error": "Too many failed attempts. Security lockout active for 15 minutes."}), 429

        if user_dict.get("otp_expires_at"):
            try:
                exp_str = str(user_dict["otp_expires_at"])[:19]
                exp_dt = datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S")
                if datetime.utcnow() > exp_dt:
                    return jsonify({"success": False, "error": "Verification code has expired. Please request a new code."}), 400
            except Exception:
                pass

        stored_otp = str(user_dict.get("otp_code") or "").strip()
        if not stored_otp or not hmac.compare_digest(stored_otp, otp):
            record_security_failed_attempt(f"fp_otp:{user_dict['id']}")
            return jsonify({"success": False, "error": "Invalid verification code. Please check and try again."}), 400

        clear_security_failed_attempts(f"fp_otp:{user_dict['id']}")
        now = datetime.utcnow()
        reset_token = jwt.encode(
            {
                "sub": str(user_dict["id"]),
                "identifier": identifier,
                "otp": otp,
                "pwd_fp": str(user_dict.get("password") or "")[-16:],
                "purpose": "forgot_password_reset",
                "iat": now,
                "exp": now + timedelta(minutes=15),
            },
            JWT_SECRET,
            algorithm=JWT_ALGORITHM,
        )
    finally:
        conn.close()

    otp_service.log_otp_verified(identifier, flow_type="FORGOT_PASSWORD", ip_address=_get_client_ip())

    return jsonify({
        "success": True,
        "reset_token": reset_token,
        "message": "OTP verified successfully. You may now create your new password."
    }), 200

@api_v1.route('/auth/forgot-password/reset', methods=['POST'])
def forgot_password_reset():
    """
    Step 3 of Forgot Password:
    Validates signed reset_token (or active OTP), sets new password, and logs user in cleanly.
    """
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()
    otp = (data.get("otp") or data.get("otp_code") or "").strip()
    reset_token = (data.get("reset_token") or "").strip()
    new_password = data.get("new_password") or ""
    confirm_password = data.get("confirm_password") or ""

    if not identifier or (not otp and not reset_token):
        return jsonify({"success": False, "error": "Email and verification code are required"}), 400
    if len(new_password) < 6:
        return jsonify({"success": False, "error": "Password must be at least 6 characters"}), 400
    if new_password != confirm_password:
        return jsonify({"success": False, "error": "Passwords do not match. Please re-enter."}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(
            cursor, identifier, "id, name, email, phone, password, currency_symbol, otp_code, otp_expires_at"
        )
        if not user:
            return jsonify({"success": False, "error": "User not found"}), 404

        user_dict = dict(user)

        if check_security_rate_limit(f"fp_otp:{user_dict['id']}", max_attempts=5, window_seconds=900):
            return jsonify({"success": False, "error": "Too many failed attempts. Security lockout active for 15 minutes."}), 429

        token_authorized = False
        if reset_token:
            try:
                rp = jwt.decode(reset_token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
                cur_fp = str(user_dict.get("password") or "")[-16:]
                if (
                    rp.get("purpose") == "forgot_password_reset"
                    and rp.get("sub") == str(user_dict["id"])
                    and hmac.compare_digest(str(rp.get("pwd_fp") or ""), cur_fp)
                ):
                    token_authorized = True
            except Exception:
                token_authorized = False

        stored_otp = str(user_dict.get("otp_code") or "").strip()
        otp_authorized = False
        if otp and stored_otp and hmac.compare_digest(stored_otp, otp):
            exp_str = user_dict.get("otp_expires_at")
            if exp_str:
                try:
                    exp_dt = datetime.strptime(str(exp_str)[:19], "%Y-%m-%d %H:%M:%S")
                    if datetime.utcnow() <= exp_dt:
                        otp_authorized = True
                except Exception:
                    otp_authorized = False
            else:
                otp_authorized = True

        if not token_authorized and not otp_authorized:
            record_security_failed_attempt(f"fp_otp:{user_dict['id']}")
            return jsonify({"success": False, "error": "Verification expired or invalid. Please request a fresh code."}), 400

        clear_security_failed_attempts(f"fp_otp:{user_dict['id']}")
        hashed_pwd = generate_password_hash(new_password, method="pbkdf2:sha256:150000")
        cursor.execute("""
            UPDATE users SET password = ?, otp_code = NULL, otp_expires_at = NULL, is_verified = 1,
            last_login_at = CURRENT_TIMESTAMP, last_active_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (hashed_pwd, user_dict["id"]))
        conn.commit()

        access_token, refresh_token = generate_tokens(user_dict["id"])
        bootstrap = _safe_bootstrap_payload(user_dict["id"], conn=conn)
    except Exception as rst_err:
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({"success": False, "error": f"Could not update password ({type(rst_err).__name__}). Please try again."}), 500
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "message": "Password reset successful! Logging you in...",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user": {
            "id": user_dict["id"],
            "name": user_dict["name"],
            "email": user_dict["email"],
            "phone": user_dict["phone"],
            "currency_symbol": user_dict["currency_symbol"]
        },
        "bootstrap": bootstrap
    }), 200

@api_v1.route('/auth/verify-otp', methods=['POST'])
def verify_registration_otp():
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()
    otp = (data.get("otp") or data.get("otp_code") or "").strip()

    if not identifier or not otp:
        return jsonify({"success": False, "error": "Identifier and OTP code are required"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(
            cursor, identifier, "id, name, email, phone, currency_symbol, otp_code, otp_expires_at"
        )
        if not user:
            return jsonify({"success": False, "error": "User not found"}), 404

        user = dict(user)

        if check_security_rate_limit(f"otp_reg:{user['id']}", max_attempts=5, window_seconds=900):
            return jsonify({"success": False, "error": "Too many failed attempts. Security lockout active for 15 minutes."}), 429

        if user.get("otp_expires_at"):
            try:
                exp_str = str(user["otp_expires_at"])[:19]
                exp_dt = datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S")
                if datetime.utcnow() > exp_dt:
                    return jsonify({"success": False, "error": "Verification OTP has expired. Please request a new code."}), 400
            except Exception:
                pass

        stored_reg_otp = str(user.get("otp_code") or "").strip()
        if not stored_reg_otp or not hmac.compare_digest(stored_reg_otp, otp):
            record_security_failed_attempt(f"otp_reg:{user['id']}")
            return jsonify({"success": False, "error": "Invalid OTP code. Please check and re-enter."}), 400

        clear_security_failed_attempts(f"otp_reg:{user['id']}")

        cursor.execute("""
            UPDATE users SET is_verified = 1, otp_code = NULL, otp_expires_at = NULL,
            last_login_at = CURRENT_TIMESTAMP, last_active_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (user["id"],))
        conn.commit()
        otp_service.log_otp_verified(identifier, flow_type="LEGACY_SIGNUP", ip_address=_get_client_ip())

        access_token, refresh_token = generate_tokens(user["id"])
        bootstrap = _safe_bootstrap_payload(user["id"], conn=conn)
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "message": "Account verified successfully!",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user": {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "phone": user["phone"],
            "currency_symbol": user["currency_symbol"]
        },
        "bootstrap": bootstrap
    }), 200

@api_v1.route('/auth/login', methods=['POST'])
def login():
    """
    Fast Password Login (returns JWT + full bootstrap payload on same pooled connection
    so the UI transitions straight into real balances & data with zero flash).
    """
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()
    password = data.get("password") or ""

    if not identifier or not password:
        return jsonify({"success": False, "error": "Email and password are required"}), 400

    client_ip = _get_client_ip()
    if check_security_rate_limit(f"login_ip:{client_ip}", max_attempts=40, window_seconds=900):
        return jsonify({"success": False, "error": "Too many login attempts from this network. Please wait 15 minutes."}), 429

    if check_security_rate_limit(f"login:{identifier}", max_attempts=15, window_seconds=900):
        return jsonify({"success": False, "error": "Too many failed login attempts. Please wait 15 minutes or reset your password."}), 429

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(
            cursor, identifier, "id, name, email, phone, password, is_verified, currency_symbol"
        )

        if not user or not user["password"] or not check_password_hash(user["password"], password):
            record_security_failed_attempt(f"login:{identifier}")
            record_security_failed_attempt(f"login_ip:{client_ip}")
            return jsonify({"success": False, "error": "Invalid email or password"}), 401

        clear_security_failed_attempts(f"login:{identifier}")
        clear_security_failed_attempts(f"login_ip:{client_ip}")
        user_dict = dict(user)
        require_2fa = data.get("require_2fa", False)

        if require_2fa:
            otp = generate_otp()
            otp_expiry = (datetime.utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")

            cursor.execute("""
                UPDATE users SET login_otp_code = ?, login_otp_expires_at = ? WHERE id = ?
            """, (otp, otp_expiry, user_dict["id"]))
            conn.commit()

            otp_service.dispatch_otp(identifier, otp, user_dict.get("name", "User"), flow_type="LOGIN_2FA", ip_address=client_ip)

            res_2fa = {
                "success": True,
                "require_otp": True,
                "message": "Login 2FA OTP sent to your registered contact.",
                "identifier": identifier
            }
            if not _is_production_env() or current_app.config.get("TESTING"):
                print(f"[SECURITY 2FA] Login OTP for user {identifier}: {otp}")
                res_2fa["otp_code"] = otp
            return jsonify(res_2fa), 200

        try:
            cursor.execute(
                "UPDATE users SET last_login_at = CURRENT_TIMESTAMP, last_active_at = CURRENT_TIMESTAMP WHERE id = ?",
                (user_dict["id"],)
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        access_token, refresh_token = generate_tokens(user_dict["id"])
        bootstrap = _safe_bootstrap_payload(user_dict["id"], conn=conn)
    except Exception as login_err:
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({"success": False, "error": f"Login error ({type(login_err).__name__}). Please try again."}), 500
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "require_otp": False,
        "message": "Login successful!",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user": {
            "id": user_dict["id"],
            "name": user_dict["name"],
            "email": user_dict["email"],
            "phone": user_dict["phone"],
            "currency_symbol": user_dict["currency_symbol"]
        },
        "bootstrap": bootstrap
    }), 200

@api_v1.route('/auth/login-verify-otp', methods=['POST'])
def login_verify_otp():
    """
    Step 2 of 2FA Login:
    Validates Login OTP and issues JWT tokens + bootstrap snapshot upon success.
    """
    data = request.get_json() or {}
    identifier = (data.get("identifier") or data.get("email") or data.get("phone") or "").strip().lower()
    otp = (data.get("otp") or data.get("otp_code") or "").strip()

    if not identifier or not otp:
        return jsonify({"success": False, "error": "Identifier and OTP are required"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        user = _lookup_user_by_identifier(
            cursor, identifier, "id, name, email, phone, currency_symbol, login_otp_code, login_otp_expires_at"
        )
        if not user:
            return jsonify({"success": False, "error": "User not found"}), 404

        user = dict(user)

        if check_security_rate_limit(f"otp_login:{user['id']}", max_attempts=5, window_seconds=900):
            return jsonify({"success": False, "error": "Too many failed login attempts. Security lockout active for 15 minutes."}), 429

        if user.get("login_otp_expires_at"):
            try:
                exp_str = str(user["login_otp_expires_at"])[:19]
                exp_dt = datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S")
                if datetime.utcnow() > exp_dt:
                    return jsonify({"success": False, "error": "Login 2FA OTP has expired. Please log in again."}), 400
            except Exception:
                pass

        stored_login_otp = str(user.get("login_otp_code") or "").strip()
        if not stored_login_otp or not hmac.compare_digest(stored_login_otp, otp):
            record_security_failed_attempt(f"otp_login:{user['id']}")
            return jsonify({"success": False, "error": "Invalid 2FA OTP code"}), 400

        clear_security_failed_attempts(f"otp_login:{user['id']}")

        cursor.execute("""
            UPDATE users SET login_otp_code = NULL, login_otp_expires_at = NULL,
            last_login_at = CURRENT_TIMESTAMP, last_active_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (user["id"],))
        conn.commit()
        otp_service.log_otp_verified(identifier, flow_type="LOGIN_2FA", ip_address=_get_client_ip())

        access_token, refresh_token = generate_tokens(user["id"])
        bootstrap = _safe_bootstrap_payload(user["id"], conn=conn)
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "message": "Authentication successful!",
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user": {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "phone": user["phone"],
            "currency_symbol": user["currency_symbol"]
        },
        "bootstrap": bootstrap
    }), 200


@api_v1.route('/auth/refresh', methods=['POST'])
def refresh_auth_session():
    """
    Rolling silent session renewal:
    Exchanges a valid 60-day refresh_token for a fresh 7-day access_token and fresh 60-day refresh_token
    so users remain seamlessly signed in across server restarts, app updates, and long-term usage.
    """
    client_ip = _get_client_ip()
    if check_security_rate_limit(f"refresh_ip:{client_ip}", max_attempts=25, window_seconds=300):
        return jsonify({"success": False, "error": "Too many refresh attempts. Please sign in again."}), 429

    data = request.get_json() or {}
    refresh_tok = (data.get("refresh_token") or "").strip()
    if not refresh_tok:
        return jsonify({"success": False, "error": "Refresh token is required"}), 400

    conn = None
    try:
        payload = jwt.decode(refresh_tok, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "refresh":
            record_security_failed_attempt(f"refresh_ip:{client_ip}")
            return jsonify({"success": False, "error": "Invalid refresh token"}), 401
        user_id = int(payload.get("sub"))

        conn = database.get_db_connection()
        user = conn.execute(
            "SELECT id, name, email, phone, currency_symbol, is_verified FROM users WHERE id = ?",
            (user_id,)
        ).fetchone()
        if not user:
            record_security_failed_attempt(f"refresh_ip:{client_ip}")
            return jsonify({"success": False, "error": "User does not exist"}), 401

        try:
            cur = conn.cursor()
            cur.execute("UPDATE users SET last_active_at = CURRENT_TIMESTAMP WHERE id = ?", (user_id,))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    except jwt.ExpiredSignatureError:
        record_security_failed_attempt(f"refresh_ip:{client_ip}")
        return jsonify({"success": False, "error": "Session expired. Please log in again."}), 401
    except (jwt.InvalidTokenError, ValueError, TypeError):
        record_security_failed_attempt(f"refresh_ip:{client_ip}")
        return jsonify({"success": False, "error": "Invalid refresh token"}), 401
    except Exception as e:
        return jsonify({"success": False, "error": f"Token refresh failed ({type(e).__name__})"}), 500
    finally:
        if conn:
            conn.close()

    clear_security_failed_attempts(f"refresh_ip:{client_ip}")
    new_access, new_refresh = generate_tokens(user_id)
    return jsonify({
        "success": True,
        "access_token": new_access,
        "refresh_token": new_refresh,
        "user": dict(user)
    }), 200


@api_v1.route('/auth/upgrade-session', methods=['POST'])
@token_required
def upgrade_auth_session():
    """Upgrades an existing valid access-only client session to carry a rolling refresh_token."""
    new_access, new_refresh = generate_tokens(request.user["id"])
    return jsonify({
        "success": True,
        "access_token": new_access,
        "refresh_token": new_refresh
    }), 200


@api_v1.route('/auth/me', methods=['GET'])
@token_required
def get_current_user_profile():
    return jsonify({"success": True, "user": request.user}), 200

@api_v1.route('/auth/profile', methods=['GET', 'PUT', 'POST'])
@token_required
def update_user_profile():
    user_id = request.user["id"]
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()

        if request.method in ['PUT', 'POST']:
            data = request.get_json() or {}
            name = (data.get("name") or "").strip()
            phone = (data.get("phone") or "").strip()

            if not name:
                return jsonify({"success": False, "error": "Full Name is required"}), 400
            if len(name) > 100:
                return jsonify({"success": False, "error": "Name must be 100 characters or fewer"}), 400

            clean_phone = phone or None
            if clean_phone:
                cursor.execute("SELECT id FROM users WHERE phone = ? AND id != ?", (clean_phone, user_id))
                if cursor.fetchone():
                    return jsonify({"success": False, "error": "This phone number is already linked to another account."}), 400

            cursor.execute("UPDATE users SET name = ?, phone = ? WHERE id = ?", (name, clean_phone, user_id))
            conn.commit()

        cursor.execute("SELECT id, name, email, phone, currency_symbol, currency_code FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
        user_data = dict(row) if row else {"id": user_id, "name": request.user.get("name")}
    except Exception:
        conn.rollback()
        return jsonify({"success": False, "error": "Could not update profile. Please verify your details."}), 400
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "message": "Profile updated successfully" if request.method in ['PUT', 'POST'] else "Profile retrieved successfully",
        "user": user_data
    }), 200

# ==================================================

# 2. Multi-Account & Wallets Endpoints
# ==================================================

@api_v1.route('/accounts', methods=['GET'])
@token_required
def list_accounts():
    user_id = request.user["id"]
    summary = database.get_net_worth_summary(user_id)
    return jsonify({"success": True, "data": summary}), 200

@api_v1.route('/accounts', methods=['POST'])
@token_required
def create_account():
    user_id = request.user["id"]
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    account_type = (data.get("account_type") or "BANK").upper()
    try:
        initial_balance = round(float(data.get("initial_balance", 0.0)), 2)
        credit_limit = round(float(data.get("credit_limit", 0.0)), 2)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Initial balance and credit limit must be valid numbers"}), 400
    color_hex = data.get("color_hex", "#4F46E5")
    icon = data.get("icon", "account_balance")

    if not name:
        return jsonify({"success": False, "error": "Account name is required"}), 400
    if len(name) > 80:
        return jsonify({"success": False, "error": "Account name must be 80 characters or fewer"}), 400
    if account_type not in ['CASH', 'BANK', 'CREDIT_CARD', 'SAVINGS', 'OTHER']:
        return jsonify({"success": False, "error": "Invalid account type"}), 400

    account_id = database.add_user_account(
        user_id=user_id,
        name=name,
        account_type=account_type,
        initial_balance=initial_balance,
        credit_limit=credit_limit,
        color_hex=color_hex,
        icon=icon
    )
    return jsonify({
        "success": True,
        "message": "Account created successfully",
        "account_id": account_id
    }), 201

@api_v1.route('/accounts/<int:acc_id>', methods=['GET'])
@token_required
def get_account_statement(acc_id):
    user_id = request.user["id"]
    detail = database.get_account_detail(user_id, acc_id)
    if not detail:
        return jsonify({"success": False, "error": "Account not found"}), 404

    # Fetch recent transactions for this account
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT t.id, t.transaction_type, t.amount, t.date, t.note,
                   c.name as category_name, c.icon as category_icon, c.color_hex as category_color,
                   a.name as account_name, ta.name as target_account_name
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.target_account_id = ta.id
            WHERE t.user_id = ? AND (t.account_id = ? OR t.target_account_id = ?)
            ORDER BY t.date DESC, t.id DESC LIMIT 30
        """, (user_id, acc_id, acc_id))
        txs = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    detail["transactions"] = txs
    return jsonify({"success": True, "account": detail}), 200

@api_v1.route('/accounts/<int:acc_id>', methods=['PUT'])
@token_required
def update_account(acc_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    new_name = data.get("name")
    if new_name is not None:
        new_name = str(new_name).strip()
        if not new_name or len(new_name) > 80:
            return jsonify({"success": False, "error": "Account name must be 1 to 80 characters"}), 400
    credit_limit = data.get("credit_limit")
    if credit_limit is not None:
        try:
            credit_limit = round(float(credit_limit), 2)
            if credit_limit < 0:
                return jsonify({"success": False, "error": "Credit limit cannot be negative"}), 400
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid credit limit value"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE accounts
            SET name = COALESCE(?, name),
                color_hex = COALESCE(?, color_hex),
                icon = COALESCE(?, icon),
                credit_limit = COALESCE(?, credit_limit)
            WHERE id = ? AND user_id = ?
        """, (new_name, data.get("color_hex"), data.get("icon"), credit_limit, acc_id, user_id))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "message": "Account updated successfully"}), 200

@api_v1.route('/accounts/<int:acc_id>/reconcile', methods=['POST'])
@token_required
def reconcile_account(acc_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    actual_bal = data.get("actual_balance")
    if actual_bal is None:
        return jsonify({"success": False, "error": "Actual balance is required"}), 400
    try:
        actual_bal = float(actual_bal)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Actual balance must be a valid number"}), 400

    result = database.reconcile_account_balance(user_id, acc_id, actual_bal)
    if not result:
        return jsonify({"success": False, "error": "Account not found"}), 404
    return jsonify({"success": True, "data": result}), 200

# ==================================================
# 3. Categories & Subcategories Endpoints
# ==================================================

def _enrich_category_visual(cat: dict) -> dict:
    """Fills missing image_url/icon/color_hex for categories without modifying existing persisted images."""
    if not cat.get("image_url"):
        vis = category_visuals.resolve_category_visual_fast(cat.get("name", ""), cat.get("type", "EXPENSE"))
        if vis.get("image_url"):
            cat["image_url"] = vis["image_url"]
        if cat.get("icon") in (None, "", "category", "tag") and vis.get("icon"):
            cat["icon"] = vis["icon"]
            cat["color_hex"] = vis["color_hex"]
    return cat


def _enrich_tx_visual(tx: dict) -> dict:
    """Ensures transaction rows include category_image cleanly."""
    if tx.get("category_name") and not tx.get("category_image"):
        vis = category_visuals.resolve_category_visual_fast(
            tx["category_name"],
            tx.get("transaction_type", "EXPENSE")
        )
        if vis.get("image_url"):
            tx["category_image"] = vis["image_url"]
    return tx


@api_v1.route('/categories', methods=['GET'])
@token_required
def get_categories():
    user_id = request.user["id"]
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()

        # Fetch Categories (System defaults + user custom, excluding user-deleted)
        cursor.execute("""
            SELECT id, name, type, icon, color_hex, image_url, is_default
            FROM categories
            WHERE (user_id IS NULL OR user_id = ?)
              AND id NOT IN (SELECT category_id FROM user_hidden_categories WHERE user_id = ?)
            ORDER BY is_default DESC, name ASC
        """, (user_id, user_id))
        cats = [dict(c) for c in cursor.fetchall()]

        # High-performance batch fetch for subcategories (1 single query instead of 16 queries)
        cat_ids = [c["id"] for c in cats]
        subcats_by_cat = {c["id"]: [] for c in cats}
        if cat_ids:
            placeholders = ",".join("?" for _ in cat_ids)
            params = list(cat_ids) + [user_id]
            cursor.execute(f"""
                SELECT id, category_id, name 
                FROM subcategories 
                WHERE category_id IN ({placeholders})
                  AND id NOT IN (SELECT subcategory_id FROM user_hidden_subcategories WHERE user_id = ?)
                ORDER BY name ASC
            """, tuple(params))
            for s in cursor.fetchall():
                s_dict = dict(s)
                c_id = s_dict["category_id"]
                if c_id in subcats_by_cat:
                    subcats_by_cat[c_id].append({"id": s_dict["id"], "name": s_dict["name"]})

        for cat in cats:
            cat["subcategories"] = subcats_by_cat.get(cat["id"], [])
            _enrich_category_visual(cat)
    finally:
        conn.close()

    expenses = [c for c in cats if c["type"] == 'EXPENSE']
    incomes = [c for c in cats if c["type"] == 'INCOME']

    return jsonify({
        "success": True,
        "categories": {
            "expense": expenses,
            "income": incomes
        }
    }), 200

@api_v1.route('/categories/suggest-visual', methods=['GET'])
@token_required
def suggest_category_visual():
    name = (request.args.get("name") or "").strip()
    cat_type = (request.args.get("type") or "EXPENSE").upper()
    if cat_type not in ("EXPENSE", "INCOME"):
        cat_type = "EXPENSE"
    visual = category_visuals.resolve_category_visual(name, cat_type, allow_ai=True)
    return jsonify({"success": True, "visual": visual}), 200

@api_v1.route('/categories/<int:cat_id>', methods=['DELETE'])
@token_required
def delete_category(cat_id):
    user_id = request.user["id"]
    try:
        success = database.delete_user_category(user_id, cat_id)
        if success:
            return jsonify({"success": True, "message": "Category deleted successfully"}), 200
        return jsonify({"success": False, "error": "Category not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@api_v1.route('/subcategories/<int:sub_id>', methods=['DELETE'])
@token_required
def delete_subcategory(sub_id):
    user_id = request.user["id"]
    try:
        success = database.delete_user_subcategory(user_id, sub_id)
        if success:
            return jsonify({"success": True, "message": "Subcategory deleted successfully"}), 200
        return jsonify({"success": False, "error": "Subcategory not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@api_v1.route('/categories', methods=['POST'])
@token_required
def create_category():
    user_id = request.user["id"]
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "error": "Category name is required"}), 400

    cat_type = (data.get("type") or "EXPENSE").upper()
    if cat_type not in ("EXPENSE", "INCOME"):
        cat_type = "EXPENSE"

    resolved = category_visuals.resolve_category_visual(name, cat_type, allow_ai=True)
    raw_icon = (data.get("icon") or "").strip()
    raw_color = (data.get("color_hex") or "").strip()
    raw_img = (data.get("image_url") or "").strip()

    # Only honor explicit frontend image if it is a verified Unsplash CDN URL; otherwise use server semantic resolution
    if raw_img.startswith("https://images.unsplash.com/"):
        image_url = raw_img
    else:
        image_url = resolved.get("image_url") or ""

    icon = resolved["icon"] if (not raw_icon or raw_icon in ("category", "tag", "sell")) and resolved.get("icon") else (raw_icon or "category")
    color_hex = resolved["color_hex"] if (not raw_color or raw_color in ("#10B981", "#6B7280", "#6366F1")) and resolved.get("color_hex") else (raw_color or "#10B981")

    cat_id = database.create_user_category(user_id, name, cat_type, icon, color_hex, image_url=image_url)
    new_cat = {
        "id": cat_id,
        "user_id": user_id,
        "name": name,
        "type": cat_type,
        "icon": icon,
        "color_hex": color_hex,
        "image_url": image_url or None,
        "visual_label": resolved.get("label"),
        "is_default": 0,
        "subcategories": []
    }
    return jsonify({"success": True, "category": new_cat}), 201

@api_v1.route('/categories/<int:cat_id>/subcategories', methods=['POST'])
@token_required
def create_subcategory(cat_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "error": "Subcategory name is required"}), 400

    sub_id = database.create_subcategory(cat_id, name, user_id=user_id)
    if sub_id is None:
        return jsonify({"success": False, "error": "Category not found"}), 404
    new_sub = {
        "id": sub_id,
        "category_id": cat_id,
        "name": name
    }
    return jsonify({"success": True, "subcategory": new_sub}), 201

# ==================================================
# 4. Transactions Ledger (Expense, Income, Transfer)
# ==================================================

@api_v1.route('/transactions', methods=['GET'])
@token_required
def get_transactions():
    user_id = request.user["id"]
    t_type = request.args.get("type")
    account_id = request.args.get("account_id")
    category_id = request.args.get("category_id")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    search = request.args.get("search")
    try:
        limit = max(1, min(200, int(request.args.get("limit", 50))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "limit and offset must be valid integers"}), 400

    query = """
        SELECT t.id, t.user_id, t.account_id, t.target_account_id, t.category_id, t.subcategory_id,
               t.transaction_type, t.amount, t.date, t.note, t.tag, t.is_recurring,
               a.name as account_name, a.color_hex as account_color,
               ta.name as target_account_name,
               c.name as category_name, c.icon as category_icon, c.color_hex as category_color,
               c.image_url as category_image,
               s.name as subcategory_name
        FROM transactions t
        LEFT JOIN accounts a ON t.account_id = a.id
        LEFT JOIN accounts ta ON t.target_account_id = ta.id
        LEFT JOIN categories c ON t.category_id = c.id
        LEFT JOIN subcategories s ON t.subcategory_id = s.id
        WHERE t.user_id = ?
    """
    params = [user_id]

    if t_type:
        query += " AND t.transaction_type = ?"
        params.append(t_type.upper())
    if account_id:
        query += " AND (t.account_id = ? OR t.target_account_id = ?)"
        params.extend([account_id, account_id])
    if category_id:
        query += " AND t.category_id = ?"
        params.append(category_id)
    if start_date:
        query += " AND t.date >= ?"
        params.append(start_date)
    if end_date:
        query += " AND t.date <= ?"
        params.append(end_date)
    if search:
        query += " AND (t.note LIKE ? OR c.name LIKE ? OR s.name LIKE ?)"
        term = f"%{search}%"
        params.extend([term, term, term])

    query += " ORDER BY t.date DESC, t.id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        transactions = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    for tx in transactions:
        tx["account_name"] = normalize_account_name(tx.get("account_name"))
        if tx.get("target_account_name"):
            tx["target_account_name"] = normalize_account_name(tx.get("target_account_name"))
        _enrich_tx_visual(tx)

    return jsonify({"success": True, "count": len(transactions), "transactions": transactions}), 200

@api_v1.route('/transactions', methods=['POST'])
@token_required
def create_transaction():
    user_id = request.user["id"]
    data = request.get_json() or {}

    try:
        client_uuid = data.get("client_uuid")
        tx_id = database.record_transaction(
            user_id=user_id,
            account_id=data.get("account_id"),
            transaction_type=str(data.get("transaction_type") or "EXPENSE").upper(),
            amount=data.get("amount"),
            date=data.get("date", date.today().strftime("%Y-%m-%d")),
            target_account_id=data.get("target_account_id"),
            category_id=data.get("category_id"),
            subcategory_id=data.get("subcategory_id"),
            note=data.get("note"),
            tag=data.get("tag"),
            is_recurring=1 if data.get("is_recurring") else 0,
            client_uuid=client_uuid
        )
        forecasting_engine.invalidate_forecast_cache(user_id)
        return jsonify({
            "success": True,
            "message": "Transaction recorded",
            "transaction_id": tx_id,
            "transaction": {"id": tx_id, "client_uuid": client_uuid}
        }), 201
    except (ValueError, TypeError) as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception:
        return jsonify({"success": False, "error": "Failed to record transaction. Please check inputs and try again."}), 500

@api_v1.route('/transactions/<int:tx_id>', methods=['DELETE'])
@token_required
def delete_transaction(tx_id):
    user_id = request.user["id"]
    success = database.delete_user_transaction(user_id, tx_id)
    if success:
        forecasting_engine.invalidate_forecast_cache(user_id)
        return jsonify({"success": True, "message": "Transaction deleted & balance restored"}), 200
    return jsonify({"success": False, "error": "Transaction not found"}), 404

@api_v1.route('/transactions/<int:tx_id>', methods=['GET'])
@token_required
def get_transaction_detail(tx_id):
    user_id = request.user["id"]
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT t.*, a.name as account_name, ta.name as target_account_name,
                   c.name as category_name, c.icon as category_icon, c.color_hex as category_color,
                   c.image_url as category_image, s.name as subcategory_name
            FROM transactions t
            LEFT JOIN accounts a ON t.account_id = a.id
            LEFT JOIN accounts ta ON t.target_account_id = ta.id
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN subcategories s ON t.subcategory_id = s.id
            WHERE t.id = ? AND t.user_id = ?
        """, (tx_id, user_id))
        tx = cursor.fetchone()
    finally:
        conn.close()
    if not tx:
        return jsonify({"success": False, "error": "Transaction not found"}), 404
    tx_dict = _enrich_tx_visual(dict(tx))
    return jsonify({"success": True, "transaction": tx_dict}), 200

@api_v1.route('/transactions/<int:tx_id>', methods=['PUT'])
@token_required
def update_transaction(tx_id):
    user_id = request.user["id"]
    data = request.get_json() or {}

    try:
        updated_id = database.update_user_transaction(
            user_id=user_id,
            transaction_id=tx_id,
            account_id=data.get("account_id"),
            transaction_type=str(data.get("transaction_type") or "EXPENSE").upper(),
            amount=data.get("amount"),
            date=data.get("date") or date.today().strftime("%Y-%m-%d"),
            target_account_id=data.get("target_account_id"),
            category_id=data.get("category_id"),
            subcategory_id=data.get("subcategory_id"),
            note=data.get("note"),
            tag=data.get("tag")
        )
        if not updated_id:
            return jsonify({"success": False, "error": "Transaction not found"}), 404
        forecasting_engine.invalidate_forecast_cache(user_id)
        return jsonify({"success": True, "message": "Transaction updated successfully", "transaction_id": updated_id}), 200
    except (ValueError, TypeError) as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception:
        return jsonify({"success": False, "error": "Failed to update transaction."}), 500

# ==================================================
# 5. Budgets Endpoints
# ==================================================

@api_v1.route('/budgets', methods=['GET'])
@token_required
def get_budgets():
    user_id = request.user["id"]
    today = date.today()
    month = int(request.args.get("month", today.month))
    year = int(request.args.get("year", today.year))

    conn = database.get_db_connection()
    cursor = conn.cursor()

    # Overall Monthly Budget
    cursor.execute("""
        SELECT amount FROM budgets
        WHERE user_id = ? AND month = ? AND year = ? AND (category_id IS NULL OR category_id = 0)
    """, (user_id, month, year))
    overall_row = cursor.fetchone()
    overall_budget = float(overall_row["amount"]) if overall_row else 0.0

    # Total MTD Expense
    pattern = f"{year:04d}-{month:02d}%"
    cursor.execute("""
        SELECT COALESCE(SUM(amount), 0.0) as total
        FROM transactions
        WHERE user_id = ? AND transaction_type = 'EXPENSE' AND date LIKE ?
    """, (user_id, pattern))
    total_spent = float(cursor.fetchone()["total"])

    utilization_pct = round((total_spent / overall_budget * 100), 1) if overall_budget > 0 else 0.0

    # Calculate Safe Daily Spending Cap
    days_in_month = calendar.monthrange(year, month)[1]
    days_remaining = max(1, days_in_month - today.day)
    remaining_budget = max(0.0, round(overall_budget - total_spent, 2))
    safe_daily_cap = round(remaining_budget / days_remaining, 2) if overall_budget > 0 else 0.0

    # Category-Specific Budgets (Batched single GROUP BY query - Zero N+1 overhead)
    cursor.execute("""
        SELECT b.id, b.category_id, b.amount, c.name as category_name, c.icon as category_icon, c.color_hex as category_color
        FROM budgets b
        JOIN categories c ON b.category_id = c.id
        WHERE b.user_id = ? AND b.month = ? AND b.year = ?
    """, (user_id, month, year))
    cat_budget_rows = cursor.fetchall()

    cat_spent_map = {}
    if cat_budget_rows:
        cursor.execute("""
            SELECT category_id, COALESCE(SUM(amount), 0.0) as cat_spent
            FROM transactions
            WHERE user_id = ? AND date LIKE ? AND transaction_type = 'EXPENSE' AND category_id IS NOT NULL
            GROUP BY category_id
        """, (user_id, pattern))
        for sr in cursor.fetchall():
            cat_spent_map[sr["category_id"]] = float(sr["cat_spent"] or 0.0)

    category_budgets = []
    for cb in cat_budget_rows:
        cid = cb["category_id"]
        limit_amt = float(cb["amount"])
        cat_spent = cat_spent_map.get(cid, 0.0)
        cat_util = round((cat_spent / limit_amt * 100), 1) if limit_amt > 0 else 0.0

        category_budgets.append({
            "id": cb["id"],
            "category_id": cid,
            "category_name": cb["category_name"],
            "category_icon": cb["category_icon"],
            "category_color": cb["category_color"],
            "budget_limit": limit_amt,
            "spent": cat_spent,
            "remaining": max(0.0, round(limit_amt - cat_spent, 2)),
            "utilization_pct": cat_util,
            "is_exceeded": cat_spent > limit_amt
        })

    conn.close()

    return jsonify({
        "success": True,
        "data": {
            "month": month,
            "year": year,
            "overall_budget": overall_budget,
            "total_spent": total_spent,
            "remaining": remaining_budget,
            "days_remaining": days_remaining,
            "safe_daily_cap": safe_daily_cap,
            "utilization_pct": utilization_pct,
            "is_exceeded": total_spent > overall_budget if overall_budget > 0 else False,
            "category_budgets": category_budgets
        }
    }), 200

@api_v1.route('/budgets', methods=['POST'])
@token_required
def set_budget():
    user_id = request.user["id"]
    data = request.get_json() or {}
    try:
        month = int(data.get("month", date.today().month))
        year = int(data.get("year", date.today().year))
        amount = float(data.get("amount", 0.0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid budget month, year, or amount"}), 400
    if not (1 <= month <= 12) or not (2000 <= year <= 2100):
        return jsonify({"success": False, "error": "Invalid budget month or year"}), 400
    category_id = data.get("category_id") # None for overall

    if amount <= 0:
        return jsonify({"success": False, "error": "Budget amount must be positive"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        if category_id:
            cursor.execute("DELETE FROM budgets WHERE user_id = ? AND month = ? AND year = ? AND category_id = ?",
                           (user_id, month, year, category_id))
            cursor.execute("INSERT INTO budgets (user_id, category_id, month, year, amount) VALUES (?, ?, ?, ?, ?)",
                           (user_id, category_id, month, year, amount))
            new_budget_id = cursor.lastrowid
        else:
            cursor.execute("DELETE FROM budgets WHERE user_id = ? AND month = ? AND year = ? AND (category_id IS NULL OR category_id = 0)",
                           (user_id, month, year))
            cursor.execute("INSERT INTO budgets (user_id, category_id, month, year, amount) VALUES (?, NULL, ?, ?, ?)",
                           (user_id, month, year, amount))
            new_budget_id = cursor.lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    forecasting_engine.invalidate_forecast_cache(user_id)

    # Trigger predictive evaluation immediately so user receives alert/status
    threading.Thread(target=database.generate_predictive_notifications, args=(user_id,), daemon=True).start()

    return jsonify({"success": True, "message": "Budget set successfully", "budget_id": new_budget_id}), 200

@api_v1.route('/budgets/<int:budget_id>', methods=['DELETE'])
@token_required
def delete_budget_entry(budget_id):
    user_id = request.user["id"]
    conn = database.get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT category_id FROM budgets WHERE id = ? AND user_id = ?", (budget_id, user_id))
    b_row = cursor.fetchone()
    if not b_row:
        conn.close()
        return jsonify({"success": False, "error": "Budget entry not found"}), 404

    cat_id = b_row["category_id"]
    cursor.execute("DELETE FROM budgets WHERE id = ? AND user_id = ?", (budget_id, user_id))
    affected = cursor.rowcount

    # Clean up corresponding unread notifications & alerts
    if cat_id:
        cursor.execute("DELETE FROM notifications WHERE user_id = ? AND category_id = ?", (user_id, cat_id))
    else:
        cursor.execute("DELETE FROM notifications WHERE user_id = ? AND (title LIKE '%Budget Overrun%' OR title LIKE '%Budget Threshold%')", (user_id,))
        cursor.execute("DELETE FROM financial_alerts WHERE user_id = ? AND alert_type IN ('BUDGET_OVERRUN', 'BUDGET_80')", (user_id,))

    conn.commit()
    conn.close()
    forecasting_engine.invalidate_forecast_cache(user_id)
    return jsonify({"success": True, "message": "Budget limit removed"}), 200

@api_v1.route('/budgets/category/<int:category_id>', methods=['DELETE'])
@token_required
def delete_budget_by_category(category_id):
    """Fallback idempotent delete by category_id for current or specified month/year."""
    user_id = request.user["id"]
    today = date.today()
    month = int(request.args.get("month", today.month))
    year = int(request.args.get("year", today.year))
    conn = database.get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM budgets WHERE user_id = ? AND category_id = ? AND month = ? AND year = ?",
        (user_id, category_id, month, year)
    )
    affected = cursor.rowcount
    # Clean up notifications for this category
    cursor.execute("DELETE FROM notifications WHERE user_id = ? AND category_id = ?", (user_id, category_id))
    conn.commit()
    conn.close()
    forecasting_engine.invalidate_forecast_cache(user_id)
    return jsonify({"success": True, "deleted": affected, "message": "Category budget limit removed"}), 200

@api_v1.route('/budgets/overall', methods=['DELETE'])
@token_required
def delete_overall_budget():
    """Deletes overall monthly budget and purges any over-budget alerts."""
    user_id = request.user["id"]
    today = date.today()
    try:
        month = int(request.args.get("month", today.month))
        year = int(request.args.get("year", today.year))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid month or year"}), 400
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM budgets WHERE user_id = ? AND (category_id IS NULL OR category_id = 0) AND month = ? AND year = ?",
            (user_id, month, year)
        )
        affected = cursor.rowcount
        cursor.execute("""
            DELETE FROM notifications 
            WHERE user_id = ? AND (title LIKE '%Budget Overrun%' OR title LIKE '%Budget Threshold%')
        """, (user_id,))
        cursor.execute("""
            DELETE FROM financial_alerts 
            WHERE user_id = ? AND alert_type IN ('BUDGET_OVERRUN', 'BUDGET_80')
        """, (user_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return jsonify({"success": True, "deleted": affected, "message": "Overall monthly budget removed"}), 200

def calculate_next_recurrence_date(current_date_str: str, frequency: str = "MONTHLY", due_day: int = 1) -> str:
    """Calculates next recurrence date advancing weekly, monthly, or yearly."""
    try:
        curr_dt = datetime.strptime(str(current_date_str)[:10], "%Y-%m-%d").date()
    except Exception:
        curr_dt = date.today()

    freq = (frequency or "MONTHLY").upper()
    if freq == 'WEEKLY':
        new_date = curr_dt + timedelta(days=7)
    elif freq == 'YEARLY':
        try:
            new_date = curr_dt.replace(year=curr_dt.year + 1)
        except ValueError:
            new_date = curr_dt.replace(year=curr_dt.year + 1, day=28)
    else:  # Default MONTHLY
        month = curr_dt.month + 1
        year = curr_dt.year
        if month > 12:
            month = 1
            year += 1
        max_days = calendar.monthrange(year, month)[1]
        target_day = min(due_day if due_day > 0 else curr_dt.day, max_days)
        new_date = date(year, month, target_day)

    return new_date.strftime("%Y-%m-%d")

# ==================================================
# 5b. Recurring Bills & Subscriptions Endpoints (Phase 2 Tracker)
# ==================================================

@api_v1.route('/recurring', methods=['GET'])
@token_required
def get_recurring_bills():
    user_id = request.user["id"]
    today = date.today()
    include_inactive = request.args.get("include_inactive", "false").lower() == "true"

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        query = """
            SELECT r.*, a.name as account_name, a.color_hex as account_color,
                   c.name as category_name, c.icon as category_icon, c.color_hex as category_color
            FROM recurring_bills r
            LEFT JOIN accounts a ON r.account_id = a.id
            LEFT JOIN categories c ON r.category_id = c.id
            WHERE r.user_id = ?
        """
        params = [user_id]
        if not include_inactive:
            query += " AND r.is_active = 1"
        query += " ORDER BY r.next_due_date ASC, r.due_day ASC"

        cursor.execute(query, params)
        rows = cursor.fetchall()
    finally:
        conn.close()

    bills = []
    for r in rows:
        b = dict(r)
        due_str = b.get("next_due_date")
        if due_str:
            try:
                due_date_obj = datetime.strptime(str(due_str)[:10], "%Y-%m-%d").date()
                days_until = (due_date_obj - today).days
            except Exception:
                days_until = 0
        else:
            days_until = 0

        if b.get("is_active") == 0:
            status = "PAUSED"
        elif days_until < 0:
            status = "OVERDUE"
        elif days_until <= 3:
            status = "DUE_SOON"
        else:
            status = "UPCOMING"

        b["days_until_due"] = days_until
        b["status"] = status
        bills.append(b)

    return jsonify({"success": True, "count": len(bills), "bills": bills}), 200

@api_v1.route('/recurring', methods=['POST'])
@token_required
def create_recurring_bill():
    user_id = request.user["id"]
    data = request.get_json() or {}
    title = (data.get("title") or "").strip()
    try:
        amount = round(float(data.get("amount", 0.0)), 2)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid bill amount"}), 400
    frequency = (data.get("frequency") or "MONTHLY").upper()
    if frequency not in ("WEEKLY", "MONTHLY", "YEARLY"):
        return jsonify({"success": False, "error": "Invalid frequency (use WEEKLY, MONTHLY, or YEARLY)"}), 400
    account_id = data.get("account_id")
    category_id = data.get("category_id")

    if not title or amount <= 0:
        return jsonify({"success": False, "error": "Title and positive amount required"}), 400

    specified_date = data.get("next_due_date")
    try:
        if specified_date:
            next_date = str(specified_date)[:10]
            try:
                due_day = datetime.strptime(next_date, "%Y-%m-%d").day
            except Exception:
                due_day = max(1, min(31, int(data.get("due_day", date.today().day))))
        else:
            due_day = max(1, min(31, int(data.get("due_day", date.today().day))))
            next_date = date.today().replace(day=min(due_day, 28)).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid due_day"}), 400

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO recurring_bills (user_id, account_id, category_id, title, amount, frequency, due_day, next_due_date, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """, (user_id, account_id, category_id, title, amount, frequency, due_day, next_date))
        bill_id = cursor.lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "message": f"Recurring bill '{title}' tracked",
        "bill_id": bill_id,
        "next_due_date": next_date
    }), 201

@api_v1.route('/recurring/<int:bill_id>', methods=['PUT'])
@token_required
def update_recurring_bill(bill_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM recurring_bills WHERE id = ? AND user_id = ?", (bill_id, user_id))
        bill = cursor.fetchone()
        if not bill:
            return jsonify({"success": False, "error": "Recurring bill not found"}), 404

        b = dict(bill)
        title = str(data.get("title", b["title"]) or "").strip()
        try:
            amount = round(float(data.get("amount", b["amount"])), 2)
            is_active = int(data.get("is_active", b["is_active"]))
        except (ValueError, TypeError):
            return jsonify({"success": False, "error": "Invalid amount or status"}), 400
        if not title or amount <= 0:
            return jsonify({"success": False, "error": "Title and positive amount required"}), 400
        frequency = str(data.get("frequency", b["frequency"]) or "MONTHLY").upper()
        if frequency not in ("WEEKLY", "MONTHLY", "YEARLY"):
            return jsonify({"success": False, "error": "Invalid frequency"}), 400
        next_due_date = data.get("next_due_date", b["next_due_date"])
        account_id = data.get("account_id", b["account_id"])
        category_id = data.get("category_id", b["category_id"])

        cursor.execute("""
            UPDATE recurring_bills
            SET title = ?, amount = ?, frequency = ?, next_due_date = ?, account_id = ?, category_id = ?, is_active = ?
            WHERE id = ? AND user_id = ?
        """, (title, amount, frequency, next_due_date, account_id, category_id, is_active, bill_id, user_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return jsonify({"success": True, "message": "Recurring bill updated"}), 200

@api_v1.route('/recurring/<int:bill_id>/pay', methods=['POST'])
@token_required
def pay_recurring_bill(bill_id):
    """
    Marks a recurring bill as paid:
    1. Generates an EXPENSE transaction in the ledger.
    2. Advances next_due_date to the next cycle (Weekly, Monthly, Yearly).
    """
    user_id = request.user["id"]
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM recurring_bills WHERE id = ? AND user_id = ?", (bill_id, user_id))
        bill = cursor.fetchone()

        if not bill:
            return jsonify({"success": False, "error": "Recurring bill not found"}), 404

        b = dict(bill)
        acc_id = b["account_id"]
        if not acc_id:
            accs = database.get_user_accounts(user_id)
            acc_id = accs[0]["id"] if accs else 1

        # Record the expense transaction
        tx_id = database.record_transaction(
            user_id=user_id,
            account_id=acc_id,
            transaction_type='EXPENSE',
            amount=b["amount"],
            date=date.today().strftime("%Y-%m-%d"),
            category_id=b["category_id"],
            note=f"Recurring Bill: {b['title']}",
            tag="#recurring"
        )

        # Advance next_due_date to next cycle
        new_due_date = calculate_next_recurrence_date(b["next_due_date"], b["frequency"], b["due_day"])
        cursor.execute("UPDATE recurring_bills SET next_due_date = ?, auto_paid = 1 WHERE id = ? AND user_id = ?", (new_due_date, bill_id, user_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "message": f"Paid ₹{b['amount']:.2f} for {b['title']}. Next due date advanced to {new_due_date}.",
        "transaction_id": tx_id,
        "next_due_date": new_due_date
    }), 200

@api_v1.route('/recurring/<int:bill_id>', methods=['DELETE'])
@token_required
def delete_recurring_bill(bill_id):
    user_id = request.user["id"]
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM recurring_bills WHERE id = ? AND user_id = ?", (bill_id, user_id))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "message": "Recurring bill deleted"}), 200

# ==================================================
# 6. Forecasting & Predictive Warnings Engine
# ==================================================

@api_v1.route('/forecast/month-end', methods=['GET'])
@token_required
def get_month_end_forecast():
    user_id = request.user["id"]
    target_date = request.args.get("date")
    result = forecasting_engine.calculate_month_end_forecast(user_id, target_date=target_date)
    return jsonify({"success": True, "forecast": result}), 200

@api_v1.route('/forecast', methods=['GET'])
@token_required
def get_forecast_v2():
    user_id = request.user["id"]
    target_date = request.args.get("date")
    fc = forecasting_engine.calculate_month_end_forecast(user_id, target_date=target_date)
    return jsonify({
        "success": True,
        "current_spend": fc["mtd_actual_spend"],
        "budget": fc["budget"],
        "remaining_budget": fc["remaining_budget"],
        "projected_month_end": fc["projected_month_end_spend"],
        "safe_daily_spend": fc["safe_daily_spend"],
        "days_elapsed": fc["days_elapsed"],
        "days_remaining": fc["days_remaining"],
        "velocity": fc["daily_spending_velocity"],
        "budget_usage_percentage": fc["projected_budget_utilization_pct"],
        "risk_level": fc["risk_level"],
        "risk_reason": fc["risk_reason"],
        "confidence": fc["confidence"],
        "confidence_score": fc["confidence_score"],
        "confidence_reason": fc["confidence_reason"],
        "historical_baseline": fc["historical_baseline"],
        "category_forecasts": fc["category_forecasts"],
        "upcoming_recurring": fc["upcoming_recurring"],
        "recommendations": fc["recommendations"],
        "forecast": fc
    }), 200

@api_v1.route('/forecast/backtest', methods=['GET'])
@token_required
def get_forecast_backtest():
    user_id = request.user["id"]
    today = date.today()
    test_months = []
    y, m = today.year, today.month
    for _ in range(3):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        test_months.append((y, m))
    results = forecast_metrics.run_backtest_simulation(user_id, test_months)
    return jsonify({"success": True, "backtest": results}), 200


# ==================================================
# 7. Insights, Cashflow & Command Center Aggregator
# ==================================================

@api_v1.route('/insights/cashflow', methods=['GET'])
@token_required
def get_cashflow():
    user_id = request.user["id"]
    today = date.today()
    month = int(request.args.get("month", today.month))
    year = int(request.args.get("year", today.year))
    cashflow = database.get_monthly_cashflow_summary(user_id, month, year)
    return jsonify({"success": True, "cashflow": cashflow}), 200

@api_v1.route('/insights/anomalies', methods=['GET'])
@token_required
def get_anomalies():
    user_id = request.user["id"]
    anomalies = forecasting_engine.detect_spending_anomalies(user_id)
    return jsonify({"success": True, "anomalies": anomalies}), 200

@api_v1.route('/insights/mom', methods=['GET'])
@token_required
def get_mom():
    user_id = request.user["id"]
    mom_data = ai_mentor_service.get_mom_analysis(user_id)
    return jsonify({"success": True, "mom": mom_data}), 200

@api_v1.route('/insights/trends', methods=['GET'])
@token_required
def get_historical_trends():
    user_id = request.user["id"]
    trends = ai_mentor_service.get_six_month_trends(user_id)
    return jsonify({"success": True, "trends": trends}), 200

@api_v1.route('/ai-mentor/chat', methods=['POST'])
@token_required
def ai_mentor_chat():
    user_id = request.user["id"]
    if check_security_rate_limit(f"ai_chat:{user_id}", max_attempts=35, window_seconds=600):
        return jsonify({"success": False, "error": "Too many AI requests in a short window. Please wait a few minutes."}), 429
    record_security_failed_attempt(f"ai_chat:{user_id}")
    data = request.get_json() or {}
    prompt_msg = data.get("message") or data.get("prompt")
    history = data.get("history") if isinstance(data.get("history"), list) else []
    client_date = data.get("client_date")
    advice = ai_mentor_service.generate_ai_mentor_advice(
        user_id,
        user_prompt=prompt_msg,
        history=history,
        client_date=client_date,
        user_info=request.user,
    )
    return jsonify({"success": True, "data": advice}), 200


@api_v1.route('/ai-mentor/chat/stream', methods=['POST'])
@token_required
def ai_mentor_chat_stream():
    user_id = request.user["id"]
    if check_security_rate_limit(f"ai_chat:{user_id}", max_attempts=35, window_seconds=600):
        return jsonify({"success": False, "error": "Too many AI requests in a short window. Please wait a few minutes."}), 429
    record_security_failed_attempt(f"ai_chat:{user_id}")
    data = request.get_json() or {}
    prompt_msg = data.get("message") or data.get("prompt")
    history = data.get("history") if isinstance(data.get("history"), list) else []
    client_date = data.get("client_date")
    user_info = dict(request.user)

    def _generate():
        for evt in ai_mentor_service.stream_ai_mentor_advice(
            user_id,
            user_prompt=prompt_msg,
            history=history,
            client_date=client_date,
            user_info=user_info,
        ):
            yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"

    return Response(
        stream_with_context(_generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )

@api_v1.route('/ai-mentor/diagnostics', methods=['GET'])
@token_required
def ai_mentor_diagnostics():
    """Returns sanitized LLM provider configuration status and last error (no secrets)."""
    return jsonify({"success": True, "diagnostics": ai_mentor_service.get_ai_diagnostics()}), 200


@api_v1.route('/ai-mentor/tts', methods=['POST'])
@token_required
def ai_mentor_tts():
    """Synthesizes warm natural Indian female neural voice audio (MP3) for Finly replies."""
    user_id = request.user["id"]
    if check_security_rate_limit(f"ai_tts:{user_id}", max_attempts=80, window_seconds=300):
        return jsonify({"success": False, "error": "Too many voice requests. Please wait a moment."}), 429
    record_security_failed_attempt(f"ai_tts:{user_id}")

    data = request.get_json(silent=True) or {}
    raw_text = str(data.get("text") or "").strip()
    if not raw_text:
        return jsonify({"success": False, "error": "Voice text cannot be empty."}), 400

    req_lang = str(data.get("lang_mode") or "").strip().lower()
    lang_mode = req_lang if req_lang in ("hi", "hinglish", "en") else None
    audio_bytes, engine_tag, voice_name = voice_tts_service.synthesize_speech_audio(
        raw_text,
        lang_mode=lang_mode,
    )
    if not audio_bytes:
        return jsonify({"success": False, "fallback": "browser", "error": "Cloud voice unavailable"}), 503

    return Response(
        audio_bytes,
        mimetype="audio/mpeg",
        headers={
            "X-TTS-Engine": engine_tag,
            "X-TTS-Voice": voice_name,
        },
    )

@api_v1.route('/affordability/check', methods=['POST'])
@token_required
def check_affordability():
    """
    Purchase Decision Assistant 2.0 ("Can I Afford This?"):
    Calculates whether a prospective purchase is Affordable, requires Caution,
    or is Not Recommended based on:
    1. Total liquid balance across Cash, Bank, UPI accounts
    2. Upcoming recurring commitments for the remainder of current month
    3. Monthly budget ceiling and current MTD spend pace
    4. Active savings goals balance protection
    5. Resulting daily safe burn rate & cash runway
    """
    import calendar
    user_id = request.user["id"]
    data = request.get_json() or {}
    try:
        amount = float(data.get("amount", 0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid purchase amount"}), 400

    if amount <= 0:
        return jsonify({"success": False, "error": "Purchase amount must be greater than zero"}), 400

    item_name = (data.get("item_name") or "Item").strip()
    category = (data.get("category") or "Shopping").strip()

    today = date.today()
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    days_elapsed = max(1, today.day)
    days_remaining = max(1, days_in_month - today.day)

    conn = database.get_db_connection()
    cursor = conn.cursor()

    # 1. Accounts & Total Liquid Funds
    cursor.execute("""
        SELECT COALESCE(SUM(current_balance), 0) as total_liquid
        FROM accounts
        WHERE user_id = ?
    """, (user_id,))
    total_liquid = float(cursor.fetchone()["total_liquid"] or 0.0)

    # 2. Monthly Budget
    cursor.execute("""
        SELECT amount FROM budgets
        WHERE user_id = ? AND month = ? AND year = ? AND (category_id IS NULL OR category_id = 0)
        LIMIT 1
    """, (user_id, today.month, today.year))
    b_row = cursor.fetchone()
    monthly_budget = float(b_row["amount"] or 0.0) if b_row else 0.0

    # Current MTD Expenses
    cur_pattern = f"{today.year:04d}-{today.month:02d}%"
    cursor.execute("""
        SELECT COALESCE(SUM(amount), 0) as mtd_spent
        FROM transactions
        WHERE user_id = ? AND transaction_type = 'EXPENSE' AND date LIKE ?
    """, (user_id, cur_pattern))
    mtd_spent = float(cursor.fetchone()["mtd_spent"] or 0.0)

    # 3. Active Financial Goals
    cursor.execute("""
        SELECT COALESCE(SUM(current_amount), 0) as total_saved,
               COALESCE(SUM(target_amount), 0) as total_targets,
               COUNT(id) as active_goals
        FROM financial_goals
        WHERE user_id = ? AND (is_completed = 0 OR is_completed IS NULL)
    """, (user_id,))
    g_row = cursor.fetchone()
    goal_savings = float(g_row["total_saved"] or 0.0) if g_row else 0.0
    active_goals_count = int(g_row["active_goals"] or 0) if g_row else 0

    # 4. Upcoming committed recurring bills this month
    cursor.execute("""
        SELECT COALESCE(SUM(amount), 0) as upcoming_bills
        FROM recurring_bills
        WHERE user_id = ? AND is_active = 1 AND due_day > ?
    """, (user_id, today.day))
    b_row = cursor.fetchone()
    upcoming_bills = float(b_row["upcoming_bills"] or 0.0) if b_row else 0.0

    # 5. Top spending category driver this month
    cursor.execute("""
        SELECT COALESCE(c.name, 'Others') as category_name,
               COALESCE(SUM(t.amount), 0) as cat_spend
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id
        WHERE t.user_id = ? AND t.transaction_type = 'EXPENSE' AND t.date LIKE ?
        GROUP BY c.id, c.name
        ORDER BY cat_spend DESC LIMIT 1
    """, (user_id, cur_pattern))
    top_cat_row = cursor.fetchone()
    top_category = top_cat_row["category_name"] if top_cat_row else "General"
    top_cat_spend = float(top_cat_row["cat_spend"] or 0.0) if top_cat_row else 0.0
    conn.close()

    # Calculations
    balance_after = total_liquid - amount
    safety_buffer = max(500.0, total_liquid * 0.10)
    uncommitted_funds = total_liquid - upcoming_bills - safety_buffer

    # Projected spend after purchase
    projected_spend_now = mtd_spent + ((mtd_spent / days_elapsed) * days_remaining)
    projected_spend_after = projected_spend_now + amount

    # New daily safe cap after purchase
    if monthly_budget > 0:
        budget_remaining_after = max(0.0, monthly_budget - mtd_spent - amount)
        new_daily_safe_cap = budget_remaining_after / days_remaining
        budget_overrun = projected_spend_after - monthly_budget
    else:
        new_daily_safe_cap = max(0.0, (balance_after - upcoming_bills) / days_remaining)
        budget_overrun = 0.0

    if monthly_budget > 0:
        max_safe_purchase = max(0.0, min(uncommitted_funds, monthly_budget - mtd_spent))
    else:
        max_safe_purchase = max(0.0, uncommitted_funds)

    daily_pace = max(10.0, mtd_spent / days_elapsed)
    runway_days_after = max(0, int(balance_after / daily_pace))

    # Decision Matrix
    if balance_after < 0:
        verdict = "NOT_RECOMMENDED"
        headline = "Insufficient Funds"
        explanation = f"You need ₹{abs(balance_after):,.2f} more in your accounts to afford this. Paying this will immediately deplete your cash reserves."
    elif monthly_budget > 0 and (mtd_spent + amount) > monthly_budget * 1.15:
        verdict = "NOT_RECOMMENDED"
        headline = "High Budget Breach Risk"
        explanation = f"This purchase will push your monthly spend to ₹{projected_spend_after:,.2f}, exceeding your ₹{monthly_budget:,.2f} budget by ₹{budget_overrun:,.2f} ({(projected_spend_after/monthly_budget)*100:.0f}% used)."
    elif balance_after < upcoming_bills:
        verdict = "NOT_RECOMMENDED"
        headline = "Threatens Upcoming Bills"
        explanation = f"You have ₹{upcoming_bills:,.2f} in upcoming bills due this month. This purchase leaves only ₹{balance_after:,.2f}, risking overdue bills."
    elif (monthly_budget > 0 and (mtd_spent + amount) > monthly_budget) or (balance_after < safety_buffer):
        verdict = "CAUTION"
        headline = "Manageable with Caution"
        explanation = f"You have enough cash, but this purchase reduces your daily safe spend to ₹{new_daily_safe_cap:,.1f}/day for the remaining {days_remaining} days of this month."
    else:
        verdict = "AFFORDABLE"
        headline = "Safe to Purchase!"
        explanation = f"You can comfortably afford this. You will have ₹{balance_after:,.2f} remaining, your upcoming bills are fully covered, and your daily safe pace stays strong at ₹{new_daily_safe_cap:,.1f}/day."

    # Actionable Advice
    if verdict == "AFFORDABLE":
        advice = "Safe to proceed! Your savings goals and emergency reserves remain 100% protected."
    elif verdict == "CAUTION":
        advice = f"Consider waiting {min(15, days_remaining)} days until next income or keeping your purchase under ₹{max_safe_purchase:,.2f}."
    else:
        advice = f"Recommended safe purchase ceiling right now: ₹{max_safe_purchase:,.2f}. Avoid dipping into your savings reserve."

    return jsonify({
        "success": True,
        "data": {
            "verdict": verdict,
            "headline": headline,
            "explanation": explanation,
            "advice": advice,
            "amount": amount,
            "item_name": item_name,
            "category": category,
            "current_liquid_funds": round(total_liquid, 2),
            "balance_after": round(balance_after, 2),
            "upcoming_bills": round(upcoming_bills, 2),
            "days_remaining": days_remaining,
            "new_daily_safe_cap": round(new_daily_safe_cap, 2),
            "cash_runway_days": runway_days_after,
            "max_safe_purchase": round(max_safe_purchase, 2),
            "active_goals_count": active_goals_count,
            "goal_savings": round(goal_savings, 2),
            "top_spending_category": top_category,
            "top_spending_amount": round(top_cat_spend, 2)
        }
    }), 200

@api_v1.route('/command-center/summary', methods=['GET'])
@token_required
def get_command_center_summary():
    """
    Super-fast aggregated payload for Home Command Center Dashboard:
    - Net Worth & Accounts
    - Cashflow this month
    - Forecast status & Predictive Warning
    - Recent 5 transactions
    """
    user_id = request.user["id"]
    today = date.today()

    net_worth = database.get_net_worth_summary(user_id)
    cashflow = database.get_monthly_cashflow_summary(user_id, today.month, today.year)
    forecast = forecasting_engine.calculate_month_end_forecast(user_id)

    # 5 Most Recent transactions
    conn = database.get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT t.id, t.transaction_type, t.amount, t.date, t.note,
               a.name as account_name,
               c.name as category_name, c.icon as category_icon, c.color_hex as category_color
        FROM transactions t
        LEFT JOIN accounts a ON t.account_id = a.id
        LEFT JOIN categories c ON t.category_id = c.id
        WHERE t.user_id = ?
        ORDER BY t.date DESC, t.id DESC LIMIT 5
    """, (user_id,))
    recent_transactions = [dict(r) for r in cursor.fetchall()]
    conn.close()

    return jsonify({
        "success": True,
        "data": {
            "net_worth": net_worth,
            "cashflow": cashflow,
            "forecast": forecast,
            "recent_transactions": recent_transactions
        }
    }), 200

def _build_bootstrap_payload(user_id: int, conn=None):
    """
    Single-Connection Pooled Bootstrap Builder:
    Executes all initial screen queries using ONE pooled DB connection
    with batched GROUP BY SQL (zero redundant DDL, zero multi-roundtrip latency).
    Reused by both /app/bootstrap and inline auth responses for instant 0-flash transitions.
    """
    today = date.today()
    month = today.month
    year = today.year
    pattern = f"{year:04d}-{month:02d}%"

    owns_conn = conn is None
    if owns_conn:
        conn = database.get_db_connection()
    cursor = conn.cursor()

    try:
        # 1. User Currency & Security Shield Settings (single query)
        cursor.execute(
            "SELECT currency_code, currency_symbol, app_pin, is_pin_enabled, privacy_mode FROM users WHERE id = ?",
            (user_id,)
        )
        u_row = cursor.fetchone()
        curr_code = u_row["currency_code"] if (u_row and u_row["currency_code"]) else "INR"
        curr_sym = u_row["currency_symbol"] if (u_row and u_row["currency_symbol"]) else "₹"
        curr = {"code": curr_code, "symbol": curr_sym}
        security_settings = {
            "has_pin": bool(u_row and u_row["app_pin"]),
            "is_pin_enabled": bool(u_row and u_row["is_pin_enabled"]),
            "privacy_mode": bool(u_row and u_row["privacy_mode"]),
            "pin_hash": (u_row["app_pin"] or "") if u_row else ""
        }

        # 2. Accounts & Net Worth (derived in-memory from 1 query)
        cursor.execute("""
            SELECT id, name, account_type, initial_balance, current_balance, credit_limit, color_hex, icon
            FROM accounts
            WHERE user_id = ? AND is_active = 1
            ORDER BY id ASC
        """, (user_id,))
        accounts = [dict(r) for r in cursor.fetchall()]
        total_assets = 0.0
        total_debt = 0.0
        for a in accounts:
            a["name"] = normalize_account_name(a.get("name"))
            bal = float(a.get("current_balance") or 0.0)
            if a.get("account_type") == 'CREDIT_CARD':
                if bal < 0:
                    total_debt += abs(bal)
            else:
                total_assets += bal
        net_worth = {
            "net_worth": round(total_assets - total_debt, 2),
            "total_assets": round(total_assets, 2),
            "total_debt": round(total_debt, 2),
            "accounts": accounts
        }

        # 3 & 8 Merged. 6-Month History + Current Month Cashflow in ONE batched GROUP BY query
        months_list = []
        for i in range(5, -1, -1):
            m = today.month - i
            y = today.year
            while m <= 0:
                m += 12
                y -= 1
            months_list.append((y, m))
        earliest_y, earliest_m = months_list[0]
        start_date_str = f"{earliest_y:04d}-{earliest_m:02d}-01"

        cursor.execute("""
            SELECT SUBSTR(CAST(date AS TEXT), 1, 7) as ym, transaction_type, SUM(amount) as total
            FROM transactions
            WHERE user_id = ? AND SUBSTR(CAST(date AS TEXT), 1, 10) >= ?
            GROUP BY SUBSTR(CAST(date AS TEXT), 1, 7), transaction_type
        """, (user_id, start_date_str))
        hist_rows = cursor.fetchall()

        monthly_totals = {}
        for r in hist_rows:
            ym = str(r["ym"])[:7]
            ttype = r["transaction_type"]
            tot = float(r["total"] or 0.0)
            if ym not in monthly_totals:
                monthly_totals[ym] = {"INCOME": 0.0, "EXPENSE": 0.0, "TRANSFER": 0.0}
            monthly_totals[ym][ttype] = tot

        history_6m = []
        for y, m in months_list:
            ym_key = f"{y:04d}-{m:02d}"
            d = monthly_totals.get(ym_key, {"INCOME": 0.0, "EXPENSE": 0.0, "TRANSFER": 0.0})
            inc = round(d.get("INCOME", 0.0), 2)
            exp = round(d.get("EXPENSE", 0.0), 2)
            net_savings = round(inc - exp, 2)
            savings_rate = round((net_savings / inc * 100), 1) if inc > 0 else 0.0
            month_label = date(y, m, 1).strftime("%b %y")
            history_6m.append({
                "label": month_label,
                "month": m,
                "year": y,
                "income": inc,
                "expenses": exp,
                "net_savings": net_savings,
                "savings_rate_pct": savings_rate
            })

        cur_ym_key = f"{year:04d}-{month:02d}"
        cur_m_data = monthly_totals.get(cur_ym_key, {"INCOME": 0.0, "EXPENSE": 0.0, "TRANSFER": 0.0})
        inc_tot = float(cur_m_data.get("INCOME", 0.0))
        exp_tot = float(cur_m_data.get("EXPENSE", 0.0))
        trf_tot = float(cur_m_data.get("TRANSFER", 0.0))
        net_sav = inc_tot - exp_tot
        sav_rate = (net_sav / inc_tot * 100) if inc_tot > 0 else 0.0
        cashflow = {
            "month": month,
            "year": year,
            "income": round(inc_tot, 2),
            "expenses": round(exp_tot, 2),
            "transfers": round(trf_tot, 2),
            "net_savings": round(net_sav, 2),
            "savings_rate_pct": round(sav_rate, 1)
        }

        # 3b. Forecast reusing the SAME pooled connection (resilient fallback)
        try:
            forecast = forecasting_engine.calculate_month_end_forecast(user_id, conn=conn, use_cache=False)
        except Exception as fc_err:
            forecast = {
                "estimated_month_end": 0.0,
                "safe_today": 0.0,
                "ai_one_liner": "Welcome to Expense Tracker Pro!",
                "ai_control_tip": "Add your first expense to begin tracking.",
                "top_spending_driver": {"category": "None", "amount": 0.0, "percentage": 0.0},
                "current_date": today.isoformat(),
                "days_elapsed": max(1, today.day),
                "total_days_in_month": calendar.monthrange(year, month)[1],
                "days_remaining": max(1, calendar.monthrange(year, month)[1] - today.day),
                "mtd_actual_spend": 0.0,
                "daily_spending_velocity": 0.0,
                "baseline_wma_history": 0.0,
                "unpaid_recurring_bills": 0.0,
                "projected_month_end_spend": 0.0,
                "monthly_budget": 0.0,
                "projected_budget_utilization_pct": 0.0,
                "risk_status": "SAFE",
                "risk_reason": "On track",
                "confidence_level": "LOW",
                "confidence_score": 0.0,
                "recommendations": []
            }

        # 4. Categories & Subcategories (excluding user-deleted/hidden, self-healing)
        try:
            cursor.execute("""
                SELECT id, name, type, icon, color_hex, image_url, is_default
                FROM categories
                WHERE (user_id IS NULL OR user_id = ?)
                  AND id NOT IN (SELECT category_id FROM user_hidden_categories WHERE user_id = ?)
                ORDER BY is_default DESC, name ASC
            """, (user_id, user_id))
            cats = [dict(c) for c in cursor.fetchall()]
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            _ensure_hidden_category_tables(conn)
            cursor.execute("""
                SELECT id, name, type, icon, color_hex, image_url, is_default
                FROM categories
                WHERE user_id IS NULL OR user_id = ?
                ORDER BY is_default DESC, name ASC
            """, (user_id,))
            cats = [dict(c) for c in cursor.fetchall()]

        cat_ids = [c["id"] for c in cats]
        subcats_by_cat = {c["id"]: [] for c in cats}
        if cat_ids:
            placeholders = ",".join("?" for _ in cat_ids)
            params = list(cat_ids) + [user_id]
            try:
                cursor.execute(f"""
                    SELECT id, category_id, name 
                    FROM subcategories 
                    WHERE category_id IN ({placeholders})
                      AND id NOT IN (SELECT subcategory_id FROM user_hidden_subcategories WHERE user_id = ?)
                    ORDER BY name ASC
                """, tuple(params))
                sub_rows = cursor.fetchall()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                cursor.execute(f"""
                    SELECT id, category_id, name 
                    FROM subcategories 
                    WHERE category_id IN ({placeholders})
                    ORDER BY name ASC
                """, tuple(cat_ids))
                sub_rows = cursor.fetchall()

            for s in sub_rows:
                s_dict = dict(s)
                c_id = s_dict["category_id"]
                if c_id in subcats_by_cat:
                    subcats_by_cat[c_id].append({"id": s_dict["id"], "name": s_dict["name"]})

        for cat in cats:
            cat["subcategories"] = subcats_by_cat.get(cat["id"], [])
            _enrich_category_visual(cat)

        categories = {
            "expense": [c for c in cats if c["type"] == 'EXPENSE'],
            "income": [c for c in cats if c["type"] == 'INCOME']
        }

        # 5. Transactions (top 50, includes client_uuid for optimistic deduplication, fail-safe)
        try:
            cursor.execute("""
                SELECT t.id, t.client_uuid, t.transaction_type, t.amount, t.date, t.note,
                       t.account_id, t.category_id, t.subcategory_id,
                       a.name as account_name,
                       c.name as category_name, c.icon as category_icon, c.color_hex as category_color,
                       c.image_url as category_image,
                       s.name as subcategory_name
                FROM transactions t
                LEFT JOIN accounts a ON t.account_id = a.id
                LEFT JOIN categories c ON t.category_id = c.id
                LEFT JOIN subcategories s ON t.subcategory_id = s.id
                WHERE t.user_id = ?
                ORDER BY t.date DESC, t.id DESC LIMIT 50
            """, (user_id,))
            tx_rows = [dict(r) for r in cursor.fetchall()]
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                cursor.execute("""
                    SELECT t.id, t.client_uuid, t.transaction_type, t.amount, t.date, t.note,
                           t.account_id, t.category_id, t.subcategory_id,
                           a.name as account_name,
                           c.name as category_name, c.icon as category_icon, c.color_hex as category_color,
                           s.name as subcategory_name
                    FROM transactions t
                    LEFT JOIN accounts a ON t.account_id = a.id
                    LEFT JOIN categories c ON t.category_id = c.id
                    LEFT JOIN subcategories s ON t.subcategory_id = s.id
                    WHERE t.user_id = ?
                    ORDER BY t.date DESC, t.id DESC LIMIT 50
                """, (user_id,))
                tx_rows = [dict(r) for r in cursor.fetchall()]
                for tx in tx_rows:
                    tx["category_image"] = None
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                tx_rows = []
        for tx in tx_rows:
            tx["account_name"] = normalize_account_name(tx.get("account_name"))
            if tx.get("target_account_name"):
                tx["target_account_name"] = normalize_account_name(tx.get("target_account_name"))
            _enrich_tx_visual(tx)

        # 6. Category Breakdown (single GROUP BY query; also feeds category_budgets!)
        cursor.execute("""
            SELECT t.category_id,
                   COALESCE(c.name, 'Uncategorized') as category_name,
                   COALESCE(c.color_hex, '#6B7280') as color_hex,
                   COALESCE(c.icon, 'category') as icon,
                   SUM(t.amount) as total_amount,
                   COUNT(t.id) as tx_count
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id
            WHERE t.user_id = ? AND t.transaction_type = 'EXPENSE' AND CAST(t.date AS TEXT) LIKE ?
            GROUP BY t.category_id, c.name, c.color_hex, c.icon
            ORDER BY total_amount DESC
        """, (user_id, pattern))
        bd_rows = cursor.fetchall()
        total_expense = sum(float(r["total_amount"]) for r in bd_rows)
        breakdown = []
        cat_spent_by_id = {}
        for r in bd_rows:
            amt = float(r["total_amount"])
            if r["category_id"] is not None:
                cat_spent_by_id[r["category_id"]] = cat_spent_by_id.get(r["category_id"], 0.0) + amt
            pct = round((amt / total_expense * 100), 1) if total_expense > 0 else 0.0
            breakdown.append({
                "name": r["category_name"],
                "amount": amt,
                "percentage": pct,
                "color": r["color_hex"],
                "icon": r["icon"],
                "count": r["tx_count"]
            })

        # 7. Budgets (1 single LEFT JOIN query gets overall + all category limits + zero N+1)
        days_in_month = calendar.monthrange(year, month)[1]
        days_remaining = max(1, days_in_month - today.day)

        cursor.execute("""
            SELECT b.id, b.category_id, b.amount, c.name as category_name, c.icon as category_icon, c.color_hex as category_color
            FROM budgets b
            LEFT JOIN categories c ON b.category_id = c.id
            WHERE b.user_id = ? AND b.month = ? AND b.year = ?
        """, (user_id, month, year))
        all_budget_rows = cursor.fetchall()

        overall_budget = 0.0
        cat_budget_rows = []
        for brow in all_budget_rows:
            if brow["category_id"] is None or brow["category_id"] == 0:
                overall_budget = float(brow["amount"] or 0.0)
            elif brow["category_name"]:
                cat_budget_rows.append(brow)

        category_budgets = []
        for cb in cat_budget_rows:
            cid = cb["category_id"]
            limit_amt = float(cb["amount"])
            cat_spent = cat_spent_by_id.get(cid, 0.0)
            cat_util = round((cat_spent / limit_amt * 100), 1) if limit_amt > 0 else 0.0
            category_budgets.append({
                "id": cb["id"],
                "category_id": cid,
                "category_name": cb["category_name"],
                "category_icon": cb["category_icon"],
                "category_color": cb["category_color"],
                "budget_limit": limit_amt,
                "spent": cat_spent,
                "remaining": max(0.0, round(limit_amt - cat_spent, 2)),
                "utilization_pct": cat_util,
                "is_exceeded": cat_spent > limit_amt
            })

        budget_data = {
            "overall_budget": overall_budget,
            "days_remaining": days_remaining,
            "category_budgets": category_budgets
        }

        # 9. Unread notifications count (single lightweight scalar query, fail-safe)
        try:
            cursor.execute("""
                SELECT COUNT(*) as cnt FROM notifications
                WHERE user_id = ? AND is_read = 0
                  AND title NOT LIKE ?
                  AND NOT (title LIKE ? AND title LIKE ?)
            """, (user_id, '%Cash in Hand%', '%Low Balance%', '%Cash%'))
            unread_cnt = int(cursor.fetchone()["cnt"] or 0)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            unread_cnt = 0

        # 10. Weekly Daily Trend (Current week Mon - Sun)
        diff_to_monday = today.weekday()
        monday = today - timedelta(days=diff_to_monday)
        sunday = monday + timedelta(days=6)
        cursor.execute("""
            SELECT SUBSTR(CAST(date AS TEXT), 1, 10) as d, SUM(amount) as daily_total
            FROM transactions
            WHERE user_id = ? AND transaction_type = 'EXPENSE' 
              AND SUBSTR(CAST(date AS TEXT), 1, 10) >= ? AND SUBSTR(CAST(date AS TEXT), 1, 10) <= ?
            GROUP BY SUBSTR(CAST(date AS TEXT), 1, 10)
        """, (user_id, monday.isoformat(), sunday.isoformat()))
        daily_rows = {row["d"]: float(row["daily_total"] or 0.0) for row in cursor.fetchall()}

        days_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        weekly_daily = []
        for i in range(7):
            cur_d = monday + timedelta(days=i)
            d_str = cur_d.isoformat()
            weekly_daily.append({
                "day": days_labels[i],
                "date": d_str,
                "expenses": daily_rows.get(d_str, 0.0),
                "is_today": (cur_d == today)
            })

        # 11. Goals included right in single bootstrap connection
        try:
            goals_list = database.get_financial_goals(user_id, conn=conn)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            goals_list = []

        return {
            "currency": curr,
            "security": security_settings,
            "accounts": accounts,
            "net_worth": net_worth,
            "cashflow": cashflow,
            "forecast": forecast,
            "categories": categories,
            "recent_transactions": tx_rows[:5],
            "transactions": tx_rows,
            "budgets": budget_data,
            "goals": goals_list,
            "breakdown": breakdown,
            "total_expense": round(total_expense, 2),
            "history_6m": history_6m,
            "weekly_daily": weekly_daily,
            "unread_notifications": unread_cnt
        }
    finally:
        if owns_conn:
            conn.close()


@api_v1.route('/app/bootstrap', methods=['GET'])
@token_required
def get_app_bootstrap():
    """Returns consolidated initial screen bootstrap payload in one pooled query pass."""
    user_id = request.user["id"]
    return jsonify({"success": True, "bootstrap": _build_bootstrap_payload(user_id)}), 200

# ==================================================
# 8. Financial Goals (Phase 11 Deepening)
# ==================================================

@api_v1.route('/goals', methods=['GET', 'POST'])
@token_required
def handle_goals():
    user_id = request.user["id"]
    if request.method == 'GET':
        goals = database.get_financial_goals(user_id)
        total_saved = sum(float(g.get("current_amount") or 0) for g in goals)
        total_target = sum(float(g.get("target_amount") or 0) for g in goals)
        return jsonify({
            "success": True, 
            "goals": goals,
            "total_saved": total_saved,
            "total_target": total_target
        }), 200

    data = request.get_json() or {}
    title = (data.get("title") or "").strip()
    try:
        target = float(data.get("target_amount", 0.0))
        current = float(data.get("current_amount", 0.0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Target and current amounts must be valid numbers"}), 400
    start_date = data.get("start_date") or date.today().strftime("%Y-%m-%d")
    target_date = data.get("target_date")
    color_hex = data.get("color_hex", "#10B981")
    icon = data.get("icon", "savings")

    if not title or target <= 0 or current < 0:
        return jsonify({"success": False, "error": "Goal title, positive target, and non-negative current amount required"}), 400

    goal_id = database.create_financial_goal(
        user_id=user_id,
        title=title,
        target_amount=target,
        current_amount=current,
        start_date=start_date,
        target_date=target_date,
        color_hex=color_hex,
        icon=icon
    )

    goals_after = database.get_financial_goals(user_id)
    created_goal = next((g for g in goals_after if g["id"] == goal_id), None)
    return jsonify({"success": True, "goal_id": goal_id, "goal": created_goal, "message": "Goal created successfully"}), 201

@api_v1.route('/goals/<int:goal_id>/deposit', methods=['POST'])
@token_required
def deposit_goal(goal_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    try:
        amount = float(data.get("amount", 0.0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid deposit amount"}), 400
    payment_method = (data.get("payment_method") or "UPI").strip()
    note = data.get("note")

    if amount <= 0:
        return jsonify({"success": False, "error": "Deposit amount must be greater than zero"}), 400

    result, err = database.deposit_to_goal(user_id, goal_id, amount, payment_method, note)
    if err:
        return jsonify({"success": False, "error": err}), 404

    return jsonify({
        "success": True, 
        "goal": result, 
        "message": f"Deposited ₹{amount:,.2f} via {payment_method} into {result.get('title', 'goal')}!"
    }), 200

@api_v1.route('/goals/<int:goal_id>/withdraw', methods=['POST'])
@token_required
def withdraw_goal(goal_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    try:
        amount = float(data.get("amount", 0.0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid withdrawal amount"}), 400
    payment_method = (data.get("payment_method") or "Cash").strip()
    note = data.get("note")

    if amount <= 0:
        return jsonify({"success": False, "error": "Withdrawal amount must be greater than zero"}), 400

    result, err = database.withdraw_from_goal(user_id, goal_id, amount, payment_method, note)
    if err:
        return jsonify({"success": False, "error": err}), 400

    return jsonify({
        "success": True, 
        "goal": result, 
        "message": f"Withdrew ₹{amount:,.2f} via {payment_method} from {result.get('title', 'goal')}!"
    }), 200

@api_v1.route('/goals/<int:goal_id>/contribute', methods=['POST'])
@token_required
def contribute_goal(goal_id):
    user_id = request.user["id"]
    data = request.get_json() or {}
    try:
        amount = float(data.get("amount", 0.0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid deposit amount"}), 400
    payment_method = data.get("payment_method") or "UPI"
    note = data.get("note") or "Quick deposit"

    if amount <= 0:
        return jsonify({"success": False, "error": "Deposit amount must be greater than zero"}), 400

    result, err = database.deposit_to_goal(user_id, goal_id, amount, payment_method, note)
    if err:
        return jsonify({"success": False, "error": err}), 404

    return jsonify({"success": True, "goal": result, "message": f"Saved ₹{amount:,.2f} to goal!"}), 200

@api_v1.route('/goals/<int:goal_id>', methods=['DELETE'])
@token_required
def delete_goal(goal_id):
    user_id = request.user["id"]
    success = database.delete_financial_goal(user_id, goal_id)
    if not success:
        return jsonify({"success": False, "error": "Goal not found"}), 404
    return jsonify({"success": True, "message": "Goal deleted successfully"}), 200

# ==================================================
# 9. Predictive Warning & Notifications (Phase 10)
# ==================================================

_last_predictive_check = {}

@api_v1.route('/notifications', methods=['GET'])
@token_required
def get_notifications():
    user_id = request.user["id"]
    
    # Non-blocking predictive health audit with 5-minute cooldown
    now_ts = datetime.utcnow().timestamp()
    if len(_last_predictive_check) > 2048:
        _last_predictive_check.clear()
    if user_id not in _last_predictive_check or (now_ts - _last_predictive_check[user_id]) > 300:
        _last_predictive_check[user_id] = now_ts
        threading.Thread(target=database.generate_predictive_notifications, args=(user_id,), daemon=True).start()
    
    unread_only = request.args.get("unread_only", "false").lower() == "true"
    try:
        limit = max(1, min(100, int(request.args.get("limit", 30))))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "limit must be an integer"}), 400
    data = database.get_user_notifications(user_id, limit=limit, unread_only=unread_only)
    return jsonify({
        "success": True,
        "unread_count": data["unread_count"],
        "notifications": data["notifications"]
    }), 200

@api_v1.route('/notifications/<int:notif_id>/read', methods=['POST'])
@token_required
def read_notification(notif_id):
    user_id = request.user["id"]
    database.mark_notification_read(user_id, notif_id)
    return jsonify({"success": True, "message": "Notification marked as read"}), 200

@api_v1.route('/notifications/read-all', methods=['POST'])
@token_required
def read_all_notifications():
    user_id = request.user["id"]
    database.mark_all_notifications_read(user_id)
    return jsonify({"success": True, "message": "All notifications marked as read"}), 200

# ==================================================
# 9b. Web Push Notifications & Preferences (Phase 3)
# ==================================================

VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "BN9z-placeholder-public-vapid-key-for-webpush-2026")

@api_v1.route('/notifications/push/public-key', methods=['GET'])
@token_required
def get_push_public_key():
    return jsonify({
        "success": True,
        "public_key": VAPID_PUBLIC_KEY,
        "is_configured": bool(os.environ.get("VAPID_PRIVATE_KEY"))
    }), 200

@api_v1.route('/notifications/push/subscribe', methods=['POST'])
@token_required
def subscribe_push():
    user_id = request.user["id"]
    data = request.get_json() or {}
    endpoint = data.get("endpoint")
    keys = data.get("keys", {})
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")

    if not endpoint:
        return jsonify({"success": False, "error": "Endpoint is required"}), 400

    database.save_push_subscription(user_id, endpoint, p256dh, auth)
    return jsonify({"success": True, "message": "Push notifications subscribed successfully"}), 201

@api_v1.route('/notifications/push/unsubscribe', methods=['POST'])
@token_required
def unsubscribe_push():
    user_id = request.user["id"]
    data = request.get_json() or {}
    endpoint = data.get("endpoint")
    if endpoint:
        database.delete_push_subscription(user_id, endpoint)
    return jsonify({"success": True, "message": "Push notifications unsubscribed"}), 200

@api_v1.route('/notifications/preferences', methods=['GET', 'POST'])
@token_required
def notification_preferences_endpoint():
    user_id = request.user["id"]
    if request.method == 'GET':
        prefs = database.get_user_notification_preferences(user_id)
        return jsonify({"success": True, "preferences": prefs}), 200

    data = request.get_json() or {}
    b80 = data.get("budget_80", 1)
    b100 = data.get("budget_100", 1)
    bill_due = data.get("bill_due", 1)
    sec = data.get("security_alerts", 1)
    forecast = data.get("forecast", 1)
    goals = data.get("goals", 1)
    weekly_summary = data.get("weekly_summary", 1)
    unusual_spending = data.get("unusual_spending", 1)
    all_off = data.get("all_off", 0)

    database.update_user_notification_preferences(
        user_id, b80, b100, bill_due, sec,
        forecast=forecast, goals=goals, weekly_summary=weekly_summary,
        unusual_spending=unusual_spending, all_off=all_off
    )
    prefs = database.get_user_notification_preferences(user_id)
    return jsonify({"success": True, "preferences": prefs, "message": "Notification preferences updated"}), 200


# ==================================================
# 10. Visual Charts & Trend Visualizations (Phase 11)
# ==================================================

@api_v1.route('/charts/breakdown', methods=['GET'])
@token_required
def get_chart_breakdown():
    """
    Returns category breakdown for current month (or specified month/year)
    for rendering donut/pie charts with percentage and category colors.
    """
    user_id = request.user["id"]
    today = date.today()
    month = int(request.args.get("month", today.month))
    year = int(request.args.get("year", today.year))
    pattern = f"{year:04d}-{month:02d}%"

    conn = database.get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT COALESCE(c.name, 'Uncategorized') as category_name,
               COALESCE(c.color_hex, '#6B7280') as color_hex,
               COALESCE(c.icon, 'category') as icon,
               SUM(t.amount) as total_amount,
               COUNT(t.id) as tx_count
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id
        WHERE t.user_id = ? AND t.transaction_type = 'EXPENSE' AND t.date LIKE ?
        GROUP BY c.id, c.name, c.color_hex, c.icon
        ORDER BY total_amount DESC
    """, (user_id, pattern))
    rows = cursor.fetchall()
    conn.close()

    total_expense = sum(float(r["total_amount"]) for r in rows)
    slices = []
    for r in rows:
        amt = float(r["total_amount"])
        pct = round((amt / total_expense * 100), 1) if total_expense > 0 else 0.0
        slices.append({
            "name": r["category_name"],
            "amount": amt,
            "percentage": pct,
            "color": r["color_hex"],
            "icon": r["icon"],
            "count": r["tx_count"]
        })

    return jsonify({
        "success": True,
        "total_expense": round(total_expense, 2),
        "month": month,
        "year": year,
        "breakdown": slices
    }), 200

@api_v1.route('/charts/history-6m', methods=['GET'])
@token_required
def get_chart_history_6m():
    """
    Returns 6 months historical comparison (Income vs Expense vs Savings)
    for rendering monthly bar/line charts.
    High-performance single batch query optimization.
    """
    user_id = request.user["id"]
    today = date.today()

    months_list = []
    for i in range(5, -1, -1):
        m = today.month - i
        y = today.year
        while m <= 0:
            m += 12
            y -= 1
        months_list.append((y, m))

    earliest_y, earliest_m = months_list[0]
    start_date_str = f"{earliest_y:04d}-{earliest_m:02d}-01"

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT SUBSTR(date, 1, 7) as ym, transaction_type, SUM(amount) as total
            FROM transactions
            WHERE user_id = ? AND SUBSTR(date, 1, 10) >= ?
            GROUP BY SUBSTR(date, 1, 7), transaction_type
        """, (user_id, start_date_str))
        rows = cursor.fetchall()
    finally:
        conn.close()

    monthly_totals = {}
    for r in rows:
        ym = str(r["ym"])[:7]
        ttype = r["transaction_type"]
        tot = float(r["total"] or 0.0)
        if ym not in monthly_totals:
            monthly_totals[ym] = {"INCOME": 0.0, "EXPENSE": 0.0, "TRANSFER": 0.0}
        monthly_totals[ym][ttype] = tot

    history = []
    for y, m in months_list:
        ym_key = f"{y:04d}-{m:02d}"
        d = monthly_totals.get(ym_key, {"INCOME": 0.0, "EXPENSE": 0.0, "TRANSFER": 0.0})
        inc = round(d.get("INCOME", 0.0), 2)
        exp = round(d.get("EXPENSE", 0.0), 2)
        net_savings = round(inc - exp, 2)
        savings_rate = round((net_savings / inc * 100), 1) if inc > 0 else 0.0
        month_label = date(y, m, 1).strftime("%b %y")
        history.append({
            "label": month_label,
            "month": m,
            "year": y,
            "income": inc,
            "expenses": exp,
            "net_savings": net_savings,
            "savings_rate_pct": savings_rate
        })

    return jsonify({
        "success": True,
        "history": history
    }), 200

@api_v1.route('/charts/history-weekly', methods=['GET'])
@token_required
def get_chart_history_weekly():
    """
    Returns daily expense history for the current week (Monday to Sunday)
    with day names (Mon, Tue, Wed, Thu, Fri, Sat, Sun).
    """
    user_id = request.user["id"]
    today = date.today()
    diff_to_monday = today.weekday()
    monday = today - timedelta(days=diff_to_monday)
    sunday = monday + timedelta(days=6)

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT SUBSTR(date, 1, 10) as d, SUM(amount) as daily_total
            FROM transactions
            WHERE user_id = ? AND transaction_type = 'EXPENSE' 
              AND SUBSTR(date, 1, 10) >= ? AND SUBSTR(date, 1, 10) <= ?
            GROUP BY SUBSTR(date, 1, 10)
        """, (user_id, monday.isoformat(), sunday.isoformat()))
        daily_rows = {row["d"]: float(row["daily_total"] or 0.0) for row in cursor.fetchall()}
    finally:
        conn.close()

    days_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    history = []
    total_week_expense = 0.0
    for i in range(7):
        cur_d = monday + timedelta(days=i)
        d_str = cur_d.isoformat()
        amt = daily_rows.get(d_str, 0.0)
        total_week_expense += amt
        history.append({
            "day": days_labels[i],
            "date": d_str,
            "expenses": amt,
            "is_today": (cur_d == today)
        })

    return jsonify({
        "success": True,
        "history": history,
        "total_week_expense": total_week_expense
    }), 200

# ==================================================
# 11. Offline Batch Sync (Phase 12)
# ==================================================

@api_v1.route('/sync/batch', methods=['POST'])
@token_required
def sync_offline_batch():
    """
    Processes an array of offline queued transactions with client UUIDs.
    Returns sync status per operation.
    """
    user_id = request.user["id"]
    data = request.get_json() or {}
    items = data.get("items", [])

    if not isinstance(items, list):
        return jsonify({"success": False, "error": "Batch items must be a list"}), 400

    results = database.process_offline_sync_batch(user_id, items)
    synced_count = sum(1 for r in results if r.get("status") == "SYNCED")

    return jsonify({
        "success": True,
        "message": f"Processed {len(items)} offline items ({synced_count} synced successfully)",
        "results": results,
        "synced_count": synced_count
    }), 200

# ==================================================
# 12. App PIN & Security Settings (Phase 13)
# ==================================================

@api_v1.route('/security/settings', methods=['GET', 'POST'])
@token_required
def handle_security_settings():
    user_id = request.user["id"]
    if request.method == 'GET':
        settings = database.get_user_security_settings(user_id)
        return jsonify({"success": True, "settings": settings}), 200

    data = request.get_json() or {}
    is_pin_enabled = data.get("is_pin_enabled")
    privacy_mode = data.get("privacy_mode")

    database.update_user_security_settings(user_id, is_pin_enabled=is_pin_enabled, privacy_mode=privacy_mode)
    settings = database.get_user_security_settings(user_id)
    return jsonify({"success": True, "settings": settings, "message": "Security settings updated"}), 200

@api_v1.route('/security/set-pin', methods=['POST'])
@token_required
def set_app_pin():
    user_id = request.user["id"]
    data = request.get_json() or {}
    pin = str(data.get("pin", "")).strip()

    if not re.match(r'^\d{4}$', pin):
        return jsonify({"success": False, "error": "PIN must be exactly 4 digits"}), 400

    enable = data.get("enable", True)
    database.set_user_app_pin(user_id, pin, enable=enable)
    settings = database.get_user_security_settings(user_id)
    return jsonify({"success": True, "settings": settings, "message": "App Security PIN set successfully"}), 200

@api_v1.route('/security/verify-pin', methods=['POST'])
@token_required
def verify_app_pin():
    user_id = request.user["id"]
    data = request.get_json() or {}
    pin = str(data.get("pin", "")).strip()

    if check_security_rate_limit(f"pin:{user_id}", max_attempts=5, window_seconds=900):
        return jsonify({
            "success": False,
            "valid": False,
            "error": "Too many incorrect PIN attempts. Security lockout active for 15 minutes."
        }), 429

    is_valid = database.verify_user_app_pin(user_id, pin)
    if not is_valid:
        record_security_failed_attempt(f"pin:{user_id}")
        return jsonify({"success": False, "valid": False, "error": "Incorrect PIN"}), 401

    clear_security_failed_attempts(f"pin:{user_id}")
    return jsonify({"success": True, "valid": True, "message": "PIN verified successfully"}), 200

@api_v1.route('/security/disable-pin', methods=['POST'])
@token_required
def disable_app_pin():
    """Deactivates and clears the user's App Security PIN."""
    user_id = request.user["id"]
    database.disable_user_app_pin(user_id)
    settings = database.get_user_security_settings(user_id)
    return jsonify({
        "success": True,
        "settings": settings,
        "message": "App Security PIN deactivated successfully"
    }), 200

# ==================================================
# 13. Reports & CSV Export Engine (Phase 14)
# ==================================================

@api_v1.route('/reports/export/csv', methods=['GET'])
@token_required
def export_transactions_csv():
    """
    Generates and streams a clean CSV export of user transactions
    matching any optional date, category, or account filters.
    """
    user_id = request.user["id"]
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    account_id = request.args.get("account_id")
    category_id = request.args.get("category_id")
    tx_type = request.args.get("tx_type")

    rows = database.get_transactions_for_export(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date,
        account_id=account_id,
        category_id=category_id,
        tx_type=tx_type
    )

    output = io.StringIO()
    writer = csv.writer(output)
    # Header row
    writer.writerow(["ID", "Date", "Type", "Account", "Destination Account", "Category", "Subcategory", "Amount (INR)", "Note", "Tag"])

    for r in rows:
        writer.writerow([
            r["id"],
            _csv_safe(r["date"]),
            _csv_safe(r["transaction_type"]),
            _csv_safe(r["account_name"] or ""),
            _csv_safe(r["target_account_name"] or ""),
            _csv_safe(r["category_name"] or ""),
            _csv_safe(r["subcategory_name"] or ""),
            f"{r['amount']:.2f}",
            _csv_safe(r["note"] or ""),
            _csv_safe(r["tag"] or "")
        ])

    csv_data = output.getvalue()
    output.close()

    filename = f"ExpenseTracker_Export_{date.today().strftime('%Y%m%d')}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@api_v1.route('/reports/summary', methods=['GET'])
@token_required
def get_reports_summary():
    """
    Returns aggregated figures, category distribution, top expenses, and
    chronological transaction ledger for any custom date range or preset period.
    """
    user_id = request.user["id"]
    today = date.today()
    start_arg = (request.args.get("start_date") or "").strip()
    end_arg = (request.args.get("end_date") or "").strip()
    period_label = (request.args.get("period_label") or "").strip()

    if start_arg and end_arg:
        try:
            start_dt = datetime.strptime(start_arg, "%Y-%m-%d").date()
            end_dt = datetime.strptime(end_arg, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"success": False, "error": "Invalid date format. Use YYYY-MM-DD."}), 400
        if start_dt > end_dt:
            start_dt, end_dt = end_dt, start_dt
        start_date = start_dt.strftime("%Y-%m-%d")
        end_date = end_dt.strftime("%Y-%m-%d")
        cashflow = database.get_date_range_cashflow_summary(user_id, start_date, end_date)
        default_period = f"{start_dt.strftime('%d %b %Y')} - {end_dt.strftime('%d %b %Y')}"
        period_display = period_label if period_label else default_period
        month = end_dt.month
        year = end_dt.year
    else:
        month = int(request.args.get("month", today.month))
        year = int(request.args.get("year", today.year))
        last_day = calendar.monthrange(year, month)[1]
        start_date = f"{year:04d}-{month:02d}-01"
        end_date = f"{year:04d}-{month:02d}-{last_day:02d}"
        cashflow = database.get_monthly_cashflow_summary(user_id, month, year)
        period_display = period_label if period_label else date(year, month, 1).strftime("%B %Y")

    conn = database.get_db_connection()
    cursor = conn.cursor()

    # Category breakdown for EXPENSE transactions in window
    cursor.execute("""
        SELECT COALESCE(c.name, 'Other') as category_name,
               COALESCE(c.color_hex, '#6B7280') as color,
               SUM(t.amount) as total_amount,
               COUNT(t.id) as count
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id
        WHERE t.user_id = ? AND t.transaction_type = 'EXPENSE' AND t.date >= ? AND t.date <= ?
        GROUP BY c.id, c.name, c.color_hex
        ORDER BY total_amount DESC
    """, (user_id, start_date, end_date))
    categories = [dict(r) for r in cursor.fetchall()]

    # Top 5 highest expenses in window
    cursor.execute("""
        SELECT t.id, t.date, t.amount, t.note,
               COALESCE(c.name, 'Other') as category_name,
               COALESCE(a.name, 'Account') as account_name
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id
        LEFT JOIN accounts a ON t.account_id = a.id
        WHERE t.user_id = ? AND t.transaction_type = 'EXPENSE' AND t.date >= ? AND t.date <= ?
        ORDER BY t.amount DESC LIMIT 5
    """, (user_id, start_date, end_date))
    top_expenses = [dict(r) for r in cursor.fetchall()]

    # Full chronological transaction ledger for clean statement print
    cursor.execute("""
        SELECT t.id, t.date, t.transaction_type, t.amount, COALESCE(t.note, '') as note,
               COALESCE(c.name, CASE WHEN t.transaction_type = 'TRANSFER' THEN 'Transfer' ELSE 'General' END) as category_name,
               COALESCE(a.name, 'Account') as account_name,
               COALESCE(dest.name, '') as target_account_name
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id
        LEFT JOIN accounts a ON t.account_id = a.id
        LEFT JOIN accounts dest ON t.target_account_id = dest.id
        WHERE t.user_id = ? AND t.date >= ? AND t.date <= ?
        ORDER BY t.date DESC, t.id DESC
    """, (user_id, start_date, end_date))
    transactions = [dict(r) for r in cursor.fetchall()]

    conn.close()

    return jsonify({
        "success": True,
        "statement": {
            "period": period_display,
            "start_date": start_date,
            "end_date": end_date,
            "month": month,
            "year": year,
            "cashflow": cashflow,
            "categories": categories,
            "top_expenses": top_expenses,
            "transactions": transactions,
            "tx_count": len(transactions),
            "generated_at": datetime.now().strftime("%d %b %Y, %I:%M %p")
        }
    }), 200

# ==================================================
# 14. Multi-Currency & Localization Engine (Phase 16)
# ==================================================

@api_v1.route('/currencies', methods=['GET'])
def get_supported_currencies():
    """
    Returns list of supported international currencies with live exchange rates,
    last updated timestamp, and user-facing display pairs (e.g. 1 USD = ₹86.50).
    """
    import fx_service
    currencies = fx_service.get_currencies_with_live_rates()
    return jsonify({"success": True, "currencies": currencies}), 200

@api_v1.route('/user/currency', methods=['GET'])
@token_required
def get_user_currency_endpoint():
    user_id = request.user["id"]
    curr = database.get_user_currency(user_id)
    return jsonify({"success": True, "currency": curr}), 200

@api_v1.route('/user/currency', methods=['POST'])
@token_required
def set_user_currency_endpoint():
    user_id = request.user["id"]
    data = request.get_json() or {}
    code = data.get("currency_code", "INR")
    updated = database.set_user_currency(user_id, code)
    return jsonify({"success": True, "currency": updated, "message": f"Currency updated to {updated['code']} ({updated['symbol']})"}), 200

# ==================================================
# 15. Smart AI Receipt Scanner Engine (Phase 17)
# ==================================================

# Known merchants and their default category mappings
MERCHANT_CATEGORY_RULES = [
    # Food & Dining
    (r'(?i)\b(starbucks|cafe|costa|ccd|blue tokai|barista|third wave)\b', "Food & Dining", "Coffee & Beverage"),
    (r'(?i)\b(mcdonald\'?s|kfc|burger king|subway|wendy\'?s|domino\'?s|pizza hut)\b', "Food & Dining", "Fast Food"),
    (r'(?i)\b(zomato|swiggy|eatsure|foodpanda)\b', "Food & Dining", "Online Food Delivery"),
    (r'(?i)\b(restaurant|bistro|diner|kitchen|dhaba|bar & grill|bakery)\b', "Food & Dining", "Restaurant Dining"),
    # Transportation
    (r'(?i)\b(uber|ola|rapido|blusmart|lyft|cab|taxi)\b', "Transportation", "Ride Hailing"),
    (r'(?i)\b(shell|bpcl|hpcl|indian oil|petrol|fuel|cng|diesel)\b', "Transportation", "Fuel"),
    (r'(?i)\b(metro|railway|irctc|flight|indigo|air india|fastag)\b', "Transportation", "Transit / Toll"),
    # Groceries
    (r'(?i)\b(blinkit|zepto|instamart|bigbasket|dunzo)\b', "Groceries", "Quick Commerce Grocery"),
    (r'(?i)\b(d-mart|dmart|reliance fresh|nature\'?s basket|spencer|supermarket|kirana|grocery)\b', "Groceries", "Supermarket"),
    # Shopping
    (r'(?i)\b(amazon|flipkart|myntra|ajio|meesho|tata cliq)\b', "Shopping", "Online Shopping"),
    (r'(?i)\b(zara|h&m|uniqlo|decathlon|westside|pantaloons|lifestyle)\b', "Shopping", "Apparel & Gear"),
    # Healthcare
    (r'(?i)\b(apollo|medplus|pharmeasy|1mg|tata 1mg|pharmacy|chemist|hospital|clinic|pathology|diagnostic)\b', "Healthcare", "Medical & Pharmacy"),
    # Entertainment
    (r'(?i)\b(pvr|inox|cinepolis|bookmyshow|movie|cinema|theater)\b', "Entertainment", "Movies & Events"),
    (r'(?i)\b(netflix|spotify|prime video|hotstar|disney|apple music|youtube premium)\b', "Entertainment", "Digital Subscriptions"),
    # Bills & Utilities
    (r'(?i)\b(airtel|jio|vodafone|vi|bsnl|broadband|wifi)\b', "Bills & Utilities", "Mobile & Internet"),
    (r'(?i)\b(electricity|bescom|tata power|adani power|water board|igl|indane|hp gas)\b', "Bills & Utilities", "Utilities"),
]

SAMPLE_RECEIPTS = {
    "starbucks": {
        "text": "STARBUCKS COFFEE\nStore #4829 - Indiranagar, BLR\nDate: 2026-09-24 14:32\n1x Caffe Latte - Rs. 380.00\n1x Butter Croissant - Rs. 240.00\nCGST (2.5%): Rs. 15.50\nSGST (2.5%): Rs. 15.50\nTotal Amount: Rs. 651.00\nPayment: UPI / Card",
        "merchant": "Starbucks Coffee",
        "amount": 651.00,
        "date": "2026-09-24",
        "category": "Food & Dining",
        "subcategory": "Coffee & Beverage"
    },
    "shell_fuel": {
        "text": "SHELL PETROL STATION\nStation 082 - Ring Road\nDate: 2026-09-24 09:15\nFuel Type: V-Power Petrol\nLitres: 28.50 L\nRate: 104.20 / L\nTotal Bill Amount: Rs. 2969.70\nPaid via Credit Card",
        "merchant": "Shell Petrol Station",
        "amount": 2969.70,
        "date": "2026-09-24",
        "category": "Transportation",
        "subcategory": "Fuel"
    },
    "apollo_pharmacy": {
        "text": "APOLLO PHARMACY LTD\nBranch: Koramangala\nInvoice: AP-98432\nDate: 2026-09-23\nMedicines & Healthcare\n1x Multivitamin 30s - Rs. 450.00\n1x Pain Relief Gel - Rs. 185.00\nTotal Net Payable: Rs. 635.00",
        "merchant": "Apollo Pharmacy",
        "amount": 635.00,
        "date": "2026-09-23",
        "category": "Healthcare",
        "subcategory": "Medical & Pharmacy"
    },
    "blinkit_grocery": {
        "text": "BLINKIT ORDER #BK-78921\n10-Minute Delivery\nDate: 2026-09-24 18:20\nOrganic Milk 2L, Bread, Eggs, Fresh Vegetables\nTotal Order Value: Rs. 488.00\nPaid via UPI",
        "merchant": "Blinkit",
        "amount": 488.00,
        "date": "2026-09-24",
        "category": "Groceries",
        "subcategory": "Quick Commerce Grocery"
    }
}

@api_v1.route('/receipts/scan', methods=['POST'])
@token_required
def scan_receipt_endpoint():
    """
    Parses an uploaded receipt image, raw OCR text, or simulation preset.
    Uses ocr_service with honest error reporting if no OCR engine is configured.
    Enforces user confirmation before saving any transaction.
    """
    import ocr_service
    user_id = request.user["id"]
    
    data = {}
    if request.is_json:
        data = request.get_json() or {}
    else:
        data = request.form.to_dict()

    raw_text = data.get("raw_text", "").strip()
    sample_key = data.get("sample_type", "").strip().lower()

    if sample_key in SAMPLE_RECEIPTS:
        raw_text = SAMPLE_RECEIPTS[sample_key]["text"]

    # If an image file was uploaded
    if 'receipt_image' in request.files:
        file = request.files['receipt_image']
        if file and file.filename:
            allowed_exts = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.heic', '.bmp'}
            ext = os.path.splitext(file.filename)[1].lower()
            if ext and ext not in allowed_exts:
                return jsonify({"success": False, "error": "Unsupported file type. Please upload an image file (PNG, JPG, WEBP)."}), 400
            image_bytes = file.read(5 * 1024 * 1024 + 1)
            if len(image_bytes) > 5 * 1024 * 1024:
                return jsonify({"success": False, "error": "Receipt image exceeds 5 MB maximum size."}), 413
            if not raw_text:
                extracted_text, err = ocr_service.extract_text_from_image(image_bytes, file.filename)
                if err or not extracted_text:
                    return jsonify({
                        "success": False,
                        "ocr_available": ocr_service.is_ocr_engine_configured(),
                        "error": err or "Could not extract text from receipt image.",
                        "message": "Real-time image OCR requires Tesseract OCR or OCR_API_KEY environment variable. You can still paste receipt/SMS text directly or fill manually."
                    }), 422
                raw_text = extracted_text

    if not raw_text:
        return jsonify({
            "success": False,
            "error": "No receipt text or image provided to scan.",
            "message": "Please provide an image, sample preset, or paste bill/SMS text."
        }), 400

    parsed = ocr_service.parse_receipt_entities(raw_text)
    if not parsed.get("success"):
        return jsonify(parsed), 400

    r = parsed["receipt"]

    # Match category in user's categories
    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM categories WHERE (user_id = ? OR user_id IS NULL) AND LOWER(name) = LOWER(?) LIMIT 1",
                       (user_id, r["category_name"]))
        cat_row = cursor.fetchone()
        cat_id = cat_row["id"] if cat_row else 1
        cat_name = cat_row["name"] if cat_row else r["category_name"]
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "receipt": {
            "merchant": r["merchant"],
            "amount": r["amount"],
            "date": r["date"],
            "date_inferred": r["date_inferred"],
            "category_id": cat_id,
            "category_name": cat_name,
            "subcategory": r["subcategory_name"],
            "note": f"Receipt from {r['merchant']}",
            "confidence": r["confidence_score"],
            "raw_snippet": raw_text[:200],
            "requires_user_confirmation": True
        },
        "message": f"Parsed receipt from {r['merchant']} (₹{r['amount']:.2f}). Please review and confirm."
    }), 200

# ==================================================
# 16. Automation & Real-World Intelligence Endpoints (Phase 6)
# ==================================================

@api_v1.route('/parser/parse-sms', methods=['POST'])
@token_required
def parse_sms_endpoint():
    """
    Parses SMS/UPI/Bank notification text, checks duplicate transaction risk,
    and returns a structured transaction proposal for user confirmation.
    """
    user_id = request.user["id"]
    data = request.get_json() or {}
    sms_text = (data.get("text") or "").strip()

    if not sms_text:
        return jsonify({"success": False, "error": "No text provided to parse."}), 400

    parsed = sms_parser_service.parse_sms_text(sms_text)
    if not parsed.get("success"):
        return jsonify(parsed), 422

    # Check for potential duplicates in ledger
    dup = sms_parser_service.detect_duplicate_transaction(
        user_id=user_id,
        amount=parsed["amount"],
        tx_date=parsed["date"],
        ref_number=parsed.get("ref_number")
    )

    # Match category in user's category list
    conn = database.get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, name FROM categories 
        WHERE (user_id = ? OR user_id IS NULL) AND LOWER(name) = LOWER(?)
        LIMIT 1
    """, (user_id, parsed["category_inferred"]))
    cat_row = cursor.fetchone()
    cat_id = cat_row["id"] if cat_row else 1
    cat_name = cat_row["name"] if cat_row else parsed["category_inferred"]

    # Select default account if not provided
    cursor.execute("SELECT id, name FROM accounts WHERE user_id = ? ORDER BY id ASC LIMIT 1", (user_id,))
    acc_row = cursor.fetchone()
    acc_id = acc_row["id"] if acc_row else 1
    acc_name = acc_row["name"] if acc_row else "Primary"

    # Log to transaction_parse_events table
    import json
    parse_event_id = None
    try:
        cursor.execute("""
            INSERT INTO transaction_parse_events (user_id, source_type, raw_text, parsed_data_json, confidence, status)
            VALUES (?, 'SMS', ?, ?, ?, 'PENDING')
        """, (user_id, sms_text, json.dumps(parsed), parsed["confidence"]))
        parse_event_id = cursor.lastrowid
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "parse_event_id": parse_event_id,
        "transaction": {
            "amount": parsed["amount"],
            "transaction_type": parsed["transaction_type"],
            "merchant": parsed["merchant"],
            "merchant_clean": parsed["merchant_clean"],
            "date": parsed["date"],
            "bank_name": parsed["bank_name"],
            "account_last4": parsed["account_last4"],
            "ref_number": parsed["ref_number"],
            "confidence": parsed["confidence"],
            "category_id": cat_id,
            "category_name": cat_name,
            "account_id": acc_id,
            "account_name": acc_name,
            "note": f"{parsed['merchant_clean']} ({parsed['bank_name']})" if parsed['bank_name'] else parsed['merchant_clean'],
            "requires_user_confirmation": True
        },
        "duplicate_warning": dup,
        "message": "Transaction parsed successfully. Please review and confirm before saving."
    }), 200


@api_v1.route('/parser/confirm-transaction', methods=['POST'])
@token_required
def confirm_parsed_transaction_endpoint():
    """
    Saves a user-confirmed parsed transaction into the official ledger.
    Guarantees user control: no transaction is saved without explicit review.
    """
    user_id = request.user["id"]
    data = request.get_json() or {}

    amount = data.get("amount")
    if amount is None:
        return jsonify({"success": False, "error": "Amount is required."}), 400

    account_id = data.get("account_id")
    if not account_id:
        conn = database.get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM accounts WHERE user_id = ? ORDER BY id ASC LIMIT 1", (user_id,))
        acc = cursor.fetchone()
        conn.close()
        account_id = acc["id"] if acc else 1

    tx_type = data.get("transaction_type", "EXPENSE").upper()
    tx_date = data.get("date", date.today().strftime("%Y-%m-%d"))
    category_id = data.get("category_id")
    note = data.get("note", "").strip()
    tag = data.get("tag", "SMS-Import")
    parse_event_id = data.get("parse_event_id")

    try:
        tx_id = database.record_transaction(
            user_id=user_id,
            account_id=account_id,
            transaction_type=tx_type,
            amount=amount,
            date=tx_date,
            category_id=category_id,
            note=note,
            tag=tag
        )

        if parse_event_id:
            try:
                conn = database.get_db_connection()
                conn.execute("""
                    UPDATE transaction_parse_events
                    SET status = 'CONFIRMED'
                    WHERE id = ? AND user_id = ?
                """, (parse_event_id, user_id))
                conn.commit()
                conn.close()
            except Exception:
                pass

        return jsonify({
            "success": True,
            "message": "Transaction verified and saved to ledger successfully.",
            "transaction_id": tx_id
        }), 201
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"success": False, "error": f"Failed to record transaction: {str(e)}"}), 500


@api_v1.route('/subscriptions/overview', methods=['GET'])
@token_required
def subscriptions_overview_endpoint():
    """
    Returns monthly/yearly recurring totals, breakdown, upcoming dues, and duplicate warnings.
    """
    user_id = request.user["id"]
    summary = subscription_service.get_subscription_summary(user_id)
    return jsonify({
        "success": True,
        "subscriptions": summary
    }), 200


@api_v1.route('/subscriptions/candidates', methods=['GET'])
@token_required
def subscriptions_candidates_endpoint():
    """
    Scans historical transactions to detect recurring charges not yet tracked as recurring bills.
    """
    user_id = request.user["id"]
    candidates = subscription_service.discover_subscription_candidates(user_id)
    return jsonify({
        "success": True,
        "candidates": candidates
    }), 200


@api_v1.route('/subscriptions/convert-candidate', methods=['POST'])
@token_required
def convert_subscription_candidate_endpoint():
    """
    Converts a discovered recurring subscription candidate into an official recurring bill.
    """
    user_id = request.user["id"]
    data = request.get_json() or {}
    title = (data.get("title") or "").strip()
    amount = data.get("amount")

    if not title or amount is None:
        return jsonify({"success": False, "error": "Title and amount are required."}), 400
    try:
        amount = round(float(amount), 2)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid amount"}), 400
    if amount <= 0:
        return jsonify({"success": False, "error": "Amount must be positive"}), 400

    frequency = data.get("frequency", "MONTHLY").upper()
    due_date = data.get("due_date", date.today().strftime("%Y-%m-%d"))
    category_id = data.get("category_id")

    bill_id = subscription_service.convert_candidate_to_recurring(
        user_id=user_id,
        title=title,
        amount=amount,
        frequency=frequency,
        due_date=due_date,
        category_id=category_id
    )

    return jsonify({
        "success": True,
        "message": f"'{title}' converted to recurring bill successfully.",
        "bill_id": bill_id
    }), 201


@api_v1.route('/cashflow/calendar', methods=['GET'])
@token_required
def cashflow_calendar_endpoint():
    """
    Returns day-by-day cashflow timeline with actual, committed, and projected balances.
    """
    user_id = request.user["id"]
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")

    calendar_data = cashflow_calendar_service.get_cashflow_calendar(
        user_id=user_id,
        start_date=start_date,
        end_date=end_date
    )
    return jsonify({
        "success": True,
        "cashflow": calendar_data
    }), 200


@api_v1.route('/goals/intelligence', methods=['GET'])
@token_required
def goals_intelligence_endpoint():
    """
    Returns pacing, required monthly savings, and projected completion date for goals.
    """
    user_id = request.user["id"]
    goals_data = alerts_engine.get_goal_intelligence(user_id)
    return jsonify({
        "success": True,
        "goals": goals_data
    }), 200


@api_v1.route('/alerts', methods=['GET'])
@token_required
def get_alerts_endpoint():
    """
    Evaluates current financial health and returns active alerts with 24h deduplication.
    """
    user_id = request.user["id"]
    alerts_engine.evaluate_and_generate_alerts(user_id)
    active_alerts = alerts_engine.get_active_alerts(user_id)
    return jsonify({
        "success": True,
        "alerts": active_alerts
    }), 200


@api_v1.route('/alerts/<int:alert_id>/dismiss', methods=['POST'])
@token_required
def dismiss_alert_endpoint(alert_id):
    """
    Dismisses / marks an alert as read.
    """
    user_id = request.user["id"]
    dismissed = alerts_engine.dismiss_alert(user_id, alert_id)
    if dismissed:
        return jsonify({"success": True, "message": "Alert dismissed."}), 200
    else:
        return jsonify({"success": False, "error": "Alert not found or already dismissed."}), 404

