"""Binary storage: local disk (Docker/dev) or private Vercel Blob. Keys are app-generated."""
import os
from .config import env, on_vercel


def data_dir():
    return os.path.dirname(env("DB_PATH", "cds.db")) or "."


class Local:
    def _p(self, key):
        root = os.path.abspath(os.path.join(data_dir(), "files"))
        p = os.path.abspath(os.path.join(root, key))
        if not p.startswith(root + os.sep):
            raise ValueError("bad key")
        return p

    def put(self, key, data, content_type="image/jpeg"):
        p = self._p(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    def get(self, key):
        try:
            with open(self._p(key), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def delete(self, key):
        try:
            os.remove(self._p(key))
        except FileNotFoundError:
            pass


class Blob:
    def __init__(self):
        from vercel.blob import sync
        self.b = sync

    def put(self, key, data, content_type="image/jpeg"):
        self.b.put_blob(key, data, access="private", content_type=content_type, allow_overwrite=True)

    def get(self, key):
        from vercel.blob import BlobNotFoundError
        try:
            return self.b.get_blob(key, access="private").body
        except BlobNotFoundError:
            return None

    def delete(self, key):
        self.b.delete_blob(key)


def storage():
    if env("BLOB_READ_WRITE_TOKEN") or env("BLOB_STORE_ID"):
        return Blob()
    if on_vercel():
        raise RuntimeError("Vercel deployment needs a private Blob store (BLOB_READ_WRITE_TOKEN)")
    return Local()
