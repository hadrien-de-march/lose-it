"""The known holes of a set of packages, from the public OSV advisory database (https://osv.dev, no key).

One batch request names the packages; each advisory it returns is then read once. Only a package's name, version and
ecosystem are sent. A withdrawn advisory is dropped. An answer that is missing, short or malformed raises
``AdvisoriesUnreadable``: silence from the service never reads as "no holes".
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

from .cvss import base_severity
from .model import PYPI, SEVERITIES, UNKNOWN, Advisory, Hole, Package, canonical_name, version_key

API = "https://api.osv.dev/v1"
#: The service refuses a batch of more than 1,000 queries.
BATCH = 1000
_ATTEMPTS = 4
_SECONDS = 60
_READERS = 8
_MODERATE = {"moderate": "medium"}

#: ``(url, body or None)`` to the answer's bytes; tests pass recorded answers.
Fetch = Callable[[str, "bytes | None"], bytes]
Key = tuple[str, str, str]
Record = dict[str, object]


class AdvisoriesUnreadable(Exception):
    """The advisory service did not give a complete answer."""


def http_fetch(url: str, body: bytes | None) -> bytes:
    """One request, retried when the service is busy or unreachable."""
    headers = {"Content-Type": "application/json"} if body else {}
    problem = ""
    for attempt in range(_ATTEMPTS):
        if attempt:
            time.sleep(2 ** attempt)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=_SECONDS) as answer:
                return bytes(answer.read())
        except urllib.error.HTTPError as exc:
            problem = f"HTTP {exc.code}"
            if exc.code < 500 and exc.code != 429:
                break
        except OSError as exc:
            problem = f"{type(exc).__name__}: {exc}"
    raise AdvisoriesUnreadable(f"{url}: {problem}")


def find_holes(packages: Iterable[Package], fetch: Fetch = http_fetch) -> list[Hole]:
    """Every hole of ``packages``, one per package and advisory, aliases merged."""
    packages = list(packages)
    ids = _advisory_ids(sorted({_key(package) for package in packages}), fetch)
    wanted = sorted({one for found in ids.values() for one in found})
    with ThreadPoolExecutor(_READERS) as pool:
        records = dict(zip(wanted, pool.map(lambda one: _record(one, fetch), wanted), strict=True))
    merged = {key: _merge(key, [records[one] for one in found], fetch) for key, found in ids.items()}
    return [Hole(package, advisory) for package in packages for advisory in merged[_key(package)]]


def _key(package: Package) -> Key:
    return package.ecosystem, package.name, package.version


def _advisory_ids(keys: list[Key], fetch: Fetch) -> dict[Key, set[str]]:
    found: dict[Key, set[str]] = {key: set() for key in keys}
    todo: list[tuple[Key, str]] = [(key, "") for key in keys]
    while todo:
        batch, todo = todo[:BATCH], todo[BATCH:]
        for (key, _), result in zip(batch, _ask(batch, fetch), strict=True):
            vulns, token = result.get("vulns", []), result.get("next_page_token")
            if not isinstance(vulns, list) or not all(isinstance(one, dict) and one.get("id") for one in vulns):
                raise AdvisoriesUnreadable(f"{API}/querybatch: malformed answer for {' '.join(key)}")
            found[key] |= {str(one["id"]) for one in vulns}
            if token:
                todo.append((key, str(token)))
    return found


def _ask(batch: list[tuple[Key, str]], fetch: Fetch) -> list[Record]:
    queries = [{"package": {"ecosystem": key[0], "name": key[1]}, "version": key[2],
                **({"page_token": token} if token else {})} for key, token in batch]
    answer = _json(f"{API}/querybatch", json.dumps({"queries": queries}).encode(), fetch)
    results = answer.get("results")
    if not isinstance(results, list) or len(results) != len(batch):
        count = len(results) if isinstance(results, list) else "no"
        raise AdvisoriesUnreadable(f"{API}/querybatch: {len(batch)} packages asked, {count} answered")
    for (key, _), result in zip(batch, results, strict=True):
        if not isinstance(result, dict):
            raise AdvisoriesUnreadable(f"{API}/querybatch: malformed answer for {' '.join(key)}")
    return results


def _json(url: str, body: bytes | None, fetch: Fetch) -> Record:
    try:
        answer = json.loads(fetch(url, body))
    except ValueError as exc:
        raise AdvisoriesUnreadable(f"{url}: the answer is not JSON: {exc}") from exc
    if not isinstance(answer, dict):
        raise AdvisoriesUnreadable(f"{url}: the answer is not an object")
    return answer


def _record(advisory: str, fetch: Fetch) -> Record:
    url = f"{API}/vulns/{advisory}"
    record = _json(url, None, fetch)
    if record.get("id") != advisory:
        raise AdvisoriesUnreadable(f"{url}: the answer is not advisory {advisory}")
    return record


def _names(record: Record) -> set[str]:
    aliases = record.get("aliases")
    return {str(record["id"]), *(str(one) for one in aliases)} if isinstance(aliases, list) else {str(record["id"])}


def _merge(key: Key, records: list[Record], fetch: Fetch) -> list[Advisory]:
    """One advisory per hole: records that share an id or an alias are the same hole."""
    groups: list[tuple[set[str], list[Record]]] = []
    for record in records:
        if record.get("withdrawn"):
            continue
        names, members = _names(record), [record]
        apart = []
        for other_names, others in groups:
            if names & other_names:
                names, members = names | other_names, members + others
            else:
                apart.append((other_names, others))
        groups = [*apart, (names, members)]
    return sorted((_advisory(key, *group, fetch) for group in groups), key=lambda one: one.id)


def _advisory(key: Key, names: set[str], records: list[Record], fetch: Fetch) -> Advisory:
    # The GitHub record first: it is reviewed, and it states its severity in words.
    records = sorted(records, key=lambda one: (not str(one["id"]).startswith("GHSA-"), str(one["id"])))
    lead = str(records[0]["id"])
    fixes = [fixed for record in records if (fixed := fixed_version(key, record))]
    summary = next((str(one["summary"]) for one in records if one.get("summary")), "")
    return Advisory(lead, tuple(sorted(names - {lead})), _severity(names, records, fetch),
                    fixes[0] if fixes else None, " ".join(summary.split()))


def _severity(names: set[str], records: list[Record], fetch: Fetch) -> str:
    """The first severity a record states; else that of the GitHub record it names; else unknown."""
    if any(name.startswith("MAL-") for name in names):
        return SEVERITIES[-1]  # the package itself is malicious
    for record in records:
        if (stated := _stated_severity(record)) != UNKNOWN:
            return stated
    read = {str(record["id"]) for record in records}
    for name in sorted(names - read):
        if name.startswith("GHSA-") and (stated := _stated_severity(_record(name, fetch))) != UNKNOWN:
            return stated
    return UNKNOWN


def _stated_severity(record: Record) -> str:
    own = record.get("database_specific")
    word = str(own.get("severity") or "").lower() if isinstance(own, dict) else ""
    word = _MODERATE.get(word, word)
    if word in SEVERITIES:
        return word
    scores = record.get("severity")
    vectors = [str(one.get("score")) for one in scores if isinstance(one, dict)] if isinstance(scores, list) else []
    return next((level for vector in vectors if (level := base_severity(vector)) != UNKNOWN), UNKNOWN)


def fixed_version(key: Key, record: Record) -> str | None:
    """The first version without this hole on the branch the package is on, or nothing when none is published."""
    ecosystem, name, version = key
    affected = record.get("affected")
    for one in affected if isinstance(affected, list) else []:
        package = one.get("package", {})
        same = (canonical_name(str(package.get("name"))) == canonical_name(name) if ecosystem == PYPI
                else package.get("name") == name)
        if package.get("ecosystem") != ecosystem or not same:
            continue
        for span in one.get("ranges", []):
            if span.get("type") != "GIT" and (fixed := _fixed_in(span.get("events", []), version)):
                return fixed
    return None


def _fixed_in(events: list[dict[str, str]], version: str) -> str | None:
    """The end of the affected span that holds ``version``: its events alternate ``introduced`` and ``fixed``."""
    current, introduced = version_key(version), None
    for event in events:
        if "introduced" in event:
            introduced = version_key(event["introduced"]) if event["introduced"] != "0" else ((), ())
        elif "fixed" in event and introduced is not None:
            if introduced <= current < version_key(event["fixed"]):
                return event["fixed"]
            introduced = None
    return None
