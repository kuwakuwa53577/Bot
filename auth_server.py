import datetime
import json
import logging
import os
import socket
import time
from zoneinfo import ZoneInfo

import firebase_admin
import requests
from firebase_admin import credentials, firestore
from flask import Flask, redirect, render_template_string, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("AuthServer")

JST = ZoneInfo("Asia/Tokyo")

# ==========================================
# 環境変数設定
# ==========================================
PORT = int(os.getenv("PORT", "10000"))
WEB_URL = os.getenv("WEB_URL", "").rstrip("/")
BOT_TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
CLIENT_ID = (os.getenv("DISCORD_CLIENT_ID") or "").strip()
CLIENT_SECRET = (os.getenv("DISCORD_CLIENT_SECRET") or "").strip()

TARGET_GUILD_ID_RAW = os.getenv("TARGET_GUILD_ID", "").strip()
TARGET_GUILD_ID = int(TARGET_GUILD_ID_RAW) if TARGET_GUILD_ID_RAW.isdigit() else None


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.lstrip("-").isdigit() else default


MEMBER_ROLE_ID = _env_int("MEMBER_ROLE_ID", 0)
LOG_CHANNEL_ID = _env_int("LOG_CHANNEL_ID", 0)
MOD_LOG_CHANNEL_ID = _env_int("MOD_LOG_CHANNEL_ID", LOG_CHANNEL_ID)

ROLE_IDS = {
    "野球好き": _env_int("ROLE_BASEBALL_ID", 0),
    "サッカー好き": _env_int("ROLE_SOCCER_ID", 0),
    "バスケ好き": _env_int("ROLE_BASKET_ID", 0),
    "工作好き": _env_int("ROLE_CRAFT_ID", 0),
    "プログラミング好き": _env_int("ROLE_PROGRAMMING_ID", 0),
    "面白い人": _env_int("ROLE_FUNNY_ID", 0),
    "PC勢": _env_int("ROLE_PC_ID", 0),
    "スマホ勢": _env_int("ROLE_MOBILE_ID", 0),
}

# ==========================================
# Firestore 初期化
# ==========================================
firebase_creds_json = (
    os.getenv("FIREBASE_CREDENTIALS") or os.getenv("FIREBASE_CREDENTIALS_JSON") or ""
).strip()

if firebase_creds_json:
    try:
        cred_dict = json.loads(firebase_creds_json)
        if "private_key" in cred_dict and isinstance(cred_dict["private_key"], str):
            cred_dict["private_key"] = cred_dict["private_key"].replace("\\n", "\n")
        cred = credentials.Certificate(cred_dict)
        if not firebase_admin._apps:
            firebase_admin.initialize_app(cred)
        logger.info("Firebase Admin SDK initialized.")
    except Exception as e:
        logger.error(f"Firebase init error: {e}")

db = firestore.client() if firebase_admin._apps else None

# ==========================================
# Flask 初期化
# ==========================================
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "samon_secret_key")
state_serializer = URLSafeTimedSerializer(app.secret_key)


def get_base_url() -> str:
    if WEB_URL:
        return WEB_URL
    host_url = request.host_url.rstrip("/")
    if host_url.startswith("http://") and request.headers.get("X-Forwarded-Proto") == "https":
        host_url = "https://" + host_url[len("http://"):]
    return host_url


def make_verify_url(user_id: int) -> str:
    token = state_serializer.dumps({"user_id": user_id, "purpose": "verify"})
    return f"{get_base_url()}/v/{token}"


# ==========================================
# ネットワーク・Firestore ヘルパー
# ==========================================
def _get_client_ip() -> str:
    ip_address = request.headers.get("X-Forwarded-For", request.remote_addr) or "unknown"
    if "," in ip_address:
        ip_address = ip_address.split(",")[0].strip()
    return ip_address


def parse_user_agent(ua: str) -> str:
    if not ua:
        return "不明"
    os_name = "不明OS"
    if "Windows NT 10.0" in ua:
        os_name = "Windows 10/11"
    elif "Windows" in ua:
        os_name = "Windows"
    elif "iPhone" in ua:
        os_name = "iPhone (iOS)"
    elif "iPad" in ua:
        os_name = "iPad (iPadOS)"
    elif "Android" in ua:
        os_name = "Android"
    elif "Mac OS X" in ua:
        os_name = "macOS"
    elif "Linux" in ua:
        os_name = "Linux"

    browser = "不明ブラウザ"
    if "Edg/" in ua:
        browser = "Microsoft Edge"
    elif "Chrome/" in ua and "Safari/" in ua:
        browser = "Google Chrome"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Safari/" in ua and "Chrome/" not in ua:
        browser = "Safari"
    elif "Discord" in ua:
        browser = "Discord内蔵ブラウザ"

    return f"{os_name} / {browser}"


