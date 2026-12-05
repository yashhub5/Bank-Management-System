import json
import logging
import os
from decimal import Decimal, InvalidOperation

import redis
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
from flask_jwt_extended import (
    JWTManager,
    create_access_token,
    get_jwt_identity,
    jwt_required,
)
from sqlalchemy import create_engine, text

# Load local environment variables from .env (never commit that file).
load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": ["*"]}})

# ---------------- APPLICATION CONFIG ----------------
app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY")
if not app.config["JWT_SECRET_KEY"]:
    raise RuntimeError("JWT_SECRET_KEY is missing. Add it to your .env file.")

jwt = JWTManager(app)

# ---------------- DATABASE ----------------
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing. Add it to your .env file.")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)

# ---------------- REDIS ----------------
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
redis_client = redis.Redis.from_url(
    REDIS_URL,
    decode_responses=True,
    max_connections=int(os.getenv("REDIS_MAX_CONNECTIONS", "20")),
    socket_connect_timeout=1,
    socket_timeout=1,
)

CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
LOGIN_LIMIT = int(os.getenv("LOGIN_LIMIT", "5"))
LOGIN_WINDOW_SECONDS = int(os.getenv("LOGIN_WINDOW_SECONDS", "60"))


def balance_cache_key(user_id):
    """Return the cache key for one user's account balance."""
    return f"bank:user:{user_id}:balance"


def transactions_cache_key(user_id):
    """Return the cache key for one user's transaction history."""
    return f"bank:user:{user_id}:transactions"


def invalidate_user_cache(user_id, include_transactions=False):
    """Delete cached data after a successful database write."""
    keys = [balance_cache_key(user_id)]
    if include_transactions:
        keys.append(transactions_cache_key(user_id))

    try:
        redis_client.delete(*keys)
    except redis.RedisError:
        logger.exception("Redis cache invalidation failed for user_id=%s", user_id)


def increment_login_attempts(key):
    """Atomically increment a login counter and set its TTL on first use."""
    script = """
    local count = redis.call('INCR', KEYS[1])
    if count == 1 then
        redis.call('EXPIRE', KEYS[1], ARGV[1])
    end
    return count
    """
    return int(redis_client.eval(script, 1, key, LOGIN_WINDOW_SECONDS))


# ---------------- HOME / FRONTEND ----------------
@app.route("/")
def home():
    return render_template("index.html")


@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html")


@app.route("/login-page")
def login_page():
    return render_template("login.html")


# ---------------- LOGIN ----------------
@app.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    password = data.get("password")

    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400

    # Rate-limit by both client IP and normalized username.
    client_ip = request.remote_addr or "unknown"
    rate_limit_key = f"bank:ratelimit:login:{client_ip}:{username.strip().lower()}"

    try:
        attempts = increment_login_attempts(rate_limit_key)
    except redis.RedisError:
        logger.exception("Redis unavailable while checking login rate limit")
        return jsonify({"error": "Login is temporarily unavailable. Please try again."}), 503

    if attempts > LOGIN_LIMIT:
        return jsonify({"error": "Too many login attempts. Try again later."}), 429

    with engine.connect() as conn:
        result = conn.execute(
            text("""
                SELECT id, password
                FROM customer
                WHERE username = :username
            """),
            {"username": username},
        )
        user = result.fetchone()

    if user is None or password != user.password:
        return jsonify({"error": "Invalid username or password"}), 401

    # Clear the counter after successful authentication.
    try:
        redis_client.delete(rate_limit_key)
    except redis.RedisError:
        logger.exception("Could not clear successful login counter")

    access_token = create_access_token(identity=str(user.id))
    return jsonify({"access_token": access_token}), 200


# ---------------- DEPOSIT ----------------
@app.route("/deposit", methods=["POST"])
@jwt_required()
def deposit():
    data = request.get_json(silent=True) or {}

    try:
        amount = Decimal(str(data.get("amount", "0")))
    except (InvalidOperation, TypeError):
        return jsonify({"error": "Invalid amount"}), 400

    if not amount.is_finite() or amount <= 0:
        return jsonify({"error": "Invalid amount"}), 400

    user_id = int(get_jwt_identity())
    with engine.begin() as conn:
        updated_balance = conn.execute(
            text("""
                UPDATE customer
                SET balance = balance + :amount
                WHERE id = :id
                RETURNING balance
            """),
            {"amount": amount, "id": user_id},
        ).scalar_one_or_none()

        if updated_balance is None:
            return jsonify({"error": "User not found"}), 404

    # Invalidate only after PostgreSQL commits successfully.
    invalidate_user_cache(user_id)

    return jsonify({"message": "Deposit successful", "amount": str(amount)}), 200


# ---------------- WITHDRAW ----------------
@app.route("/withdraw", methods=["POST"])
@jwt_required()
def withdraw():
    data = request.get_json(silent=True) or {}

    try:
        amount = Decimal(str(data.get("amount", "0")))
    except (InvalidOperation, TypeError):
        return jsonify({"error": "Invalid amount"}), 400

    if not amount.is_finite() or amount <= 0:
        return jsonify({"error": "Enter positive amount"}), 400

    user_id = int(get_jwt_identity())
    with engine.begin() as conn:
        updated_balance = conn.execute(
            text("""
                UPDATE customer
                SET balance = balance - :amount
                WHERE id = :id AND balance >= :amount
                RETURNING balance
            """),
            {"amount": amount, "id": user_id},
        ).scalar_one_or_none()

        if updated_balance is None:
            user_exists = conn.execute(
                text("SELECT id FROM customer WHERE id = :id"),
                {"id": user_id},
            ).scalar_one_or_none()
            if user_exists is None:
                return jsonify({"error": "User not found"}), 404
            return jsonify({"error": "No sufficient funds"}), 400

        conn.execute(
            text("""
                INSERT INTO transactions (customer_id, amount, txn_type)
                VALUES (:id, :amount, :type)
            """),
            {"id": user_id, "amount": -amount, "type": "withdraw"},
        )

    invalidate_user_cache(user_id, include_transactions=True)
    return jsonify({"message": "Withdraw successful", "amount": str(amount)}), 200


