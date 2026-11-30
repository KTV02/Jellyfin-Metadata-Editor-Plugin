"""Minimal Jellyfin API client with a fixed set of operations.

There is intentionally no generic request method in the public interface:
every call is a named method with a hard-coded path template. Path segments
are validated IDs or enum values, never free user input.
"""
from __future__ import annotations

import base64
import http.client
import json
import re
import threading
import urllib.parse

from . import __version__

ID_RE = re.compile(r"[0-9a-f]{32}")
IMAGE_TYPES = ("Primary", "Backdrop", "Thumb", "Logo", "Banner", "Art")
CLIENT = "Jellyfin Metadata Editor"


class JellyfinError(Exception):
    def __init__(self, status: int, message: str = "Jellyfin request failed"):
        super().__init__(message)
        self.status = status


def check_id(value) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError("invalid item id")
    return value


def _quote_header(value: str) -> str:
    return re.sub(r'[^A-Za-z0-9 ._()\-]', "", value)[:80]


class Jellyfin:
    def __init__(self, base_url: str, api_key: str, concurrency: int = 4, timeout: float = 20.0):
        parts = urllib.parse.urlsplit(base_url)
        self._https = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._https else 80)
        self._base = parts.path.rstrip("/")
        self._key = api_key
        self._sem = threading.BoundedSemaphore(concurrency)
        self._timeout = timeout

    # -- transport ---------------------------------------------------------
    def _auth(self, token=None, device_id="jme-service", device="Metadata Editor service"):
        value = (f'MediaBrowser Client="{CLIENT}", Device="{_quote_header(device)}", '
                 f'DeviceId="{_quote_header(device_id)}", Version="{__version__}"')
        if token:
            value += f', Token="{token}"'
        return value

    def _call(self, method, path, *, query=None, body=None, token=None, admin=False,
              content_type="application/json", raw=False, max_bytes=4 * 1024 * 1024,
              device_id="jme-service", device="Metadata Editor service", timeout=None):
        if admin:
            token = self._key
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
        headers = {"Authorization": self._auth(token, device_id, device), "Accept": "application/json, image/*"}
        payload = None
        if body is not None:
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers["Content-Type"] = content_type
        conn_cls = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        with self._sem:
            conn = conn_cls(self._host, self._port, timeout=timeout or self._timeout)
            try:
                conn.request(method, url, body=payload, headers=headers)
                res = conn.getresponse()
                length = res.getheader("Content-Length")
                if length and length.isdigit() and int(length) > max_bytes:
                    raise JellyfinError(502, "Jellyfin response too large")
                data = res.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise JellyfinError(502, "Jellyfin response too large")
                ctype = res.getheader("Content-Type", "")
                status = res.status
            except (OSError, http.client.HTTPException):
                raise JellyfinError(503, "Jellyfin is unreachable") from None
            finally:
                conn.close()
        if status >= 400:
            raise JellyfinError(status)
        if raw:
            return data, ctype
        if not data:
            return None
        try:
            return json.loads(data)
        except ValueError:
            raise JellyfinError(502, "Unexpected Jellyfin response") from None

    # -- authentication ----------------------------------------------------
    def authenticate(self, username: str, password: str, device_id: str, device: str):
        return self._call("POST", "/Users/AuthenticateByName",
                          body={"Username": username, "Pw": password},
                          device_id=device_id, device=device)

    def logout(self, token: str, device_id: str):
        try:
            self._call("POST", "/Sessions/Logout", token=token, device_id=device_id)
        except JellyfinError:
            pass

    def me(self, token: str, device_id: str):
        return self._call("GET", "/Users/Me", token=token, device_id=device_id)

    def public_info(self):
        return self._call("GET", "/System/Info/Public")

    # -- reads as the user (Jellyfin enforces library and parental access) ---
    def user_views(self, token, user_id, device_id):
        return self._call("GET", "/UserViews", query={"userId": check_id(user_id)},
                          token=token, device_id=device_id)

    def user_items(self, token, user_id, device_id, *, parent_id=None, search=None,
                   types=("Movie", "Series"), start=0, limit=50, recursive=True, ids=None):
        query = {
            "userId": check_id(user_id), "recursive": str(recursive).lower(),
            "includeItemTypes": ",".join(types), "startIndex": int(start), "limit": int(limit),
            "sortBy": "SortName", "sortOrder": "Ascending", "enableTotalRecordCount": "true",
            "fields": "ProductionYear,PremiereDate,ParentId,SeriesName,SeasonName",
            "enableImageTypes": "Primary", "imageTypeLimit": 1, "enableUserData": "false",
        }
        if parent_id:
            query["parentId"] = check_id(parent_id)
        if search:
            query["searchTerm"] = search
        if ids:
            query["ids"] = ",".join(check_id(i) for i in ids)
        return self._call("GET", "/Items", query=query, token=token, device_id=device_id)

    def user_item(self, token, user_id, device_id, item_id):
        return self._call("GET", f"/Items/{check_id(item_id)}",
                          query={"userId": check_id(user_id)}, token=token, device_id=device_id)

    def user_ancestors(self, token, user_id, device_id, item_id):
        return self._call("GET", f"/Items/{check_id(item_id)}/Ancestors",
                          query={"userId": check_id(user_id)}, token=token, device_id=device_id)

    def seasons(self, token, user_id, device_id, series_id):
        return self._call("GET", f"/Shows/{check_id(series_id)}/Seasons",
                          query={"userId": check_id(user_id), "enableImages": "true",
                                 "enableImageTypes": "Primary", "imageTypeLimit": 1},
                          token=token, device_id=device_id)

    def episodes(self, token, user_id, device_id, series_id, season_id):
        return self._call("GET", f"/Shows/{check_id(series_id)}/Episodes",
                          query={"userId": check_id(user_id), "seasonId": check_id(season_id),
                                 "fields": "PremiereDate", "enableImages": "true",
                                 "enableImageTypes": "Primary", "imageTypeLimit": 1},
                          token=token, device_id=device_id)

    def count_episodes(self, token, user_id, device_id, parent_id):
        data = self._call("GET", "/Items", query={
            "userId": check_id(user_id), "parentId": check_id(parent_id), "recursive": "true",
            "includeItemTypes": "Episode", "limit": 0, "enableTotalRecordCount": "true"},
            token=token, device_id=device_id)
        return int((data or {}).get("TotalRecordCount") or 0)

    def remote_search(self, token, device_id, kind, item_id, info):
        if kind not in ("Movie", "Series"):
            raise ValueError("unsupported search type")
        return self._call("POST", f"/Items/RemoteSearch/{kind}", token=token, device_id=device_id,
                          body={"SearchInfo": info, "ItemId": check_id(item_id),
                                "IncludeDisabledProviders": False}, timeout=45)

    def remote_images(self, token, device_id, item_id, image_type, start, limit):
        if image_type not in IMAGE_TYPES:
            raise ValueError("unsupported image type")
        return self._call("GET", f"/Items/{check_id(item_id)}/RemoteImages", token=token,
                          device_id=device_id, timeout=45,
                          query={"type": image_type, "startIndex": int(start), "limit": int(limit),
                                 "includeAllLanguages": "false"})

    # -- privileged operations (service API key) -----------------------------
    def admin_item(self, item_id, user_id):
        # Jellyfin 12.2 requires userId for the full single-item DTO and applies
        # that user's visibility rules even with the service key.
        return self._call("GET", f"/Items/{check_id(item_id)}", admin=True, query={"userId": check_id(user_id)})

    def admin_metadata_editor(self, item_id):
        return self._call("GET", f"/Items/{check_id(item_id)}/MetadataEditor", admin=True)

    def admin_update_item(self, item_id, dto):
        return self._call("POST", f"/Items/{check_id(item_id)}", body=dto, admin=True)

    def admin_refresh(self, item_id, *, full: bool, replace_images: bool):
        mode = "FullRefresh" if full else "Default"
        return self._call("POST", f"/Items/{check_id(item_id)}/Refresh", admin=True, query={
            "metadataRefreshMode": mode, "imageRefreshMode": mode,
            "replaceAllMetadata": str(bool(full)).lower(),
            "replaceAllImages": str(bool(replace_images)).lower(),
            "regenerateTrickplay": "false"})

    def admin_apply_search_result(self, item_id, result, replace_images: bool):
        return self._call("POST", f"/Items/RemoteSearch/Apply/{check_id(item_id)}", admin=True,
                          body=result, query={"replaceAllImages": str(bool(replace_images)).lower()},
                          timeout=60)

    def admin_download_remote_image(self, item_id, image_type, url):
        if image_type not in IMAGE_TYPES:
            raise ValueError("unsupported image type")
        return self._call("POST", f"/Items/{check_id(item_id)}/RemoteImages/Download", admin=True,
                          query={"type": image_type, "imageUrl": url}, timeout=60)

    def admin_image_infos(self, item_id):
        return self._call("GET", f"/Items/{check_id(item_id)}/Images", admin=True)

    def admin_get_image(self, item_id, image_type, index=None, max_width=None, max_bytes=20 * 1024 * 1024):
        if image_type not in IMAGE_TYPES:
            raise ValueError("unsupported image type")
        path = f"/Items/{check_id(item_id)}/Images/{image_type}"
        if index is not None:
            path += f"/{int(index)}"
        query = {"maxWidth": int(max_width), "quality": 85} if max_width else None
        return self._call("GET", path, admin=True, query=query, raw=True, max_bytes=max_bytes)

    def admin_set_image(self, item_id, image_type, data: bytes, mime: str, index=None):
        if image_type not in IMAGE_TYPES:
            raise ValueError("unsupported image type")
        path = f"/Items/{check_id(item_id)}/Images/{image_type}"
        if index is not None:
            path += f"/{int(index)}"
        # Jellyfin expects the image body base64 encoded.
        return self._call("POST", path, admin=True, body=base64.b64encode(data),
                          content_type=mime, timeout=60)

    def admin_delete_image(self, item_id, image_type, index=None):
        if image_type not in IMAGE_TYPES:
            raise ValueError("unsupported image type")
        path = f"/Items/{check_id(item_id)}/Images/{image_type}"
        if index is not None:
            path += f"/{int(index)}"
        return self._call("DELETE", path, admin=True)

    def admin_user(self, user_id):
        return self._call("GET", f"/Users/{check_id(user_id)}", admin=True)

    def admin_virtual_folders(self):
        return self._call("GET", "/Library/VirtualFolders", admin=True) or []

    def admin_users(self):
        return self._call("GET", "/Users", admin=True) or []

    def admin_active_transcodes(self) -> int:
        sessions = self._call("GET", "/Sessions", admin=True, query={"activeWithinSeconds": 120}) or []
        return sum(1 for s in sessions if s.get("NowPlayingItem") and s.get("TranscodingInfo")
                   and not (s["TranscodingInfo"].get("IsVideoDirect") and s["TranscodingInfo"].get("IsAudioDirect")))