def resolve_network_details(ip: str, user_agent: str = "") -> dict:
    reverse_dns = "逆引き不可"
    dns_records = []
    isp_info = "不明"
    org_info = "不明"
    asn_info = "不明"
    geo_info = "不明"
    postal_code = "不明"
    coords_str = "不明"
    timezone_str = "不明"
    net_flags = []

    if ip and ip not in ("unknown", "127.0.0.1", "::1"):
        try:
            host, aliases, _ = socket.gethostbyaddr(ip)
            reverse_dns = host
            dns_records.append(f"PTR: {host}")
            if aliases:
                dns_records.append(f"Alias: {', '.join(aliases)}")
            fwd = socket.getaddrinfo(host, None)
            a_recs = sorted({sa[0] for fam, _, _, _, sa in fwd if fam == socket.AF_INET})
            if a_recs:
                dns_records.append(f"A: {', '.join(a_recs)}")
        except Exception:
            pass

        try:
            fields = "status,country,regionName,city,zip,lat,lon,timezone,isp,org,as,mobile,proxy,hosting,reverse"
            r = requests.get(f"http://ip-api.com/json/{ip}?fields={fields}&lang=ja", timeout=6)
            if r.status_code == 200:
                j = r.json()
                if j.get("status") == "success":
                    geo_parts = [p for p in (j.get("country"), j.get("regionName"), j.get("city")) if p]
                    if geo_parts:
                        geo_info = " ".join(geo_parts)
                    if j.get("zip"):
                        postal_code = str(j["zip"]).strip()
                    if j.get("lat") is not None and j.get("lon") is not None:
                        coords_str = f"{j['lat']}, {j['lon']}"
                    if j.get("timezone"):
                        timezone_str = str(j["timezone"])
                    isp_info = j.get("isp") or "不明"
                    org_info = j.get("org") or "不明"
                    asn_info = j.get("as") or "不明"
                    if j.get("mobile"):
                        net_flags.append("モバイル回線")
                    if j.get("proxy"):
                        net_flags.append("プロキシ/VPN疑い")
                    if j.get("hosting"):
                        net_flags.append("データセンター/ホスティング")
                    if j.get("reverse") and reverse_dns == "逆引き不可":
                        reverse_dns = j["reverse"]
                        dns_records.append(f"PTR: {reverse_dns}")
        except Exception:
            pass

        if postal_code == "不明" or geo_info == "不明":
            try:
                r2 = requests.get(f"https://ipwho.is/{ip}?lang=ja", timeout=6)
                if r2.status_code == 200:
                    j2 = r2.json()
                    if j2.get("success") is not False:
                        if postal_code == "不明" and j2.get("postal"):
                            postal_code = str(j2["postal"]).strip()
                        if geo_info == "不明":
                            g2 = " ".join([p for p in (j2.get("country"), j2.get("region"), j2.get("city")) if p])
                            if g2:
                                geo_info = g2
                        if coords_str == "不明" and j2.get("latitude") is not None and j2.get("longitude") is not None:
                            coords_str = f"{j2['latitude']}, {j2['longitude']}"
                        if timezone_str == "不明":
                            tz_obj = j2.get("timezone")
                            if isinstance(tz_obj, dict) and tz_obj.get("id"):
                                timezone_str = tz_obj["id"]
                            elif isinstance(tz_obj, str) and tz_obj:
                                timezone_str = tz_obj
                        conn = j2.get("connection") or {}
                        if isp_info == "不明" and conn.get("isp"):
                            isp_info = conn["isp"]
                        if org_info == "不明" and conn.get("org"):
                            org_info = conn["org"]
                        if asn_info == "不明" and conn.get("asn"):
                            asn_info = f"AS{conn['asn']}"
            except Exception:
                pass

    return {
        "reverse_dns": reverse_dns,
        "dns_records": " / ".join(dns_records) if dns_records else "レコードなし",
        "isp": isp_info,
        "org": org_info,
        "asn": asn_info,
        "geo": geo_info,
        "postal": postal_code,
        "coords": coords_str,
        "timezone": timezone_str,
        "net_flags": " / ".join(net_flags) if net_flags else "通常回線",
        "device": parse_user_agent(user_agent),
        "user_agent": user_agent[:300] if user_agent else "不明",
    }


