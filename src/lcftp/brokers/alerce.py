"""ALeRCE broker plugin for Rubin/LSST alerts.

The query strategy and field names come from the ALeRCE LSST spike; see
``docs/superpowers/notes/alerce-lsst-spike.md``. All knowledge of
ALeRCE's response format is confined to the ``_field`` accessors here.
"""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import Enum
from importlib.metadata import version
from typing import Any, Protocol

from lcftp_models.candidate import BrokerRef, Candidate

from ..photometry import flux_njy_to_ab_mag
from .base import BrokerUnavailableError

__all__ = [
    "DETECTION_FIELDS",
    "OBJECT_FIELDS",
    "AlerceBroker",
    "MissingFieldError",
    "NullFieldError",
    "create_broker",
    "datetime_to_mjd",
    "mjd_to_datetime",
    "resolve_field",
]

_MJD_EPOCH = datetime(1858, 11, 17, tzinfo=UTC)
_SURVEY = "lsst"
_REJECTED_CLASSES = frozenset({"bogus"})
"""Classes whose objects are dropped before fetching detections."""

logger = logging.getLogger(__name__)


def mjd_to_datetime(mjd: float) -> datetime:
    """Convert a Modified Julian Date to a UTC datetime."""
    return _MJD_EPOCH + timedelta(days=mjd)


def datetime_to_mjd(when: datetime) -> float:
    """Convert a datetime to a Modified Julian Date."""
    return (when - _MJD_EPOCH) / timedelta(days=1)


_TRANSIENT = frozenset({429, 502, 503, 504})
"""HTTP statuses worth retrying: rate limiting and gateway trouble."""


class AlerceClient(Protocol):
    """The subset of ``alerce.core.Alerce`` this plugin uses."""

    def query_objects(self, **kwargs: Any) -> Any:
        """Query a page of objects."""

    def query_detections(self, **kwargs: Any) -> Any:
        """Query an object's detections."""


OBJECT_FIELDS: Mapping[str, tuple[str, ...]] = {
    "oid": ("oid",),
    "ra": ("meanra",),
    "dec": ("meandec",),
    "lastmjd": ("lastmjd",),
    "class": ("class_name",),
    "score": ("probability",),
    "classifier_version": ("classifier_version",),
}
"""ALeRCE object-list field names for each logical field, in priority order."""

DETECTION_FIELDS: Mapping[str, tuple[str, ...]] = {
    "mjd": ("mjd", "midpointMjdTai"),
    "flux": ("psfFlux",),
    "ra": ("ra",),
    "dec": ("dec",),
    "alert_id": ("measurement_id", "diaSourceId", "candid"),
    "band": ("band_name",),
}
"""ALeRCE detection field names for each logical field, in priority order."""


class MissingFieldError(ValueError):
    """An ALeRCE record has none of the names for a logical field."""

    def __init__(self, field: str, keys: list[str]) -> None:
        self.field = field
        self.keys = keys
        super().__init__(f"no {field!r} field; record keys: {keys}")


class NullFieldError(ValueError):
    """An ALeRCE record has a logical field, but its value is null."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"{field!r} is null")


def resolve_field(
    record: Mapping[str, Any],
    fields: Mapping[str, tuple[str, ...]],
    logical: str,
    *,
    required: bool = True,
) -> Any:
    """Return the first non-null value among a logical field's names.

    A required field raises `MissingFieldError` when none of its names is a
    key (the response schema has changed) and `NullFieldError` when a name
    is present but every value is null (this record lacks the data).
    """
    names = fields[logical]
    for name in names:
        if record.get(name) is not None:
            return record[name]
    if not required:
        return None
    if any(name in record for name in names):
        raise NullFieldError(logical)
    raise MissingFieldError(logical, sorted(record))


def _classifier_version(obj: Mapping[str, Any]) -> tuple[int, ...]:
    """Sort key for an object row's classifier version (``"2.0.10"``)."""
    raw = resolve_field(
        obj, OBJECT_FIELDS, "classifier_version", required=False
    )
    try:
        return tuple(int(part) for part in str(raw).split("."))
    except ValueError:
        return ()


