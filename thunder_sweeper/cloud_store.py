import json
import threading
import time

from . import util


CONFIG_DIR = "config"
THUMB_DIR = "thumbs"
STATE_FILE = "cloud_sync_state.json"


def _state_path():
    return util.DATA_DIR / STATE_FILE


def load_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"thumbs": {}, "config_uploaded_at": 0}


def save_state(state):
    util.atomic_write_json(_state_path(), state)


def _find_child(api, parent_id, name, kind):
    try:
        entries = api.list_folder(parent_id)
    except Exception:
        return None
    wanted = kind.lower().rsplit("#", 1)[-1]
    for entry in entries:
        if entry.get("kind") == kind and entry.get("name") == name:
            return entry
    return None


def ensure_folder(api, parent_id, name):
    entry = _find_child(api, parent_id, name, "drive#folder")
    if entry:
        return entry["id"]
    return api.create_folder(name, parent_id)


def upload_config(api, force=True):
    from . import cloud_config

    data = json.dumps(cloud_config.make_bundle(), ensure_ascii=False, indent=2).encode("utf-8")
    root_id = ensure_folder(api, "", CONFIG_DIR)
    old = _find_child(api, root_id, cloud_config.CLOUD_FILE, "drive#file")
    if old:
        try:
            api.trash(old["id"])
            time.sleep(0.4)
        except Exception:
            pass
    api.upload_file(cloud_config.CLOUD_FILE, root_id, data)
    state = load_state()
    state["config_uploaded_at"] = int(time.time())
    save_state(state)
    return len(data)


def download_config(api):
    from . import cloud_config

    entry = None
    root_id = ensure_folder(api, "", CONFIG_DIR)
    try:
        entry = _find_child(api, root_id, cloud_config.CLOUD_FILE, "drive#file")
    except Exception:
        pass
    if not entry:
        return False
    raw = cloud_config.download(api, entry["id"])
    bundle = json.loads(raw.decode("utf-8"))
    cloud_config.apply_bundle(bundle)
    (_state_path().parent).mkdir(parents=True, exist_ok=True)
    _state_path().write_bytes(raw)
    return True


def _thumb_files():
    if not util.THUMB_DIR.exists():
        return []
    out = []
    for video_dir in sorted(p for p in util.THUMB_DIR.iterdir() if p.is_dir()):
        for image in sorted(video_dir.glob("*.jpg")):
            if image.stat().st_size > 0:
                out.append((video_dir.name, image))
    return out


def upload_thumbs(api, limit=0, on_progress=None):
    state = load_state()
    thumbs = state.setdefault("thumbs", {})
    files = _thumb_files()
    if limit:
        files = files[:limit]
    root_id = ensure_folder(api, "", THUMB_DIR)
    remote_cache = {}
    uploaded = 0
    for idx, (vid, path) in enumerate(files, 1):
        rel = f"{vid}/{path.name}"
        if vid not in remote_cache:
            folder_id = ensure_folder(api, root_id, vid)
            try:
                entries = api.list_folder(folder_id)
            except Exception:
                entries = []
            remote_cache[vid] = {
                e.get("name") for e in entries
                if e.get("kind") == "drive#file"
            }
        if path.name in remote_cache[vid]:
            thumbs[rel] = int(time.time())
            continue
        folder_id = ensure_folder(api, root_id, vid)
        data = path.read_bytes()
        api.upload_file(path.name, folder_id, data)
        thumbs[rel] = int(time.time())
        remote_cache[vid].add(path.name)
        uploaded += 1
        if uploaded % 20 == 0:
            save_state(state)
        if on_progress:
            on_progress(idx, len(files), rel)
    save_state(state)
    return uploaded


def download_thumbs(api):
    state = load_state()
    thumbs = state.setdefault("thumbs", {})
    root_id = ensure_folder(api, "", THUMB_DIR)
    downloaded = 0
    try:
        video_dirs = api.list_folder(root_id)
    except Exception:
        video_dirs = []
    for video_dir in video_dirs:
        if video_dir.get("kind") != "drive#folder":
            continue
        vid = video_dir.get("name") or ""
        if not vid:
            continue
        try:
            files = api.list_folder(video_dir["id"])
        except Exception:
            continue
        target_dir = util.THUMB_DIR / vid
        target_dir.mkdir(parents=True, exist_ok=True)
        for item in files:
            if item.get("kind") != "drive#file":
                continue
            name = item.get("name") or ""
            if not name.lower().endswith(".jpg"):
                continue
            target = target_dir / name
            if target.exists() and target.stat().st_size > 0:
                continue
            try:
                raw = api.play_links(item["id"])
                url = raw.get("vip") or raw.get("media") or raw.get("web")
                if not url:
                    continue
                import requests
                from .chrome_tokens import UA
                resp = requests.get(url, headers={"User-Agent": UA,
                                                  "Referer": "https://pan.xunlei.com/"},
                                    timeout=30)
                resp.raise_for_status()
                target.write_bytes(resp.content)
                downloaded += 1
            except Exception:
                continue
    save_state(state)
    return downloaded


class CloudSync:
    def __init__(self, api):
        self.api = api
        self.lock = threading.Lock()
        self.status = {
            "running": False,
            "kind": "",
            "current": 0,
            "total": 0,
            "message": "",
            "error": None,
            "updated_at": int(time.time()),
        }

    def _begin(self, kind, total=0):
        with self.lock:
            if self.status["running"]:
                raise RuntimeError("已有云端同步任务在运行")
            self.status.update(
                running=True,
                kind=kind,
                current=0,
                total=total,
                message="",
                error=None,
                updated_at=int(time.time()),
            )

    def _finish(self, message=""):
        with self.lock:
            self.status.update(
                running=False,
                message=message,
                updated_at=int(time.time()),
            )

    def status_payload(self):
        with self.lock:
            return {"ok": True, **self.status}

    def config(self):
        self._begin("config")
        try:
            size = upload_config(self.api, force=True)
            self._finish(f"配置已上传 {size} 字节")
            return size
        except Exception as exc:
            self._finish(str(exc))
            raise
        finally:
            with self.lock:
                self.status["running"] = False

    def thumbs(self, limit=0):
        files = _thumb_files()
        self._begin("thumbs", len(files))
        try:
            n = upload_thumbs(self.api, limit=limit,
                              on_progress=self._progress)
            self._finish(f"缩略图同步完成 {n} 张")
            return n
        except Exception as exc:
            self._finish(str(exc))
            raise
        finally:
            with self.lock:
                self.status["running"] = False

    def pull(self):
        self._begin("pull")
        try:
            ok = download_config(self.api)
            n = download_thumbs(self.api)
            self._finish(f"已下载配置 {ok}，缩略图 {n} 张")
            return ok, n
        except Exception as exc:
            self._finish(str(exc))
            raise
        finally:
            with self.lock:
                self.status["running"] = False

    def _progress(self, current, total, message=""):
        with self.lock:
            self.status.update(
                current=current,
                total=total,
                message=str(message),
                updated_at=int(time.time()),
            )