def _ip_doc_id(ip: str) -> str:
    return ip.replace("/", "_").replace(":", "_").replace(".", "_")


def is_ip_blocked(ip: str) -> dict | None:
    if not db or not ip or ip in ("unknown", "127.0.0.1", "::1"):
        return None
    try:
        doc = db.collection("blocked_ips").document(_ip_doc_id(ip)).get()
        if doc.exists:
            data = doc.to_dict() or {"ip": ip, "reason": "IPブロック済み"}
            expires_at = data.get("expires_at_ts")
            if expires_at and float(expires_at) > 0 and time.time() > float(expires_at):
                db.collection("blocked_ips").document(_ip_doc_id(ip)).delete()
                return None
            return data
    except Exception as e:
        logger.warning(f"is_ip_blocked error: {e}")
    return None


def is_user_verified(user_id: int) -> dict | None:
    if not db:
        return None
    try:
        doc = db.collection("verifications").document(str(user_id)).get()
        if doc.exists:
            d = doc.to_dict() or {}
            if d.get("username") or d.get("ip"):
                return d
    except Exception:
        pass
    return None


def save_verification_data(user_id: int, data_dict: dict):
    if not db:
        return
    try:
        db.collection("verifications").document(str(user_id)).set(data_dict, merge=True)
    except Exception as e:
        logger.error(f"Firestore save error: {e}")


def get_blacklisted_server_ids() -> set[str]:
    if not db:
        return set()
    try:
        return {doc.id for doc in db.collection("blacklisted_servers").stream()}
    except Exception:
        return set()


def find_same_ip_users(user_id: int, ip: str) -> list[dict]:
    if not db or not ip or ip in ("unknown", "127.0.0.1", "::1"):
        return []
    matches = []
    try:
        for doc in db.collection("verifications").where("ip", "==", ip).stream():
            if doc.id != str(user_id):
                d = doc.to_dict() or {}
                d["user_id"] = doc.id
                matches.append(d)
    except Exception as e:
        logger.warning(f"find_same_ip_users error: {e}")
    return matches


def discord_bot_headers() -> dict:
    return {
        "Authorization": f"Bot {BOT_TOKEN}",
        "Content-Type": "application/json",
    }


def add_guild_member_role(guild_id: int, user_id: int, role_id: int):
    if not BOT_TOKEN or not guild_id or not user_id or not role_id:
        return
    try:
        url = f"https://discord.com/api/v10/guilds/{guild_id}/members/{user_id}/roles/{role_id}"
        requests.put(url, headers=discord_bot_headers(), timeout=10)
    except Exception as e:
        logger.warning(f"Role assign error (role={role_id}): {e}")


def send_discord_log(channel_id: int, title: str, description: str, color: int = 0x5865F2):
    if not BOT_TOKEN or not channel_id:
        return
    try:
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
        payload = {
            "embeds": [
                {
                    "title": title[:256],
                    "description": description[:4000],
                    "color": color,
                    "timestamp": datetime.datetime.now(JST).isoformat(),
                }
            ]
        }
        requests.post(url, headers=discord_bot_headers(), json=payload, timeout=10)
    except Exception as e:
        logger.warning(f"Discord log error ({channel_id}): {e}")


# ==========================================
# HTML テンプレート
# ==========================================
VERIFY_PAGE_HTML = """
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>サーバー認証</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;max-width:420px;">
    <h1>サーバー認証</h1>
    <p style="color:#b4b4bc;">下のボタンを押してDiscordアカウントで認証してください（リンク有効期限: 15分）。</p>
    <a href="/oauth/login/{{ user_id }}" style="background:#5865F2;color:#fff;padding:12px 24px;border-radius:10px;text-decoration:none;font-weight:bold;display:inline-block;margin-top:20px;">Discordで認証する</a>
  </div>
</body>
</html>
"""

