"""HTTPS без proxy/netrc/git config; DNS проверен и адрес соединения закреплён."""
import http.client
import json
import queue
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote, urljoin, urlsplit

from ...services import ServiceError
from .dto import RepositoryBranch, RepositoryBranches
from .policy import RepositoryHost, public_address, remote_parts


class Deadline:
    def __init__(self, seconds):
        self.end = time.monotonic() + seconds

    def remaining(self):
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise ServiceError(504, "REPOSITORY_TIMEOUT", "Repository import timed out")
        return remaining


class CredentialProvider(Protocol):
    def authorization(self, reference: str, remote_url: str) -> str | None:
        """Только зарегистрированный сервером provider: Authorization, без чтения профилей здесь."""
        ...


@dataclass(frozen=True)
class RepositoryArchive:
    commit_sha: str
    data: bytes


class RepositoryTransport(Protocol):
    def branches(self, remote_url, credential_ref, page, deadline) -> RepositoryBranches: ...
    def fetch(self, remote_url, ref, credential_ref, limits, deadline) -> RepositoryArchive: ...


_DNS_SLOTS = threading.BoundedSemaphore(4)


def resolve_public(host, deadline):
    # getaddrinfo не поддерживает deadline. Ограничены и ожидание, и число зависших resolver threads.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise ServiceError(503, "REPOSITORY_DNS_BUSY", "Repository DNS resolver is busy")
    results = queue.Queue(maxsize=1)

    def resolve():
        try:
            results.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except Exception as error:
            results.put(error)
        finally:
            _DNS_SLOTS.release()

    threading.Thread(target=resolve, daemon=True).start()
    try:
        addresses = results.get(timeout=deadline.remaining())
    except queue.Empty:
        raise ServiceError(504, "REPOSITORY_TIMEOUT", "Repository DNS lookup timed out") from None
    if isinstance(addresses, Exception) or not addresses:
        raise ServiceError(502, "REPOSITORY_UNAVAILABLE", "Repository DNS lookup failed")
    if any(not public_address(row[4][0]) for row in addresses):
        raise ServiceError(422, "REPOSITORY_ADDRESS_DENIED", "Repository host must resolve only to public addresses")
    return addresses[0]


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address, deadline):
        super().__init__(host, timeout=deadline.remaining(), context=ssl.create_default_context())
        self.address, self.deadline = address, deadline

    def connect(self):
        family, kind, proto, _, address = self.address
        self.sock = socket.socket(family, kind, proto)
        self.sock.settimeout(self.deadline.remaining())
        self.sock.connect(address)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)

    def abort(self):
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class SafeHTTPS:
    def __init__(self, host_policy):
        self.host_policy = host_policy

    def get(self, url, deadline, max_bytes, authorization=None):
        for redirect in range(4):
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname not in self.host_policy.allowed_hosts
                    or parsed.netloc != parsed.hostname or parsed.fragment
                    or any(ord(c) < 32 or ord(c) == 127 for c in url)):
                raise ServiceError(422, "REPOSITORY_REDIRECT_DENIED", "Repository URL or redirect is not allowed")
            address = resolve_public(parsed.hostname, deadline)
            connection = PinnedHTTPS(parsed.hostname, address, deadline)
            timer = threading.Timer(deadline.remaining(), connection.abort)
            timer.daemon = True
            timer.start()
            try:
                headers = {"User-Agent": "proveryalka-repository-import", "Accept": "application/vnd.github+json",
                           "Accept-Encoding": "identity"}
                if authorization:
                    headers["Authorization"] = authorization
                connection.request("GET", parsed.path + ("?" + parsed.query if parsed.query else ""), headers=headers)
                response = connection.getresponse()
                deadline.remaining()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location or redirect == 3:
                        raise ServiceError(502, "REPOSITORY_REDIRECT_LIMIT", "Repository redirect limit exceeded")
                    if any(ord(c) < 32 or ord(c) == 127 for c in location):
                        raise ServiceError(422, "REPOSITORY_REDIRECT_DENIED", "Repository redirect is not allowed")
                    try:
                        next_url = urljoin(url, location)
                        next_host = urlsplit(next_url).hostname
                    except ValueError:
                        raise ServiceError(422, "REPOSITORY_REDIRECT_DENIED", "Repository redirect is not allowed") from None
                    authorization = None  # No credential forwarding, even on same-host redirects.
                    url = next_url
                    continue
                if response.status in (401, 404):
                    raise ServiceError(403, "REPOSITORY_ACCESS_REQUIRED", "Repository/ref is missing or requires authorized access")
                if response.status == 403:
                    raise ServiceError(403, "REPOSITORY_ACCESS_DENIED", "Repository access denied or provider rate limit reached")
                if response.status == 422 and self.host_policy.provider == "github" and "/commits/" in parsed.path:
                    raise ServiceError(422, "REPOSITORY_REVISION_INVALID", "Check the branch name or commit SHA")
                if response.status == 429:
                    raise ServiceError(429, "REPOSITORY_RATE_LIMIT", "Repository provider rate limit reached")
                if response.status != 200:
                    raise ServiceError(502, "REPOSITORY_UNAVAILABLE", "Repository provider request failed")
                length = response.getheader("Content-Length")
                if length and (not length.isdigit() or int(length) > max_bytes):
                    raise ServiceError(413, "REPOSITORY_SIZE_LIMIT", "Repository download exceeds byte limit")
                chunks, size = [], 0
                while True:
                    deadline.remaining()
                    chunk = response.read1(min(64 * 1024, max_bytes - size + 1))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise ServiceError(413, "REPOSITORY_SIZE_LIMIT", "Repository download exceeds byte limit")
                    chunks.append(chunk)
                deadline.remaining()
                return b"".join(chunks)
            except (OSError, http.client.HTTPException):
                deadline.remaining()
                raise ServiceError(502, "REPOSITORY_UNAVAILABLE", "Repository HTTPS request failed") from None
            finally:
                timer.cancel()
                connection.close()

    def send(self, method, url, payload, deadline, authorization, max_bytes=4 * 1024 * 1024):
        """Один запрос к API без перенаправлений; возвращает HTTP-статус и разобранный JSON."""
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname != self.host_policy.api_host or parsed.netloc != parsed.hostname
                or parsed.fragment or any(ord(c) < 33 or ord(c) == 127 for c in url)):
            raise ServiceError(422, "REPOSITORY_URL_DENIED", "Repository API URL is not allowed")
        connection = PinnedHTTPS(parsed.hostname, resolve_public(parsed.hostname, deadline), deadline)
        timer = threading.Timer(deadline.remaining(), connection.abort)
        timer.daemon = True
        timer.start()
        try:
            connection.request(method, parsed.path + ("?" + parsed.query if parsed.query else ""),
                               body=None if payload is None else json.dumps(payload).encode(),
                               headers={"User-Agent": "proveryalka-repository-export", "Accept": "application/json",
                                        "Accept-Encoding": "identity", "Content-Type": "application/json",
                                        "Authorization": authorization})
            response = connection.getresponse()
            data = response.read(max_bytes + 1)
            deadline.remaining()
            if len(data) > max_bytes:
                raise ServiceError(502, "REPOSITORY_UNAVAILABLE", "Repository API response is too large")
            if not 200 <= response.status < 300:
                return response.status, None
            return response.status, json.loads(data)
        except (OSError, http.client.HTTPException, ValueError):
            deadline.remaining()
            raise ServiceError(502, "REPOSITORY_UNAVAILABLE", "Repository HTTPS request failed") from None
        finally:
            timer.cancel()
            connection.close()