# ---------------- TRANSFER ----------------
@app.route("/transfer", methods=["POST"])
@jwt_required()
def transfer_money():
    data = request.get_json(silent=True) or {}
    sender_id = int(get_jwt_identity())
    try:
        receiver_id = int(data.get("receiver_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid receiver ID"}), 400

    try:
        amount = Decimal(str(data.get("amount", "0")))
    except (InvalidOperation, TypeError):
        return jsonify({"error": "Invalid amount"}), 400

    if not receiver_id:
        return jsonify({"error": "Receiver ID is required"}), 400
    if not amount.is_finite() or amount <= 0:
        return jsonify({"error": "Invalid amount"}), 400
    if str(receiver_id) == str(sender_id):
        return jsonify({"error": "Cannot transfer to the same account"}), 400

    with engine.begin() as conn:
        # Validate the receiver before changing the sender's balance.
        receiver = conn.execute(
            text("SELECT id FROM customer WHERE id = :id"),
            {"id": receiver_id},
        ).scalar_one_or_none()
        if receiver is None:
            return jsonify({"error": "Receiver not found"}), 404

        # Conditional UPDATE prevents concurrent transfers from overspending.
        updated_balance = conn.execute(
            text("""
                UPDATE customer
                SET balance = balance - :amount
                WHERE id = :id AND balance >= :amount
                RETURNING balance
            """),
            {"amount": amount, "id": sender_id},
        ).scalar_one_or_none()

        if updated_balance is None:
            sender_exists = conn.execute(
                text("SELECT id FROM customer WHERE id = :id"),
                {"id": sender_id},
            ).scalar_one_or_none()
            if sender_exists is None:
                return jsonify({"error": "Sender not found"}), 404
            return jsonify({"error": "Insufficient funds"}), 400

        conn.execute(
            text("UPDATE customer SET balance = balance + :amount WHERE id = :id"),
            {"amount": amount, "id": receiver_id},
        )

        reference_id = f"TXN{sender_id}{receiver_id}{amount}"
        conn.execute(
            text("""
                INSERT INTO transactions(reference_id, customer_id, amount, txn_type)
                VALUES(:ref, :id, :amount, :type)
            """),
            {"ref": reference_id, "id": sender_id, "amount": -amount, "type": "transfer_sent"},
        )
        conn.execute(
            text("""
                INSERT INTO transactions(reference_id, customer_id, amount, txn_type)
                VALUES(:ref, :id, :amount, :type)
            """),
            {"ref": reference_id, "id": receiver_id, "amount": amount, "type": "transfer_received"},
        )

    # Invalidate both accounts only after the transfer transaction commits.
    invalidate_user_cache(sender_id, include_transactions=True)
    invalidate_user_cache(receiver_id, include_transactions=True)

    return jsonify({"message": "Transfer Successful", "reference_id": reference_id, "amount": str(amount)}), 200


# ---------------- CHECK BALANCE (CACHE-ASIDE) ----------------
@app.route("/check_balance", methods=["GET"])
@jwt_required()
def check_balance():
    user_id = int(get_jwt_identity())
    cache_key = balance_cache_key(user_id)

    try:
        cached_balance = redis_client.get(cache_key)
    except redis.RedisError:
        logger.exception("Redis read failed for balance; falling back to PostgreSQL")
        cached_balance = None

    if cached_balance is not None:
        return jsonify({"customer_id": user_id, "balance": cached_balance, "cache": "HIT"}), 200

    with engine.connect() as conn:
        balance = conn.execute(
            text("SELECT balance FROM customer WHERE id = :id"),
            {"id": user_id},
        ).scalar_one_or_none()

    if balance is None:
        return jsonify({"error": "User not found"}), 404

    balance_value = str(balance)
    try:
        redis_client.setex(cache_key, CACHE_TTL_SECONDS, balance_value)
    except redis.RedisError:
        logger.exception("Redis write failed for balance cache")

    return jsonify({"customer_id": user_id, "balance": balance_value, "cache": "MISS"}), 200


# ---------------- TRANSACTIONS (CACHE-ASIDE) ----------------
@app.route("/transactions", methods=["GET"])
@jwt_required()
def get_transactions():
    user_id = int(get_jwt_identity())
    cache_key = transactions_cache_key(user_id)

    try:
        cached_transactions = redis_client.get(cache_key)
    except redis.RedisError:
        logger.exception("Redis read failed for transactions; falling back to PostgreSQL")
        cached_transactions = None

    if cached_transactions is not None:
        return jsonify(json.loads(cached_transactions)), 200

    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT txn_id, amount, txn_type
                FROM transactions
                WHERE customer_id = :id
                ORDER BY txn_id DESC
            """),
            {"id": user_id},
        ).fetchall()

    transactions = [
        {"txn_id": row.txn_id, "amount": str(row.amount), "txn_type": row.txn_type}
        for row in rows
    ]

    try:
        redis_client.setex(cache_key, CACHE_TTL_SECONDS, json.dumps(transactions))
    except redis.RedisError:
        logger.exception("Redis write failed for transactions cache")

    return jsonify(transactions), 200


# ---------------- RUN ----------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5002, debug=os.getenv("FLASK_DEBUG", "false").lower() == "true")
