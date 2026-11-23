"""Import/export WorkBuddy (CodeBuddy) accounts in workbuddy-manager format.

Export: one JSON file per account inside ``accounts.zip``, named
``workbuddy-<uid>.json``.  Import accepts those JSON files (a single object,
an array, or ``{"accounts": [...]}``), and also accepts the ZIP package
directly for convenience.  Field aliases follow workbuddy-manager's
``server/routers/accounts.py`` so files can be moved between the two panels.
"""

import io
import json
import re
import time
import zipfile

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_ZIP_ENTRIES = 200
MAX_IMPORT_BYTES = 32 * 1024 * 1024

# Only these fields travel in an exported account file.  Local bookkeeping
# (credits snapshots, cooldown state, ...) stays out of the archive.
EXPORT_FIELDS = (
    "uid", "access_token", "refresh_token", "expires_at", "domain", "realm",
    "enterprise_id", "nickname", "device_token", "proxy", "weight", "proxy_name",
)

ALIASES = {
    "uid": ("uid", "user_id", "id"),
    "access_token": ("accessToken", "access_token", "token"),
    "refresh_token": ("refreshToken", "refresh_token"),
    "expires_at": ("expiresAt", "expires_at", "expiry"),
    "expires_in": ("expiresIn", "expires_in"),
    "domain": ("domain",),
    "realm": ("realm",),
    "enterprise_id": ("enterpriseId", "enterprise_id"),
    "nickname": ("nickname", "name"),
    "device_token": ("device_token", "deviceToken"),
    "proxy": ("proxy",),
}


class InvalidAccount(ValueError):
    """A single entry is malformed; other entries can still be imported."""


def _first(sources, keys):
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if value not in (None, ""):
                return value
    return ""


def normalize(raw, filename=""):
    """Turn one exported account object into this gateway's account data."""
    if not isinstance(raw, dict):
        raise InvalidAccount("账号条目必须是对象")
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    sources = (auth, account, raw)

    uid = str(_first(sources, ALIASES["uid"])).strip()
    token = str(_first(sources, ALIASES["access_token"])).strip()
    if not uid:
        raise InvalidAccount("缺少 uid")
    if not token:
        raise InvalidAccount("缺少 accessToken")

    expiry = _first(sources, ALIASES["expires_at"])
    duration = _first(sources, ALIASES["expires_in"])
    try:
        if expiry not in (None, ""):
            expires_at = int(expiry)
        elif duration not in (None, ""):
            expires_at = int(time.time()) + int(duration)
        else:
            expires_at = 0
    except (TypeError, ValueError):
        raise InvalidAccount("expiresAt 必须是数字")
    if expires_at < 0:
        raise InvalidAccount("expiresAt 必须是非负数字")

    data = {
        "uid": uid,
        "access_token": token,
        "expires_at": expires_at,
    }
    for field in ("refresh_token", "domain", "realm", "enterprise_id",
                  "nickname", "device_token", "proxy"):
        value = _first(sources, ALIASES[field])
        if value not in (None, ""):
            data[field] = value
    for key in ("weight", "proxy_name"):
        value = raw.get(key)
        if value not in (None, ""):
            data[key] = value
    data["source"] = data.get("source") or "workbuddy-import"
    if filename:
        data["import_file"] = str(filename)[:160]
    return data


