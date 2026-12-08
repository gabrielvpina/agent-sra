"""NCBI E-utilities HTTP client with POST batching, caching, rate limiting, and retry."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from agent_sra.config import Config
from agent_sra.storage.sqlite import CacheDB

EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
BATCH_SIZE = 200
TTL_SEARCH_S = 24 * 3600
TTL_FETCH_S = 7 * 24 * 3600
TTL_TAXONOMY_S = 30 * 24 * 3600

# Secrets / client identity excluded from cache keys and --explain traces.
_SENSITIVE_OR_IDENTITY_KEYS = frozenset({"api_key", "email", "tool"})
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class AgentSraError(Exception):
    def __init__(self, code: str, message: str, hint: str, exit_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.exit_code = exit_code


class UsageError(AgentSraError):
    def __init__(self, message: str, hint: str) -> None:
        super().__init__("usage_error", message, hint, exit_code=1)


class NotFoundError(AgentSraError):
    def __init__(self, message: str, hint: str) -> None:
        super().__init__("not_found", message, hint, exit_code=2)


class ApiError(AgentSraError):
    def __init__(self, message: str, hint: str) -> None:
        super().__init__("api_error", message, hint, exit_code=3)


class RateLimitError(AgentSraError):
    def __init__(self, message: str, hint: str) -> None:
        super().__init__("rate_limit", message, hint, exit_code=4)


@dataclass(frozen=True)
class FetchResult:
    body: bytes
    fetched_at: str
    from_cache: bool


def make_cache_key(endpoint: str, params: dict[str, str]) -> str:
    """Hash endpoint and non-secret parameters deterministically (never includes api_key)."""
    clean = sorted((k, v) for k, v in params.items() if k not in _SENSITIVE_OR_IDENTITY_KEYS)
    payload = json.dumps([endpoint, clean], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def chunked(items: Iterable[str], size: int = BATCH_SIZE) -> list[list[str]]:
    seq = list(items)
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def _parse_retry_after(header_value: str | None, fallback_s: float) -> float:
    if not header_value:
        return fallback_s
    try:
        return max(0.0, min(60.0, float(header_value.strip())))
    except ValueError:
        return fallback_s


class EntrezClient:
    """Minimal NCBI E-utilities client with SQLite cache and cross-process rate limiting."""

    def __init__(
        self,
        config: Config,
        cache: CacheDB,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 30.0,
        max_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
        use_cache: bool = True,
    ) -> None:
        self.config = config
        self.cache = cache
        self.max_retries = max_retries
        self._sleep = sleep_fn
        self.use_cache = use_cache
        self.trace: list[dict[str, Any]] = []
        self._client = httpx.Client(
            base_url=EUTILS_BASE,
            timeout=timeout_s,
            transport=transport,
            headers={"User-Agent": f"{config.tool_name}/0.1.0"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EntrezClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(self, endpoint: str, params: dict[str, str], *, ttl_s: int) -> FetchResult:
        # Strip any accidental secret before caching or tracing.
        public_params = {k: v for k, v in params.items() if k not in _SENSITIVE_OR_IDENTITY_KEYS}
        cache_key = make_cache_key(endpoint, public_params)

        if self.use_cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                self.trace.append({"endpoint": endpoint, "params": public_params, "cache": True})
                return FetchResult(body=cached.body, fetched_at=cached.fetched_at, from_cache=True)

        req_data = dict(public_params)
        req_data["tool"] = self.config.tool_name
        if self.config.email:
            req_data["email"] = self.config.email
        if self.config.api_key:
            req_data["api_key"] = self.config.api_key

        last_status: int | None = None
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.cache.acquire_rate_slot(self.config.min_request_interval_s)
            try:
                resp = self._client.post(f"/{endpoint}", data=req_data)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self._sleep(float(2**attempt))
                    continue
                raise ApiError(
                    f"Network error calling NCBI {endpoint}: {exc}",
                    "Check network connectivity and retry.",
                ) from exc

            if resp.status_code == 200:
                fetched_at = self.cache.put(cache_key, endpoint, resp.content, ttl_s)
                self.trace.append({"endpoint": endpoint, "params": public_params, "cache": False})
                return FetchResult(body=resp.content, fetched_at=fetched_at, from_cache=False)

            last_status = resp.status_code
            if resp.status_code in _RETRYABLE_STATUS and attempt < self.max_retries:
                wait_s = _parse_retry_after(resp.headers.get("Retry-After"), float(2**attempt))
                self._sleep(wait_s)
                continue
            break

        if last_status == 429:
            raise RateLimitError(
                f"NCBI rate limit exceeded on {endpoint} after {self.max_retries + 1} attempts.",
                "Set NCBI_API_KEY (raises limit from 3 to 10 req/s) or wait a few seconds.",
            )
        raise ApiError(
            f"NCBI {endpoint} failed with HTTP {last_status or 'error'}"
            + (f": {last_exc}" if last_exc else ""),
            "Retry shortly or inspect query with --explain.",
        )

    def esearch(
        self, db: str, term: str, *, retmax: int = 500, retstart: int = 0
    ) -> tuple[list[str], int, FetchResult]:
        ttl = TTL_TAXONOMY_S if db == "taxonomy" else TTL_SEARCH_S
        params: dict[str, str] = {"db": db, "term": term, "retmode": "json", "retmax": str(retmax)}
        if retstart > 0:
            params["retstart"] = str(retstart)
        res = self._request("esearch.fcgi", params, ttl_s=ttl)
        data = json.loads(res.body)
        esearch_res = data.get("esearchresult", {})
        if "ERROR" in esearch_res and not esearch_res.get("idlist"):
            raise ApiError(
                f"NCBI esearch error on {db}: {esearch_res['ERROR']}",
                "Check accession or query syntax with --explain.",
            )
        ids = [str(x) for x in esearch_res.get("idlist", [])]
        count = int(esearch_res.get("count", len(ids)))
        return ids, count, res

    def elink(
        self, dbfrom: str, db: str, ids: list[str], *, linkname: str | None = None
    ) -> list[str]:
        """Resolve linked numeric UIDs across NCBI databases using chunked POST batches."""
        if not ids:
            return []
        linked: list[str] = []
        seen: set[str] = set()
        for batch in chunked(ids):
            params: dict[str, str] = {
                "dbfrom": dbfrom,
                "db": db,
                "id": ",".join(batch),
                "retmode": "json",
            }
            if linkname:
                params["linkname"] = linkname
            res = self._request("elink.fcgi", params, ttl_s=TTL_SEARCH_S)
            data = json.loads(res.body)
            for linkset in data.get("linksets", []):
                for ldb in linkset.get("linksetdbs", []):
                    if linkname and ldb.get("linkname") != linkname:
                        continue
                    for uid in ldb.get("links", []):
                        s_uid = str(uid)
                        if s_uid not in seen:
                            seen.add(s_uid)
                            linked.append(s_uid)
        return linked

    def esummary(
        self, db: str, ids: list[str]
    ) -> tuple[dict[str, dict[str, Any]], FetchResult | None]:
        """Fetch JSON summaries for numeric UIDs in POST batches."""
        if not ids:
            return {}, None
        summaries: dict[str, dict[str, Any]] = {}
        last_res: FetchResult | None = None
        for batch in chunked(ids):
            res = self._request(
                "esummary.fcgi",
                {"db": db, "id": ",".join(batch), "retmode": "json"},
                ttl_s=TTL_FETCH_S,
            )
            last_res = res
            data = json.loads(res.body)
            result = data.get("result", {})
            for uid in result.get("uids", []):
                if uid in result and isinstance(result[uid], dict):
                    summaries[str(uid)] = result[uid]
        return summaries, last_res

    def efetch_batches(
        self,
        db: str,
        ids: list[str],
        *,
        rettype: str | None = None,
        retmode: str = "xml",
    ) -> list[FetchResult]:
        """Fetch raw XML/TSV payloads for numeric UIDs in POST batches."""
        results: list[FetchResult] = []
        for batch in chunked(ids):
            params: dict[str, str] = {"db": db, "id": ",".join(batch), "retmode": retmode}
            if rettype:
                params["rettype"] = rettype
            results.append(self._request("efetch.fcgi", params, ttl_s=TTL_FETCH_S))
        return results