class ArchiveTransport:
    def __init__(self, host_policy=RepositoryHost(), credential_provider: CredentialProvider | None = None):
        self.host_policy = host_policy
        self.credential_provider = credential_provider
        self.http = SafeHTTPS(host_policy)

    def authorization(self, credential_ref, canonical):
        if not credential_ref:
            return None
        if self.credential_provider is None:
            raise ServiceError(403, "REPOSITORY_CREDENTIAL_UNAVAILABLE", "No repository credential provider is configured")
        try:
            authorization = self.credential_provider.authorization(credential_ref, canonical)
        except Exception:
            raise ServiceError(403, "REPOSITORY_CREDENTIAL_UNAVAILABLE", "Repository credential reference is unavailable") from None
        if not authorization or "\r" in authorization or "\n" in authorization:
            raise ServiceError(403, "REPOSITORY_CREDENTIAL_UNAVAILABLE", "Repository credential reference is unavailable")
        return authorization

    def api(self, remote_url):
        canonical, owner, name = remote_parts(remote_url, self.host_policy)
        if self.host_policy.provider == 'gitlab':
            return canonical, f"https://{self.host_policy.api_host}/api/v4/projects/{quote(owner+'/'+name,safe='')}/repository"
        return canonical, f"https://{self.host_policy.api_host}/repos/{owner}/{name}"

    def branches(self, remote_url, credential_ref, page, deadline):
        canonical, api = self.api(remote_url)
        gitlab = self.host_policy.provider == "gitlab"

        def read(url):
            auth = self.authorization(credential_ref, canonical)
            return json.loads(self.http.get(url, deadline, 2 * 1024 * 1024, auth))

        try:
            default = None
            if page == 1:
                # GitLab exposes project metadata above /repository. GitHub also
                # allows a project literally named "repository".
                metadata = read(api.removesuffix("/repository") if gitlab else api)
                default = metadata["default_branch"]
                if default is not None and not isinstance(default, str):
                    raise ValueError()
            rows = read(f"{api}/branches?per_page=100&page={page}")
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError()
            has_more = len(rows) == 100
            # The default branch may sort beyond the first page.
            if has_more and default and all(row["name"] != default for row in rows):
                rows.insert(0, read(f"{api}/branches/{quote(default, safe='')}"))
            branches = [RepositoryBranch(name=row["name"], commit_sha=row["commit"]["id" if gitlab else "sha"])
                        for row in rows]
            branches.sort(key=lambda branch: branch.name != default)
            return RepositoryBranches(default_branch=default, branches=branches, has_more=has_more)
        except (ValueError, KeyError, TypeError):
            raise ServiceError(502, "REPOSITORY_INVALID_BRANCHES", "Provider returned invalid branch metadata") from None

    def resolve_commit(self, remote_url, ref, credential_ref, deadline):
        canonical, api = self.api(remote_url)
        authorization = self.authorization(credential_ref, canonical)
        revision = ref
        if self.host_policy.provider == "gitlab" and ref == "HEAD":
            data = self.http.get(api.removesuffix("/repository"), deadline, 256 * 1024, authorization)
            try:
                revision = json.loads(data)["default_branch"]
            except (ValueError, KeyError, TypeError):
                revision = None
            if not isinstance(revision, str) or not revision:
                raise ServiceError(422, "REPOSITORY_EMPTY", "The project has no default branch")
            authorization = self.authorization(credential_ref, canonical)
        metadata = self.http.get(f"{api}/commits/{quote(revision, safe='')}", deadline, 256 * 1024, authorization)
        try:
            commit = json.loads(metadata)['id' if self.host_policy.provider == 'gitlab' else 'sha']
            if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise ServiceError(502, "REPOSITORY_INVALID_COMMIT", "Provider did not return a full commit SHA") from None
        if re.fullmatch(r"[0-9a-f]{40}", ref) and ref != commit:
            raise ServiceError(409, "REPOSITORY_COMMIT_MISMATCH", "Provider commit differs from requested SHA")
        return commit

    def fetch(self, remote_url, ref, credential_ref, limits, deadline):
        canonical, api = self.api(remote_url)
        commit = self.resolve_commit(canonical,ref,credential_ref,deadline)
        # Re-check local revocation before the archive request; secrets are not cached.
        authorization = self.authorization(credential_ref,canonical)
        url = f"{api}/archive.tar.gz?sha={commit}" if self.host_policy.provider == 'gitlab' else f"{api}/tarball/{commit}"
        data = self.http.get(url, deadline, limits.download_bytes, authorization)
        return RepositoryArchive(commit, data)