def parse_json(raw, filename=""):
    """Parse one exported JSON document into a list of normalized data dicts."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InvalidAccount("文件不是 UTF-8 文本")
    try:
        doc = json.loads(text)
    except (ValueError, TypeError):
        raise InvalidAccount("JSON 格式无效")
    if isinstance(doc, dict) and isinstance(doc.get("accounts"), list):
        entries = doc["accounts"]
    elif isinstance(doc, list):
        entries = doc
    else:
        entries = [doc]
    if not entries:
        raise InvalidAccount("JSON 中没有账号条目")
    out = []
    for entry in entries:
        out.append(normalize(entry, filename))
    return out


def expand_files(files):
    """Expand uploaded (filename, bytes) pairs; ZIP packages are extracted.

    ``files`` items are dicts with ``name`` and ``data`` keys.  Returns
    ``(documents, errors)`` where documents are ``(name, bytes)`` JSON files.
    """
    documents = []
    errors = []
    for item in files:
        name = str(item.get("name") or "未命名文件")
        data = item.get("data") or b""
        if len(data) > MAX_IMPORT_BYTES:
            errors.append({"file": name, "message": "文件不能超过 32 MB"})
            continue
        if name.lower().endswith(".zip"):
            try:
                archive = zipfile.ZipFile(io.BytesIO(data))
            except (zipfile.BadZipFile, OSError):
                errors.append({"file": name, "message": "ZIP 包无法打开"})
                continue
            names = [n for n in archive.namelist()
                     if n.lower().endswith(".json") and not n.endswith("/")]
            if not names:
                errors.append({"file": name, "message": "ZIP 包里没有 JSON 账号文件"})
                continue
            if len(names) > MAX_ZIP_ENTRIES:
                errors.append({"file": name, "message": "ZIP 包内账号文件过多"})
                continue
            for member in names:
                info = archive.getinfo(member)
                if info.file_size > MAX_FILE_BYTES:
                    errors.append({"file": member, "message": "文件不能超过 2 MB"})
                    continue
                try:
                    documents.append((member.rsplit("/", 1)[-1], archive.read(info)))
                except (OSError, RuntimeError, zipfile.BadZipFile):
                    errors.append({"file": member, "message": "ZIP 成员读取失败"})
            continue
        if not name.lower().endswith(".json"):
            errors.append({"file": name,
                           "message": "只支持 .json 或 .zip 文件（ZIP 可直接导入）"})
            continue
        if len(data) > MAX_FILE_BYTES:
            errors.append({"file": name, "message": "文件不能超过 2 MB"})
            continue
        documents.append((name, data))
    return documents, errors


def import_accounts(manager, files, channel="codebuddy", overwrite=False):
    """Import uploaded documents into the account pool.

    Returns a summary dict compatible with the upstream panel's shape.
    """
    documents, failed = expand_files(files)
    added = []
    overwritten = []
    rejected = []
    for name, data in documents:
        try:
            entries = parse_json(data, name)
        except InvalidAccount as exc:
            failed.append({"file": name, "message": str(exc)})
            continue
        for entry in entries:
            uid = str(entry.get("uid") or "")
            existing = manager.store.find_account(channel, uid)
            if existing and not overwrite:
                rejected.append({"file": name, "uid": uid,
                                 "message": "账号已存在，未覆盖"})
                continue
            try:
                if existing:
                    acc = manager.store.get_account(existing["id"])
                    merged = dict(acc.get("data") or {})
                    merged.update(entry)
                    acc["data"] = merged
                    acc["channel"] = channel
                    acc["realm"] = acc.get("realm") or entry.get("realm") or ""
                    acc["enabled"] = True
                    manager.store.save_account(acc)
                else:
                    acc = manager.add(channel, entry, name=entry.get("nickname") or "",
                                      realm=entry.get("realm") or "")
                item = {"file": name, "uid": uid, "id": acc["id"],
                        "updated": bool(existing)}
                (overwritten if existing else added).append(item)
            except Exception:
                failed.append({"file": name, "uid": uid, "message": "账号写入失败"})

    return {
        "ok": not failed and not rejected,
        "added": added,
        "overwritten": overwritten,
        "rejected": rejected,
        "failed": failed,
        "uploaded": added + overwritten,
    }


def _safe_filename(uid):
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(uid or "")).strip("._") or "unknown"
    return text[:80]


def export_zip(accounts, channel="codebuddy", realm=""):
    """Build a workbuddy-manager compatible ZIP archive as bytes."""
    buffer = io.BytesIO()
    selected = [a for a in accounts if not channel or a.get("channel") == channel]
    if realm:
        selected = [a for a in selected
                    if str((a.get("data") or {}).get("realm") or a.get("realm") or "")
                    .lower() == realm.lower()]
    written = 0
    seen = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for acc in selected:
            data = acc.get("data") or {}
            uid = str(data.get("uid") or "")
            if not uid or not data.get("access_token"):
                continue
            entry = {}
            for key in EXPORT_FIELDS:
                value = data.get(key)
                if value not in (None, ""):
                    entry[key] = value
            if not entry.get("realm"):
                entry["realm"] = acc.get("realm") or ""
            name = "workbuddy-%s.json" % _safe_filename(uid)
            if name in seen:
                suffix = 2
                while "%s-%d.json" % (name[:-5], suffix) in seen:
                    suffix += 1
                name = "%s-%d.json" % (name[:-5], suffix)
            seen.add(name)
            archive.writestr(name, json.dumps(entry, ensure_ascii=False, indent=2))
            written += 1
    return buffer.getvalue(), written