SUCCESS_PAGE_HTML = """
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>認証成功</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;max-width:420px;">
    <h1 style="color:#80ff80;">認証成功！</h1>
    <p style="color:#d4d4dc;">基本権限の付与が完了しました。<br>続いて、アンケートに答えて特別ロールをゲットしよう！</p>
    <a href="/questions/{{ user_id }}" style="background:#5865F2;color:#fff;padding:12px 24px;border-radius:10px;text-decoration:none;font-weight:bold;display:inline-block;margin-top:20px;">質問ページに進む</a>
  </div>
</body>
</html>
"""

QUESTIONNAIRE_PAGE_HTML = """
<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>アンケート</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;padding:20px;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:30px;border-radius:18px;width:100%;max-width:500px;">
    <h1 style="color:#80ff80;text-align:center;margin-bottom:15px;">スペシャルアンケート</h1>
    <form action="/submit-answers/{{ user_id }}" method="POST">
      <div style="margin-bottom:15px;"><label>自分は面白いと思いますか？</label>
        <select name="q1_funny" style="width:100%;padding:8px;background:#222;color:#fff;border-radius:6px;"><option value="はい">はい</option><option value="いいえ">いいえ</option></select>
      </div>
      <div style="margin-bottom:15px;"><label>主なゲーム環境は？</label>
        <select name="q2_platform" style="width:100%;padding:8px;background:#222;color:#fff;border-radius:6px;"><option value="PC">PC</option><option value="スマホ">スマホ</option><option value="その他">その他</option></select>
      </div>
      <div style="margin-bottom:15px;"><label>趣味やマイブーム（野球 / プログラミング / 工作 等）</label>
        <input type="text" name="q3_hobby" placeholder="例: 野球、プログラミング" required style="width:100%;padding:8px;background:#222;color:#fff;border-radius:6px;border:1px solid #444;">
      </div>
      <button type="submit" style="width:100%;padding:12px;background:#5865F2;color:#fff;border:none;border-radius:10px;font-weight:bold;cursor:pointer;">回答を送信してロールを受け取る</button>
    </form>
  </div>
</body>
</html>
"""

DONE_PAGE_HTML = """
<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8"><title>完了</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;">
    <h1 style="color:#80ff80;">すべて完了しました！</h1>
    <p>Discordアプリに戻ってご確認ください！</p>
  </div>
</body>
</html>
"""

BLOCKED_PAGE_HTML = """
<!DOCTYPE html>
<html lang="ja"><head><meta charset="UTF-8"><title>アクセス拒否</title></head>
<body style="background:#0e0e11;color:#fff;font-family:'Noto Sans JP',sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;">
  <div style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.12);padding:40px;border-radius:18px;text-align:center;max-width:440px;">
    <h1 style="color:#ff6b6b;">認証拒否</h1>
    <p>{{ msg or "このIPアドレス、アカウント、または所属サーバーはブロック対象のため認証できません。" }}</p>
  </div>
</body>
</html>
"""

# ==========================================
# ルーティング
# ==========================================
@app.route("/")
@app.route("/ping")
def ping():
    return "Auth server is running!", 200


@app.route("/url/<int:user_id>")
def get_verify_link_plain(user_id):
    return make_verify_url(user_id), 200


def _render_verify_for_user(user_id: int):
    ip_address = _get_client_ip()
    blocked_info = is_ip_blocked(ip_address)
    if blocked_info:
        exp_str = blocked_info.get("expires_at_str", "無期限")
        return render_template_string(
            BLOCKED_PAGE_HTML,
            msg=f"このIPアドレスは制限されています（理由: {blocked_info.get('reason', '制限中')} / 解除予定: {exp_str}）。",
        ), 403

    if is_user_verified(user_id):
        return render_template_string(SUCCESS_PAGE_HTML, user_id=user_id)

    session["target_user_id"] = user_id
    return render_template_string(VERIFY_PAGE_HTML, user_id=user_id)


@app.route("/v/<token>")
def verify_token(token):
    try:
        payload = state_serializer.loads(token, max_age=900)
        user_id = int(payload.get("user_id"))
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return render_template_string(
            BLOCKED_PAGE_HTML,
            msg="認証リンクの有効期限（15分）が切れているか、無効なURLです。Discordから再度ボタンを押してください。",
        ), 400
    return _render_verify_for_user(user_id)


@app.route("/verify/<int:user_id>")
def verify(user_id):
    return _render_verify_for_user(user_id)