def _newest_rows(
    objects: Sequence[Mapping[str, Any]], seen: set[str]
) -> list[Mapping[str, Any]]:
    """Keep one row per object not in ``seen``: the newest classifier's.

    ALeRCE lists an object once per classifier that classified it. Rows
    without an oid are kept so they fail field resolution visibly. Rows of
    one object split across pages are not merged; the first page wins.
    """
    rows: list[Mapping[str, Any]] = []
    best: dict[str, int] = {}
    for obj in objects:
        oid = obj.get("oid")
        if oid is None:
            rows.append(obj)
            continue
        key = str(oid)
        if key in seen:
            continue
        if key not in best:
            best[key] = len(rows)
            rows.append(obj)
        elif _classifier_version(obj) > _classifier_version(rows[best[key]]):
            rows[best[key]] = obj
    seen.update(best)
    return rows


class _Outcome(Enum):
    SKIPPED = "skipped"
    """Dropped before its fields were resolved."""

    FILTERED = "filtered"
    """Fields resolved, but the object is unusable or not wanted."""


class AlerceBroker:
    """Poll ALeRCE's LSST API for recently updated, bright objects."""

    def __init__(
        self,
        client: AlerceClient | None = None,
        *,
        page_size: int = 100,
        max_pages: int = 50,
        concurrency: int = 4,
        page_delay_s: float = 0.2,
        retries: int = 4,
        retry_delay_s: float = 2.0,
    ) -> None:
        if client is None:
            from alerce.core import Alerce  # noqa: PLC0415

            client = Alerce()
        self._client = client
        self.page_size = page_size
        self.max_pages = max_pages
        self._semaphore = asyncio.Semaphore(concurrency)
        self._page_delay_s = page_delay_s
        self.retries = retries
        self.retry_delay_s = retry_delay_s

    @property
    def name(self) -> str:
        """Broker name."""
        return "alerce"

    @property
    def version(self) -> str:
        """Version of the alerce client library."""
        try:
            return version("alerce")
        except Exception:  # pragma: no cover
            return "unknown"

    async def poll(
        self, since: datetime, mag_limit: float
    ) -> AsyncIterator[Candidate]:
        """Yield objects detected after ``since`` and brighter than limit."""
        window = [
            datetime_to_mjd(since),
            datetime_to_mjd(datetime.now(tz=UTC)),
        ]
        seen: set[str] = set()
        schema_error: MissingFieldError | None = None
        resolved = 0
        for page in range(1, self.max_pages + 1):
            objects = await self._call(
                self._client.query_objects,
                survey=_SURVEY,
                format="json",
                lastmjd=window,
                order_by="lastmjd",
                order_mode="DESC",
                page=page,
                page_size=self.page_size,
            )
            if not objects:
                break
            unique = _newest_rows(objects, seen)
            results = await asyncio.gather(
                *(self._safe_candidate(o, since, mag_limit) for o in unique)
            )
            for result in results:
                if isinstance(result, MissingFieldError):
                    schema_error = schema_error or result
                elif result is not _Outcome.SKIPPED:
                    resolved += 1
                if isinstance(result, Candidate):
                    yield result
            if self._page_delay_s:
                await asyncio.sleep(self._page_delay_s)
        else:
            logger.warning(
                "ALeRCE poll stopped at max_pages=%d; older updates were not"
                " fetched (raise LCFTP_BROKER_ALERCE_MAX_PAGES)",
                self.max_pages,
            )
        self._check_schema(schema_error, resolved)

    @staticmethod
    def _check_schema(error: MissingFieldError | None, resolved: int) -> None:
        """Fail the poll if no object's fields could be resolved."""
        if error is not None and resolved == 0:
            msg = f"ALeRCE response schema changed: {error}"
            raise BrokerUnavailableError(msg)

    async def _call(self, method: Any, **kwargs: Any) -> Any:
        """Call the client, retrying rate limits and gateway errors.

        The semaphore is held while backing off, so a rate-limited broker
        slows all its requests down rather than just the one refused.
        """
        async with self._semaphore:
            for attempt in range(self.retries + 1):
                try:
                    return await asyncio.to_thread(method, **kwargs)
                except Exception as e:
                    code = getattr(e, "code", None)
                    if code in _TRANSIENT and attempt < self.retries:
                        delay = self._backoff(e, attempt)
                        logger.info(
                            "ALeRCE returned HTTP %s; retrying in %.1f s",
                            code,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    msg = f"ALeRCE request failed: {e}"
                    raise BrokerUnavailableError(msg) from e
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, error: Exception, attempt: int) -> float:
        """Seconds to wait: ``Retry-After`` if given, else exponential."""
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None) or {}
        try:
            return max(0.0, float(headers["Retry-After"]))
        except KeyError, TypeError, ValueError:
            return self.retry_delay_s * 2**attempt

    async def _safe_candidate(
        self, obj: Mapping[str, Any], since: datetime, mag_limit: float
    ) -> Candidate | MissingFieldError | _Outcome:
        """Convert one object, logging and skipping it on any error.

        Returns the candidate, the `MissingFieldError` that made the object
        unusable, `_Outcome.SKIPPED` if its detections could not be fetched,
        or `_Outcome.FILTERED` for any other skip.
        """
        oid = obj.get("oid")
        try:
            return await self._candidate(obj, since, mag_limit)
        except MissingFieldError as e:
            logger.warning("Skipping ALeRCE object %s: %s", oid, e)
            return e
        except BrokerUnavailableError as e:
            logger.warning("Skipping ALeRCE object %s: %s", oid, e)
            return _Outcome.SKIPPED
        except (ValueError, TypeError) as e:
            logger.warning("Skipping ALeRCE object %s: %s", oid, e)
            return _Outcome.FILTERED

    async def _candidate(
        self, obj: Mapping[str, Any], since: datetime, mag_limit: float
    ) -> Candidate | _Outcome:
        oid = resolve_field(obj, OBJECT_FIELDS, "oid")
        try:
            dia_object_id = int(str(oid))
        except ValueError:
            logger.warning(
                "Skipping ALeRCE object %s: oid is not numeric", oid
            )
            return _Outcome.SKIPPED
        classification = resolve_field(
            obj, OBJECT_FIELDS, "class", required=False
        )
        if classification in _REJECTED_CLASSES:
            logger.debug("Skipping ALeRCE object %s: %s", oid, classification)
            return _Outcome.SKIPPED
        score = resolve_field(obj, OBJECT_FIELDS, "score", required=False)
        lastmjd = resolve_field(obj, OBJECT_FIELDS, "lastmjd", required=False)
        if lastmjd is not None and mjd_to_datetime(float(lastmjd)) <= since:
            return _Outcome.SKIPPED
        detections: Sequence[Mapping[str, Any]] = await self._call(
            self._client.query_detections,
            survey=_SURVEY,
            oid=oid,
            format="json",
        )
        if not detections:
            logger.warning("Skipping ALeRCE object %s: no detections", oid)
            return _Outcome.SKIPPED
        latest = max(
            detections,
            key=lambda d: float(resolve_field(d, DETECTION_FIELDS, "mjd")),
        )
        when = mjd_to_datetime(
            float(resolve_field(latest, DETECTION_FIELDS, "mjd"))
        )
        flux = float(resolve_field(latest, DETECTION_FIELDS, "flux"))
        band = str(resolve_field(latest, DETECTION_FIELDS, "band"))
        ra = resolve_field(
            latest, DETECTION_FIELDS, "ra", required=False
        ) or resolve_field(obj, OBJECT_FIELDS, "ra")
        dec = resolve_field(
            latest, DETECTION_FIELDS, "dec", required=False
        ) or resolve_field(obj, OBJECT_FIELDS, "dec")
        if not math.isfinite(flux):
            logger.warning("Skipping ALeRCE object %s: flux %s", oid, flux)
            return _Outcome.FILTERED
        if flux <= 0:
            # Normal in difference imaging: the source is below its template.
            logger.debug("Skipping ALeRCE object %s: flux %s", oid, flux)
            return _Outcome.FILTERED
        mag = flux_njy_to_ab_mag(flux)
        if mag > mag_limit or when <= since:
            return _Outcome.FILTERED
        alert_id = resolve_field(
            latest, DETECTION_FIELDS, "alert_id", required=False
        )
        now = datetime.now(tz=UTC)
        return Candidate(
            dia_object_id=dia_object_id,
            sources=[BrokerRef(broker=self.name, broker_object_id=str(oid))],
            latest_alert_id=str(alert_id) if alert_id is not None else None,
            latest_alert_time=when,
            ra=float(ra) % 360,
            dec=float(dec),
            mag=mag,
            band=band,
            classification=(
                str(classification) if classification is not None else None
            ),
            score=float(score) if score is not None else None,
            first_seen=now,
            last_updated=now,
        )


def create_broker(config: Mapping[str, str]) -> AlerceBroker:
    """Create the broker from ``LCFTP_BROKER_ALERCE_*`` configuration."""
    return AlerceBroker(
        page_size=int(config.get("page_size", "100")),
        max_pages=int(config.get("max_pages", "50")),
        concurrency=int(config.get("concurrency", "4")),
        page_delay_s=float(config.get("page_delay_s", "0.2")),
        retries=int(config.get("retries", "4")),
        retry_delay_s=float(config.get("retry_delay_s", "2")),
    )
