"""HTTP API and static hosting for the Buben Telegram Mini App."""
from __future__ import annotations

import hashlib
import ipaddress
import hmac
import json
import logging
import os
import re
import secrets
import time
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from http.cookies import SimpleCookie
from uuid import UUID, uuid4

from ..postgres import PostgresMessageRepository

log = logging.getLogger("group_intelligence.miniapp")

# IP geolocation cache: (country_code, expires_at), shared by request threads.
_GEOIP_CACHE: dict[str, tuple[str | None, float]] = {}
_GEOIP_CACHE_LOCK = threading.Lock()
_GEOIP_CACHE_TTL = 6 * 60 * 60
_GEOIP_CACHE_MAX = 2048


def _country_for_ip(ip: str) -> str | None:
    now = time.monotonic()
    with _GEOIP_CACHE_LOCK:
        cached = _GEOIP_CACHE.get(ip)
        if cached and cached[1] > now:
            return cached[0]
    country = None
    try:
        request = urllib.request.Request(
            f"https://ipwho.is/{ip}",
            headers={"Accept": "application/json", "User-Agent": "Buben-MiniApp/1.0"},
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            data = json.loads(response.read(16_384).decode("utf-8"))
        if data.get("success") is True:
            country = str(data.get("country_code") or "").upper() or None
    except Exception as error:
        log.warning("IP geolocation lookup failed: %s", error)
        return None
    with _GEOIP_CACHE_LOCK:
        if len(_GEOIP_CACHE) >= _GEOIP_CACHE_MAX:
            _GEOIP_CACHE.clear()
        _GEOIP_CACHE[ip] = (country, now + _GEOIP_CACHE_TTL)
    return country




def validate_init_data(init_data: str, bot_token: str, *, now: int | None = None,
                       max_age: int = 86400) -> dict:
    """Validate Telegram WebApp initData and return its signed user object."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > 16_384:
        raise ValueError("missing or oversized Telegram initData")
    from urllib.parse import parse_qsl
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate Telegram initData fields")
    values = dict(pairs)
    received_hash = values.pop("hash", "")
    if not received_hash or len(received_hash) != 64:
        raise ValueError("invalid Telegram initData hash")
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise ValueError("Telegram initData signature mismatch")
    try:
        auth_date = int(values["auth_date"])
        user = json.loads(values["user"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Telegram initData is incomplete") from None
    current = int(time.time()) if now is None else int(now)
    if auth_date > current + 60 or current - auth_date > max_age:
        raise ValueError("Telegram initData has expired")
    if not isinstance(user, dict) or type(user.get("id")) is not int:
        raise ValueError("Telegram user is missing")
    return user


class MiniAppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, repository, bot_token, responder=None):
        super().__init__(address, handler)
        self.repository = repository
        self.bot_token = bot_token
        self.responder = responder
        self.generation_events: dict[tuple[int, str], threading.Event] = {}
        self.generation_lock = threading.Lock()
        self.request_locks: dict[tuple[int, str, str], dict] = {}
        self.request_lock_guard = threading.Lock()

    def acquire_request_lock(self, key):
        with self.request_lock_guard:
            entry = self.request_locks.get(key)
            if entry is None:
                entry = {"lock": threading.Lock(), "users": 0}
                self.request_locks[key] = entry
            entry["users"] += 1
        entry["lock"].acquire()
        return key, entry

    def release_request_lock(self, token):
        key, entry = token
        entry["lock"].release()
        with self.request_lock_guard:
            entry["users"] -= 1
            if entry["users"] == 0 and self.request_locks.get(key) is entry:
                self.request_locks.pop(key, None)

    def expire_generation_event(self, key, event):
        def cleanup():
            with self.generation_lock:
                if self.generation_events.get(key) is event:
                    self.generation_events.pop(key, None)
        timer = threading.Timer(60, cleanup)
        timer.daemon = True
        timer.start()


class MiniAppHandler(BaseHTTPRequestHandler):
    server: MiniAppServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.info("miniapp %s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload, content_type="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("invalid content length") from None
        # A Mini App request may include one bounded image encoded as a data URL.
        if length < 0 or length > 4_500_000:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("invalid JSON") from None
        if not isinstance(value, dict):
            raise ValueError("JSON object required")
        return value

    def _client_country(self) -> str | None:
        """Return the GeoIP country code for the public client IP."""
        forwarded = self.headers.get("X-Forwarded-For", "")
        candidate = forwarded.split(",", 1)[0].strip() if forwarded else ""
        if not candidate:
            candidate = self.headers.get("X-Real-IP", "").strip()
        if not candidate:
            candidate = self.client_address[0]
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            log.warning("Could not determine client IP for regional check")
            return None
        if not address.is_global:
            log.warning("Regional check received a non-public client IP")
            return None
        return _country_for_ip(str(address))

    def _is_region_blocked(self) -> bool:
        """Block requests whose public client IP geolocates to a restricted country."""
        return self._client_country() in {"RU", "US", "GB"}

    def _guest_cookie_user(self):
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(raw_cookie)
            token = cookies.get("buben_guest")
            if token is None:
                return None
            value = token.value
            guest_id, expires, signature = value.split(".", 2)
            payload = f"{guest_id}.{expires}"
            expected = hmac.new(
                self.server.bot_token.encode("utf-8"),
                ("buben-guest:" + payload).encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(signature, expected):
                return None
            user_id = int(guest_id)
            if user_id >= 0 or int(expires) < int(time.time()):
                return None
            return {"id": user_id, "username": None, "first_name": "Гость",
                    "last_name": "", "is_guest": True}
        except (ValueError, TypeError):
            return None

    def _create_guest_session(self):
        user_id = -(secrets.randbelow((1 << 62) - 1) + 1)
        expires = int(time.time()) + 30 * 24 * 60 * 60
        payload = f"{user_id}.{expires}"
        signature = hmac.new(
            self.server.bot_token.encode("utf-8"),
            ("buben-guest:" + payload).encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return {"id": user_id, "username": None, "first_name": "Гость",
                "last_name": "", "is_guest": True}, f"{payload}.{signature}"

    def _user(self):
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            raw_token = authorization[7:].strip()
            if not raw_token or len(raw_token) > 256:
                raise ValueError("Invalid Buben session")
            token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            with self._db() as conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS buben_api_sessions (
                    token_hash TEXT PRIMARY KEY, telegram_user_id BIGINT NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    last_used_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                row = conn.execute("""UPDATE buben_api_sessions SET last_used_at = now()
                    WHERE token_hash = %s AND expires_at > now()
                    RETURNING telegram_user_id""", (token_hash,)).fetchone()
            if not row:
                raise ValueError("Buben session expired or invalid")
            user_id = int(row[0])
            with self._db() as conn:
                profile = conn.execute("""SELECT username, first_name, last_name
                    FROM miniapp_users WHERE telegram_user_id = %s""", (user_id,)).fetchone()
            return {"id": user_id, "username": profile[0] if profile else None,
                    "first_name": profile[1] if profile else "",
                    "last_name": profile[2] if profile else "", "is_guest": False}
        header = self.headers.get("X-Telegram-Init-Data", "")
        if header:
            return validate_init_data(header, self.server.bot_token)
        user = self._guest_cookie_user()
        if user is None:
            raise ValueError("Guest session required")
        return user

    def _verify_telegram_id_token(self, id_token, expected_nonce):
        client_id = os.environ.get("BUBEN_TELEGRAM_CLIENT_ID", "").strip()
        if not client_id:
            raise RuntimeError("BUBEN_TELEGRAM_CLIENT_ID is not configured")
        if not isinstance(id_token, str) or not id_token or len(id_token) > 16_384:
            raise ValueError("invalid Telegram ID token")
        try:
            import jwt
            from jwt import PyJWKClient
            jwks = PyJWKClient(
                "https://oauth.telegram.org/.well-known/jwks.json",
                cache_jwk_set=True, lifespan=3600, timeout=5,
            )
            signing_key = jwks.get_signing_key_from_jwt(id_token)
            claims = jwt.decode(
                id_token, signing_key.key, algorithms=["RS256"],
                audience=client_id, issuer="https://oauth.telegram.org",
                leeway=30, options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except RuntimeError:
            raise
        except Exception as error:
            log.warning("Telegram OIDC token validation failed: %s", error)
            raise ValueError("Telegram ID token verification failed") from None
        if not hmac.compare_digest(str(claims.get("nonce", "")), expected_nonce):
            raise ValueError("Telegram nonce mismatch")
        raw_id = claims.get("id", claims.get("sub"))
        try:
            telegram_id = int(raw_id)
        except (TypeError, ValueError):
            raise ValueError("Telegram token has no numeric user ID") from None
        if telegram_id <= 0:
            raise ValueError("invalid Telegram user ID")
        name = str(claims.get("name") or "").strip()
        first_name = str(claims.get("given_name") or name or "Telegram user")[:128]
        last_name = str(claims.get("family_name") or "")[:128]
        username = str(claims.get("preferred_username") or "")[:64] or None
        return {"id": telegram_id, "username": username,
                "first_name": first_name, "last_name": last_name}

    def _db(self):
        import psycopg
        return psycopg.connect(self.server.repository.dsn)

    def _save_user(self, user):
        country = self._client_country()
        with self._db() as conn:
            conn.execute(
                """INSERT INTO miniapp_users
                   (telegram_user_id, username, first_name, last_name, last_seen_at)
                   VALUES (%s, %s, %s, %s, now())
                   ON CONFLICT (telegram_user_id) DO UPDATE SET
                   username = EXCLUDED.username, first_name = EXCLUDED.first_name,
                   last_name = EXCLUDED.last_name, last_seen_at = now()""",
                (user["id"], user.get("username"), user.get("first_name", ""),
                 user.get("last_name", "")),
            )
            conn.execute("""CREATE TABLE IF NOT EXISTS buben_user_profiles (
                telegram_user_id BIGINT PRIMARY KEY, country_code TEXT,
                country_source TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
            if country:
                conn.execute("""INSERT INTO buben_user_profiles
                    (telegram_user_id, country_code, country_source)
                    VALUES (%s, %s, 'ip_geolocation')
                    ON CONFLICT (telegram_user_id) DO UPDATE SET
                    country_code = EXCLUDED.country_code,
                    country_source = EXCLUDED.country_source, updated_at = now()""",
                    (user["id"], country))

    def _age_tables(self, conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS buben_age_restrictions (
            telegram_user_id BIGINT PRIMARY KEY, likelihood DOUBLE PRECISION NOT NULL,
            evidence_count INTEGER NOT NULL DEFAULT 0, evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
            status TEXT NOT NULL DEFAULT 'restricted', created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), lifted_at TIMESTAMPTZ)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS buben_age_assessments (
            telegram_user_id BIGINT PRIMARY KEY, likelihood DOUBLE PRECISION NOT NULL,
            evidence_count INTEGER NOT NULL DEFAULT 0, assessed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            decision TEXT, self_reported_age INTEGER,
            evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
            question_attempts INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("ALTER TABLE buben_age_assessments ADD COLUMN IF NOT EXISTS decision TEXT")
        conn.execute("ALTER TABLE buben_age_assessments ADD COLUMN IF NOT EXISTS self_reported_age INTEGER")
        conn.execute("ALTER TABLE buben_age_assessments ADD COLUMN IF NOT EXISTS evidence JSONB NOT NULL DEFAULT '[]'::jsonb")
        conn.execute("ALTER TABLE buben_age_assessments ADD COLUMN IF NOT EXISTS question_attempts INTEGER NOT NULL DEFAULT 0")

    def _age_restriction(self, user_id):
        with self._db() as conn:
            self._age_tables(conn)
            row = conn.execute(
                "SELECT likelihood, evidence_count, evidence, status FROM buben_age_restrictions WHERE telegram_user_id = %s",
                (user_id,),
            ).fetchone()
        if not row or row[3] != "restricted":
            return None
        return {
            "restricted": True, "likelihood": float(row[0]),
            "evidence_count": int(row[1]), "evidence": row[2] or [],
        }

    def _assess_user_age(self, user_id):
        """Assess every new message; only a clear self-report can restrict."""
        with self._db() as conn:
            self._age_tables(conn)
            active = conn.execute(
                "SELECT 1 FROM buben_age_restrictions WHERE telegram_user_id = %s AND status = 'restricted'",
                (user_id,),
            ).fetchone()
            if active:
                return {"action": "restrict"}
            rows = conn.execute("""SELECT m.content FROM miniapp_messages m
                JOIN miniapp_chats c ON c.id = m.chat_id
                WHERE c.telegram_user_id = %s AND m.role = 'user'
                ORDER BY m.id DESC LIMIT 60""", (user_id,)).fetchall()
            previous = conn.execute(
                """SELECT decision, self_reported_age, question_attempts,
                          likelihood, evidence_count, evidence
                   FROM buben_age_assessments WHERE telegram_user_id = %s""",
                (user_id,),
            ).fetchone()

        messages = [row[0] for row in reversed(rows)]
        if not messages:
            return None

        try:
            from ..age_safety import assess_age_risk, extract_self_reported_age
            previous_decision = previous[0] if previous else None
            attempts = int(previous[2] or 0) if previous else 0
            pending_question = previous_decision in {
                "age_question_sent", "age_question_pending", "age_review_pending"
            }
            disclosure = extract_self_reported_age(
                messages[-1], allow_bare=pending_question
            )

            # Once a user has clearly reported being an adult, contextual school
            # references do not reopen the check. A later explicit minor claim
            # still takes precedence and is handled below.
            if previous_decision == "adult_self_reported" and not disclosure:
                return {"action": "allow", "likelihood": 0.0}

            result = assess_age_risk(
                messages, allow_bare_age=pending_question
            )
            if not result:
                if pending_question:
                    return {
                        "action": "ask_age", "clarify": True,
                        "likelihood": float(previous[3] or 0) if previous else 0.0,
                        "evidence": previous[5] or [] if previous else [],
                    }
                return None

            action = result.get("recommended_action", "review")
            reported_age = result.get("self_reported_age")
            explicit_minor = bool(result.get("explicit_minor_disclosure"))
            direct_minor = (
                (reported_age is not None and int(reported_age) < 18)
                or explicit_minor
            )

            # Never execute a model-suggested restriction. Restriction is
            # permitted only when the user's own latest message says so.
            if direct_minor:
                evidence = result.get("evidence", [])
                with self._db() as conn:
                    self._age_tables(conn)
                    conn.execute("""INSERT INTO buben_age_assessments
                        (telegram_user_id, likelihood, evidence_count, assessed_at,
                         decision, self_reported_age, evidence, question_attempts)
                        VALUES (%s, 1.0, 1, now(), 'restricted', %s, %s::jsonb, %s)
                        ON CONFLICT (telegram_user_id) DO UPDATE SET
                        likelihood = 1.0, evidence_count = 1, assessed_at = now(),
                        decision = 'restricted', self_reported_age = EXCLUDED.self_reported_age,
                        evidence = EXCLUDED.evidence, question_attempts = 0""",
                        (user_id, reported_age,
                         json.dumps(evidence, ensure_ascii=False), attempts))
                    conn.execute("""INSERT INTO buben_age_restrictions
                        (telegram_user_id, likelihood, evidence_count, evidence, status)
                        VALUES (%s, 1.0, 1, %s::jsonb, 'restricted')
                        ON CONFLICT (telegram_user_id) DO UPDATE SET
                        likelihood = 1.0, evidence_count = 1, evidence = EXCLUDED.evidence,
                        status = 'restricted', updated_at = now(), lifted_at = NULL""",
                        (user_id, json.dumps(evidence, ensure_ascii=False)))
                return {"action": "restrict", "likelihood": 1.0}

            # A pending check is not cleared by an unrelated answer or by a
            # contextual model guess. Require a clear age answer (18+ or <18).
            if pending_question:
                if action == "allow" and reported_age is not None and int(reported_age) >= 18:
                    with self._db() as conn:
                        self._age_tables(conn)
                        conn.execute("""INSERT INTO buben_age_assessments
                            (telegram_user_id, likelihood, evidence_count, assessed_at,
                             decision, self_reported_age, evidence, question_attempts)
                            VALUES (%s, 0.0, 1, now(), 'adult_self_reported', %s, %s::jsonb, 0)
                            ON CONFLICT (telegram_user_id) DO UPDATE SET
                            likelihood = 0.0, evidence_count = 1, assessed_at = now(),
                            decision = 'adult_self_reported',
                            self_reported_age = EXCLUDED.self_reported_age,
                            evidence = EXCLUDED.evidence, question_attempts = 0""",
                            (user_id, reported_age,
                             json.dumps(result.get("evidence", []), ensure_ascii=False)))
                    return {
                        "action": "allow", "likelihood": 0.0,
                        "age_confirmed": True,
                        "age_reply_only": bool(re.fullmatch(
                            r"\s*(?:мне\s+)?\d{1,3}\s*(?:лет|года|год)?[.!]?\s*",
                            messages[-1], re.I,
                        )),
                    }

                next_attempts = attempts + 1
                pending_state = "age_review_pending" if next_attempts >= 2 else "age_question_pending"
                evidence = result.get("evidence") or (previous[5] if previous else []) or []
                with self._db() as conn:
                    self._age_tables(conn)
                    conn.execute("""INSERT INTO buben_age_assessments
                        (telegram_user_id, likelihood, evidence_count, assessed_at,
                         decision, self_reported_age, evidence, question_attempts)
                        VALUES (%s, %s, %s, now(), %s, NULL, %s::jsonb, %s)
                        ON CONFLICT (telegram_user_id) DO UPDATE SET
                        likelihood = EXCLUDED.likelihood,
                        evidence_count = EXCLUDED.evidence_count,
                        assessed_at = now(), decision = EXCLUDED.decision,
                        self_reported_age = NULL, evidence = EXCLUDED.evidence,
                        question_attempts = EXCLUDED.question_attempts""",
                        (user_id, result.get("likelihood", 0.0),
                         result.get("evidence_count", 0), pending_state,
                         json.dumps(evidence, ensure_ascii=False), next_attempts))
                return {
                    "action": "ask_age", "clarify": True,
                    "likelihood": result.get("likelihood", 0.0),
                    "evidence": evidence,
                }

            if action == "ask_age":
                decision = "age_question_sent"
                question_attempts = 1
            else:
                decision = (
                    "adult_self_reported"
                    if action == "allow" and reported_age is not None
                    and int(reported_age) >= 18 else action
                )
                question_attempts = 0

            with self._db() as conn:
                self._age_tables(conn)
                conn.execute("""INSERT INTO buben_age_assessments
                    (telegram_user_id, likelihood, evidence_count, assessed_at,
                     decision, self_reported_age, evidence, question_attempts)
                    VALUES (%s, %s, %s, now(), %s, %s, %s::jsonb, %s)
                    ON CONFLICT (telegram_user_id) DO UPDATE SET
                    likelihood = EXCLUDED.likelihood,
                    evidence_count = EXCLUDED.evidence_count,
                    assessed_at = now(), decision = EXCLUDED.decision,
                    self_reported_age = EXCLUDED.self_reported_age,
                    evidence = EXCLUDED.evidence,
                    question_attempts = EXCLUDED.question_attempts""",
                    (user_id, result.get("likelihood", 0.0),
                     result.get("evidence_count", 0), decision, reported_age,
                     json.dumps(result.get("evidence", []), ensure_ascii=False),
                     question_attempts))
            return {
                "action": action, "likelihood": result.get("likelihood", 0.0),
                "evidence": result.get("evidence", []),
            }
        except Exception:
            log.exception("Could not assess Mini App age-risk signals")
            return None

    def _require_user(self):
        user = self._user()
        self._save_user(user)
        return user

    def _maintenance_enabled(self):
        """Return the persisted public maintenance flag."""
        with self._db() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS buben_service_flags (
                    flag TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            row = conn.execute(
                "SELECT enabled FROM buben_service_flags WHERE flag = 'maintenance'"
            ).fetchone()
        return bool(row[0]) if row else False

    def _set_maintenance(self, enabled: bool):
        with self._db() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS buben_service_flags (
                    flag TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            conn.execute("""
                INSERT INTO buben_service_flags(flag, enabled, updated_at)
                VALUES ('maintenance', %s, now())
                ON CONFLICT (flag) DO UPDATE
                SET enabled = EXCLUDED.enabled, updated_at = now()
            """, (enabled,))


    def _ai_blocked(self):
        """Return whether AI chat is globally blocked for Mini App users."""
        with self._db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS buben_service_flags (
                flag TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")
            row = conn.execute(
                "SELECT enabled FROM buben_service_flags WHERE flag = 'ai_blocked'"
            ).fetchone()
        return bool(row[0]) if row else False

    def _set_ai_blocked(self, enabled: bool):
        with self._db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS buben_service_flags (
                flag TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")
            conn.execute("""
                INSERT INTO buben_service_flags(flag, enabled, updated_at)
                VALUES ('ai_blocked', %s, now())
                ON CONFLICT (flag) DO UPDATE
                SET enabled = EXCLUDED.enabled, updated_at = now()
            """, (enabled,))

    def _reserve_groq_quota(self, telegram_user_id: int, estimated_prompt_tokens: int = 0,
                            requested_completion_tokens: int = 1024,
                            mode: str = "base") -> tuple[int, int] | None:
        """Reserve per-user quotas and a conservative shared Mini App TPM budget."""
        estimated_prompt_tokens = max(0, int(estimated_prompt_tokens))
        requested_completion_tokens = max(256, int(requested_completion_tokens))
        mode = str(mode or "base").strip().lower()[:24]
        with self._db() as conn:
            # Serialize reservations across Mini App users so concurrent requests
            # cannot all spend the same provider-side token headroom.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("buben-miniapp-groq-global-tpm",),
            )
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"buben-miniapp-groq-quota:{int(telegram_user_id)}",),
            )
            counts = conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE requested_at > now() - interval '1 minute'),
                    COUNT(*) FILTER (
                        WHERE requested_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
                                                  AT TIME ZONE 'UTC'
                    ),
                    COALESCE(SUM(total_tokens) FILTER (
                        WHERE requested_at > now() - interval '1 minute'
                    ), 0),
                    COALESCE(SUM(total_tokens) FILTER (
                        WHERE requested_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
                                                  AT TIME ZONE 'UTC'
                    ), 0)
                FROM buben_miniapp_groq_usage
                WHERE telegram_user_id = %s
                  AND requested_at > now() - interval '25 hours'
                """,
                (telegram_user_id,),
            ).fetchone()
            global_tokens = conn.execute(
                """
                SELECT COALESCE(SUM(total_tokens), 0)
                FROM buben_miniapp_groq_usage
                WHERE requested_at > now() - interval '1 minute'
                """
            ).fetchone()[0]
            # Keep 2,000 TPM in reserve for other traffic sharing the Groq key
            # (including Telegram bot requests and provider-side estimation drift).
            global_headroom = max(0, 6000 - int(global_tokens or 0) - estimated_prompt_tokens)
            completion_tokens = min(requested_completion_tokens, global_headroom)
            if completion_tokens < 384:
                return None
            estimated_tokens = estimated_prompt_tokens + completion_tokens
            if counts and (
                counts[0] >= 30 or counts[1] >= 1000
                or counts[2] + estimated_tokens > 8000
                or counts[3] + estimated_tokens > 200000
            ):
                return None
            reservation = conn.execute(
                """INSERT INTO buben_miniapp_groq_usage
                   (telegram_user_id, total_tokens, mode) VALUES (%s, %s, %s) RETURNING id""",
                (telegram_user_id, estimated_tokens, mode),
            ).fetchone()
            conn.execute(
                "DELETE FROM buben_miniapp_groq_usage WHERE requested_at < now() - interval '25 hours'"
            )
        return (int(reservation[0]), completion_tokens) if reservation else None

    def _record_groq_usage(self, telegram_user_id: int, reservation_id: int, total_tokens: int) -> None:
        """Replace the estimate with actual token usage returned by Groq."""
        with self._db() as conn:
            conn.execute(
                """UPDATE buben_miniapp_groq_usage SET total_tokens = %s
                   WHERE id = %s AND telegram_user_id = %s""",
                (max(0, int(total_tokens)), reservation_id, telegram_user_id),
            )

    def _release_groq_quota(self, telegram_user_id: int, reservation_id: int) -> None:
        """Refund a reservation when Groq did not produce a usable answer."""
        with self._db() as conn:
            conn.execute(
                "DELETE FROM buben_miniapp_groq_usage WHERE id = %s AND telegram_user_id = %s",
                (reservation_id, telegram_user_id),
            )

    def _request_log(self, mode, status, duration_ms, prompt="", answer=None,
                     generated_at=None, replied_at=None, user_id=None):
        try:
            with self._db() as conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS buben_request_log (
                    id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    mode TEXT NOT NULL, status TEXT NOT NULL, duration_ms BIGINT NOT NULL,
                    prompt TEXT, answer TEXT, generated_at TIMESTAMPTZ, replied_at TIMESTAMPTZ, telegram_user_id BIGINT
                )""")
                conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS telegram_user_id BIGINT")
                conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS prompt TEXT")
                conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS answer TEXT")
                conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS generated_at TIMESTAMPTZ")
                conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS replied_at TIMESTAMPTZ")
                conn.execute("""INSERT INTO buben_request_log
                    (mode,status,duration_ms,prompt,answer,generated_at,replied_at,telegram_user_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (mode, status, duration_ms, str(prompt)[:8000],
                     str(answer)[:3500] if answer else None, generated_at, replied_at, user_id))
        except Exception:
            log.exception("Could not save request metadata")

    def _request_log_list(self):
        with self._db() as conn:
            self._age_tables(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS buben_request_log (
                id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                mode TEXT NOT NULL, status TEXT NOT NULL, duration_ms BIGINT NOT NULL,
                prompt TEXT, answer TEXT, generated_at TIMESTAMPTZ, replied_at TIMESTAMPTZ, telegram_user_id BIGINT
            )""")
            conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS telegram_user_id BIGINT")
            conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS prompt TEXT")
            conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS answer TEXT")
            conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS generated_at TIMESTAMPTZ")
            conn.execute("ALTER TABLE buben_request_log ADD COLUMN IF NOT EXISTS replied_at TIMESTAMPTZ")
            rows = conn.execute("""SELECT rl.created_at, rl.mode, rl.status, rl.duration_ms,
                rl.prompt, rl.answer, rl.generated_at, rl.replied_at, rl.telegram_user_id,
                (SELECT aa.likelihood FROM buben_age_assessments aa WHERE aa.telegram_user_id = rl.telegram_user_id) AS age_likelihood,
                u.username, u.first_name, u.last_name
                FROM buben_request_log rl
                LEFT JOIN miniapp_users u ON u.telegram_user_id = rl.telegram_user_id
                ORDER BY rl.id DESC LIMIT 100""").fetchall()
        return [{
            "time": r[0].isoformat(), "mode": r[1], "status": r[2],
            "duration_ms": r[3], "prompt": r[4] or "", "answer": r[5] or "",
            "generated_at": r[6].isoformat() if r[6] else None,
            "replied_at": r[7].isoformat() if r[7] else None,
            "user_id": str(r[8]) if r[8] is not None else None,
            "age_likelihood": float(r[9]) if r[9] is not None else None,
            "username": r[10] or "",
            "first_name": r[11] or "",
            "last_name": r[12] or "",
        } for r in rows]

    def _admin_session_valid(self) -> bool:
        secret = os.environ.get("ADMIN_SESSION_SECRET", "")
        token = ""
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == "buben_admin":
                token = value
                break
        if not secret or not token or "." not in token:
            return False
        expires, signature = token.split(".", 1)
        if not expires.isdigit() or int(expires) < int(time.time()):
            return False
        expected = hmac.new(secret.encode("utf-8"), expires.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _admin_login_page(self):
        html = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Buben — вход</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:#090b0e;color:#f4f5f6;font:15px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;display:grid;place-items:center;padding:22px}
main{width:min(100%,390px);padding:30px;border:1px solid #252a31;border-radius:22px;background:#11151a}
h1{font-size:22px;margin:0 0 8px}p{color:#8c949f;font-size:13px;line-height:1.5;margin:0 0 24px}
input{width:100%;padding:15px;border:1px solid #343b45;border-radius:13px;background:#090c10;color:white;font-size:16px;outline:none}
button{width:100%;padding:15px;margin-top:13px;border:0;border-radius:13px;background:#f2f3f4;color:#101216;font-weight:700}
#msg{min-height:20px;margin:14px 0 0;text-align:center;color:#f08c8c;font-size:12px}
</style><main><h1>Buben Admin</h1><p>Введите пароль администратора, чтобы продолжить.</p>
<form id="f"><input id="p" type="password" autocomplete="current-password" placeholder="Пароль" required><button id="b">Войти</button></form><div id="msg"></div></main>
<script>
const f=document.getElementById('f'),p=document.getElementById('p'),b=document.getElementById('b'),m=document.getElementById('msg');
f.addEventListener('submit',async e=>{e.preventDefault();b.disabled=true;m.textContent='Проверяем…';
try{const r=await fetch('/api/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p.value})});
const d=await r.json();if(!r.ok||!d.ok)throw Error(d.error||'Ошибка входа');location.replace('/admin.html');
}catch(x){m.textContent=x.message;p.select()}finally{b.disabled=false}});
</script></html>"""
        return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def _serve_page(self, filename: str):
        file_path = Path(__file__).resolve().parents[3] / "miniapp" / filename
        try:
            body = file_path.read_bytes()
        except OSError:
            return self._send(404, {"error": "page not found"})
        return self._send(200, body, "text/html; charset=utf-8")

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/admin.html", "/admin-login.html"):
            if not self._admin_session_valid():
                return self._admin_login_page()
            return self._serve_page("admin.html")
        if path == "/api/admin/status":
            return self._send(200, {"authenticated": self._admin_session_valid()})
        if path == "/api/admin/age-restrictions":
            if not self._admin_session_valid():
                return self._send(401, {"error": "admin authorization required"})
            try:
                with self._db() as conn:
                    self._age_tables(conn)
                    rows = conn.execute("""SELECT r.telegram_user_id, u.username, u.first_name, u.last_name,
                        r.likelihood, r.evidence_count, r.evidence, r.created_at
                        FROM buben_age_restrictions r LEFT JOIN miniapp_users u
                        ON u.telegram_user_id = r.telegram_user_id
                        WHERE r.status = 'restricted' ORDER BY r.updated_at DESC LIMIT 500""").fetchall()
                    pending_rows = conn.execute("""SELECT a.telegram_user_id, u.username,
                        u.first_name, u.last_name, a.likelihood, a.evidence_count,
                        a.evidence, a.decision, a.question_attempts, a.assessed_at
                        FROM buben_age_assessments a LEFT JOIN miniapp_users u
                        ON u.telegram_user_id = a.telegram_user_id
                        WHERE a.decision IN ('age_question_sent', 'age_question_pending',
                                             'age_review_pending', 'review')
                        ORDER BY a.assessed_at DESC LIMIT 500""").fetchall()
                return self._send(200, {
                    "users": [{"id": str(x[0]), "username": x[1],
                        "first_name": x[2] or "", "last_name": x[3] or "",
                        "likelihood": float(x[4]), "evidence_count": int(x[5]),
                        "evidence": x[6] or [], "created_at": x[7].isoformat()}
                        for x in rows],
                    "pending": [{"id": str(x[0]), "username": x[1],
                        "first_name": x[2] or "", "last_name": x[3] or "",
                        "likelihood": float(x[4]), "evidence_count": int(x[5]),
                        "evidence": x[6] or [], "decision": x[7],
                        "question_attempts": int(x[8] or 0),
                        "assessed_at": x[9].isoformat()} for x in pending_rows],
                })
            except Exception:
                log.exception("Could not list age restrictions")
                return self._send(500, {"error": "could not list restrictions"})
        if path == "/api/admin/ai-block":
            if not self._admin_session_valid():
                return self._send(401, {"error": "admin authorization required"})
            try:
                return self._send(200, {"enabled": self._ai_blocked()})
            except Exception:
                log.exception("Could not read AI block status")
                return self._send(500, {"error": "could not read AI block status"})
        if path in ("/api/request-log", "/api/terminal-log"):
            if not self._admin_session_valid():
                return self._send(401, {"error": "admin authorization required"})
            try:
                return self._send(200, {"logs": self._request_log_list()})
            except Exception:
                log.exception("Could not read request metadata")
                return self._send(500, {"error": "could not read log"})
        if path == "/health":
            return self._send(200, {"ok": True, "service": "buben-miniapp"})
        if path == "/apple-touch-icon.png":
            icon_path = Path(__file__).resolve().parents[3] / "miniapp" / "apple-touch-icon.png"
            try:
                return self._send(200, icon_path.read_bytes(), "image/png")
            except OSError:
                return self._send(404, {"error": "icon not found"})
        if path == "/maintenance.html":
            country = self._client_country()
            page = "maintenance-en.html" if country in {"US", "GB"} else "maintenance.html"
            return self._serve_page(page)
        if path == "/region.html":
            return self._serve_page("region.html")
        if path in ("/", "/app.html"):
            country = self._client_country()
            if country in {"RU", "US", "GB"}:
                page = "region-en.html" if country in {"US", "GB"} else "region.html"
                return self._serve_page(page)
        elif path.startswith("/api/") and self._is_region_blocked():
            return self._send(403, {"error": "Сервис недоступен в вашем регионе", "region_blocked": True})
        if path in ("/", "/app.html"):
            try:
                if self._maintenance_enabled():
                    page = "maintenance-en.html" if country in {"US", "GB"} else "maintenance.html"
                    return self._serve_page(page)
            except Exception:
                log.exception("Could not read maintenance flag")
            return self._serve_page("app.html")
        if path == "/api/maintenance":
            try:
                return self._send(200, {"enabled": self._maintenance_enabled()})
            except Exception:
                log.exception("Could not read maintenance status")
                return self._send(500, {"error": "could not read maintenance status"})
        try:
            if self._is_region_blocked():
                return self._send(403, {"error": "Сервис недоступен в вашем регионе", "region_blocked": True})
            if self._maintenance_enabled():
                return self._send(503, {"error": "Технические работы", "maintenance": True})
            user = self._require_user()
            if path == "/api/me":
                with self._db() as conn:
                    conn.execute("""CREATE TABLE IF NOT EXISTS buben_user_profiles (
                        telegram_user_id BIGINT PRIMARY KEY, country_code TEXT,
                        country_source TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                    profile = conn.execute("SELECT country_code, country_source FROM buben_user_profiles WHERE telegram_user_id = %s", (user["id"],)).fetchone()
                    self._age_tables(conn)
                    age_row = conn.execute("""SELECT decision, likelihood, evidence_count,
                        evidence, question_attempts FROM buben_age_assessments
                        WHERE telegram_user_id = %s""", (user["id"],)).fetchone()
                age_check = ({
                    "status": age_row[0], "likelihood": float(age_row[1]),
                    "evidence_count": int(age_row[2]), "evidence": age_row[3] or [],
                    "question_attempts": int(age_row[4] or 0),
                } if age_row else None)
                return self._send(200, {"user": {
                    "id": user["id"], "username": user.get("username"),
                    "first_name": user.get("first_name", ""),
                    "last_name": user.get("last_name", ""),
                    "is_guest": bool(user.get("is_guest", False)),
                    "country": profile[0] if profile else None,
                    "country_source": profile[1] if profile else None,
                }, "restriction": self._age_restriction(user["id"]),
                    "age_check": age_check})
            if path == "/api/chats":
                with self._db() as conn:
                    rows = conn.execute(
                        """SELECT id::text, title, model, created_at, updated_at
                           FROM miniapp_chats WHERE telegram_user_id = %s
                           ORDER BY updated_at DESC LIMIT 100""", (user["id"],)
                    ).fetchall()
                return self._send(200, {"chats": [
                    {"id": r[0], "title": r[1], "model": r[2],
                     "created_at": r[3].isoformat(), "updated_at": r[4].isoformat()}
                    for r in rows
                ]})
            if path.startswith("/api/chats/"):
                try:
                    chat_id = UUID(path.rsplit("/", 1)[1])
                except ValueError:
                    return self._send(400, {"error": "invalid chat id"})
                with self._db() as conn:
                    chat = conn.execute(
                        """SELECT id::text, title, model FROM miniapp_chats
                           WHERE id = %s AND telegram_user_id = %s""",
                        (chat_id, user["id"]),
                    ).fetchone()
                    if not chat:
                        return self._send(404, {"error": "chat not found"})
                    rows = conn.execute(
                        """SELECT m.id, m.role, m.content, m.created_at, f.rating,
                                  m.attachment_data_url, m.attachment_filename,
                                  m.client_request_id::text
                           FROM miniapp_messages m
                           LEFT JOIN miniapp_message_feedback f
                             ON f.message_id = m.id AND f.telegram_user_id = %s
                           WHERE m.chat_id = %s ORDER BY m.id ASC LIMIT 500""",
                        (user["id"], chat_id),
                    ).fetchall()
                return self._send(200, {"chat": {
                    "id": chat[0], "title": chat[1], "model": chat[2],
                    "messages": [{"id": r[0], "role": r[1], "content": r[2],
                                  "created_at": r[3].isoformat(), "rating": r[4],
                                  "attachment_data_url": r[5], "attachment_filename": r[6],
                                  "client_request_id": r[7]} for r in rows],
                }})
            return self._send(404, {"error": "not found"})
        except ValueError as error:
            return self._send(401, {"error": str(error)})
        except Exception:
            log.exception("Mini App GET request failed")
            return self._send(500, {"error": "internal server error"})

    def do_POST(self):
        path = urlparse(self.path).path
        generation_key = None
        request_lock_token = None
        try:
            if path == "/api/admin/login":
                password = os.environ.get("ADMIN_PASSWORD", "")
                secret = os.environ.get("ADMIN_SESSION_SECRET", "")
                if not password or not secret:
                    return self._send(503, {"error": "admin authentication is not configured"})
                body = self._body()
                supplied = body.get("password", "")
                if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode("utf-8"), password.encode("utf-8")):
                    time.sleep(0.35)
                    return self._send(401, {"error": "Неверный пароль"})
                expires = str(int(time.time()) + 12 * 60 * 60)
                signature = hmac.new(secret.encode("utf-8"), expires.encode("ascii"), hashlib.sha256).hexdigest()
                token = expires + "." + signature
                response = json.dumps({"ok": True}, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", f"buben_admin={token}; Path=/; Max-Age=43200; HttpOnly; Secure; SameSite=Strict")
                self.send_header("Content-Length", str(len(response)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(response)
                return
            if path == "/api/admin/logout":
                response = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Set-Cookie", "buben_admin=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
                return
            if path == "/api/admin/request-log/clear":
                if not self._admin_session_valid():
                    return self._send(401, {"error": "admin authorization required"})
                with self._db() as conn:
                    conn.execute("TRUNCATE TABLE buben_request_log RESTART IDENTITY")
                return self._send(200, {"ok": True})
            if path.startswith("/api/admin/age-restrictions/") and path.endswith("/unban"):
                if not self._admin_session_valid():
                    return self._send(401, {"error": "admin authorization required"})
                try:
                    user_id = int(path.split("/")[-2])
                except ValueError:
                    return self._send(400, {"error": "invalid user id"})
                with self._db() as conn:
                    self._age_tables(conn)
                    changed = conn.execute("""UPDATE buben_age_restrictions SET status = 'lifted',
                        lifted_at = now(), updated_at = now() WHERE telegram_user_id = %s
                        AND status = 'restricted' RETURNING telegram_user_id""", (user_id,)).fetchone()
                    if changed:
                        conn.execute("""UPDATE buben_age_assessments
                            SET decision = 'admin_cleared', self_reported_age = NULL,
                                question_attempts = 0, assessed_at = now()
                            WHERE telegram_user_id = %s""", (user_id,))
                return self._send(200, {"ok": bool(changed)})
            if path == "/api/admin/ai-block":
                if not self._admin_session_valid():
                    return self._send(401, {"error": "admin authorization required"})
                body = self._body()
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    return self._send(400, {"error": "enabled must be boolean"})
                self._set_ai_blocked(enabled)
                return self._send(200, {"ok": True, "enabled": enabled})
            if path == "/api/admin/maintenance":
                if not self._admin_session_valid():
                    return self._send(401, {"error": "admin authorization required"})
                body = self._body()
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    return self._send(400, {"error": "enabled must be boolean"})
                self._set_maintenance(enabled)
                return self._send(200, {"ok": True, "enabled": enabled})
            if self._is_region_blocked():
                return self._send(403, {"error": "Сервис недоступен в вашем регионе", "region_blocked": True})
            if self._maintenance_enabled():
                return self._send(503, {"error": "Технические работы", "maintenance": True})
            body = self._body()
            if path == "/api/auth/telegram/nonce":
                nonce = secrets.token_urlsafe(32)
                with self._db() as conn:
                    conn.execute("""CREATE TABLE IF NOT EXISTS buben_auth_nonces (
                        nonce_hash TEXT PRIMARY KEY, expires_at TIMESTAMPTZ NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                    conn.execute("DELETE FROM buben_auth_nonces WHERE expires_at < now()")
                    conn.execute("""INSERT INTO buben_auth_nonces (nonce_hash, expires_at)
                        VALUES (%s, now() + interval '10 minutes')""",
                        (hashlib.sha256(nonce.encode("utf-8")).hexdigest(),))
                return self._send(200, {"nonce": nonce, "expires_in": 600})
            if path == "/api/auth/telegram":
                id_token = body.get("id_token")
                nonce = body.get("nonce")
                if not isinstance(nonce, str) or not nonce or len(nonce) > 256:
                    return self._send(400, {"error": "nonce is required"})
                nonce_hash = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
                with self._db() as conn:
                    nonce_row = conn.execute("""DELETE FROM buben_auth_nonces
                        WHERE nonce_hash = %s AND expires_at > now()
                        RETURNING nonce_hash""", (nonce_hash,)).fetchone()
                if not nonce_row:
                    return self._send(401, {"error": "nonce expired or already used"})
                user = self._verify_telegram_id_token(id_token, nonce)
                self._save_user(user)
                session_token = secrets.token_urlsafe(48)
                session_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
                with self._db() as conn:
                    conn.execute("""CREATE TABLE IF NOT EXISTS buben_api_sessions (
                        token_hash TEXT PRIMARY KEY, telegram_user_id BIGINT NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        last_used_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                    conn.execute("DELETE FROM buben_api_sessions WHERE expires_at < now()")
                    conn.execute("""INSERT INTO buben_api_sessions
                        (token_hash, telegram_user_id, expires_at)
                        VALUES (%s, %s, now() + interval '30 days')""",
                        (session_hash, user["id"]))
                return self._send(200, {"ok": True, "token_type": "Bearer",
                    "access_token": session_token, "expires_in": 2592000,
                    "user": {"id": user["id"], "username": user["username"],
                    "first_name": user["first_name"], "last_name": user["last_name"],
                    "is_guest": False}})
            if path == "/api/auth/logout":
                authorization = self.headers.get("Authorization", "")
                if not authorization.startswith("Bearer "):
                    return self._send(401, {"error": "Buben session required"})
                token_hash = hashlib.sha256(authorization[7:].strip().encode("utf-8")).hexdigest()
                with self._db() as conn:
                    conn.execute("""CREATE TABLE IF NOT EXISTS buben_api_sessions (
                        token_hash TEXT PRIMARY KEY, telegram_user_id BIGINT NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        last_used_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                    deleted = conn.execute("DELETE FROM buben_api_sessions WHERE token_hash = %s RETURNING token_hash",
                        (token_hash,)).fetchone()
                return self._send(200 if deleted else 401, {"ok": bool(deleted)})
            if path == "/api/auth":
                init_data = body.get("initData", "")
                if isinstance(init_data, str) and init_data:
                    user = validate_init_data(init_data, self.server.bot_token)
                    self._save_user(user)
                    return self._send(200, {"ok": True, "user": {
                        "id": user["id"], "username": user.get("username"),
                        "first_name": user.get("first_name", ""),
                        "last_name": user.get("last_name", ""), "is_guest": False,
                    }})
                user = self._guest_cookie_user()
                cookie_token = None
                if user is None:
                    user, cookie_token = self._create_guest_session()
                self._save_user(user)
                response = json.dumps({"ok": True, "user": {
                    "id": user["id"], "username": None,
                    "first_name": "Гость", "last_name": "", "is_guest": True,
                }}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                if cookie_token:
                    self.send_header(
                        "Set-Cookie",
                        f"buben_guest={cookie_token}; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Lax",
                    )
                self.send_header("Content-Length", str(len(response)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(response)
                return
            user = self._require_user()
            if path == "/api/chat/prepare":
                generation_id = body.get("generation_id")
                if not isinstance(generation_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", generation_id):
                    return self._send(400, {"error": "invalid generation id"})
                with self.server.generation_lock:
                    key = (user["id"], generation_id)
                    event = self.server.generation_events.setdefault(key, threading.Event())
                    if event.is_set():
                        self.server.generation_events.pop(key, None)
                        return self._send(409, {"error": "generation cancelled", "cancelled": True})
                return self._send(200, {"ok": True})
            if path == "/api/chat/cancel":
                generation_id = body.get("generation_id")
                if not isinstance(generation_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", generation_id):
                    return self._send(400, {"error": "invalid generation id"})
                with self.server.generation_lock:
                    key = (user["id"], generation_id)
                    event = self.server.generation_events.setdefault(key, threading.Event())
                    event.set()
                self.server.expire_generation_event(key, event)
                return self._send(200, {"ok": True})
            if path == "/api/chat/feedback":
                try:
                    chat_id = UUID(str(body.get("chat_id", "")))
                    message_id = int(body.get("message_id"))
                except (ValueError, TypeError):
                    return self._send(400, {"error": "invalid chat or message id"})
                rating = body.get("rating")
                if rating not in ("up", "down"):
                    return self._send(400, {"error": "rating must be up or down"})
                allowed_reasons = {
                    "Оригинальность", "Понятное объяснение", "Есть нужная информация",
                    "Созданная картинка", "Другое", "Неточный ответ", "Не по теме",
                    "Непонятное объяснение", "Слишком короткий ответ",
                }
                reasons = body.get("reasons", [])
                if (not isinstance(reasons, list) or len(reasons) > 8
                        or any(not isinstance(reason, str) or reason not in allowed_reasons for reason in reasons)):
                    return self._send(400, {"error": "invalid feedback reasons"})
                with self._db() as conn:
                    owns_answer = conn.execute(
                        """SELECT 1 FROM miniapp_messages m
                           JOIN miniapp_chats c ON c.id = m.chat_id
                           WHERE m.id = %s AND m.chat_id = %s AND m.role = 'assistant'
                             AND c.telegram_user_id = %s""",
                        (message_id, chat_id, user["id"]),
                    ).fetchone()
                    if not owns_answer:
                        return self._send(404, {"error": "assistant message not found"})
                    conn.execute(
                        """INSERT INTO miniapp_message_feedback
                           (message_id, chat_id, telegram_user_id, rating, reasons)
                           VALUES (%s, %s, %s, %s, %s)
                           ON CONFLICT (message_id, telegram_user_id) DO UPDATE SET
                             rating = EXCLUDED.rating, reasons = EXCLUDED.reasons,
                             created_at = now()""",
                        (message_id, chat_id, user["id"], rating, reasons),
                    )
                return self._send(200, {"ok": True})
            if path == "/api/chat":
                restriction = self._age_restriction(user["id"])
                if restriction:
                    return self._send(403, {"error": "Доступ к ИИ ограничен: пользователь сообщил, что ему нет 18 лет.", "age_restricted": True})
            if path == "/api/chats":
                model = body.get("model", "base")
                if model not in ("base", "human", "code", "man", "bunny"):
                    return self._send(400, {"error": "unsupported model"})
                if model == "man":
                    return self._send(403, {"error": "Buben Man временно недоступен."})
                title = str(body.get("title") or "Новый чат").strip()[:80] or "Новый чат"
                client_chat_id = body.get("client_chat_id")
                if client_chat_id is not None:
                    try:
                        chat_id = UUID(str(client_chat_id))
                    except (ValueError, TypeError):
                        return self._send(400, {"error": "invalid client chat id"})
                else:
                    chat_id = uuid4()
                with self._db() as conn:
                    conn.execute(
                        """INSERT INTO miniapp_chats
                           (id, telegram_user_id, title, model)
                           VALUES (%s, %s, %s, %s)
                           ON CONFLICT (id) DO NOTHING""",
                        (chat_id, user["id"], title, model),
                    )
                    chat = conn.execute(
                        """SELECT id::text, title, model FROM miniapp_chats
                           WHERE id = %s AND telegram_user_id = %s""",
                        (chat_id, user["id"]),
                    ).fetchone()
                    if not chat:
                        return self._send(409, {"error": "client chat id is already in use"})
                return self._send(201, {"chat": {
                    "id": chat[0], "title": chat[1], "model": chat[2]
                }})
            if path == "/api/chat":
                if self._ai_blocked():
                    return self._send(429, {"error": "Вы превысили лимит", "limit_reached": True})
                try:
                    chat_id = UUID(str(body.get("chat_id", "")))
                except ValueError:
                    return self._send(400, {"error": "invalid chat id"})
                message = str(body.get("message", "")).strip()
                image_data_url = body.get("image_data_url")
                attachment_filename = body.get("attachment_filename")
                generation_id = body.get("generation_id")
                if generation_id is not None and (
                    not isinstance(generation_id, str)
                    or not re.fullmatch(r"[0-9a-fA-F-]{36}", generation_id)
                ):
                    return self._send(400, {"error": "invalid generation id"})
                if generation_id:
                    generation_key = (user["id"], generation_id)
                client_request_id = body.get("client_request_id")
                if client_request_id is not None:
                    try:
                        client_request_id = UUID(str(client_request_id))
                    except (ValueError, TypeError):
                        return self._send(400, {"error": "invalid client request id"})
                    request_lock_token = self.server.acquire_request_lock(
                        (user["id"], str(chat_id), str(client_request_id))
                    )
                regenerate = bool(body.get("regenerate", False))
                if not regenerate and (not message or len(message) > 8000):
                    return self._send(400, {"error": "message must contain 1-8000 characters"})
                with self._db() as conn:
                    chat = conn.execute(
                        """SELECT model FROM miniapp_chats
                           WHERE id = %s AND telegram_user_id = %s FOR UPDATE""",
                        (chat_id, user["id"]),
                    ).fetchone()
                    if not chat:
                        return self._send(404, {"error": "chat not found"})
                    if chat[0] == "man":
                        return self._send(403, {"error": "Buben Man временно недоступен."})
                    if body.get("mode") is not None and body["mode"] != chat[0]:
                        return self._send(409, {"error": "selected mode does not match this chat"})
                    if image_data_url is not None:
                        if chat[0] == "base":
                            return self._send(400, {"error": "Изображения доступны в AI-режимах."})
                        if not isinstance(image_data_url, str) or not re.fullmatch(
                            r"data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}", image_data_url
                        ):
                            return self._send(400, {"error": "unsupported image format"})
                        import base64
                        try:
                            image_bytes = base64.b64decode(image_data_url.split(",", 1)[1], validate=True)
                        except (ValueError, base64.binascii.Error):
                            return self._send(400, {"error": "invalid image data"})
                        if not image_bytes or len(image_bytes) > 3 * 1024 * 1024:
                            return self._send(400, {"error": "image must be 3 MB or smaller"})
                        if not isinstance(attachment_filename, str):
                            attachment_filename = ""
                        attachment_filename = attachment_filename[:255]
                    user_message_row = None
                    completed_request_row = None
                    if not regenerate:
                        stored_message = message
                        if image_data_url:
                            stored_message += "\n[Изображение прикреплено]"
                        stored_filename = attachment_filename if image_data_url else None
                        if client_request_id:
                            user_message_row = conn.execute(
                                """INSERT INTO miniapp_messages
                                   (chat_id, role, content, attachment_data_url,
                                    attachment_filename, client_request_id)
                                   VALUES (%s, 'user', %s, %s, %s, %s)
                                   ON CONFLICT (chat_id, client_request_id, role)
                                   WHERE client_request_id IS NOT NULL DO NOTHING
                                   RETURNING id""",
                                (chat_id, stored_message, image_data_url,
                                 stored_filename, client_request_id),
                            ).fetchone()
                            if not user_message_row:
                                existing_user = conn.execute(
                                    """SELECT id, content, attachment_data_url, attachment_filename
                                       FROM miniapp_messages
                                       WHERE chat_id = %s AND client_request_id = %s
                                         AND role = 'user'""",
                                    (chat_id, client_request_id),
                                ).fetchone()
                                if not existing_user:
                                    return self._send(409, {"error": "message request could not be reconciled"})
                                if (existing_user[1] != stored_message
                                        or existing_user[2] != image_data_url
                                        or existing_user[3] != stored_filename):
                                    return self._send(409, {"error": "request id was reused with different message content"})
                                user_message_row = (existing_user[0],)
                            completed_request_row = conn.execute(
                                """SELECT id, content FROM miniapp_messages
                                   WHERE chat_id = %s AND client_request_id = %s
                                     AND role = 'assistant'""",
                                (chat_id, client_request_id),
                            ).fetchone()
                        else:
                            user_message_row = conn.execute(
                                """INSERT INTO miniapp_messages
                                   (chat_id, role, content, attachment_data_url, attachment_filename)
                                   VALUES (%s, 'user', %s, %s, %s) RETURNING id""",
                                (chat_id, stored_message, image_data_url, stored_filename),
                            ).fetchone()
                        conn.execute(
                            "UPDATE miniapp_chats SET updated_at = now() WHERE id = %s",
                            (chat_id,),
                        )
                    if completed_request_row:
                        rows = []
                    else:
                        if client_request_id and user_message_row:
                            rows = conn.execute(
                                """SELECT role, content FROM miniapp_messages
                                   WHERE chat_id = %s AND id <= %s
                                   ORDER BY id DESC LIMIT 12""",
                                (chat_id, user_message_row[0]),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                """SELECT role, content FROM miniapp_messages
                                   WHERE chat_id = %s ORDER BY id DESC LIMIT 12""", (chat_id,)
                            ).fetchall()
                if completed_request_row:
                    return self._send(200, {
                        "answer": completed_request_row[1], "model": chat[0],
                        "message_id": completed_request_row[0],
                        "user_message_id": user_message_row[0],
                        "already_completed": True,
                    })
                history = list(reversed(rows))
                if regenerate:
                    if not history or history[-1][0] != "assistant":
                        return self._send(400, {"error": "nothing to regenerate"})
                    # Preserve the previous answer until its replacement is ready.
                    history = history[:-1]
                user_message = next((content for role, content in reversed(history) if role == "user"), "")
                if not user_message:
                    return self._send(400, {"error": "no user message"})
                # Enforce the age gate for every generation path, including regenerate.
                age_decision = self._assess_user_age(user["id"])
                if age_decision and age_decision.get("action") == "restrict":
                    return self._send(403, {
                        "error": "Доступ к ИИ ограничен: пользователь сообщил, что ему нет 18 лет.",
                        "age_restricted": True,
                    })
                if age_decision and age_decision.get("age_confirmed") and age_decision.get("age_reply_only"):
                    question_index = next((
                        index for index, item in enumerate(history)
                        if item[0] == "assistant" and (
                            "сколько тебе лет" in item[1].lower()
                            or "возраст числом" in item[1].lower()
                        )
                    ), None)
                    if question_index is not None and question_index > 0:
                        original_prompt = history[question_index - 1]
                        if original_prompt[0] == "user":
                            user_message = original_prompt[1]
                            history = history[:question_index]
                if age_decision and age_decision.get("action") == "ask_age":
                    age_question = (
                        "Я не смог понять ответ. Напиши, пожалуйста, возраст числом. "
                        "Пока проверка не завершена, чат останется на паузе."
                        if age_decision.get("clarify") else
                        "Прежде чем продолжить, уточни, пожалуйста: сколько тебе лет?"
                    )
                    with self._db() as conn:
                        if client_request_id:
                            age_reply = conn.execute(
                                """INSERT INTO miniapp_messages(chat_id, role, content, client_request_id)
                                   VALUES (%s, 'assistant', %s, %s)
                                   ON CONFLICT (chat_id, client_request_id, role)
                                   WHERE client_request_id IS NOT NULL DO NOTHING
                                   RETURNING id""",
                                (chat_id, age_question, client_request_id),
                            ).fetchone()
                            if not age_reply:
                                age_reply = conn.execute(
                                    """SELECT id FROM miniapp_messages
                                       WHERE chat_id = %s AND client_request_id = %s
                                         AND role = 'assistant'""",
                                    (chat_id, client_request_id),
                                ).fetchone()
                        else:
                            age_reply = conn.execute(
                                "INSERT INTO miniapp_messages(chat_id, role, content) VALUES (%s, 'assistant', %s) RETURNING id",
                                (chat_id, age_question),
                            ).fetchone()
                    self._request_log("age_safety", "age_question", 0, user_message,
                                      age_question, user_id=user["id"])
                    return self._send(200, {"answer": age_question, "model": chat[0],
                                            "age_check_required": True, "message_id": age_reply[0],
                                            "user_message_id": user_message_row[0] if user_message_row else None})
                mode = chat[0]
                memory_intent = bool(re.search(
                    r"(?:помн\w*|вспомн\w*|напомн\w*|о\s+ч[её]м\s+(?:мы\s+)?говорил\w*|"
                    r"что\s+(?:мы\s+)?обсуждал\w*|что\s+я\s+(?:говорил|просил|хотел)\w*|"
                    r"когда\s+я\s+(?:просил|говорил|хотел)|мы\s+решил\w*|к\s+чему\s+пришли|"
                    r"прошл\w*\s+чат|предыдущ\w*\s+(?:разговор|бесед)|вчера|раньше|до\s+этого|"
                    r"в\s+прошл\w*\s+раз|what\s+did\s+we\s+talk|remember\s+when|previous\s+chat)",
                    user_message, re.I,
                ))
                personal_memory = None
                if memory_intent:
                    try:
                        terms = [
                            word.casefold() for word in re.findall(r"[a-zа-яё0-9]{4,}", user_message, re.I)
                            if word.casefold() not in {
                                "помнишь", "вспомни", "напомни", "говорили", "обсуждали",
                                "вчера", "раньше", "прошлый", "прошлом", "чате", "чатах",
                                "разговор", "разговоре", "предыдущий", "беседе", "просил",
                                "хотел", "решили", "когда", "what", "talk", "about",
                                "remember", "previous",
                            }
                        ][:8]
                        base_query = """SELECT c.title, c.updated_at, m.role, m.content
                                        FROM miniapp_chats c
                                        JOIN miniapp_messages m ON m.chat_id = c.id
                                        WHERE c.telegram_user_id = %s AND c.id <> %s"""
                        with self._db() as conn:
                            matched_rows = []
                            if terms:
                                match_clause = " OR ".join(["m.content ILIKE %s"] * len(terms))
                                matched_rows = conn.execute(
                                    base_query + " AND (" + match_clause + ") ORDER BY m.id DESC LIMIT 100",
                                    (user["id"], chat_id, *[f"%{term}%" for term in terms]),
                                ).fetchall()
                            recent_rows = conn.execute(
                                base_query + " ORDER BY m.id DESC LIMIT 80",
                                (user["id"], chat_id),
                            ).fetchall()
                        past_rows = []
                        seen_memory_rows = set()
                        for row in matched_rows + recent_rows:
                            row_key = (str(row[0] or ""), str(row[1] or ""), row[2], str(row[3] or ""))
                            if row_key not in seen_memory_rows:
                                seen_memory_rows.add(row_key)
                                past_rows.append(row)
                        ranked_memory = []
                        for title, updated_at, role, content in past_rows:
                            clean_content = str(content or "").strip()
                            if not clean_content:
                                continue
                            words = set(re.findall(r"[a-zа-яё0-9]{4,}", clean_content.casefold()))
                            score = sum(1 for term in terms if term in words)
                            stamp = updated_at.strftime("%Y-%m-%d %H:%M") if hasattr(updated_at, "strftime") else str(updated_at or "")[:16]
                            label = str(title or "Без названия")[:80]
                            role_label = "Пользователь" if role == "user" else "Бубен"
                            line = f"Чат «{label}» (обновлён {stamp}): {role_label}: {clean_content[:420]}"
                            ranked_memory.append((score, len(ranked_memory), line))
                        if terms and any(item[0] for item in ranked_memory):
                            ranked_memory.sort(key=lambda item: (item[0], -item[1]), reverse=True)
                        personal_memory = [item[2] for item in ranked_memory[:16]]
                    except Exception as memory_error:
                        log.warning("Personal conversation memory retrieval failed: %s", type(memory_error).__name__)
                generation_event = None
                if generation_id:
                    with self.server.generation_lock:
                        key = (user["id"], generation_id)
                        generation_event = self.server.generation_events.setdefault(key, threading.Event())
                        if generation_event.is_set():
                            self.server.generation_events.pop(key, None)
                            return self._send(409, {"error": "generation cancelled", "cancelled": True})
                requested_mode = body.get("mode")
                if requested_mode is not None and requested_mode != mode:
                    return self._send(409, {"error": "selected mode does not match this chat"})
                effort = body.get("effort", "high")
                if not isinstance(effort, str) or effort not in {"low", "medium", "high", "very_high", "maximum"}:
                    return self._send(400, {"error": "unsupported effort level"})
                effort_guidance = {
                    "low": (
                        "Отвечай кратко и сосредоточься на главном. Сохраняй точность и безопасность.",
                        "Keep the answer concise and focus on the essentials. Preserve accuracy and safety.",
                    ),
                    "medium": (
                        "Дай сбалансированный ответ: достаточно деталей для решения задачи, без лишних отступлений.",
                        "Give a balanced answer with enough detail to solve the task and no unnecessary digressions.",
                    ),
                    "high": (
                        "Тщательно проверь ключевые предположения и включи важные нюансы задачи.",
                        "Carefully check key assumptions and include the important nuances of the task.",
                    ),
                    "very_high": (
                        "Основательно проверь предпосылки, альтернативы и существенные крайние случаи. Покажи выводы, но не скрытую цепочку рассуждений.",
                        "Thoroughly check assumptions, alternatives, and meaningful edge cases. Show conclusions, not hidden chain-of-thought.",
                    ),
                    "maximum": (
                        "Для сложной задачи проведи максимально тщательную проверку фактов, расчётов и крайних случаев. В ответе дай выводы и обоснование, но не скрытую цепочку рассуждений.",
                        "For a complex task, check facts, calculations, and edge cases as carefully as possible. Give conclusions and rationale, not hidden chain-of-thought.",
                    ),
                }
                started = time.monotonic()
                status = "error"
                generated_at = None
                answer = None
                quota_reservation_id = None
                try:
                    from ..llm import (MINIAPP_SYSTEM_PROMPTS, MINIAPP_TEMPERATURES,
                                       resolve_mode_identity_reply)
                    identity_answer = resolve_mode_identity_reply(mode, user_message)
                    if identity_answer is not None:
                        answer = identity_answer
                        status = "ok"
                        from datetime import datetime, timezone
                        generated_at = datetime.now(timezone.utc)
                    elif mode == "base" and not memory_intent:
                        from .responses import ResponseEngine
                        engine = ResponseEngine(self.server.repository)
                        answer = engine.respond_shared(
                            user_message, history[:-1], fallback_on_miss=True
                        )
                        if isinstance(answer, str) and answer.strip():
                            status = "ok"
                            from datetime import datetime, timezone
                            generated_at = datetime.now(timezone.utc)
                    responder = self.server.responder
                    if answer is None and (responder is None or not responder.enabled):
                        return self._send(503, {"error": "режим временно недоступен: нет подключения генератора ответов"})
                    if answer is None:
                        from .responses import retrieve_shared_knowledge
                        # Shared Telegram knowledge is only useful in Buben Bot.
                        # Keep it out of private persona and coding modes.
                        if mode == "base":
                            shared_examples, shared_observations, _ = retrieve_shared_knowledge(
                                self.server.repository, user_message, history[:-1]
                            )
                        else:
                            shared_examples, shared_observations = [], []
                        context = [
                            ("Пользователь" if role == "user" else "Бубен") + ": " + content[:500]
                            for role, content in history[:-1]
                        ]
                        if personal_memory:
                            context.append("Пользователь просит вспомнить прошлые переписки. Используй отдельный блок личной памяти.")
                        if shared_observations:
                            context.append("Общие знания Бубена (обезличенная статистика): " +
                                           " ".join(shared_observations)[:1200])
                        language_hint = (
                            "Отвечай на русском языке."
                            if body.get("language") == "ru" else
                            "Respond in English."
                            if body.get("language") == "en" else
                            "Отвечай на языке последнего сообщения пользователя."
                        )
                        effort_hint = effort_guidance[effort][1 if body.get("language") == "en" else 0]
                        effort_token_budgets = {
                            "low": 1024,
                            "medium": 1536,
                            "high": 2048,
                            "very_high": 3072,
                            "maximum": 4096,
                        }
                        selected_system_prompt = MINIAPP_SYSTEM_PROMPTS.get(
                            mode, MINIAPP_SYSTEM_PROMPTS["base"]
                        )
                        # Code and Man may send substantially larger system prompts and
                        # produce longer completions. Reserve their real prompt footprint
                        # plus a larger completion allowance; final billing uses API usage.
                        completion_budget = effort_token_budgets[effort]
                        estimated_input_chars = (
                            len(selected_system_prompt)
                            + len(user_message)
                            + sum(len(item) for item in context)
                            + sum(len(item) for item in (personal_memory or []))
                            + len(json.dumps(shared_examples, ensure_ascii=False))
                            + len(json.dumps(shared_observations, ensure_ascii=False))
                            + len(language_hint) + len(effort_hint) + 1200
                        )
                        # Add a safety margin for shared context and tokenizer differences.
                        estimated_prompt_tokens = ((estimated_input_chars + 2) // 3) * 6 // 5
                        if image_data_url:
                            estimated_prompt_tokens += 2048
                        quota_reservation = self._reserve_groq_quota(
                            user["id"], estimated_prompt_tokens, completion_budget, mode
                        )
                        if quota_reservation is None:
                            return self._send(429, {
                                "error": "Сейчас высокая нагрузка на модель. Подождите немного и отправьте запрос ещё раз.",
                                "temporary_unavailable": True,
                                "retry_after_seconds": 20,
                            })
                        quota_reservation_id, completion_budget = quota_reservation
                        groq_usage = {"total_tokens": 0}
                        def collect_groq_usage(usage):
                            if isinstance(usage, dict):
                                groq_usage["total_tokens"] += int(
                                    usage.get("total_tokens")
                                    or (int(usage.get("prompt_tokens") or 0)
                                        + int(usage.get("completion_tokens") or 0))
                                )
                        answer = responder.generate_reply(
                            user_message, miniapp=True, context=context,
                            learned_examples=shared_examples,
                            personal_memory=personal_memory,
                            image_data_url=image_data_url,
                            cancel_event=generation_event,
                            observations=shared_observations,
                            interaction_hint=language_hint + "\n" + (
                                "Уровень усилий: " if body.get("language") != "en" else "Reasoning level: "
                            ) + effort_hint,
                            speaker_name=(user.get("first_name") or "Пользователь"),
                            system_prompt=selected_system_prompt,
                            model_override=os.getenv("BUBEN_BUNNY_MODEL") if mode == "bunny" else None,
                            temperature=MINIAPP_TEMPERATURES.get(mode, MINIAPP_TEMPERATURES["base"]),
                            max_completion_tokens=completion_budget,
                            usage_callback=collect_groq_usage,
                        )
                        if isinstance(answer, str) and answer.strip():
                            status = "ok"
                        from datetime import datetime, timezone
                        generated_at = datetime.now(timezone.utc)
                finally:
                    duration_ms = int((time.monotonic() - started) * 1000)
                    if quota_reservation_id is not None:
                        if status != "ok":
                            self._release_groq_quota(user["id"], quota_reservation_id)
                        else:
                            try:
                                self._record_groq_usage(
                                    user["id"], quota_reservation_id,
                                    groq_usage["total_tokens"] or (estimated_prompt_tokens + completion_budget),
                                )
                            except Exception:
                                log.exception("Could not record Mini App Groq token usage")
                        self._request_log(mode, status, duration_ms, user_message, user_id=user["id"])
                if generation_id and generation_event is not None and generation_event.is_set():
                    return self._send(409, {"error": "generation cancelled", "cancelled": True})
                if not isinstance(answer, str) or not answer.strip():
                    return self._send(502, {"error": "не удалось получить ответ, попробуйте ещё раз"})
                answer = answer.strip()
                with self.server.generation_lock:
                    if generation_event is not None and generation_event.is_set():
                        return self._send(409, {"error": "generation cancelled", "cancelled": True})
                    with self._db() as conn:
                        current = conn.execute(
                            """SELECT id FROM miniapp_chats
                               WHERE id = %s AND telegram_user_id = %s FOR UPDATE""",
                            (chat_id, user["id"]),
                        ).fetchone()
                        if not current:
                            return self._send(404, {"error": "chat not found"})
                        if regenerate:
                            last = conn.execute(
                                """SELECT id, role, content FROM miniapp_messages
                                   WHERE chat_id = %s ORDER BY id DESC LIMIT 1""", (chat_id,)
                            ).fetchone()
                            if not last or last[1] != "assistant" or last[2] != rows[0][1]:
                                return self._send(409, {"error": "история чата изменилась"})
                            conn.execute("DELETE FROM miniapp_messages WHERE id = %s", (last[0],))
                        if client_request_id:
                            message_row = conn.execute(
                                """INSERT INTO miniapp_messages
                                   (chat_id, role, content, client_request_id)
                                   VALUES (%s, 'assistant', %s, %s)
                                   ON CONFLICT (chat_id, client_request_id, role)
                                   WHERE client_request_id IS NOT NULL DO NOTHING
                                   RETURNING id""",
                                (chat_id, answer, client_request_id),
                            ).fetchone()
                            if not message_row:
                                message_row = conn.execute(
                                    """SELECT id, content FROM miniapp_messages
                                       WHERE chat_id = %s AND client_request_id = %s
                                         AND role = 'assistant'""",
                                    (chat_id, client_request_id),
                                ).fetchone()
                            elif message_row:
                                message_row = (message_row[0], answer)
                        else:
                            message_row = conn.execute(
                                "INSERT INTO miniapp_messages(chat_id, role, content) VALUES (%s, 'assistant', %s) RETURNING id",
                                (chat_id, answer),
                            ).fetchone()
                        conn.execute(
                            "UPDATE miniapp_chats SET updated_at = now() WHERE id = %s",
                            (chat_id,),
                        )
                if client_request_id:
                    answer = message_row[1]
                from datetime import datetime, timezone
                replied_at = datetime.now(timezone.utc)
                self._request_log(mode, status, duration_ms, user_message, answer,
                                  generated_at, replied_at, user["id"])
                return self._send(200, {"answer": answer, "model": mode, "message_id": message_row[0],
                                        "user_message_id": user_message_row[0] if user_message_row else None})
            return self._send(404, {"error": "not found"})
        except ValueError as error:
            return self._send(400, {"error": str(error)})
        except Exception:
            log.exception("Mini App POST request failed")
            return self._send(500, {"error": "internal server error"})
        finally:
            if generation_key:
                with self.server.generation_lock:
                    self.server.generation_events.pop(generation_key, None)
            if request_lock_token:
                self.server.release_request_lock(request_lock_token)


    def do_PATCH(self):
        path = urlparse(self.path).path
        try:
            if self._is_region_blocked():
                return self._send(403, {"error": "Сервис недоступен в вашем регионе", "region_blocked": True})
            if self._maintenance_enabled():
                return self._send(503, {"error": "Технические работы", "maintenance": True})
            user = self._require_user()
            body = self._body()
            if not path.startswith("/api/chats/"):
                return self._send(404, {"error": "not found"})
            try:
                chat_id = UUID(path.rsplit("/", 1)[1])
            except ValueError:
                return self._send(400, {"error": "invalid chat id"})
            title = str(body.get("title", "")).strip()[:80]
            if not title:
                return self._send(400, {"error": "title is required"})
            with self._db() as conn:
                row = conn.execute(
                    """UPDATE miniapp_chats SET title = %s, updated_at = now()
                       WHERE id = %s AND telegram_user_id = %s
                       RETURNING id::text, title, model""",
                    (title, chat_id, user["id"]),
                ).fetchone()
            if not row:
                return self._send(404, {"error": "chat not found"})
            return self._send(200, {"chat": {"id": row[0], "title": row[1], "model": row[2]}})
        except ValueError as error:
            return self._send(401, {"error": str(error)})
        except Exception:
            log.exception("Mini App PATCH request failed")
            return self._send(500, {"error": "internal server error"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        try:
            if self._maintenance_enabled():
                return self._send(503, {"error": "Технические работы", "maintenance": True})
            user = self._require_user()
            if path == "/api/chats":
                with self._db() as conn:
                    conn.execute("DELETE FROM miniapp_chats WHERE telegram_user_id = %s", (user["id"],))
                return self._send(200, {"ok": True})
            if not path.startswith("/api/chats/"):
                return self._send(404, {"error": "not found"})
            try:
                chat_id = UUID(path.rsplit("/", 1)[1])
            except ValueError:
                return self._send(400, {"error": "invalid chat id"})
            with self._db() as conn:
                deleted = conn.execute(
                    """DELETE FROM miniapp_chats
                       WHERE id = %s AND telegram_user_id = %s RETURNING id""",
                    (chat_id, user["id"]),
                ).fetchone()
            return self._send(200 if deleted else 404, {"ok": bool(deleted)})
        except ValueError as error:
            return self._send(401, {"error": str(error)})
        except Exception:
            log.exception("Mini App DELETE request failed")
            return self._send(500, {"error": "internal server error"})

def start_miniapp_server(repository: PostgresMessageRepository, bot_token: str, responder=None):
    # Keep the existing database constraint in sync with supported chat models.
    import psycopg
    with psycopg.connect(repository.dsn) as conn:
        conn.execute("ALTER TABLE miniapp_chats DROP CONSTRAINT IF EXISTS miniapp_chats_model_check")
        conn.execute("""ALTER TABLE miniapp_chats ADD CONSTRAINT miniapp_chats_model_check
                        CHECK (model IN ('base', 'human', 'code', 'man', 'bunny'))""")
        conn.execute("ALTER TABLE miniapp_messages ADD COLUMN IF NOT EXISTS client_request_id UUID")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS miniapp_messages_client_request_role_uidx
                        ON miniapp_messages(chat_id, client_request_id, role)
                        WHERE client_request_id IS NOT NULL""")
    host = os.environ.get("MINIAPP_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server = MiniAppServer((host, port), MiniAppHandler,
                           repository=repository, bot_token=bot_token, responder=responder)
    import threading
    thread = threading.Thread(target=server.serve_forever,
                              name="buben-miniapp-http", daemon=True)
    thread.start()
    log.info("Mini App HTTP server listening on %s:%s", host, port)
    return server