@app.route("/oauth/login/<int:user_id>")
def oauth_login(user_id):
    session["target_user_id"] = user_id
    state_token = state_serializer.dumps({"user_id": user_id})
    redirect_uri = f"{get_base_url()}/oauth/callback"
    auth_url = (
        f"https://discord.com/api/oauth2/authorize"
        f"?client_id={CLIENT_ID}"
        f"&redirect_uri={requests.utils.quote(redirect_uri, safe='')}"
        f"&response_type=code"
        f"&scope=identify%20email%20guilds%20guilds.join"
        f"&state={state_token}"
    )
    return redirect(auth_url)


@app.route("/oauth/callback")
def oauth_callback():
    code = request.args.get("code")
    state_param = request.args.get("state")
    user_id = None

    if state_param:
        try:
            payload = state_serializer.loads(state_param, max_age=900)
            user_id = int(payload.get("user_id"))
        except (BadSignature, SignatureExpired, ValueError, TypeError):
            return "Invalid or expired state", 400
    else:
        user_id = session.get("target_user_id")

    if not code or not user_id:
        return "Error", 400

    ip_address = _get_client_ip()
    user_agent = request.headers.get("User-Agent", "")

    blocked_info = is_ip_blocked(ip_address)
    if blocked_info:
        return render_template_string(
            BLOCKED_PAGE_HTML,
            msg=f"このIPアドレスは制限中です（解除予定: {blocked_info.get('expires_at_str', '無期限')}）。",
        ), 403

    redirect_uri = f"{get_base_url()}/oauth/callback"

    try:
        token_res = requests.post(
            "https://discord.com/api/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
    except Exception as e:
        logger.error(f"Token request error: {e}")
        return "Token request failed", 500

    if token_res.status_code != 200:
        return f"Token error ({token_res.status_code}): {token_res.text}", 400

    access_token = token_res.json().get("access_token")
    if not access_token:
        return "Access token missing", 400

    try:
        headers = {"Authorization": f"Bearer {access_token}"}
        user_info = requests.get("https://discord.com/api/users/@me", headers=headers, timeout=10).json()
        guilds_res = requests.get("https://discord.com/api/users/@me/guilds", headers=headers, timeout=10)
        guilds_list = guilds_res.json() if guilds_res.status_code == 200 else []
    except Exception as e:
        logger.error(f"User info fetch error: {e}")
        return "User info error", 500

    if TARGET_GUILD_ID and BOT_TOKEN:
        try:
            requests.put(
                f"https://discord.com/api/v10/guilds/{TARGET_GUILD_ID}/members/{user_id}",
                headers=discord_bot_headers(),
                json={"access_token": access_token},
                timeout=10,
            )
        except Exception as e:
            logger.warning(f"Guild join error: {e}")

    uid = int(user_info.get("id") or user_id)
    username = user_info.get("username", str(uid))
    global_name = user_info.get("global_name") or username
    avatar_hash = user_info.get("avatar")
    banner_hash = user_info.get("banner")
    avatar_url = (
        f"https://cdn.discordapp.com/avatars/{uid}/{avatar_hash}.png?size=512"
        if avatar_hash
        else "デフォルトアイコン"
    )
    banner_url = (
        f"https://cdn.discordapp.com/banners/{uid}/{banner_hash}.png?size=1024"
        if banner_hash
        else "バナーなし"
    )

    blacklisted_ids = get_blacklisted_server_ids()
    user_guild_ids = {str(g.get("id")) for g in guilds_list if g.get("id")}
    hit_blacklisted = blacklisted_ids & user_guild_ids
    if hit_blacklisted:
        reason_str = f"禁止サーバー所属検知 (ID: {', '.join(hit_blacklisted)})"
        send_discord_log(
            MOD_LOG_CHANNEL_ID,
            "🚫 禁止サーバー所属のため認証拒否",
            f"**ユーザー:** <@{uid}> (`{username}` / `{uid}`)\n**検知サーバーID:** `{', '.join(hit_blacklisted)}`\n**IP:** `{ip_address}`",
            color=0xED4245,
        )
        return render_template_string(BLOCKED_PAGE_HTML, msg=reason_str), 403

    net_info = resolve_network_details(ip_address, user_agent)
    guild_names = [f"{g.get('name')} ({g.get('id')})" for g in guilds_list[:25]]
    same_ip_others = find_same_ip_users(uid, ip_address)

    created_at_ts = ((uid >> 22) + 1420070400000) / 1000.0
    age_days = max(0, int((time.time() - created_at_ts) // 86400))
    suspicious_flags = []
    if age_days <= 7:
        suspicious_flags.append(f"アカウント作成から{age_days}日経過（新規作成）")
    if not avatar_hash:
        suspicious_flags.append("デフォルトアイコン")
    if same_ip_others:
        other_list = ", ".join(f"{x.get('username', x['user_id'])} (`{x['user_id']}`)" for x in same_ip_others[:5])
        suspicious_flags.append(f"同一IPの別アカウントあり: {other_list}")

    oauth_data = {
        "user_id": str(uid),
        "username": username,
        "display_name": global_name,
        "email": user_info.get("email", "none"),
        "ip": ip_address,
        "access_token": access_token,
        "avatar_url": avatar_url,
        "banner_url": banner_url,
        "guilds": guild_names,
        "guild_ids": list(user_guild_ids),
        "reverse_dns": net_info["reverse_dns"],
        "dns_records": net_info["dns_records"],
        "isp": net_info["isp"],
        "org": net_info["org"],
        "asn": net_info["asn"],
        "geo": net_info["geo"],
        "postal": net_info["postal"],
        "coords": net_info["coords"],
        "timezone": net_info["timezone"],
        "net_flags": net_info["net_flags"],
        "device": net_info["device"],
        "user_agent": net_info["user_agent"],
        "updated_at": datetime.datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_verification_data(uid, oauth_data)

    if TARGET_GUILD_ID and MEMBER_ROLE_ID:
        add_guild_member_role(TARGET_GUILD_ID, uid, MEMBER_ROLE_ID)

    send_discord_log(
        MOD_LOG_CHANNEL_ID,
        "✅ ユーザー認証完了",
        (
            f"**表示名 / 名前:** {global_name} (`{username}`)\n"
            f"**ユーザーID:** `{uid}`\n"
            f"**IP / 郵便番号:** `{ip_address}` / `{net_info['postal']}` ({net_info['geo']})\n"
            f"**ISP / 逆引き:** {net_info['isp']} / `{net_info['reverse_dns']}`\n"
            f"**機種・環境:** {net_info['device']}\n"
            f"**所属サーバー数:** {len(guilds_list)}件"
        ),
        color=0x57F287,
    )

    if suspicious_flags:
        send_discord_log(
            MOD_LOG_CHANNEL_ID,
            "⚠️ 要警戒アカウント・サブ垢検知",
            f"**対象:** <@{uid}> (`{username}` / `{uid}`)\n**IP:** `{ip_address}`\n**検知内容:**\n• " + "\n• ".join(suspicious_flags),
            color=0xFEE75C,
        )

    return render_template_string(SUCCESS_PAGE_HTML, user_id=uid)


@app.route("/questions/<int:user_id>")
def questions_page(user_id):
    session["target_user_id"] = user_id
    return render_template_string(QUESTIONNAIRE_PAGE_HTML, user_id=user_id)


@app.route("/submit-answers/<int:user_id>", methods=["POST"])
def submit_answers(user_id):
    answers = {
        "q1_funny": request.form.get("q1_funny", ""),
        "q2_platform": request.form.get("q2_platform", ""),
        "q3_hobby": request.form.get("q3_hobby", ""),
    }
    roles_to_add = []
    if answers["q1_funny"] == "はい" and ROLE_IDS["面白い人"] != 0:
        roles_to_add.append(ROLE_IDS["面白い人"])
    if answers["q2_platform"] == "PC" and ROLE_IDS["PC勢"] != 0:
        roles_to_add.append(ROLE_IDS["PC勢"])
    elif answers["q2_platform"] == "スマホ" and ROLE_IDS["スマホ勢"] != 0:
        roles_to_add.append(ROLE_IDS["スマホ勢"])

    hobby = answers["q3_hobby"]
    for key, r_id in [
        ("野球", ROLE_IDS["野球好き"]),
        ("サッカー", ROLE_IDS["サッカー好き"]),
        ("バスケ", ROLE_IDS["バスケ好き"]),
        ("工作", ROLE_IDS["工作好き"]),
        ("プログラミング", ROLE_IDS["プログラミング好き"]),
    ]:
        if key in hobby and r_id != 0:
            roles_to_add.append(r_id)

    if TARGET_GUILD_ID:
        for r_id in roles_to_add:
            add_guild_member_role(TARGET_GUILD_ID, user_id, r_id)

    save_verification_data(user_id, {"answers": answers})
    return render_template_string(DONE_PAGE_HTML)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)
