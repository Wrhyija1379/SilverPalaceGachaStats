# -*- coding: utf-8 -*-
"""Read the local Silver Palace (CN) HeSDK login session and fetch official Revelation Records.

Only read-only operations are used:
  * local HeSDK key-value file (protected with Windows DPAPI) and launcher DeviceUDID
  * official HeSDK passport/authorize
  * official gacha redirect page and gacha/get_list pagination

Tokens/tickets stay in memory and are never returned to the browser or written to disk.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import requests
from cryptography.hazmat.primitives import hashes, padding, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# ---- CN-specific constants (verified 2026-12-17 against the local CN 1.0.0.31 client) -----------------
SDK_BASE_URL = "https://loginapi.leyuansu.com/v3/"
SDK_DC_APPID = "silver_pccn_prod"
SDK_SERVER_PUB = (
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEkd8yy112w3su3dipez5r14KmsZ1U7Yz4lWB6KOwQgbSg5i2"
    "/c6c1qwPaVvNngZq5TNw6itYAlIn7U5MrLcT5GQ=="
)
GACHA_HOST = "pd-release-cn-gacha.happyelement.com.cn"
GACHA_SECRET = "x8flJNZFMnUbEoJtueR2cyr0ytNEfs7h"
GACHA_LIST_PATH = "/server/index.php/gacha/get_list"
GACHA_REGION = "cn"
GACHA_LANG = "c_zh"
GACHA_TIME_OFFSET = "28800"

# Official banner pools (CN order from the community tool, confirmed by pool_type_name in API data).
POOL_DEFS = {
    "2001": {"name": "限时剧目", "kind": "character", "hard_pity": 100, "basis": "up",
             "rate": 0.014, "up": True},
    "1001": {"name": "固定剧目", "kind": "character", "hard_pity": 80, "basis": "any",
             "rate": None, "up": False},
    "3001": {"name": "限时独白", "kind": "motive", "hard_pity": 80, "basis": "up",
             "rate": 0.015, "up": True},
    "1002": {"name": "固定独白", "kind": "motive", "hard_pity": 80, "basis": "any",
             "rate": None, "up": False},
    "4001": {"name": "首演剧目", "kind": "character", "hard_pity": 50, "basis": "any",
             "rate": None, "up": False},
}
POOL_ORDER = ["2001", "1001", "3001", "1002", "4001"]

# Visual class from the official history page: levelClasses = [normal, purple, purple-up, yellow, yellow-up]
# 0 -> 3★, 1 -> 4★, 2 -> 4★ UP, 3 -> 5★, 4 -> 5★ UP
LEVEL_RARITY = {0: 3, 1: 4, 2: 4, 3: 5, 4: 5}
LEVEL_IS_UP = {0: False, 1: False, 2: True, 3: False, 4: True}


class SessionError(RuntimeError):
    """Raised when local login data is missing/invalid or the session has expired."""


@dataclass(repr=False)
class LocalSession:
    server_id: str
    role_id: str
    user_id: str
    channel_name: str
    channel_token: str
    hei_token: str
    game_version: str
    hotfix_version: str
    nickname: str = ""

    def public_hint(self) -> dict:
        """Non-secret information that is safe to show in the UI."""
        return {
            "serverId": self.server_id,
            "gameVersion": self.game_version,
            "hotfixVersion": self.hotfix_version,
        }


# --------------------------------------------------------------------------- Windows helpers

def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_uint8))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)))
    out_blob = DATA_BLOB()
    ok = crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
    if not ok:
        raise OSError("CryptUnprotectData failed (WinError %d)" % ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def read_registry_value(path: str, name: str) -> str | None:
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
        try:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value)
        finally:
            key.Close()
    except Exception:
        return None


def get_device_udid() -> str | None:
    """DeviceUDID written by the CN launcher (SilverPalaceLauncherCN)."""
    for path in (
        r"Software\Happyelements\SilverPalaceLauncherCN",
        r"Software\WOW6432Node\Happyelements\SilverPalaceLauncherCN",
    ):
        v = read_registry_value(path, "DeviceUDID")
        if v:
            return v
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\happyelements\SilverPalaceLauncherCN")
        try:
            v, _ = winreg.QueryValueEx(key, "DeviceUDID")
            return str(v) or None
        finally:
            key.Close()
    except Exception:
        return None


# --------------------------------------------------------------------------- game folder discovery

def _looks_like_game_root(path: str) -> bool:
    return os.path.isdir(os.path.join(path, "Content", "Paks")) and os.path.isdir(os.path.join(path, "Saved"))


def _normalize_game_root(path: str) -> str | None:
    try:
        p = os.path.abspath(path.strip().strip('"'))
    except Exception:
        return None
    for cand in (p, os.path.join(p, "SilverPalace"), os.path.join(p, "Silver Palace", "SilverPalace")):
        if _looks_like_game_root(cand):
            return cand
    if os.path.basename(p).lower() == "paks":
        root = os.path.dirname(os.path.dirname(p))
        if _looks_like_game_root(root):
            return root
    parent = os.path.dirname(p)
    if _looks_like_game_root(parent):
        return parent
    return None


def find_game_root() -> str | None:
    """Auto-detect the local Silver Palace installation (CN launcher)."""
    env = os.environ.get("SILVER_PALACE_GAME")
    if env and _normalize_game_root(env):
        return _normalize_game_root(env)
    for p in (
        r"D:\downloads\SilverPalaceLauncherCN\Silver Palace\SilverPalace",
        r"C:\downloads\SilverPalaceLauncherCN\Silver Palace\SilverPalace",
        r"D:\SilverPalaceLauncherCN\Silver Palace\SilverPalace",
        r"C:\SilverPalaceLauncherCN\Silver Palace\SilverPalace",
    ):
        if _looks_like_game_root(p):
            return p
    # Launcher install binding (%APPDATA%\SilverPalaceLauncherCN\game_install_binding.conf.dat)
    appdata = os.environ.get("APPDATA")
    if appdata:
        bind = os.path.join(appdata, "SilverPalaceLauncherCN", "game_install_binding.conf.dat")
        if os.path.isfile(bind):
            try:
                raw = open(bind, "r", encoding="utf-8", errors="ignore").read()
                for m in re.finditer(r'"([^"]*(?:SilverPalace|Silver Palace)[^"]*)"', raw):
                    r = _normalize_game_root(m.group(1).replace("\\", "/"))
                    if r:
                        return r
            except Exception:
                pass
    # Uninstall entries
    try:
        import winreg

        for root, sub in ((winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
                          (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                          (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")):
            try:
                k = winreg.OpenKey(root, sub)
            except Exception:
                continue
            with k:
                for i in range(winreg.QueryInfoKey(k)[0]):
                    try:
                        name = winreg.EnumKey(k, i)
                        sk = winreg.OpenKey(k, name)
                        with sk:
                            disp, _ = winreg.QueryValueEx(sk, "DisplayName")
                            if "白银之城" in str(disp) or "Silver Palace" in str(disp):
                                loc, _ = winreg.QueryValueEx(sk, "InstallLocation")
                                r = _normalize_game_root(str(loc))
                                if r:
                                    return r
                    except Exception:
                        continue
    except Exception:
        pass
    return None


def _data_dir(game_root: str | None) -> str | None:
    if not game_root:
        return None
    for rel in ("Saved/HeSDK/Data", "Saved/HeSDKGlobal/Data"):
        d = os.path.join(game_root, rel)
        if os.path.isfile(os.path.join(d, "HeSDK")) and os.path.isfile(os.path.join(d, "HeSDK.crc")):
            return d
    return None


# --------------------------------------------------------------------------- HeSDK KV decoding

def _read_varint(data: bytes, pos: int):
    res = 0
    shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        shift += 7
        if b < 0x80:
            return res, pos
    return res, pos


def read_he_kv(data_dir: str) -> dict[str, bytes]:
    kv_path = os.path.join(data_dir, "HeSDK")
    with open(kv_path, "rb") as f:
        kv = f.read()
    with open(os.path.join(data_dir, "HeSDK.crc"), "rb") as f:
        crc = f.read()
    if len(kv) < 8 or len(crc) < 8:
        return {}
    ver = struct.unpack_from("<I", crc, 4)[0]
    if ver >= 4:
        sz28 = struct.unpack_from("<I", crc, 28)[0]
        sz32 = struct.unpack_from("<I", crc, 32)[0]
        size = sz28 if 0 < sz28 and 4 + sz28 <= len(kv) else sz32
    else:
        size = struct.unpack_from("<I", kv, 0)[0]
    if not size:
        size = len(kv) - 4
    end = min(len(kv), 4 + size)
    pos = 4
    _, pos = _read_varint(kv, pos)
    items: dict[str, bytes] = {}
    while pos < end:
        kl, pos = _read_varint(kv, pos)
        if kl <= 0 or kl > 300 or pos + kl > end:
            break
        k = kv[pos:pos + kl].decode("utf-8", "replace")
        pos += kl
        vl, pos = _read_varint(kv, pos)
        if vl < 0 or pos + vl > end:
            break
        items[k] = kv[pos:pos + vl]
        pos += vl
    return items


def _kv_string(val: bytes | None) -> str:
    if not val:
        return ""
    n, pos = _read_varint(val, 0)
    if n <= 0 or pos + n > len(val):
        return ""
    return val[pos:pos + n].decode("utf-8", "replace")


def _decrypt_one_key(data_dir: str, val: bytes) -> dict:
    mk_path = os.path.join(data_dir, ".kv_mk.bin")
    if not os.path.isfile(mk_path):
        raise SessionError("找不到 .kv_mk.bin —— 请先启动游戏登录一次")
    try:
        mk = _dpapi_unprotect(open(mk_path, "rb").read())
        hexd = hashlib.sha256(mk).hexdigest()
        key = hexd[:24].encode("ascii")
        iv = hexd[24:40].encode("ascii")
        ct = base64.b64decode(_kv_string(val))
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        pt = dec.update(ct) + dec.finalize()
        unp = padding.PKCS7(128).unpadder()
        raw = unp.update(pt) + unp.finalize()
        return json.loads(raw.decode("utf-8"))
    except SessionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SessionError("读取本地登录态失败（可能登录数据损坏或已过期）") from exc


def load_session(game_root: str | None = None) -> LocalSession:
    """Read and decrypt the local HeSDK one-key session. Never logs/returns the raw tokens."""
    root = game_root or find_game_root()
    data_dir = _data_dir(root)
    if not data_dir:
        raise SessionError("找不到游戏登录数据（Saved/HeSDK/Data）。请先启动《白银之城》并登录。")
    items = read_he_kv(data_dir)
    if "HeSDKAccount.HeSDKUserInfo_onekey" not in items:
        raise SessionError("本地没有 HeSDK 登录会话，请先启动游戏并登录一次。")
    user = _decrypt_one_key(data_dir, items["HeSDKAccount.HeSDKUserInfo_onekey"])
    channel_token = str(user.get("ChannelToken") or "")
    hei_token = str(user.get("HeiToken") or "")
    if not channel_token or not hei_token:
        raise SessionError("本地登录会话缺少令牌，请重新启动游戏登录。")
    udid = get_device_udid()
    if not udid:
        raise SessionError("读不到启动器的 DeviceUDID（注册表 SilverPalaceLauncherCN）")
    server_id = _kv_string(items.get("HeSDKUserInfo.HeSDKGameServerId")) or str(user.get("ServerId") or "")
    role_id = _kv_string(items.get("HeSDKUserInfo.HeSDKGameRoleId"))
    user_id = _kv_string(items.get("HeSDKUserInfo.HeSDKGameUserId")) or str(user.get("SdkUid") or "")
    if not server_id or not role_id or not user_id:
        raise SessionError("本地登录数据里缺少角色/区服信息，请进入游戏后再试。")
    return LocalSession(
        server_id=server_id,
        role_id=role_id,
        user_id=user_id,
        channel_name=str(user.get("ChannelName") or "mobile"),
        channel_token=channel_token,
        hei_token=hei_token,
        game_version=_kv_string(items.get("HeSDKMetaInfo.LastVersion")) or "1.0.0.0",
        hotfix_version=_kv_string(items.get("HeSDKMetaInfo.LastGameHotfixVersion")) or "",
        nickname=str(user.get("Nickname") or ""),
    )


# --------------------------------------------------------------------------- official API calls

def _sdk_authorize(session: LocalSession) -> str:
    srv = serialization.load_der_public_key(base64.b64decode(SDK_SERVER_PUB))
    priv = ec.generate_private_key(ec.SECP256R1())
    shared = priv.exchange(ec.ECDH(), srv)
    h = hashes.Hash(hashes.SHA256())
    h.update(shared)
    sym = h.finalize()
    pub_b64 = base64.b64encode(priv.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
    body = {
        "channelToken": session.channel_token,
        "heiToken": session.hei_token,
        "udid": get_device_udid(),
        "channelName": session.channel_name or "email",
    }
    nonce = os.urandom(12)
    ct = AESGCM(sym).encrypt(nonce, json.dumps(body, separators=(",", ":")).encode(), None)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Lys-Service": "app",
        "Lys-Client-Pub": pub_b64,
        "lys-request-base64encoded": "true",
        "sdk-udid": get_device_udid(),
        "sdk-appid": "silver",
        "sdk-channelname": session.channel_name or "mobile",
        "sdk-gameversion": session.game_version,
        "sdk-platform": "windows",
        "Lys-TraceId": uuid.uuid4().hex,
        "Lys-DcAppId": SDK_DC_APPID,
        "Lys-SessionId": uuid.uuid4().hex.upper(),
        "Lys-PageSource": "login",
    }
    try:
        r = requests.post(SDK_BASE_URL + "api/v3/passport/authorize", headers=headers,
                          data=base64.b64encode(nonce + ct).decode(), timeout=20)
    except requests.Timeout:
        raise SessionError("登录服务请求超时") from None
    except requests.RequestException:
        raise SessionError("无法连接 HeSDK 登录服务，请检查网络") from None
    try:
        j = r.json()
    except Exception as exc:  # noqa: BLE001
        raise SessionError("HeSDK 返回异常（HTTP %s）" % r.status_code) from exc
    if j.get("code") != 0:
        raise SessionError("登录态验证失败，请重新启动游戏登录后再试")
    try:
        raw = base64.b64decode(j["data"])
        data = json.loads(AESGCM(sym).decrypt(raw[:12], raw[12:], None))
    except Exception as exc:  # noqa: BLE001
        raise SessionError("无法解密 HeSDK 登录响应") from exc
    ticket = str(data.get("ticket") or "")
    if not ticket:
        raise SessionError("HeSDK 未返回 ticket，请重新登录游戏后再试。")
    return ticket


def _get_pool_token(session: LocalSession, ticket: str, pool_id: str) -> str:
    ts = int(time.time())
    p = {
        "inapp": "1", "lang": GACHA_LANG, "packtype": "release", "pool_id": pool_id,
        "region": GACHA_REGION, "role_id": session.role_id, "ticket": ticket,
        "timeoffset": GACHA_TIME_OFFSET, "timestamp": str(ts), "udid": get_device_udid(),
        "user_id": session.user_id, "world_id": session.server_id,
    }
    formatted = "&".join("%s=%s" % (k, urllib.parse.quote(str(v), safe="")) for k, v in p.items())
    sign = hashlib.md5((formatted + GACHA_SECRET).encode()).hexdigest()
    url = "https://%s/gacha/redirect?%s&sign=%s" % (GACHA_HOST, formatted, sign)
    try:
        r = requests.get(url, timeout=30)
    except requests.Timeout:
        raise SessionError("卡池连接请求超时") from None
    except requests.RequestException:
        raise SessionError("无法连接破幕记录服务（gacha redirect）") from None
    if r.headers.get("content-type", "").startswith("application/json"):
        try:
            j = r.json()
            raise SessionError("破幕记录服务返回错误，请重新登录后再试")
        except ValueError as exc:
            raise SessionError("破幕记录服务返回无法解析的响应") from exc
    m = re.search(r'GACHA_ACCESS_TOKEN\s*=\s*"([^"]*)"', r.text)
    if not m or not m.group(1):
        raise SessionError("获取破幕记录令牌失败，请在游戏内打开一次『破幕记录』后再试")
    return m.group(1)


def _fetch_page(token: str, page: int, cursor: str = "") -> dict:
    url = "https://%s%s" % (GACHA_HOST, GACHA_LIST_PATH)
    for attempt in range(5):
        params = {"page": str(page), "cursor": cursor, "t": str(int(time.time() * 1000))}
        try:
            r = requests.get(url, params=params, headers={"Authorization": "Bearer " + token}, timeout=30)
        except requests.Timeout:
            raise SessionError(f"第 {page} 页请求超时") from None
        except requests.RequestException:
            raise SessionError(f"第 {page} 页网络连接失败") from None

        try:
            body = r.json()
        except ValueError:
            body = None
        data = body if isinstance(body, dict) else {}
        code = str(data.get("code"))
        # Never echo response text, URLs, cursors or arbitrary server messages.
        reason = str(data.get("desc") or data.get("message") or "").lower()
        status = f"HTTP {r.status_code}"
        if re.fullmatch(r"-?[0-9]{1,8}", code):
            status += f"，服务码 {code}"
        detail = f"第 {page} 页，{status}"
        if r.status_code == 429 or code == "-7429" or reason == "network_busy":
            delay = 1.5 * 2 ** attempt
            hint = r.headers.get("Retry-After")
            if hint:
                try:
                    seconds = float(hint) if hint.isdecimal() else parsedate_to_datetime(hint).timestamp() - time.time()
                    delay = max(delay, seconds)
                except (ValueError, TypeError, OverflowError, OSError):
                    pass
            if attempt == 4 or delay > 30:
                raise SessionError(f"服务繁忙（{detail}，已重试 {attempt} 次）")
            time.sleep(delay)
            continue
        if reason in ("pool_unavailable", "pool_not_open", "pool_closed"):
            raise SessionError(f"卡池不可用（{detail}）")
        if not 200 <= r.status_code < 300:
            raise SessionError(f"记录服务错误（{detail}）")
        if not re.fullmatch(r"-?[0-9]{1,8}", code):
            raise SessionError(f"记录响应格式异常（{detail}）")
        if code != "0":
            raise SessionError(f"记录服务返回错误（{detail}）")
        return data


def fetch_pool(session: LocalSession, pool_id: str) -> list[dict]:
    """Return all records of one pool, newest first, as dictionaries with pool_id included."""
    ticket = _sdk_authorize(session)
    token = _get_pool_token(session, ticket, pool_id)
    rows: list[dict] = []
    seen = set()
    page, cursor = 1, ""
    while True:
        js = _fetch_page(token, page, cursor)
        d = js.get("data")
        if not isinstance(d, dict) or not isinstance(d.get("log_data"), list):
            raise SessionError(f"第 {page} 页记录格式异常")
        got = d["log_data"]
        for r in got:
            if not isinstance(r, dict) or str(r.get("level")) not in ("0", "1", "2", "3", "4"):
                raise SessionError(f"第 {page} 页记录星级异常")
            rows.append({
                "pool_id": str(pool_id),
                "pool_type_name": str(r.get("pool_type_name") or ""),
                "item_name": str(r.get("item_name") or ""),
                "item_type_name": str(r.get("item_type_name") or ""),
                "date": str(r.get("date") or ""),
                "level": int(r.get("level") or 0),
                "seen_order": len(rows),
            })
        # cursor pagination: after page 1 total_page becomes 1, so only an empty next_cursor ends it.
        nxt = d.get("next_cursor")
        if not got and (page > 1 or nxt not in (None, "", 0)):
            raise SessionError("分页意外中断")
        if nxt in (None, "", 0):
            break
        if str(nxt) in seen:
            raise SessionError("分页游标重复")
        seen.add(str(nxt))
        cursor = str(nxt)
        page += 1
        if page > 1000:
            raise SessionError("破幕记录页数异常")
        time.sleep(0.3)
    return rows


def sync_all(session: LocalSession) -> dict:
    """Fetch all 5 pools. Returns {'pools': {pool_id: [rows]}, 'errors': [str]}."""
    out: dict = {"pools": {}, "errors": []}
    for index, pool_id in enumerate(POOL_ORDER):
        if index:
            time.sleep(0.3)
        try:
            out["pools"][pool_id] = fetch_pool(session, pool_id)
        except SessionError as exc:
            out["errors"].append("%s: %s" % (POOL_DEFS[pool_id]["name"], exc))
            # Login expiry would fail every pool — abort early.
            if "登录态" in str(exc) or "ticket" in str(exc).lower() or "invalid_ticket" in str(exc):
                break
    return out
