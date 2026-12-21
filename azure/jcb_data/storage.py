"""File stores: private Azure Blob (working copies, raw MLS pages), JCB SharePoint (finished files),
and a local folder for tests. Same small interface: read(name) -> bytes|None, write(name, data),
and list(prefix) on stores that can list. Managed identity only; no passwords or keys."""
import base64
import os
import urllib.parse
import xml.etree.ElementTree as ET

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
SIMPLE_LIMIT = 4 * 1024 * 1024
CHUNK = 320 * 1024 * 32          # 10 MiB, a multiple of 320 KiB as Graph requires
BLOCK = 32 * 1024 * 1024         # Blob block size for large uploads


class LocalStore:
    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)

    def _p(self, name):
        return os.path.join(self.folder, *name.split("/"))

    def read(self, name):
        p = self._p(name)
        if not os.path.exists(p):
            return None
        with open(p, "rb") as f:
            return f.read()

    def write(self, name, data, content_type="application/octet-stream"):
        p = self._p(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "wb") as f:
            f.write(data)
        os.replace(p + ".tmp", p)

    def list(self, prefix):
        out = []
        for root, _, files in os.walk(self.folder):
            for fn in files:
                rel = os.path.relpath(os.path.join(root, fn), self.folder).replace(os.sep, "/")
                if rel.startswith(prefix) and not rel.endswith(".tmp"):
                    out.append(rel)
        return sorted(out)


class BlobStore:
    """One private container in JCB's storage account (meckmapsyncd5e5d6 / mls-data).
    The Function App's managed identity holds Storage Blob Data Contributor on it."""

    def __init__(self, account, container, token_provider, session=None):
        self.base = "https://%s.blob.core.windows.net/%s" % (account, container)
        self.token = token_provider
        self.s = session or requests.Session()

    def _h(self, extra=None):
        h = {"Authorization": "Bearer " + self.token(), "x-ms-version": "2021-08-06"}
        h.update(extra or {})
        return h

    def _u(self, name):
        return self.base + "/" + urllib.parse.quote(name)

    def read(self, name):
        r = self.s.get(self._u(name), headers=self._h(), timeout=600)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content

    def write(self, name, data, content_type="application/octet-stream"):
        if len(data) <= BLOCK:
            r = self.s.put(self._u(name), data=data, timeout=600,
                           headers=self._h({"x-ms-blob-type": "BlockBlob", "Content-Type": content_type}))
            r.raise_for_status()
            return
        ids = []
        for i, start in enumerate(range(0, len(data), BLOCK)):
            bid = base64.b64encode(b"%08d" % i).decode()
            ids.append(bid)
            r = self.s.put(self._u(name) + "?comp=block&blockid=" + urllib.parse.quote(bid), data=data[start:start + BLOCK],
                           headers=self._h(), timeout=600)
            r.raise_for_status()
        body = "<?xml version='1.0' encoding='utf-8'?><BlockList>%s</BlockList>" % "".join(
            "<Latest>%s</Latest>" % b for b in ids)
        r = self.s.put(self._u(name) + "?comp=blocklist", data=body.encode(), timeout=600,
                       headers=self._h({"x-ms-blob-content-type": content_type}))
        r.raise_for_status()

    def list(self, prefix):
        out, marker = [], ""
        while True:
            url = self.base + "?restype=container&comp=list&prefix=" + urllib.parse.quote(prefix)
            if marker:
                url += "&marker=" + urllib.parse.quote(marker)
            r = self.s.get(url, headers=self._h(), timeout=120)
            r.raise_for_status()
            root = ET.fromstring(r.content)
            out += [b.findtext("Name") for b in root.iter("Blob")]
            marker = root.findtext("NextMarker") or ""
            if not marker:
                return sorted(out)


class SharePointStore:
    """One folder of the MeckMap site's Documents library, through Microsoft Graph. The managed
    identity has Sites.Selected with write on the MeckMap site only. Subfolders go in the name."""

    def __init__(self, drive_id, folder, token_provider, session=None):
        self.drive_id, self.folder = drive_id, folder.strip("/")
        self.token = token_provider
        self.s = session or requests.Session()

    def _h(self, extra=None):
        h = {"Authorization": "Bearer " + self.token()}
        h.update(extra or {})
        return h

    def _path(self, name):
        full = "/".join(x for x in (self.folder, name) if x)
        return "%s/drives/%s/root:/%s:" % (GRAPH, self.drive_id, urllib.parse.quote(full))

    def read(self, name):
        r = self.s.get(self._path(name) + "/content", headers=self._h(), timeout=600)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content

    def write(self, name, data, content_type="application/octet-stream"):
        if len(data) <= SIMPLE_LIMIT:
            r = self.s.put(self._path(name) + "/content", data=data,
                           headers=self._h({"Content-Type": content_type}), timeout=300)
            r.raise_for_status()
            return
        r = self.s.post(self._path(name) + "/createUploadSession", headers=self._h(),
                        json={"item": {"@microsoft.graph.conflictBehavior": "replace"}}, timeout=60)
        r.raise_for_status()
        url, total = r.json()["uploadUrl"], len(data)
        for start in range(0, total, CHUNK):
            part = data[start:start + CHUNK]
            # The upload URL is pre-authorized; Graph rejects an Authorization header on it.
            q = self.s.put(url, data=part, timeout=600,
                           headers={"Content-Range": "bytes %d-%d/%d" % (start, start + len(part) - 1, total)})
            q.raise_for_status()


def _mi(scope):
    from azure.identity import ManagedIdentityCredential
    cred = ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID") or None)
    return lambda: cred.get_token(scope).token


def storage_token():
    return _mi("https://storage.azure.com/.default")


def graph_token():
    return _mi("https://graph.microsoft.com/.default")
